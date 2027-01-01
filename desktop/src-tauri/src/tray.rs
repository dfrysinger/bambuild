use std::fs;
use std::process::{Command, Stdio};
use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::thread;

use tauri::image::Image;
use tauri::menu::{CheckMenuItem, Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Manager, Wry};
use tauri_plugin_autostart::ManagerExt as AutostartExt;
use tauri_plugin_clipboard_manager::ClipboardExt;

use crate::settings::{bambuild_state_dir, open_rotated_log, server_log_path};
use crate::supervisor::{navigate_main_window, ServerState};

pub(crate) struct TrayHandles {
    pub status_item: MenuItem<Wry>,
    pub restart_item: MenuItem<Wry>,
}

/// Parse `gdbus call` (`(<true>,)`) or `busctl --user get-property` (`b true`) output for
/// `org.kde.StatusNotifierWatcher.IsStatusNotifierHostRegistered`.
pub fn parse_status_notifier_host_registered(output: &str) -> bool {
    let trimmed = output.trim();
    if trimmed.is_empty() {
        return false;
    }
    // `gdbus call ... Properties.Get ... IsStatusNotifierHostRegistered` -> `(<true>,)`
    if trimmed.contains("<true>") {
        return true;
    }
    if trimmed.contains("<false>") {
        return false;
    }
    // `busctl --user get-property ... IsStatusNotifierHostRegistered` -> `b true`
    let mut parts = trimmed.split_whitespace();
    if let (Some(kind), Some(val)) = (parts.next(), parts.next()) {
        if kind == "b" && val.eq_ignore_ascii_case("true") && parts.next().is_none() {
            return true;
        }
    }
    false
}

#[cfg(target_os = "linux")]
fn run_cmd_with_deadline(prog: &str, args: &[&str], deadline: std::time::Instant) -> Option<String> {
    if std::time::Instant::now() >= deadline {
        return None;
    }
    let mut child = Command::new(prog)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                if !status.success() {
                    return None;
                }
                let mut out = String::new();
                if let Some(mut stdout) = child.stdout.take() {
                    use std::io::Read;
                    let _ = stdout.take(4096).read_to_string(&mut out);
                }
                return Some(out);
            }
            Ok(None) => {
                if std::time::Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return None;
                }
                thread::sleep(std::time::Duration::from_millis(25));
            }
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                return None;
            }
        }
    }
}

#[cfg(target_os = "linux")]
pub(crate) fn linux_tray_host_available() -> bool {
    let deadline = std::time::Instant::now() + std::time::Duration::from_millis(1500);
    if let Some(out) = run_cmd_with_deadline(
        "gdbus",
        &[
            "call",
            "--session",
            "--dest",
            "org.kde.StatusNotifierWatcher",
            "--object-path",
            "/StatusNotifierWatcher",
            "--method",
            "org.freedesktop.DBus.Properties.Get",
            "org.kde.StatusNotifierWatcher",
            "IsStatusNotifierHostRegistered",
        ],
        deadline,
    ) {
        return parse_status_notifier_host_registered(&out);
    }
    if let Some(out) = run_cmd_with_deadline(
        "busctl",
        &[
            "--user",
            "get-property",
            "org.kde.StatusNotifierWatcher",
            "/StatusNotifierWatcher",
            "org.kde.StatusNotifierWatcher",
            "IsStatusNotifierHostRegistered",
        ],
        deadline,
    ) {
        return parse_status_notifier_host_registered(&out);
    }
    false
}

pub(crate) fn update_tray_status(state: &ServerState, status_text: &str, can_restart: bool) {
    let guard = state.tray_handles.lock().unwrap_or_else(|e| e.into_inner());
    if let Some(handles) = guard.as_ref() {
        let _ = handles.status_item.set_text(status_text);
        let _ = handles.restart_item.set_enabled(can_restart);
        let _ = handles.restart_item.set_text(if can_restart {
            "Restart Server"
        } else {
            "Restart Server (External)"
        });
    }
}

pub(crate) fn show_main_window(app: &AppHandle) {
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.unminimize();
        let _ = win.show();
        let _ = win.set_focus();
    }
}

