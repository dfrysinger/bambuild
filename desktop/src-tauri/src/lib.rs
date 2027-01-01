use serde::Deserialize;
use std::fs::{self, OpenOptions};
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use tauri::image::Image;
use tauri::menu::{Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Manager, RunEvent, Url, WindowEvent};
use tauri_plugin_clipboard_manager::ClipboardExt;

pub const DEFAULT_PORT: u16 = 8012;
pub const RESTART_EXIT_CODE: i32 = 75;
const HEALTH_WAIT_TIMEOUT: Duration = Duration::from_secs(25);
const SHUTDOWN_GRACE_PERIOD: Duration = Duration::from_secs(3);

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DesktopSettings {
    pub bind_host: String,
    pub port: u16,
    pub lan_warning_acknowledged: bool,
}

impl Default for DesktopSettings {
    fn default() -> Self {
        Self {
            bind_host: "127.0.0.1".to_string(),
            port: DEFAULT_PORT,
            lan_warning_acknowledged: false,
        }
    }
}

#[derive(Debug, Deserialize)]
struct RawDesktopSettings {
    bind_host: Option<String>,
    port: Option<serde_json::Value>,
    lan_warning_acknowledged: Option<bool>,
}

#[derive(Debug, Deserialize)]
struct RuntimeManifest {
    python_relpath: String,
    app_relpath: String,
    server_relpath: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum HealthProbeResult {
    BamBuild { pid: Option<u64>, legacy: bool },
    ForeignListener,
    Unreachable,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum StartupDecision {
    AttachExternal,
    SpawnManaged,
    PortOccupiedByForeign,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SupervisorAction {
    Stop,
    Respawn,
    ShowError(String),
}

/// Fail-closed parser for `~/.bambuild/desktop_settings.json`.
pub fn parse_desktop_settings(raw: &str) -> DesktopSettings {
    let parsed: RawDesktopSettings = match serde_json::from_str(raw) {
        Ok(v) => v,
        Err(_) => return DesktopSettings::default(),
    };
    let ack = parsed.lan_warning_acknowledged == Some(true);
    let raw_host = parsed.bind_host.unwrap_or_else(|| "127.0.0.1".to_string());
    let bind_host = if raw_host.trim() == "0.0.0.0" && ack {
        "0.0.0.0".to_string()
    } else {
        "127.0.0.1".to_string()
    };
    let port = parsed
        .port
        .and_then(|v| v.as_u64())
        .and_then(|n| u16::try_from(n).ok())
        .filter(|&p| p >= 1024)
        .unwrap_or(DEFAULT_PORT);

    DesktopSettings {
        bind_host,
        port,
        lan_warning_acknowledged: ack,
    }
}

/// Classify a `/health` JSON response body, recognizing BOTH the extended new payload
/// (`app == "bambuild"`) and the pre-port legacy macOS `launchd` shape (`ok, pid, clients, mode, file`).
pub fn classify_health_json(body: &str) -> HealthProbeResult {
    let val: serde_json::Value = match serde_json::from_str(body.trim()) {
        Ok(v) => v,
        Err(_) => return HealthProbeResult::ForeignListener,
    };
    let obj = match val.as_object() {
        Some(m) => m,
        None => return HealthProbeResult::ForeignListener,
    };
    let ok = obj.get("ok").and_then(|v| v.as_bool()).unwrap_or(false);
    if !ok {
        return HealthProbeResult::ForeignListener;
    }
    let pid = obj.get("pid").and_then(|v| v.as_u64());
    if obj.get("app").and_then(|v| v.as_str()) == Some("bambuild") {
        return HealthProbeResult::BamBuild { pid, legacy: false };
    }
    // Legacy BamBuild /health shape: {ok: true, pid, clients, mode, file}
    let has_legacy_keys = obj.contains_key("pid")
        && obj.contains_key("clients")
        && obj.contains_key("mode")
        && obj.contains_key("file");
    if has_legacy_keys {
        return HealthProbeResult::BamBuild { pid, legacy: true };
    }
    HealthProbeResult::ForeignListener
}

pub fn decide_startup(probe: &HealthProbeResult) -> StartupDecision {
    match probe {
        HealthProbeResult::BamBuild { .. } => StartupDecision::AttachExternal,
        HealthProbeResult::Unreachable => StartupDecision::SpawnManaged,
        HealthProbeResult::ForeignListener => StartupDecision::PortOccupiedByForeign,
    }
}

pub fn decide_supervisor_action(exit_code: Option<i32>, shutting_down: bool) -> SupervisorAction {
    if shutting_down {
        return SupervisorAction::Stop;
    }
    if exit_code == Some(RESTART_EXIT_CODE) {
        return SupervisorAction::Respawn;
    }
    match exit_code {
        Some(code) => SupervisorAction::ShowError(format!(
            "BamBuild server exited unexpectedly (code {}).",
            code
        )),
        None => SupervisorAction::ShowError(
            "BamBuild server terminated unexpectedly by signal.".to_string(),
        ),
    }
}

fn user_home_dir() -> PathBuf {
    #[cfg(target_os = "windows")]
    {
        if let Ok(h) = std::env::var("USERPROFILE") {
            if !h.trim().is_empty() {
                return PathBuf::from(h);
            }
        }
        if let Ok(h) = std::env::var("HOME") {
            if !h.trim().is_empty() {
                return PathBuf::from(h);
            }
        }
    }
    #[cfg(not(target_os = "windows"))]
    {
        if let Ok(h) = std::env::var("HOME") {
            if !h.trim().is_empty() {
                return PathBuf::from(h);
            }
        }
        if let Ok(h) = std::env::var("USERPROFILE") {
            if !h.trim().is_empty() {
                return PathBuf::from(h);
            }
        }
    }
    PathBuf::from(".")
}

pub fn splash_base_url_for_os(is_windows: bool) -> &'static str {
    if is_windows {
        "http://tauri.localhost/index.html"
    } else {
        "tauri://localhost/index.html"
    }
}

pub fn splash_base_url() -> &'static str {
    splash_base_url_for_os(cfg!(target_os = "windows"))
}

pub fn bambuild_state_dir() -> PathBuf {
    if let Ok(raw) = std::env::var("BAM_STATE_DIR") {
        if !raw.trim().is_empty() {
            return PathBuf::from(raw.trim());
        }
    }
    user_home_dir().join(".bambuild")
}

pub fn desktop_settings_path() -> PathBuf {
    if let Ok(raw) = std::env::var("BAM_DESKTOP_SETTINGS") {
        if !raw.trim().is_empty() {
            return PathBuf::from(raw.trim());
        }
    }
    bambuild_state_dir().join("desktop_settings.json")
}

pub fn server_log_path() -> PathBuf {
    bambuild_state_dir().join("desktop-server.log")
}

pub fn load_desktop_settings() -> DesktopSettings {
    let path = desktop_settings_path();
    let mut cfg = match fs::read_to_string(&path) {
        Ok(raw) => parse_desktop_settings(&raw),
        Err(_) => DesktopSettings::default(),
    };
    // Honor explicit port override (for isolated testing or custom launchd/CLI port)
    for key in ["BAM_DESKTOP_PORT", "BAM_WORKSPACE_PORT"] {
        if let Ok(raw_p) = std::env::var(key) {
            if let Ok(p) = raw_p.trim().parse::<u16>() {
                if p >= 1024 {
                    cfg.port = p;
                    break;
                }
            }
        }
    }
    cfg
}

fn decode_http_body(raw_response: &[u8]) -> Option<(u16, String)> {
    let raw_str = String::from_utf8_lossy(raw_response);
    let (head, body) = raw_str
        .split_once("\r\n\r\n")
        .or_else(|| raw_str.split_once("\n\n"))?;
    let status_line = head.lines().next()?;
    let status_code = status_line.split_whitespace().nth(1)?.parse::<u16>().ok()?;
    let is_chunked = head
        .lines()
        .any(|ln| ln.to_ascii_lowercase().contains("transfer-encoding:") && ln.to_ascii_lowercase().contains("chunked"));
    if !is_chunked {
        return Some((status_code, body.to_string()));
    }
    let mut decoded = String::new();
    let mut rest = body;
    loop {
        let (size_line, after) = rest.split_once("\r\n")?;
        let hex_part = size_line.split(';').next().unwrap_or("").trim();
        let chunk_len = usize::from_str_radix(hex_part, 16).ok()?;
        if chunk_len == 0 {
            break;
        }
        if after.len() < chunk_len {
            return None;
        }
        decoded.push_str(&after[..chunk_len]);
        rest = after[chunk_len..].strip_prefix("\r\n").unwrap_or(&after[chunk_len..]);
    }
    Some((status_code, decoded))
}

pub fn probe_health(port: u16) -> HealthProbeResult {
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    let mut stream = match TcpStream::connect_timeout(&addr, Duration::from_millis(800)) {
        Ok(s) => s,
        Err(_) => return HealthProbeResult::Unreachable,
    };
    let _ = stream.set_read_timeout(Some(Duration::from_millis(1200)));
    let _ = stream.set_write_timeout(Some(Duration::from_millis(800)));
    let req = format!(
        "GET /health HTTP/1.1\r\nHost: 127.0.0.1:{}\r\nConnection: close\r\nAccept: application/json\r\n\r\n",
        port
    );
    if stream.write_all(req.as_bytes()).is_err() {
        return HealthProbeResult::ForeignListener;
    }
    let mut buf = Vec::with_capacity(1024);
    let _ = stream.read_to_end(&mut buf);
    match decode_http_body(&buf) {
        Some((200, body)) => classify_health_json(&body),
        _ => HealthProbeResult::ForeignListener,
    }
}

fn wait_for_bambuild_health(
    port: u16,
    timeout: Duration,
    shutting_down: &AtomicBool,
    managed: &ManagedChild,
) -> Result<(), String> {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if shutting_down.load(Ordering::SeqCst) {
            return Err("shutting_down".to_string());
        }
        if matches!(probe_health(port), HealthProbeResult::BamBuild { .. }) {
            return Ok(());
        }
        // Detect early server crash (e.g. server.lock conflict or missing Python module) immediately!
        let exited = {
            let mut cg = managed.child.lock().unwrap_or_else(|e| e.into_inner());
            match cg.as_mut() {
                Some(c) => c.try_wait().ok().flatten(),
                None => return Err("server process ended unexpectedly".to_string()),
            }
        };
        if let Some(st) = exited {
            return Err(format!(
                "BamBuild server exited during startup (status {}).",
                st.code()
                    .map(|c| c.to_string())
                    .unwrap_or_else(|| "signal".to_string())
            ));
        }
        thread::sleep(Duration::from_millis(150));
    }
    Err(format!(
        "The local server did not become ready on port {} within {}s.",
        port,
        timeout.as_secs()
    ))
}

