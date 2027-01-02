use std::fs;
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use tauri::{AppHandle, Manager, Url};

use crate::settings::{
    desktop_settings_path, format_running_status, load_desktop_settings, open_rotated_log,
    server_log_path, splash_base_url, DesktopSettings, RuntimeManifest, RESTART_EXIT_CODE,
};
#[cfg(target_os = "macos")]
use crate::settings::{bsgui_log_path, bsgui_port};
use crate::tray::{update_tray_status, TrayHandles};

const HEALTH_WAIT_TIMEOUT: Duration = Duration::from_secs(30);
const SHUTDOWN_GRACE_PERIOD: Duration = Duration::from_secs(3);
const MAX_HEALTH_RESPONSE_BYTES: u64 = 64 * 1024;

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

/// Recognize a live `bsgui` `/health` JSON response (both new `app == "bsgui"` and legacy shape).
pub fn classify_bsgui_health_json(body: &str) -> bool {
    let val: serde_json::Value = match serde_json::from_str(body.trim()) {
        Ok(v) => v,
        Err(_) => return false,
    };
    let obj = match val.as_object() {
        Some(m) => m,
        None => return false,
    };
    if obj.get("ok").and_then(|v| v.as_bool()) != Some(true) {
        return false;
    }
    if obj.get("app").and_then(|v| v.as_str()) == Some("bsgui") {
        return true;
    }
    obj.contains_key("pid") && obj.contains_key("app_pid") && obj.contains_key("busy")
}

pub fn decide_startup(probe: &HealthProbeResult) -> StartupDecision {
    match probe {
        HealthProbeResult::BamBuild { .. } => StartupDecision::AttachExternal,
        HealthProbeResult::Unreachable => StartupDecision::SpawnManaged,
        HealthProbeResult::ForeignListener => StartupDecision::PortOccupiedByForeign,
    }
}

