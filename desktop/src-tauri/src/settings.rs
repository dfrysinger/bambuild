use serde::Deserialize;
use std::fs::{self, OpenOptions};
use std::path::{Path, PathBuf};

pub const DEFAULT_PORT: u16 = 8012;
pub const DEFAULT_BSGUI_PORT: u16 = 8011;
pub const BSGUI_DEFAULT_PORT: u16 = DEFAULT_BSGUI_PORT;
pub const RESTART_EXIT_CODE: i32 = 75;
pub const MAX_LOG_BYTES: u64 = 5 * 1024 * 1024;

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

#[derive(Debug, Deserialize, PartialEq, Eq)]
pub struct RuntimeManifest {
    pub python_relpath: String,
    pub app_relpath: String,
    pub server_relpath: String,
    #[serde(default)]
    pub bsgui_relpath: Option<String>,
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

    let lan_warning_acknowledged = ack && bind_host == "0.0.0.0";
    DesktopSettings {
        bind_host,
        port,
        lan_warning_acknowledged,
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

#[cfg(target_os = "macos")]
pub fn bsgui_log_path() -> PathBuf {
    bambuild_state_dir().join("desktop-bsgui.log")
}

#[cfg(target_os = "macos")]
pub fn bsgui_port() -> u16 {
    if let Ok(raw) = std::env::var("BSGUI_PORT") {
        if let Ok(p) = raw.trim().parse::<u16>() {
            if p >= 1024 {
                return p;
            }
        }
    }
    BSGUI_DEFAULT_PORT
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

pub fn rotate_log_if_needed(log_path: &Path) {
    let rotated = log_path.with_extension("log.1");
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if rotated.exists() {
            let _ = fs::set_permissions(&rotated, fs::Permissions::from_mode(0o600));
        }
    }
    if let Ok(meta) = fs::metadata(log_path) {
        if meta.len() > MAX_LOG_BYTES {
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                let _ = fs::set_permissions(log_path, fs::Permissions::from_mode(0o600));
            }
            let _ = fs::remove_file(&rotated);
            if fs::rename(log_path, &rotated).is_err() {
                let _ = OpenOptions::new().write(true).truncate(true).open(log_path);
            } else {
                #[cfg(unix)]
                {
                    use std::os::unix::fs::PermissionsExt;
                    let _ = fs::set_permissions(&rotated, fs::Permissions::from_mode(0o600));
                }
            }
        }
    }
}

pub fn open_rotated_log(log_path: &Path) -> Result<fs::File, String> {
    if let Some(parent) = log_path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    rotate_log_if_needed(log_path);

    let mut opts = OpenOptions::new();
    opts.create(true).append(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o600);
    }
    let file = opts
        .open(log_path)
        .map_err(|e| format!("Could not open log {}: {}", log_path.display(), e))?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(log_path, fs::Permissions::from_mode(0o600));
    }
    Ok(file)
}

pub fn format_running_status(cfg: &DesktopSettings) -> String {
    if cfg.bind_host == "0.0.0.0" {
        format!("Running • LAN active (0.0.0.0:{})", cfg.port)
    } else {
        format!("Running • Local only (127.0.0.1:{})", cfg.port)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;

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
        assert_eq!(
            parse_desktop_settings(r#"{"bind_host":"127.0.0.1","port":80,"lan_warning_acknowledged":false}"#).port,
            DEFAULT_PORT
        );
        // Normalize lan_warning_acknowledged to false when bind_host is loopback (matches Python SSOT)
        assert_eq!(
            parse_desktop_settings(r#"{"bind_host":"127.0.0.1","port":8012,"lan_warning_acknowledged":true}"#),
            DesktopSettings {
                bind_host: "127.0.0.1".to_string(),
                port: 8012,
                lan_warning_acknowledged: false,
            }
        );
    }

    #[test]
    fn runtime_manifest_deserializes_with_and_without_bsgui_relpath() {
        let mac_json = r#"{
            "python_relpath": "python/bin/python3.12",
            "app_relpath": "app",
            "server_relpath": "app/workspace/server.py",
            "bsgui_relpath": "app/gui/server.py"
        }"#;
        let mac: RuntimeManifest = serde_json::from_str(mac_json).expect("mac manifest must parse");
        assert_eq!(mac.bsgui_relpath.as_deref(), Some("app/gui/server.py"));

        let win_json = r#"{
            "python_relpath": "python/python.exe",
            "app_relpath": "app",
            "server_relpath": "app/workspace/server.py",
            "bsgui_relpath": null
        }"#;
        let win: RuntimeManifest = serde_json::from_str(win_json).expect("win manifest must parse");
        assert_eq!(win.bsgui_relpath, None);

        let legacy_json = r#"{
            "python_relpath": "python/bin/python3",
            "app_relpath": "app",
            "server_relpath": "app/workspace/server.py"
        }"#;
        let legacy: RuntimeManifest =
            serde_json::from_str(legacy_json).expect("legacy manifest without bsgui_relpath must parse");
        assert_eq!(legacy.bsgui_relpath, None);
    }

    #[test]
    fn splash_base_url_matches_tauri_v2_per_os_origin() {
        assert_eq!(splash_base_url_for_os(true), "http://tauri.localhost/index.html");
        assert_eq!(splash_base_url_for_os(false), "tauri://localhost/index.html");
    }

    #[test]
    fn open_rotated_log_rotates_oversized_file_and_sets_private_mode() {
        let tmp_dir = std::env::temp_dir().join(format!(
            "bambuild-log-test-{}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&tmp_dir);
        fs::create_dir_all(&tmp_dir).unwrap();
        let log_p = tmp_dir.join("desktop-server.log");
        let rotated_p = log_p.with_extension("log.1");
        {
            let f = fs::File::create(&log_p).unwrap();
            f.set_len(MAX_LOG_BYTES + 128).unwrap();
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(&log_p, fs::Permissions::from_mode(0o644)).unwrap();
        }
        let mut f = open_rotated_log(&log_p).expect("open_rotated_log must succeed");
        writeln!(f, "fresh line").unwrap();
        drop(f);

        assert!(rotated_p.is_file(), "oversized log must rotate to .log.1");
        assert!(fs::metadata(&log_p).unwrap().len() < 1024, "fresh log must be small after rotation");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = fs::metadata(&log_p).unwrap().permissions().mode() & 0o777;
            assert_eq!(mode, 0o600, "active log file must be 0600 on Unix");
            let rot_mode = fs::metadata(&rotated_p).unwrap().permissions().mode() & 0o777;
            assert_eq!(
                rot_mode, 0o600,
                "rotated .log.1 archive must be 0600 even when pre-existing log had 0644"
            );

            // Also verify pre-existing 0644 .log.1 is tightened even when active log is below threshold
            fs::set_permissions(&rotated_p, fs::Permissions::from_mode(0o644)).unwrap();
            let f2 = open_rotated_log(&log_p).expect("second open_rotated_log must succeed");
            drop(f2);
            let rot_mode2 = fs::metadata(&rotated_p).unwrap().permissions().mode() & 0o777;
            assert_eq!(rot_mode2, 0o600, "pre-existing .log.1 archive must be tightened to 0600");
        }
        let _ = fs::remove_dir_all(&tmp_dir);
    }
}