fn resolve_resources_root(app: &AppHandle) -> Result<PathBuf, String> {
    let mut candidates = Vec::new();
    if let Ok(env_dir) = std::env::var("BAM_DESKTOP_RESOURCES_DIR") {
        if !env_dir.trim().is_empty() {
            candidates.push(PathBuf::from(env_dir.trim()));
        }
    }
    if let Ok(res_dir) = app.path().resource_dir() {
        candidates.push(res_dir.join("resources"));
        candidates.push(res_dir);
    }
    // Development fallback ONLY in debug builds so release packages never silently use source-tree resources!
    #[cfg(debug_assertions)]
    {
        let manifest_res = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("resources");
        candidates.push(manifest_res);
    }

    for cand in &candidates {
        if cand.join("runtime-manifest.json").is_file() {
            return Ok(cand.clone());
        }
    }
    Err(format!(
        "Bundled Python runtime manifest not found. Searched: {:?}",
        candidates
    ))
}

struct ManagedChild {
    child: Mutex<Option<Child>>,
    stdin: Mutex<Option<ChildStdin>>,
}

struct ServerState {
    port: Mutex<u16>,
    owns_server: AtomicBool,
    shutting_down: AtomicBool,
    supervisor_gen: AtomicU64,
    restart_lock: Mutex<()>,
    active_child: Mutex<Option<Arc<ManagedChild>>>,
}

