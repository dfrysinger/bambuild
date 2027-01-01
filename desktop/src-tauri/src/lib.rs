pub mod settings;
pub mod supervisor;
pub mod tray;

pub use settings::{
    bambuild_state_dir, desktop_settings_path, format_running_status, load_desktop_settings,
    open_rotated_log, parse_desktop_settings, rotate_log_if_needed, server_log_path,
    splash_base_url, splash_base_url_for_os, DesktopSettings, RuntimeManifest, BSGUI_DEFAULT_PORT,
    DEFAULT_BSGUI_PORT, DEFAULT_PORT, MAX_LOG_BYTES, RESTART_EXIT_CODE,
};
#[cfg(target_os = "macos")]
pub use settings::{bsgui_log_path, bsgui_port};

#[cfg(target_os = "macos")]
pub use supervisor::probe_bsgui_health;
pub use supervisor::{
    can_respawn_after_stop, classify_bsgui_health_json, classify_health_json, decide_startup,
    decide_supervisor_action, decode_http_body, probe_health, should_prevent_window_close,
    HealthProbeResult, StartupDecision, SupervisorAction,
};

use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::thread;

use tauri::{AppHandle, RunEvent, WindowEvent};
use tauri_plugin_autostart::MacosLauncher;

use supervisor::{start_or_attach_supervisor, ServerState};
use tray::{open_server_log_in_os, setup_tray, show_main_window};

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
    open_server_log_in_os()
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
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            show_main_window(app);
        }))
        .plugin(tauri_plugin_autostart::init(MacosLauncher::LaunchAgent, None))
        .plugin(tauri_plugin_clipboard_manager::init())
        .manage(server_state)
        .invoke_handler(tauri::generate_handler![restart_server, open_server_log])
        .setup(move |app| {
            match setup_tray(app.handle(), state_for_setup.clone()) {
                Ok(()) => {
                    #[cfg(target_os = "linux")]
                    {
                        // Probe StatusNotifierHost off the setup thread with a bounded timeout so an
                        // unresponsive D-Bus watcher never delays startup; default to exit-on-close
                        // until a usable tray host is confirmed.
                        state_for_setup.tray_active.store(false, Ordering::SeqCst);
                        let st_probe = state_for_setup.clone();
                        std::thread::spawn(move || {
                            let active = tray::linux_tray_host_available();
                            if !active {
                                eprintln!(
                                    "Warning: Linux StatusNotifierHost unavailable; window close will exit BamBuild"
                                );
                            }
                            st_probe.tray_active.store(active, Ordering::SeqCst);
                        });
                    }
                    #[cfg(not(target_os = "linux"))]
                    {
                        state_for_setup.tray_active.store(true, Ordering::SeqCst);
                    }
                }
                Err(err) => {
                    eprintln!(
                        "Warning: system tray unavailable ({}); window close will exit BamBuild",
                        err
                    );
                    state_for_setup.tray_active.store(false, Ordering::SeqCst);
                }
            }
            start_or_attach_supervisor(app.handle().clone(), state_for_setup.clone());
            Ok(())
        })
        .on_window_event(move |window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                let app_exiting = state_for_window.app_exiting.load(Ordering::SeqCst);
                let tray_active = state_for_window.tray_active.load(Ordering::SeqCst);
                if should_prevent_window_close(app_exiting, tray_active) {
                    // Close window -> hide to system tray so mobile/remote web access stays live!
                    api.prevent_close();
                    let _ = window.hide();
                } else {
                    state_for_window.app_exiting.store(true, Ordering::SeqCst);
                }
            }
        })
        .build(tauri::generate_context!())
        .expect("error building BamBuild desktop application");

    app.run(move |app_handle, event| match event {
        RunEvent::ExitRequested { .. } | RunEvent::Exit => {
            state_for_run.shutdown_for_exit();
        }
        #[cfg(target_os = "macos")]
        RunEvent::Reopen { .. } => {
            show_main_window(app_handle);
        }
        _ => {}
    });
}