pub(crate) fn open_server_log_in_os() -> Result<(), String> {
    let log_path = server_log_path();
    let _ = fs::create_dir_all(bambuild_state_dir());
    if !log_path.exists() {
        let _ = open_rotated_log(&log_path);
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

pub(crate) fn setup_tray(app: &AppHandle, state: Arc<ServerState>) -> tauri::Result<()> {
    let status_item = MenuItem::with_id(app, "status", "Starting BamBuild…", false, None::<&str>)?;
    let sep0 = PredefinedMenuItem::separator(app)?;
    let show_item = MenuItem::with_id(app, "show", "Show BamBuild", true, None::<&str>)?;
    let remote_item = MenuItem::with_id(app, "remote_access", "Remote Access…", true, None::<&str>)?;
    let copy_url_item = MenuItem::with_id(app, "copy_url", "Copy Local URL", true, None::<&str>)?;
    let open_log_item = MenuItem::with_id(app, "open_log", "Open Server Log", true, None::<&str>)?;
    let sep1 = PredefinedMenuItem::separator(app)?;
    let autostart_enabled = app.autolaunch().is_enabled().unwrap_or(false);
    let autostart_item = CheckMenuItem::with_id(
        app,
        "autostart",
        "Start at Login",
        true,
        autostart_enabled,
        None::<&str>,
    )?;
    let restart_item = MenuItem::with_id(app, "restart", "Restart Server", true, None::<&str>)?;
    let sep2 = PredefinedMenuItem::separator(app)?;
    let quit_item = MenuItem::with_id(app, "quit", "Quit BamBuild", true, None::<&str>)?;

    let menu = Menu::with_items(
        app,
        &[
            &status_item,
            &sep0,
            &show_item,
            &remote_item,
            &copy_url_item,
            &open_log_item,
            &sep1,
            &autostart_item,
            &restart_item,
            &sep2,
            &quit_item,
        ],
    )?;

    {
        let mut handles = state.tray_handles.lock().unwrap_or_else(|e| e.into_inner());
        *handles = Some(TrayHandles {
            status_item: status_item.clone(),
            restart_item: restart_item.clone(),
        });
    }

    #[cfg(target_os = "macos")]
    let tray_icon = Image::from_bytes(include_bytes!("../icons/tray-template.png"))?;
    #[cfg(not(target_os = "macos"))]
    let tray_icon = Image::from_bytes(include_bytes!("../icons/tray.png"))?;

    let st_menu = state.clone();
    let autostart_menu_item = autostart_item.clone();

    let mut builder = TrayIconBuilder::with_id("bambuild-tray")
        .icon(tray_icon)
        .tooltip("BamBuild — 3D Printing Workspace")
        .menu(&menu)
        .show_menu_on_left_click(false);

    #[cfg(target_os = "macos")]
    {
        #[allow(deprecated)]
        {
            builder = builder.icon_as_template(true);
        }
    }

    builder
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
            "open_log" => {
                let _ = open_server_log_in_os();
            }
            "autostart" => {
                let currently = app.autolaunch().is_enabled().unwrap_or(false);
                let res = if currently {
                    app.autolaunch().disable()
                } else {
                    app.autolaunch().enable()
                };
                if let Err(err) = res {
                    eprintln!("Warning: failed to toggle Start at Login: {}", err);
                }
                let updated = app.autolaunch().is_enabled().unwrap_or(currently);
                let _ = autostart_menu_item.set_checked(updated);
            }
            "restart" => {
                let st_clone = st_menu.clone();
                let app_clone = app.clone();
                thread::spawn(move || {
                    st_clone.restart_managed_server(app_clone);
                });
            }
            "quit" => {
                st_menu.app_exiting.store(true, Ordering::SeqCst);
                let st_clone = st_menu.clone();
                let app_clone = app.clone();
                thread::spawn(move || {
                    st_clone.shutdown_for_exit();
                    app_clone.exit(0);
                });
            }
            _ => {}
        })
        .build(app)?;

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn status_notifier_host_parser_handles_gdbus_busctl_and_errors() {
        assert!(parse_status_notifier_host_registered("(<true>,)\n"));
        assert!(parse_status_notifier_host_registered("(<true>,)"));
        assert!(!parse_status_notifier_host_registered("(<false>,)\n"));
        assert!(parse_status_notifier_host_registered("b true\n"));
        assert!(!parse_status_notifier_host_registered("b false\n"));
        assert!(!parse_status_notifier_host_registered(""));
        assert!(!parse_status_notifier_host_registered(
            "Error: GDBus.Error:org.freedesktop.DBus.Error.ServiceUnknown"
        ));
        assert!(!parse_status_notifier_host_registered("b true extra"));
    }
}