fn terminate_managed_child(managed: &ManagedChild) {
    // Closing stdin pipe triggers Python's `--exit-on-stdin-eof` clean shutdown & session flush.
    {
        let mut stdin_guard = managed.stdin.lock().unwrap_or_else(|e| e.into_inner());
        drop(stdin_guard.take());
    }
    let deadline = Instant::now() + SHUTDOWN_GRACE_PERIOD;
    loop {
        let exited = {
            let mut cg = managed.child.lock().unwrap_or_else(|e| e.into_inner());
            match cg.as_mut() {
                Some(c) => matches!(c.try_wait(), Ok(Some(_))),
                None => true,
            }
        };
        if exited {
            break;
        }
        if Instant::now() >= deadline {
            let mut cg = managed.child.lock().unwrap_or_else(|e| e.into_inner());
            if let Some(c) = cg.as_mut() {
                let _ = c.kill();
                let _ = c.wait();
            }
            break;
        }
        thread::sleep(Duration::from_millis(60));
    }
}

impl ServerState {
    fn new(port: u16) -> Self {
        Self {
            port: Mutex::new(port),
            owns_server: AtomicBool::new(false),
            shutting_down: AtomicBool::new(false),
            supervisor_gen: AtomicU64::new(0),
            restart_lock: Mutex::new(()),
            active_child: Mutex::new(None),
        }
    }

