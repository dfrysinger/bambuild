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
                if st_menu.owns_server.load(Ordering::SeqCst) {
                    let st_clone = st_menu.clone();
                    let app_clone = app.clone();
                    thread::spawn(move || {
                        st_clone.restart_managed_server(app_clone);
                    });
                }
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