pub fn decide_supervisor_action(exit_code: Option<i32>, stopping: bool) -> SupervisorAction {
    if stopping {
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

/// Pure lifecycle policy: hide to tray on window close UNLESS the app is exiting or tray is unavailable.
/// Note: `restarting` intentionally does NOT allow closing/destroying the main window.
pub fn should_prevent_window_close(app_exiting: bool, tray_active: bool) -> bool {
    !app_exiting && tray_active
}

/// Pure lifecycle policy: never respawn children once `app_exiting` has been set.
pub fn can_respawn_after_stop(app_exiting: bool) -> bool {
    !app_exiting
}

fn find_bytes(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    if needle.is_empty() {
        return Some(0);
    }
    haystack.windows(needle.len()).position(|w| w == needle)
}

/// Byte-safe HTTP/1.x response body decoder supporting Content-Length and Transfer-Encoding: chunked.
/// Operates strictly on `&[u8]` so multi-byte UTF-8 sequences split across chunk boundaries never panic.
pub fn decode_http_body(raw_response: &[u8]) -> Option<(u16, String)> {
    let (head_bytes, body_bytes) = if let Some(idx) = find_bytes(raw_response, b"\r\n\r\n") {
        (&raw_response[..idx], &raw_response[idx + 4..])
    } else if let Some(idx) = find_bytes(raw_response, b"\n\n") {
        (&raw_response[..idx], &raw_response[idx + 2..])
    } else {
        return None;
    };

    let head = String::from_utf8_lossy(head_bytes);
    let status_line = head.lines().next()?;
    let status_code = status_line.split_whitespace().nth(1)?.parse::<u16>().ok()?;
    let is_chunked = head.lines().any(|ln| {
        let lower = ln.to_ascii_lowercase();
        lower.contains("transfer-encoding:") && lower.contains("chunked")
    });
    if !is_chunked {
        return Some((status_code, String::from_utf8_lossy(body_bytes).into_owned()));
    }

    let mut decoded: Vec<u8> = Vec::with_capacity(body_bytes.len());
    let mut rest = body_bytes;
    loop {
        let crlf_pos = find_bytes(rest, b"\r\n")?;
        let size_line = std::str::from_utf8(&rest[..crlf_pos]).ok()?;
        let hex_part = size_line.split(';').next().unwrap_or("").trim();
        let chunk_len = usize::from_str_radix(hex_part, 16).ok()?;
        let after = &rest[crlf_pos + 2..];
        if chunk_len == 0 {
            break;
        }
        if after.len() < chunk_len {
            return None;
        }
        decoded.extend_from_slice(&after[..chunk_len]);
        let tail = &after[chunk_len..];
        rest = tail.strip_prefix(b"\r\n").unwrap_or(tail);
    }
    Some((status_code, String::from_utf8_lossy(&decoded).into_owned()))
}

fn read_http_health_raw(port: u16) -> Option<Vec<u8>> {
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    let mut stream = TcpStream::connect_timeout(&addr, Duration::from_millis(800)).ok()?;
    let _ = stream.set_read_timeout(Some(Duration::from_millis(1200)));
    let _ = stream.set_write_timeout(Some(Duration::from_millis(800)));
    let req = format!(
        "GET /health HTTP/1.1\r\nHost: 127.0.0.1:{}\r\nConnection: close\r\nAccept: application/json\r\n\r\n",
        port
    );
    if stream.write_all(req.as_bytes()).is_err() {
        return Some(Vec::new());
    }
    let mut buf = Vec::with_capacity(1024);
    let _ = stream.take(MAX_HEALTH_RESPONSE_BYTES).read_to_end(&mut buf);
    Some(buf)
}

pub fn probe_health(port: u16) -> HealthProbeResult {
    let buf = match read_http_health_raw(port) {
        Some(b) => b,
        None => return HealthProbeResult::Unreachable,
    };
    match decode_http_body(&buf) {
        Some((200, body)) => classify_health_json(&body),
        _ => HealthProbeResult::ForeignListener,
    }
}

#[cfg(target_os = "macos")]
pub fn probe_bsgui_health(port: u16) -> bool {
    let buf = match read_http_health_raw(port) {
        Some(b) => b,
        None => return false,
    };
    match decode_http_body(&buf) {
        Some((200, body)) => classify_bsgui_health_json(&body),
        _ => false,
    }
}

pub(crate) struct ManagedChild {
    pub child: Mutex<Option<Child>>,
    pub stdin: Mutex<Option<ChildStdin>>,
}

pub(crate) struct ServerState {
    pub port: Mutex<u16>,
    pub owns_server: AtomicBool,
    pub app_exiting: AtomicBool,
    pub restarting: AtomicBool,
    pub tray_active: AtomicBool,
    pub supervisor_gen: AtomicU64,
    pub restart_lock: Mutex<()>,
    pub active_child: Mutex<Option<Arc<ManagedChild>>>,
    #[cfg(target_os = "macos")]
    pub active_bsgui: Mutex<Option<Arc<ManagedChild>>>,
    #[cfg(target_os = "macos")]
    pub bsgui_lifecycle_lock: Mutex<()>,
    pub tray_handles: Mutex<Option<TrayHandles>>,
}

pub(crate) fn terminate_managed_child(managed: &ManagedChild) {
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
    pub(crate) fn new(port: u16) -> Self {
        Self {
            port: Mutex::new(port),
            owns_server: AtomicBool::new(false),
            app_exiting: AtomicBool::new(false),
            restarting: AtomicBool::new(false),
            tray_active: AtomicBool::new(false),
            supervisor_gen: AtomicU64::new(0),
            restart_lock: Mutex::new(()),
            active_child: Mutex::new(None),
            #[cfg(target_os = "macos")]
            active_bsgui: Mutex::new(None),
            #[cfg(target_os = "macos")]
            bsgui_lifecycle_lock: Mutex::new(()),
            tray_handles: Mutex::new(None),
        }
    }

    pub(crate) fn is_stopping(&self) -> bool {
        self.app_exiting.load(Ordering::SeqCst) || self.restarting.load(Ordering::SeqCst)
    }

    pub(crate) fn current_port(&self) -> u16 {
        *self.port.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub(crate) fn set_port(&self, port: u16) {
        *self.port.lock().unwrap_or_else(|e| e.into_inner()) = port;
    }

    pub(crate) fn local_url(&self) -> String {
        format!("http://127.0.0.1:{}", self.current_port())
    }

    pub(crate) fn update_tray_status(&self, status_text: &str, can_restart: bool) {
        update_tray_status(self, status_text, can_restart);
    }

    pub(crate) fn stop_owned_children(&self) {
        let child_arc = {
            let mut guard = self.active_child.lock().unwrap_or_else(|e| e.into_inner());
            self.supervisor_gen.fetch_add(1, Ordering::SeqCst);
            self.owns_server.store(false, Ordering::SeqCst);
            guard.take()
        };
        #[cfg(target_os = "macos")]
        let bsgui_arc = {
            let mut guard = self.active_bsgui.lock().unwrap_or_else(|e| e.into_inner());
            guard.take()
        };
        if let Some(managed) = child_arc {
            terminate_managed_child(&managed);
        }
        #[cfg(target_os = "macos")]
        if let Some(managed_bsgui) = bsgui_arc {
            terminate_managed_child(&managed_bsgui);
        }
    }

    /// Gracefully shut down owned Python processes for application exit.
    /// Sets `app_exiting` permanently so no in-flight restart can respawn children.
    pub(crate) fn shutdown_for_exit(&self) {
        self.app_exiting.store(true, Ordering::SeqCst);
        self.stop_owned_children();
    }

    pub(crate) fn restart_managed_server(self: &Arc<Self>, app: AppHandle) {
        let _guard = self.restart_lock.lock().unwrap_or_else(|e| e.into_inner());
        if !can_respawn_after_stop(self.app_exiting.load(Ordering::SeqCst)) {
            return;
        }
        self.restarting.store(true, Ordering::SeqCst);
        self.update_tray_status("Restarting server…", false);
        self.stop_owned_children();
        if !can_respawn_after_stop(self.app_exiting.load(Ordering::SeqCst)) {
            self.restarting.store(false, Ordering::SeqCst);
            return;
        }
        self.restarting.store(false, Ordering::SeqCst);
        start_or_attach_supervisor(app, self.clone());
    }
}

pub(crate) fn wait_for_bambuild_health(
    port: u16,
    timeout: Duration,
    state: &ServerState,
    managed: &ManagedChild,
) -> Result<(), String> {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if state.is_stopping() {
            return Err("stopping".to_string());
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
    // Timeout expired while child may still be alive: cleanly terminate it before returning Err!
    terminate_managed_child(managed);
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

pub(crate) fn spawn_python_server(
    resources_root: &Path,
    cfg: &DesktopSettings,
) -> Result<Arc<ManagedChild>, String> {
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

    let log_path = server_log_path();
    let stdout_file = open_rotated_log(&log_path)?;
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

#[cfg(target_os = "macos")]
pub(crate) fn spawn_bsgui_server(
    resources_root: &Path,
    port: u16,
) -> Result<Option<Arc<ManagedChild>>, String> {
    let manifest_raw = fs::read_to_string(resources_root.join("runtime-manifest.json"))
        .map_err(|e| format!("cannot read runtime-manifest.json for bsgui: {}", e))?;
    let manifest: RuntimeManifest = serde_json::from_str(&manifest_raw)
        .map_err(|e| format!("invalid runtime-manifest.json for bsgui: {}", e))?;
    let bsgui_rel = match manifest.bsgui_relpath {
        Some(rel) if !rel.trim().is_empty() => rel,
        _ => return Ok(None),
    };

    let py_exe = resources_root.join(&manifest.python_relpath);
    let app_dir = resources_root.join(&manifest.app_relpath);
    let bsgui_py = resources_root.join(&bsgui_rel);
    if !py_exe.is_file() || !bsgui_py.is_file() {
        return Err(format!(
            "bundled bsgui files missing (python={}, bsgui={})",
            py_exe.display(),
            bsgui_py.display()
        ));
    }

    let log_path = bsgui_log_path();
    let stdout_file = open_rotated_log(&log_path)
        .map_err(|e| format!("cannot open bsgui log: {}", e))?;
    let stderr_file = stdout_file
        .try_clone()
        .map_err(|e| format!("cannot clone bsgui log handle: {}", e))?;

    let mut cmd = Command::new(&py_exe);
    cmd.arg("-u")
        .arg("-s")
        .arg(&bsgui_py)
        .arg("--port")
        .arg(port.to_string())
        .arg("--exit-on-stdin-eof")
        .arg("--no-eager-launch")
        .env_remove("PYTHONHOME")
        .env_remove("PYTHONSTARTUP")
        .env("PYTHONPATH", &app_dir)
        .env("PYTHONNOUSERSITE", "1")
        .env("BAM_MANAGED_BY", "tauri")
        .env("BSGUI_PORT", port.to_string())
        .stdin(Stdio::piped())
        .stdout(Stdio::from(stdout_file))
        .stderr(Stdio::from(stderr_file));

    let mut child = cmd
        .spawn()
        .map_err(|e| format!("failed spawning bundled bsgui: {}", e))?;
    let stdin = child.stdin.take();
    Ok(Some(Arc::new(ManagedChild {
        child: Mutex::new(Some(child)),
        stdin: Mutex::new(stdin),
    })))
}

#[cfg(target_os = "macos")]
pub(crate) fn publish_bsgui_if_current(
    state: &ServerState,
    expected_gen: u64,
    managed: &Arc<ManagedChild>,
) -> bool {
    let published = {
        let mut guard = state.active_bsgui.lock().unwrap_or_else(|e| e.into_inner());
        if state.is_stopping() || state.supervisor_gen.load(Ordering::SeqCst) != expected_gen {
            false
        } else {
            *guard = Some(managed.clone());
            true
        }
    };
    if !published {
        terminate_managed_child(managed);
    }
    published
}

#[cfg(target_os = "macos")]
pub(crate) fn bsgui_respawn_backoff_ms(consecutive_failures: u32) -> u64 {
    let shift = consecutive_failures.min(5);
    1000u64.saturating_mul(1u64 << shift).min(30_000)
}

#[cfg(target_os = "macos")]
pub(crate) fn reap_exited_managed_bsgui(state: &ServerState) -> Option<Option<i32>> {
    let mut guard = state.active_bsgui.lock().unwrap_or_else(|e| e.into_inner());
    let exited_code = if let Some(existing) = guard.as_ref() {
        let mut cg = existing.child.lock().unwrap_or_else(|e| e.into_inner());
        match cg.as_mut() {
            Some(c) => match c.try_wait() {
                Ok(Some(st)) => Some(st.code()),
                Ok(None) => None,
                Err(_) => Some(None),
            },
            None => Some(Some(0)),
        }
    } else {
        return None;
    };
    if exited_code.is_some() {
        *guard = None;
    }
    exited_code
}

#[cfg(target_os = "macos")]
struct BsguiWatchState {
    consecutive_failures: u32,
    next_respawn_at: Option<Instant>,
    last_spawn_at: Instant,
}

#[cfg(target_os = "macos")]
impl BsguiWatchState {
    fn new() -> Self {
        Self {
            consecutive_failures: 0,
            next_respawn_at: None,
            last_spawn_at: Instant::now(),
        }
    }

    fn tick(&mut self, app: &AppHandle, state: &Arc<ServerState>, expected_gen: u64) {
        if state.is_stopping() || state.supervisor_gen.load(Ordering::SeqCst) != expected_gen {
            return;
        }
        if let Some(code) = reap_exited_managed_bsgui(state) {
            if self.last_spawn_at.elapsed() >= Duration::from_secs(30) {
                self.consecutive_failures = 0;
            }
            let delay_ms = bsgui_respawn_backoff_ms(self.consecutive_failures);
            self.consecutive_failures = self.consecutive_failures.saturating_add(1);
            self.next_respawn_at = Some(Instant::now() + Duration::from_millis(delay_ms));
            eprintln!(
                "Warning: managed bsgui exited unexpectedly (code={:?}); scheduling respawn in {}ms",
                code, delay_ms
            );
            return;
        }
        if let Some(when) = self.next_respawn_at {
            if Instant::now() >= when {
                self.next_respawn_at = None;
                self.last_spawn_at = Instant::now();
                ensure_macos_bsgui(app, state, expected_gen);
                let has_live = {
                    let guard = state.active_bsgui.lock().unwrap_or_else(|e| e.into_inner());
                    guard.is_some()
                };
                if !has_live && !probe_bsgui_health(bsgui_port()) {
                    let delay_ms = bsgui_respawn_backoff_ms(self.consecutive_failures);
                    self.consecutive_failures = self.consecutive_failures.saturating_add(1);
                    self.next_respawn_at = Some(Instant::now() + Duration::from_millis(delay_ms));
                }
            }
        }
    }
}

#[cfg(target_os = "macos")]
fn ensure_macos_bsgui(app: &AppHandle, state: &Arc<ServerState>, expected_gen: u64) {
    if state.is_stopping() || state.supervisor_gen.load(Ordering::SeqCst) != expected_gen {
        return;
    }
    // Serialize bsgui health probing, spawning, and publication across supervisor generations
    // so a replacement supervisor never attaches to a superseded unpublished child about to be killed.
    let _bsgui_guard = state
        .bsgui_lifecycle_lock
        .lock()
        .unwrap_or_else(|e| e.into_inner());
    if state.is_stopping() || state.supervisor_gen.load(Ordering::SeqCst) != expected_gen {
        return;
    }
    // Skip if we already own a live bundled bsgui child
    {
        let mut guard = state.active_bsgui.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(existing) = guard.as_ref() {
            let still_alive = {
                let mut cg = existing.child.lock().unwrap_or_else(|e| e.into_inner());
                matches!(cg.as_mut().and_then(|c| c.try_wait().ok()), Some(None))
            };
            if still_alive {
                return;
            }
            *guard = None;
        }
    }

    let port = bsgui_port();
    // Attach cleanly if an external bsgui (e.g. LaunchAgent from scripts/install.sh) is already live!
    if probe_bsgui_health(port) {
        return;
    }
    if state.is_stopping() || state.supervisor_gen.load(Ordering::SeqCst) != expected_gen {
        return;
    }

    let resources_root = match resolve_resources_root(app) {
        Ok(r) => r,
        Err(msg) => {
            eprintln!("Warning: cannot start bundled bsgui (resources missing): {}", msg);
            return;
        }
    };
    let managed = match spawn_bsgui_server(&resources_root, port) {
        Ok(Some(m)) => m,
        Ok(None) => return,
        Err(msg) => {
            eprintln!("Warning: {}", msg);
            return;
        }
    };

    let _ = publish_bsgui_if_current(state, expected_gen, &managed);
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

pub(crate) fn navigate_main_window(app: &AppHandle, target_url: &str) {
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

pub(crate) fn start_or_attach_supervisor(app: AppHandle, state: Arc<ServerState>) {
    let my_gen = state.supervisor_gen.fetch_add(1, Ordering::SeqCst) + 1;
    thread::spawn(move || {
        loop {
            if state.is_stopping() || state.supervisor_gen.load(Ordering::SeqCst) != my_gen {
                return;
            }
            let cfg = load_desktop_settings();
            state.set_port(cfg.port);
            let probe = probe_health(cfg.port);

            match decide_startup(&probe) {
                StartupDecision::AttachExternal => {
                    state.owns_server.store(false, Ordering::SeqCst);
                    #[cfg(target_os = "macos")]
                    ensure_macos_bsgui(&app, &state, my_gen);
                    state.update_tray_status("Attached to external server", false);
                    navigate_main_window(&app, &format!("http://127.0.0.1:{}", cfg.port));
                    #[cfg(target_os = "macos")]
                    {
                        let owns_bsgui = {
                            let guard = state.active_bsgui.lock().unwrap_or_else(|e| e.into_inner());
                            guard.is_some()
                        };
                        if owns_bsgui {
                            let mut bsgui_watch = BsguiWatchState::new();
                            loop {
                                if state.is_stopping()
                                    || state.supervisor_gen.load(Ordering::SeqCst) != my_gen
                                {
                                    return;
                                }
                                bsgui_watch.tick(&app, &state, my_gen);
                                thread::sleep(Duration::from_millis(500));
                            }
                        }
                    }
                    return;
                }
                StartupDecision::PortOccupiedByForeign => {
                    state.owns_server.store(false, Ordering::SeqCst);
                    state.update_tray_status(&format!("Port {} occupied", cfg.port), false);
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
                            state.update_tray_status("Runtime missing", false);
                            show_splash_error(&app, "Runtime missing", &msg, false);
                            return;
                        }
                    };
                    let managed = match spawn_python_server(&resources_root, &cfg) {
                        Ok(m) => m,
                        Err(msg) => {
                            state.update_tray_status("Server failed to start", true);
                            show_splash_error(&app, "Failed to start BamBuild", &msg, true);
                            return;
                        }
                    };
                    // Atomically verify ownership under active_child lock before publishing;
                    // if superseded or stopping mid-spawn, immediately close & reap the child!
                    let published = {
                        let mut guard = state.active_child.lock().unwrap_or_else(|e| e.into_inner());
                        if state.is_stopping()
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

                    #[cfg(target_os = "macos")]
                    ensure_macos_bsgui(&app, &state, my_gen);

                    match wait_for_bambuild_health(
                        cfg.port,
                        HEALTH_WAIT_TIMEOUT,
                        &state,
                        &managed,
                    ) {
                        Ok(()) => {
                            if state.supervisor_gen.load(Ordering::SeqCst) == my_gen {
                                state.update_tray_status(&format_running_status(&cfg), true);
                                navigate_main_window(&app, &format!("http://127.0.0.1:{}", cfg.port));
                            }
                        }
                        Err(reason) => {
                            {
                                let mut guard = state.active_child.lock().unwrap_or_else(|e| e.into_inner());
                                if let Some(cur) = guard.as_ref() {
                                    if Arc::ptr_eq(cur, &managed) {
                                        *guard = None;
                                    }
                                }
                            }
                            if state.is_stopping()
                                || state.supervisor_gen.load(Ordering::SeqCst) != my_gen
                            {
                                return;
                            }
                            state.update_tray_status("Server failed to start", true);
                            show_splash_error(
                                &app,
                                "BamBuild server failed to start",
                                &format!("{} Log: {}", reason, server_log_path().display()),
                                true,
                            );
                            return;
                        }
                    }

                    #[cfg(target_os = "macos")]
                    let mut bsgui_watch = BsguiWatchState::new();

                    // Wait for child exit (blocking on try_wait poll so shutdown can also lock child)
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
                        if state.is_stopping()
                            || state.supervisor_gen.load(Ordering::SeqCst) != my_gen
                        {
                            return;
                        }
                        #[cfg(target_os = "macos")]
                        bsgui_watch.tick(&app, &state, my_gen);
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

                    match decide_supervisor_action(exit_code, state.is_stopping()) {
                        SupervisorAction::Stop => return,
                        SupervisorAction::Respawn => {
                            // Dedicated exit code 75 (bind_host changed): brief settle & loop to respawn!
                            thread::sleep(Duration::from_millis(150));
                            continue;
                        }
                        SupervisorAction::ShowError(err_msg) => {
                            state.update_tray_status("Server stopped unexpectedly", true);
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

#[cfg(test)]
mod tests {
    use super::*;
    use crate::settings::DEFAULT_PORT;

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
    fn bsgui_health_classifier_recognizes_new_and_legacy_shapes() {
        assert!(classify_bsgui_health_json(
            r#"{"ok":true,"app":"bsgui","pid":123,"app_pid":null,"busy":null}"#
        ));
        assert!(classify_bsgui_health_json(
            r#"{"ok":true,"pid":123,"app_pid":456,"busy":null}"#
        ));
        assert!(!classify_bsgui_health_json(
            r#"{"ok":false,"app":"bsgui","pid":123}"#
        ));
        assert!(!classify_bsgui_health_json(
            r#"{"ok":true,"service":"other"}"#
        ));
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
    fn lifecycle_separates_app_exiting_from_restarting_and_respects_tray_availability() {
        // Normal running with active tray -> close hides to tray
        assert!(should_prevent_window_close(false, true));
        // App exiting -> close allowed even with tray active
        assert!(!should_prevent_window_close(true, true));
        // Linux tray unavailable -> close exits app instead of stranding invisibly
        assert!(!should_prevent_window_close(false, false));

        // Restarting never permits respawning after app_exiting flips true
        assert!(can_respawn_after_stop(false));
        assert!(!can_respawn_after_stop(true));

        let st = ServerState::new(DEFAULT_PORT);
        assert!(!st.is_stopping());
        st.restarting.store(true, Ordering::SeqCst);
        assert!(st.is_stopping());
        // Window close still prevented while restarting (app_exiting is false!)
        assert!(should_prevent_window_close(
            st.app_exiting.load(Ordering::SeqCst),
            true
        ));
        st.restarting.store(false, Ordering::SeqCst);
        assert!(!st.is_stopping());
        st.app_exiting.store(true, Ordering::SeqCst);
        assert!(st.is_stopping());
        assert!(!can_respawn_after_stop(st.app_exiting.load(Ordering::SeqCst)));
    }

    #[test]
    fn decode_http_body_handles_content_length_and_chunked_and_multibyte_utf8_splits() {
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

        // 3. Multi-chunk Transfer-Encoding: chunked with multi-byte UTF-8 split MID-CHARACTER across chunks!
        // "🖨" is 4 UTF-8 bytes ([0xF0, 0x9F, 0x96, 0xA8]) and "—" is 3 UTF-8 bytes ([0xE2, 0x80, 0x94]).
        let utf8_payload = r#"{"ok":true,"app":"bambuild","pid":4242,"file":"🖨—café.3mf"}"#;
        let raw_bytes = utf8_payload.as_bytes();
        // Split right inside the 4-byte emoji AND inside the 3-byte em-dash!
        let emoji_pos = utf8_payload.find('🖨').expect("emoji present");
        let c1 = &raw_bytes[..emoji_pos + 2];
        let c2 = &raw_bytes[emoji_pos + 2..emoji_pos + 5];
        let c3 = &raw_bytes[emoji_pos + 5..];
        let mut split_resp: Vec<u8> = Vec::new();
        split_resp.extend_from_slice(b"HTTP/1.1 200 OK\r\ntransfer-encoding: Chunked\r\n\r\n");
        split_resp.extend_from_slice(format!("{:x};ext=1\r\n", c1.len()).as_bytes());
        split_resp.extend_from_slice(c1);
        split_resp.extend_from_slice(b"\r\n");
        split_resp.extend_from_slice(format!("{:X};foo=bar\r\n", c2.len()).as_bytes());
        split_resp.extend_from_slice(c2);
        split_resp.extend_from_slice(b"\r\n");
        split_resp.extend_from_slice(format!("{:x}\r\n", c3.len()).as_bytes());
        split_resp.extend_from_slice(c3);
        split_resp.extend_from_slice(b"\r\n0\r\n\r\n");

        let (code_u, body_u) =
            decode_http_body(&split_resp).expect("multi-byte split chunked response must decode without panic");
        assert_eq!(code_u, 200);
        assert_eq!(body_u, utf8_payload);
        assert_eq!(
            classify_health_json(&body_u),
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

    #[cfg(target_os = "macos")]
    #[test]
    fn bsgui_stale_generation_cannot_overwrite_active_bsgui() {
        let st = ServerState::new(DEFAULT_PORT);
        st.supervisor_gen.store(2, Ordering::SeqCst);

        let current_managed = Arc::new(ManagedChild {
            child: Mutex::new(None),
            stdin: Mutex::new(None),
        });
        assert!(publish_bsgui_if_current(&st, 2, &current_managed));

        let stale_managed = Arc::new(ManagedChild {
            child: Mutex::new(None),
            stdin: Mutex::new(None),
        });
        assert!(!publish_bsgui_if_current(&st, 1, &stale_managed));

        // Verify current_managed is still the published entry (never overwritten by stale gen)
        let guard = st.active_bsgui.lock().unwrap();
        let active = guard.as_ref().expect("current active_bsgui must remain");
        assert!(Arc::ptr_eq(active, &current_managed));
        drop(guard);

        // When stopping, even matching generation must refuse to publish
        st.restarting.store(true, Ordering::SeqCst);
        let stopping_managed = Arc::new(ManagedChild {
            child: Mutex::new(None),
            stdin: Mutex::new(None),
        });
        assert!(!publish_bsgui_if_current(&st, 2, &stopping_managed));
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn bsgui_supervision_backoff_and_exit_reaping() {
        assert_eq!(bsgui_respawn_backoff_ms(0), 1_000);
        assert_eq!(bsgui_respawn_backoff_ms(1), 2_000);
        assert_eq!(bsgui_respawn_backoff_ms(2), 4_000);
        assert_eq!(bsgui_respawn_backoff_ms(3), 8_000);
        assert_eq!(bsgui_respawn_backoff_ms(4), 16_000);
        assert_eq!(bsgui_respawn_backoff_ms(5), 30_000);
        assert_eq!(bsgui_respawn_backoff_ms(9), 30_000);

        let st = ServerState::new(DEFAULT_PORT);
        st.supervisor_gen.store(1, Ordering::SeqCst);
        // Spawn a short-lived process that exits immediately with status 0
        let child = Command::new("/usr/bin/true")
            .spawn()
            .expect("spawn /usr/bin/true");
        let managed = Arc::new(ManagedChild {
            child: Mutex::new(Some(child)),
            stdin: Mutex::new(None),
        });
        assert!(publish_bsgui_if_current(&st, 1, &managed));

        // Poll briefly until the child finishes and reap_exited_managed_bsgui clears active_bsgui
        let mut reaped = None;
        for _ in 0..40 {
            if let Some(code) = reap_exited_managed_bsgui(&st) {
                reaped = Some(code);
                break;
            }
            thread::sleep(Duration::from_millis(20));
        }
        assert_eq!(reaped, Some(Some(0)));
        assert!(st.active_bsgui.lock().unwrap().is_none());
    }
}