    fn current_port(&self) -> u16 {
        *self.port.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn set_port(&self, port: u16) {
        *self.port.lock().unwrap_or_else(|e| e.into_inner()) = port;
    }

    fn local_url(&self) -> String {
        format!("http://127.0.0.1:{}", self.current_port())
    }

    /// Gracefully shut down the owned Python server via stdin EOF (with 3s hard-kill fallback).
    /// NEVER kills an external server (`active_child` is only populated when BamBuild spawned it).
    fn shutdown_owned_server(&self) {
        let child_arc = {
            let mut guard = self.active_child.lock().unwrap_or_else(|e| e.into_inner());
            self.supervisor_gen.fetch_add(1, Ordering::SeqCst);
            self.shutting_down.store(true, Ordering::SeqCst);
            self.owns_server.store(false, Ordering::SeqCst);
            guard.take()
        };
        if let Some(managed) = child_arc {
            terminate_managed_child(&managed);
        }
    }

    fn restart_managed_server(self: &Arc<Self>, app: AppHandle) {
        let _guard = self.restart_lock.lock().unwrap_or_else(|e| e.into_inner());
        self.shutdown_owned_server();
        self.shutting_down.store(false, Ordering::SeqCst);
        start_or_attach_supervisor(app, self.clone());
    }
}

fn spawn_python_server(resources_root: &Path, cfg: &DesktopSettings) -> Result<Arc<ManagedChild>, String> {
    let manifest_raw = fs::read_to_string(resources_root.join("runtime-manifest.json"))
        .map_err(|e| format!("Failed reading runtime-manifest.json: {}", e))?;
    let manifest: RuntimeManifest = serde_json::from_str(&manifest_raw)
        .map_err(|e| format!("Invalid runtime-manifest.json: {}", e))?;

    let py_exe = resources_root.join(&manifest.python_relpath);
    let app_dir = resources_root.join(&manifest.app_relpath);
    let server_py = resources_root.join(&manifest.server_relpath);
    if !py_exe.is_file() {
        return Err(format!("Bundled Python binary missing: {}", py_exe.display()));
    }
    if !server_py.is_file() {
        return Err(format!("Bundled server.py missing: {}", server_py.display()));
    }

    let state_dir = bambuild_state_dir();
    let _ = fs::create_dir_all(&state_dir);
    let log_path = server_log_path();
    let stdout_file = OpenOptions::new()
        .create(true)
        .append(true)
        .open(&log_path)
        .map_err(|e| format!("Could not open server log {}: {}", log_path.display(), e))?;
    let stderr_file = stdout_file
        .try_clone()
        .map_err(|e| format!("Could not clone server log handle: {}", e))?;

    let mut cmd = Command::new(&py_exe);
    cmd.arg("-s")
        .arg(&server_py)
        .arg("--host")
        .arg(&cfg.bind_host)
        .arg("--port")
        .arg(cfg.port.to_string())
        .arg("--exit-on-stdin-eof")
        .env_remove("PYTHONHOME")
        .env_remove("PYTHONSTARTUP")
        .env("PYTHONPATH", &app_dir)
        .env("PYTHONNOUSERSITE", "1")
        .env("BAM_MANAGED_BY", "tauri")
        .stdin(Stdio::piped())
        .stdout(Stdio::from(stdout_file))
        .stderr(Stdio::from(stderr_file));

    // Linux AppImage's AppRun exports PYTHONHOME and LD_LIBRARY_PATH pointing at <AppDir>/usr;
    // remove AppDir's LD_LIBRARY_PATH so bundled standalone Python uses its own libraries cleanly.
    #[cfg(target_os = "linux")]
    {
        if std::env::var_os("APPDIR").is_some() || std::env::var_os("APPIMAGE").is_some() {
            cmd.env_remove("LD_LIBRARY_PATH");
        }
    }

    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    let mut child = cmd
        .spawn()
        .map_err(|e| format!("Failed spawning BamBuild Python server: {}", e))?;
    let stdin = child.stdin.take();
    Ok(Arc::new(ManagedChild {
        child: Mutex::new(Some(child)),
        stdin: Mutex::new(stdin),
    }))
}

fn url_encode_query(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for b in s.bytes() {
        match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => out.push(b as char),
            b' ' => out.push_str("%20"),
            _ => out.push_str(&format!("%{:02X}", b)),
        }
    }
    out
}

fn navigate_main_window(app: &AppHandle, target_url: &str) {
    if let Some(win) = app.get_webview_window("main") {
        if let Ok(parsed) = Url::parse(target_url) {
            let _ = win.navigate(parsed);
        }
    }
}

fn show_splash_error(app: &AppHandle, title: &str, detail: &str, can_restart: bool) {
    let url = format!(
        "{}?error={}&detail={}&can_restart={}",
        splash_base_url(),
        url_encode_query(title),
        url_encode_query(detail),
        if can_restart { "1" } else { "0" }
    );
    navigate_main_window(app, &url);
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.show();
        let _ = win.set_focus();
    }
}

fn start_or_attach_supervisor(app: AppHandle, state: Arc<ServerState>) {
    let my_gen = state.supervisor_gen.fetch_add(1, Ordering::SeqCst) + 1;
    thread::spawn(move || {
        loop {
            if state.shutting_down.load(Ordering::SeqCst)
                || state.supervisor_gen.load(Ordering::SeqCst) != my_gen
            {
                return;
            }
            let cfg = load_desktop_settings();
            state.set_port(cfg.port);
            let probe = probe_health(cfg.port);

            match decide_startup(&probe) {
                StartupDecision::AttachExternal => {
                    state.owns_server.store(false, Ordering::SeqCst);
                    navigate_main_window(&app, &format!("http://127.0.0.1:{}", cfg.port));
                    return;
                }
                StartupDecision::PortOccupiedByForeign => {
                    state.owns_server.store(false, Ordering::SeqCst);
                    show_splash_error(
                        &app,
                        "Port already in use",
                        &format!(
                            "Port {} is occupied by another application (not BamBuild). Stop that service or choose another port in {}.",
                            cfg.port,
                            desktop_settings_path().display()
                        ),
                        false,
                    );
                    return;
                }
                StartupDecision::SpawnManaged => {
                    let resources_root = match resolve_resources_root(&app) {
                        Ok(r) => r,
                        Err(msg) => {
                            show_splash_error(&app, "Runtime missing", &msg, false);
                            return;
                        }
                    };
                    let managed = match spawn_python_server(&resources_root, &cfg) {
                        Ok(m) => m,
                        Err(msg) => {
                            show_splash_error(&app, "Failed to start BamBuild", &msg, true);
                            return;
                        }
                    };
                    // Atomically verify ownership under active_child lock before publishing;
                    // if superseded or shutting down mid-spawn, immediately close & reap the child!
                    let published = {
                        let mut guard = state.active_child.lock().unwrap_or_else(|e| e.into_inner());
                        if state.shutting_down.load(Ordering::SeqCst)
                            || state.supervisor_gen.load(Ordering::SeqCst) != my_gen
                        {
                            false
                        } else {
                            state.owns_server.store(true, Ordering::SeqCst);
                            *guard = Some(managed.clone());
                            true
                        }
                    };
                    if !published {
                        terminate_managed_child(&managed);
                        return;
                    }

                    match wait_for_bambuild_health(
                        cfg.port,
                        HEALTH_WAIT_TIMEOUT,
                        &state.shutting_down,
                        &managed,
                    ) {
                        Ok(()) => {
                            if state.supervisor_gen.load(Ordering::SeqCst) == my_gen {
                                navigate_main_window(&app, &format!("http://127.0.0.1:{}", cfg.port));
                            }
                        }
                        Err(reason) => {
                            if state.shutting_down.load(Ordering::SeqCst)
                                || state.supervisor_gen.load(Ordering::SeqCst) != my_gen
                            {
                                return;
                            }
                            show_splash_error(
                                &app,
                                "BamBuild server failed to start",
                                &format!("{} Log: {}", reason, server_log_path().display()),
                                true,
                            );
                            return;
                        }
                    }

                    // Wait for child exit (blocking on try_wait poll so shutdown_owned_server can also lock child)
                    let exit_code = loop {
                        let maybe_status = {
                            let mut cg = managed.child.lock().unwrap_or_else(|e| e.into_inner());
                            match cg.as_mut() {
                                Some(c) => c.try_wait().ok().flatten(),
                                None => break Some(0),
                            }
                        };
                        if let Some(st) = maybe_status {
                            break st.code();
                        }
                        if state.shutting_down.load(Ordering::SeqCst)
                            || state.supervisor_gen.load(Ordering::SeqCst) != my_gen
                        {
                            return;
                        }
                        thread::sleep(Duration::from_millis(120));
                    };

                    {
                        let mut guard = state.active_child.lock().unwrap_or_else(|e| e.into_inner());
                        if let Some(cur) = guard.as_ref() {
                            if Arc::ptr_eq(cur, &managed) {
                                *guard = None;
                            }
                        }
                    }

                    if state.supervisor_gen.load(Ordering::SeqCst) != my_gen {
                        return;
                    }

                    match decide_supervisor_action(exit_code, state.shutting_down.load(Ordering::SeqCst)) {
                        SupervisorAction::Stop => return,
                        SupervisorAction::Respawn => {
                            // Dedicated exit code 75 (bind_host changed): brief settle & loop to respawn!
                            thread::sleep(Duration::from_millis(150));
                            continue;
                        }
                        SupervisorAction::ShowError(err_msg) => {
                            show_splash_error(
                                &app,
                                "BamBuild server stopped",
                                &format!("{} Log: {}", err_msg, server_log_path().display()),
                                true,
                            );
                            return;
                        }
                    }
                }
            }
        }
    });
}

#[tauri::command]
fn restart_server(app: AppHandle, state: tauri::State<'_, Arc<ServerState>>) -> Result<(), String> {
    let st = state.inner().clone();
    thread::spawn(move || {
        st.restart_managed_server(app);
    });
    Ok(())
}

#[tauri::command]
fn open_server_log() -> Result<(), String> {
    let log_path = server_log_path();
    let _ = fs::create_dir_all(bambuild_state_dir());
    if !log_path.exists() {
        let _ = fs::write(&log_path, "");
    }
    #[cfg(target_os = "macos")]
    {
        Command::new("open")
            .arg(&log_path)
            .stdin(Stdio::null())
            .spawn()
            .map_err(|e| e.to_string())?;
    }
    #[cfg(target_os = "windows")]
    {
        Command::new("explorer.exe")
            .arg(&log_path)
            .stdin(Stdio::null())
            .spawn()
            .map_err(|e| e.to_string())?;
    }
    #[cfg(target_os = "linux")]
    {
        Command::new("xdg-open")
            .arg(&log_path)
            .stdin(Stdio::null())
            .spawn()
            .map_err(|e| e.to_string())?;
    }
    Ok(())
}

fn show_main_window(app: &AppHandle) {
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.unminimize();
        let _ = win.show();
        let _ = win.set_focus();
    }
}

fn setup_tray(app: &AppHandle, state: Arc<ServerState>) -> tauri::Result<()> {
    let show_item = MenuItem::with_id(app, "show", "Show BamBuild", true, None::<&str>)?;
    let remote_item = MenuItem::with_id(app, "remote_access", "Remote Access…", true, None::<&str>)?;
    let copy_url_item = MenuItem::with_id(app, "copy_url", "Copy Local URL", true, None::<&str>)?;
    let sep1 = PredefinedMenuItem::separator(app)?;
    let restart_item = MenuItem::with_id(app, "restart", "Restart Server", true, None::<&str>)?;
    let sep2 = PredefinedMenuItem::separator(app)?;
    let quit_item = MenuItem::with_id(app, "quit", "Quit BamBuild", true, None::<&str>)?;

    let menu = Menu::with_items(
        app,
        &[
            &show_item,
            &remote_item,
            &copy_url_item,
            &sep1,
            &restart_item,
            &sep2,
            &quit_item,
        ],
    )?;

    let tray_icon = Image::from_bytes(include_bytes!("../icons/tray.png"))?;
    let st_menu = state.clone();

    TrayIconBuilder::with_id("bambuild-tray")
        .icon(tray_icon)
        .tooltip("BamBuild — 3D Printing Workspace")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                show_main_window(tray.app_handle());
            }
        })
        .on_menu_event(move |app, event| match event.id.as_ref() {
            "show" => show_main_window(app),
            "remote_access" => {
                show_main_window(app);
                let url = format!("{}/#remote-access", st_menu.local_url());
                navigate_main_window(app, &url);
            }
            "copy_url" => {
                let _ = app.clipboard().write_text(st_menu.local_url());
            }
            "restart" => {
                if st_menu.owns_server.load(Ordering::SeqCst) {
                    let st_clone = st_menu.clone();
                    let app_clone = app.clone();
                    thread::spawn(move || {
                        st_clone.restart_managed_server(app_clone);
                    });
                }
            }
            "quit" => {
                st_menu.shutdown_owned_server();
                app.exit(0);
            }
            _ => {}
        })
        .build(app)?;

    Ok(())
}

pub fn run() {
    #[cfg(target_os = "linux")]
    {
        if std::env::var("BAMBUILD_WEBKIT_DISABLE_DMABUF").as_deref() == Ok("1") {
            std::env::set_var("WEBKIT_DISABLE_DMABUF_RENDERER", "1");
        }
    }

    let initial_cfg = load_desktop_settings();
    let server_state = Arc::new(ServerState::new(initial_cfg.port));
    let state_for_setup = server_state.clone();
    let state_for_window = server_state.clone();
    let state_for_run = server_state.clone();

    let app = tauri::Builder::default()
        .plugin(tauri_plugin_clipboard_manager::init())
        .manage(server_state)
        .invoke_handler(tauri::generate_handler![restart_server, open_server_log])
        .setup(move |app| {
            setup_tray(app.handle(), state_for_setup.clone())?;
            start_or_attach_supervisor(app.handle().clone(), state_for_setup.clone());
            Ok(())
        })
        .on_window_event(move |window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                if !state_for_window.shutting_down.load(Ordering::SeqCst) {
                    // Close window -> hide to system tray so mobile/remote web access stays live!
                    api.prevent_close();
                    let _ = window.hide();
                }
            }
        })
        .build(tauri::generate_context!())
        .expect("error building BamBuild desktop application");

    app.run(move |app_handle, event| match event {
        RunEvent::ExitRequested { .. } | RunEvent::Exit => {
            state_for_run.shutdown_owned_server();
        }
        #[cfg(target_os = "macos")]
        RunEvent::Reopen { .. } => {
            show_main_window(app_handle);
        }
        _ => {}
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn desktop_settings_fail_closed_on_missing_corrupt_or_unacked_lan() {
        assert_eq!(parse_desktop_settings(""), DesktopSettings::default());
        assert_eq!(parse_desktop_settings("{not json"), DesktopSettings::default());
        assert_eq!(
            parse_desktop_settings(r#"{"bind_host":"0.0.0.0","port":8012,"lan_warning_acknowledged":false}"#),
            DesktopSettings {
                bind_host: "127.0.0.1".to_string(),
                port: 8012,
                lan_warning_acknowledged: false,
            }
        );
        assert_eq!(
            parse_desktop_settings(r#"{"bind_host":"0.0.0.0","port":9090,"lan_warning_acknowledged":true}"#),
            DesktopSettings {
                bind_host: "0.0.0.0".to_string(),
                port: 9090,
                lan_warning_acknowledged: true,
            }
        );
        // Invalid privileged port resets to 8012
        assert_eq!(
            parse_desktop_settings(r#"{"bind_host":"127.0.0.1","port":80,"lan_warning_acknowledged":false}"#).port,
            DEFAULT_PORT
        );
    }

    #[test]
    fn health_classifier_recognizes_new_and_legacy_bambuild_and_rejects_foreign() {
        let new_payload = r#"{"ok":true,"app":"bambuild","pid":4242,"clients":1,"mode":"print","file":null,"bind_host":"127.0.0.1","port":8012}"#;
        assert_eq!(
            classify_health_json(new_payload),
            HealthProbeResult::BamBuild {
                pid: Some(4242),
                legacy: false,
            }
        );

        let legacy_payload = r#"{"ok":true,"pid":1337,"clients":0,"mode":"assembly","file":null}"#;
        assert_eq!(
            classify_health_json(legacy_payload),
            HealthProbeResult::BamBuild {
                pid: Some(1337),
                legacy: true,
            }
        );

        let foreign_payload = r#"{"ok":true,"service":"other-app"}"#;
        assert_eq!(classify_health_json(foreign_payload), HealthProbeResult::ForeignListener);
        assert_eq!(classify_health_json("<html>nginx</html>"), HealthProbeResult::ForeignListener);
    }

    #[test]
    fn startup_decision_attaches_for_new_and_legacy_bambuild_and_never_port_switches() {
        assert_eq!(
            decide_startup(&HealthProbeResult::BamBuild { pid: Some(10), legacy: false }),
            StartupDecision::AttachExternal
        );
        assert_eq!(
            decide_startup(&HealthProbeResult::BamBuild { pid: Some(10), legacy: true }),
            StartupDecision::AttachExternal
        );
        assert_eq!(
            decide_startup(&HealthProbeResult::Unreachable),
            StartupDecision::SpawnManaged
        );
        assert_eq!(
            decide_startup(&HealthProbeResult::ForeignListener),
            StartupDecision::PortOccupiedByForeign
        );
    }

    #[test]
    fn supervisor_respawns_only_on_exit_code_75_and_never_loops_on_crash() {
        assert_eq!(decide_supervisor_action(Some(75), false), SupervisorAction::Respawn);
        assert_eq!(decide_supervisor_action(Some(75), true), SupervisorAction::Stop);
        assert_eq!(decide_supervisor_action(Some(0), true), SupervisorAction::Stop);
        assert!(matches!(
            decide_supervisor_action(Some(1), false),
            SupervisorAction::ShowError(_)
        ));
        assert!(matches!(
            decide_supervisor_action(None, false),
            SupervisorAction::ShowError(_)
        ));
    }

    #[test]
    fn splash_base_url_matches_tauri_v2_per_os_origin() {
        assert_eq!(splash_base_url_for_os(true), "http://tauri.localhost/index.html");
        assert_eq!(splash_base_url_for_os(false), "tauri://localhost/index.html");
    }

    #[test]
    fn decode_http_body_handles_content_length_and_chunked_and_rejects_invalid_chunks() {
        // 1. Standard Content-Length response
        let body_json = r#"{"ok":true,"app":"bambuild","pid":9001,"clients":0,"mode":"print","file":null}"#;
        let cl_resp = format!(
            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{}",
            body_json.len(),
            body_json
        );
        let (code, body) = decode_http_body(cl_resp.as_bytes()).expect("content-length response must decode");
        assert_eq!(code, 200);
        assert_eq!(body, body_json);
        assert_eq!(
            classify_health_json(&body),
            HealthProbeResult::BamBuild {
                pid: Some(9001),
                legacy: false,
            }
        );

        let err_resp = b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 4\r\n\r\nbusy";
        assert_eq!(decode_http_body(err_resp), Some((503, "busy".to_string())));

        // 2. Single-chunk Transfer-Encoding: chunked JSON body
        let single_chunk = format!(
            "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nContent-Type: application/json\r\n\r\n{:x}\r\n{}\r\n0\r\n\r\n",
            body_json.len(),
            body_json
        );
        let (code_s, body_s) =
            decode_http_body(single_chunk.as_bytes()).expect("single-chunk response must decode");
        assert_eq!(code_s, 200);
        assert_eq!(body_s, body_json);
        assert_eq!(
            classify_health_json(&body_s),
            HealthProbeResult::BamBuild {
                pid: Some(9001),
                legacy: false,
            }
        );

        // 3. Multi-chunk Transfer-Encoding: chunked JSON body (with mixed case & chunk extension)
        let part1 = r#"{"ok":true,"app":"bambuild","#;
        let part2 = r#""pid":4242,"clients":2,"#;
        let part3 = r#""mode":"print","file":null}"#;
        let multi_chunk = format!(
            "HTTP/1.1 200 OK\r\ntransfer-encoding: Chunked\r\n\r\n{:x};ext=1\r\n{}\r\n{:X}\r\n{}\r\n{:x}\r\n{}\r\n0\r\n\r\n",
            part1.len(),
            part1,
            part2.len(),
            part2,
            part3.len(),
            part3
        );
        let (code_m, body_m) =
            decode_http_body(multi_chunk.as_bytes()).expect("multi-chunk response must decode");
        assert_eq!(code_m, 200);
        assert_eq!(body_m, format!("{}{}{}", part1, part2, part3));
        assert_eq!(
            classify_health_json(&body_m),
            HealthProbeResult::BamBuild {
                pid: Some(4242),
                legacy: false,
            }
        );

        // 4. Invalid / truncated chunked bodies must return None
        let truncated = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n10\r\nshort";
        assert_eq!(decode_http_body(truncated), None);

        let bad_hex = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nZZ\r\nhello\r\n0\r\n\r\n";
        assert_eq!(decode_http_body(bad_hex), None);

        let missing_zero = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n4\r\n{\"ok\"";
        assert_eq!(decode_http_body(missing_zero), None);

        let no_delim = b"HTTP/1.1 200 OK\r\nContent-Length: 2";
        assert_eq!(decode_http_body(no_delim), None);
    }
}
