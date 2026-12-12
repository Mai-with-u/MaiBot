//! Machine-local Windows desktop preferences, independent of the connected bot.
use crate::shortcuts::{self, Bindings, ShortcutService};
use crate::{error, local, local_window, report, write_settings, Reply, Shared};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tauri::menu::{CheckMenuItem, MenuItem};
use tauri::{AppHandle, Manager, WebviewWindow, Wry};

#[derive(Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub(super) struct Preferences {
    pub game_mode: bool,
    bindings: Bindings,
}

impl Preferences {
    fn read(settings: &Value) -> Result<Self, String> {
        let Some(value) = settings.get("desktopPreferences") else {
            return Ok(Self {
                game_mode: false,
                bindings: shortcuts::default_bindings(),
            });
        };
        let mut prefs: Self = serde_json::from_value(value.clone()).map_err(error)?;
        shortcuts::add_panel_defaults(&mut prefs.bindings);
        shortcuts::validate_bindings(&prefs.bindings)?;
        Ok(prefs)
    }

    fn view(&self, shortcut_error: Option<&String>) -> Value {
        let bindings: serde_json::Map<String, Value> = shortcuts::ACTIONS
            .into_iter()
            .map(|action| {
                let keys = self
                    .bindings
                    .get(action)
                    .into_iter()
                    .flatten()
                    .map(|&code| json!({"code":code, "label":shortcuts::key_label(code)}))
                    .collect();
                (action.to_string(), Value::Array(keys))
            })
            .collect();
        json!({"gameMode":self.game_mode,"bindings":bindings,"shortcutError":shortcut_error})
    }
}

struct Controls {
    menu: CheckMenuItem<Wry>,
    shortcuts: Result<ShortcutService, String>,
}

fn shortcut_status(
    result: Result<ShortcutService, String>,
    directory: &std::path::Path,
) -> Result<ShortcutService, String> {
    result.map_err(|cause| {
        let message = format!("快捷键服务不可用：{cause}");
        report(&message);
        // Release builds have no console. Keep only the last initialization error, never keystrokes.
        match std::fs::write(directory.join("shortcuts.log"), &message) {
            Ok(()) => message,
            Err(e) => format!("{message}；写入快捷键日志失败：{e}"),
        }
    })
}

pub(super) static CHANGES: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

fn current(app: &AppHandle) -> Result<Preferences, String> {
    Preferences::read(&app.state::<Shared>().lock().unwrap().settings)
}

pub(super) fn install(app: &tauri::App) -> Result<(MenuItem<Wry>, CheckMenuItem<Wry>), String> {
    let prefs = current(app.handle())?;
    let menu = CheckMenuItem::with_id(
        app,
        "gameMode",
        "游戏模式",
        true,
        prefs.game_mode,
        None::<&str>,
    )
    .map_err(error)?;
    let open =
        MenuItem::with_id(app, "settings", "桌宠设置…", true, None::<&str>).map_err(error)?;
    let actions = app.handle().clone();
    let recordings = app.handle().clone();
    let service = ShortcutService::start(
        prefs.bindings,
        move |action| dispatch(actions.clone(), action.to_owned()),
        move |candidate| {
            let keys: Vec<_> = candidate
                .keys
                .iter()
                .zip(&candidate.labels)
                .map(|(code, label)| json!({"code":code,"label":label}))
                .collect();
            if let Some(window) = recordings.get_webview_window("settings") {
                if let Err(e) = notify(
                    &window,
                    "desktop-keys",
                    &json!({"keys":keys,"error":candidate.error}),
                ) {
                    report(e);
                }
            }
        },
    );
    let directory = app.state::<Shared>().lock().unwrap().directory.clone();
    app.manage(Controls {
        menu: menu.clone(),
        shortcuts: shortcut_status(service, &directory),
    });
    Ok((open, menu))
}

fn notify(window: &WebviewWindow, event: &str, payload: &Value) -> Result<(), String> {
    window
        .eval(format!(
            "window.dispatchEvent(new CustomEvent('{}',{{detail:{}}}));",
            event, payload
        ))
        .map_err(error)
}

fn open(app: &AppHandle) -> Result<(), String> {
    let window = match app.get_webview_window("settings") {
        Some(window) => {
            window.unminimize().map_err(error)?;
            window
        }
        None => {
            let window = local_window(app, "settings", "桌宠设置", 460.0, 590.0)?;
            let handle = app.clone();
            window.on_window_event(move |event| {
                if matches!(event, tauri::WindowEvent::Destroyed) {
                    if let Ok(service) = &handle.state::<Controls>().shortcuts {
                        if let Err(e) = service.cancel_recording() {
                            report(e);
                        }
                    }
                }
            });
            window
        }
    };
    window.show().map_err(error)?;
    window.set_focus().map_err(error)
}

pub(super) fn game_mode(app: &AppHandle) -> Result<bool, String> {
    Ok(current(app)?.game_mode)
}

pub(super) fn set_panel_open(app: &AppHandle, open: bool) -> Result<(), String> {
    match &app.state::<Controls>().shortcuts {
        Ok(service) => service.set_panel_open(open),
        Err(_) => Ok(()), // No shortcuts to suspend while typing.
    }
}

async fn update(app: &AppHandle, method: &str, args: &[Value]) -> Reply {
    let _guard = CHANGES.lock().await;
    let controls = app.state::<Controls>();
    let shortcuts = || controls.shortcuts.as_ref().map_err(Clone::clone);
    let mut prefs = current(app)?;
    match method {
        "get" => (),
        "begin_record" => shortcuts()?.begin_recording()?,
        "cancel_record" => shortcuts()?.cancel_recording()?,
        "toggle_mode" | "game_mode" => {
            let enabled = if method == "toggle_mode" {
                !prefs.game_mode
            } else {
                args.first()
                    .and_then(Value::as_bool)
                    .ok_or("游戏模式需要布尔值")?
            };
            prefs.game_mode = enabled;
            let value = serde_json::to_value(&prefs).map_err(error)?;
            let pet = app.state::<Shared>().lock().unwrap().pet.clone();
            let previous = if let Some(controller) = &pet {
                if enabled {
                    crate::finish_pet_drag(app, controller).await?;
                }
                Some((controller, controller.set_game_mode(enabled)?))
            } else {
                None
            };
            if let Err(save) = write_settings(app, Some(value)).await {
                if let Some((controller, mode)) = previous {
                    controller
                        .set_game_mode(mode)
                        .map_err(|restore| format!("{save}；恢复游戏模式失败：{restore}"))?;
                }
                return Err(save);
            }
            controls.menu.set_checked(enabled).map_err(error)?;
            if let Some(window) = app.get_webview_window("pet") {
                notify(&window, "desktop-game-mode", &json!(enabled))?;
            }
        }
        "bind" | "reset" => {
            let service = shortcuts()?;
            if method == "reset" {
                prefs.bindings = shortcuts::default_bindings();
            } else {
                let action = args
                    .first()
                    .and_then(Value::as_str)
                    .ok_or("缺少快捷键动作")?;
                let keys = serde_json::from_value(args.get(1).ok_or("缺少按键")?.clone())
                    .map_err(error)?;
                prefs.bindings.insert(action.into(), keys);
            }
            let value = serde_json::to_value(&prefs).map_err(error)?;
            service.rebind(prefs.bindings.clone())?;
            if let Err(save) = write_settings(app, Some(value)).await {
                service
                    .rebind(current(app)?.bindings)
                    .map_err(|restore| format!("{save}；恢复快捷键失败：{restore}"))?;
                return Err(save);
            }
            service.cancel_recording()?;
        }
        _ => return Err("未知设置操作".into()),
    }
    let view = prefs.view(controls.shortcuts.as_ref().err());
    if matches!(method, "toggle_mode" | "game_mode" | "bind" | "reset") {
        if let Some(window) = app.get_webview_window("settings") {
            notify(&window, "desktop-preferences", &view)?;
        }
    }
    Ok(view)
}

#[tauri::command]
pub(super) async fn preferences_call(
    window: WebviewWindow,
    method: String,
    args: Vec<Value>,
) -> Reply {
    if method == "pet_mode" {
        local(&window, "pet")?;
        return Ok(json!(game_mode(window.app_handle())?));
    }
    if matches!(method.as_str(), "panel_input" | "panel_open") {
        local(&window, "pet")?;
        let active = args
            .first()
            .and_then(Value::as_bool)
            .ok_or("缺少输入状态")?;
        if method == "panel_open" {
            set_panel_open(window.app_handle(), active)?;
            return Ok(Value::Null);
        }
        let _guard = CHANGES.lock().await;
        let app = window.app_handle();
        let mut restore_on_failure = None;
        if game_mode(app)? {
            let pet = app
                .state::<Shared>()
                .lock()
                .unwrap()
                .pet
                .clone()
                .ok_or("桌宠已关闭")?;
            if pet.set_game_mode(!active)? && active {
                restore_on_failure = Some(pet);
            }
        }
        if active {
            // Reactivating the top-level HWND alone can leave WebView2 without keyboard input.
            if let Err(focus) = window.set_focus().and_then(|_| window.as_ref().set_focus()) {
                if let Some(pet) = restore_on_failure {
                    pet.set_game_mode(true)
                        .map_err(|restore| format!("{focus}；恢复游戏模式失败：{restore}"))?;
                }
                return Err(error(focus));
            }
        }
        return Ok(Value::Null);
    }
    local(&window, "settings")?;
    update(window.app_handle(), &method, &args).await
}

pub(super) fn dispatch(app: AppHandle, action: String) {
    tauri::async_runtime::spawn(async move {
        let result: Result<(), String> = async {
            match action.as_str() {
                shortcuts::SETTINGS => {
                    let _guard = CHANGES.lock().await;
                    open(&app)
                }
                shortcuts::GAME_MODE => {
                    update(&app, "toggle_mode", &[]).await?;
                    Ok(())
                }
                id if id == shortcuts::VISIBILITY || shortcuts::PANELS.contains(&id) => {
                    let guard = CHANGES.lock().await;
                    let pet = app.get_webview_window("pet").ok_or("桌宠尚未打开")?;
                    let panel = id != shortcuts::VISIBILITY;
                    let visible = pet.is_visible().map_err(error)?;
                    if panel && visible {
                        return notify(&pet, "desktop-panel", &json!(id));
                    }
                    let session = app
                        .state::<Shared>()
                        .lock()
                        .unwrap()
                        .session
                        .clone()
                        .ok_or("桌宠未连接")?;
                    let (request, receiver) =
                        crate::queue_pet_visibility(&app, &session, !visible).await?;
                    if panel {
                        notify(&pet, "desktop-panel", &json!(id))?;
                    }
                    // A hidden WebView may not acknowledge until shown. Only the
                    // native change and the ordered notification need the lock.
                    drop(guard);
                    crate::wait_reply(&app, request, receiver, 15).await?;
                    Ok(())
                }
                _ => Err("未知快捷键动作".into()),
            }
        }
        .await;
        if let Err(e) = result {
            if action == shortcuts::GAME_MODE {
                match game_mode(&app).and_then(|mode| {
                    app.state::<Controls>()
                        .menu
                        .set_checked(mode)
                        .map_err(error)
                }) {
                    Ok(()) => (),
                    Err(menu_err) => report(menu_err),
                }
            }
            report(e);
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn shortcut_initialization_failure_is_visible_and_logged() {
        let dir = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
        std::fs::create_dir(&dir).unwrap();
        let status = shortcut_status(Err("no keyboard target".into()), &dir);
        let log = dir.join("shortcuts.log");
        let message = std::fs::read_to_string(&log).unwrap();
        std::fs::remove_file(log).unwrap();
        std::fs::remove_dir(dir).unwrap();
        let prefs = Preferences::read(&json!({"clients":{}})).unwrap();
        let view = prefs.view(status.as_ref().err());
        assert!(message.contains("no keyboard target"));
        assert_eq!(view["shortcutError"], message);
        assert_eq!(view["gameMode"], false);
        assert_eq!(view["bindings"]["chat"].as_array().unwrap().len(), 3);
    }

    #[test]
    fn panel_defaults_preserve_custom_and_cleared_bindings() {
        let prefs = Preferences::read(&json!({"desktopPreferences":{"gameMode":true,
            "bindings":{"visibility":[64,29,56],"todo":[]}}}))
        .unwrap();
        assert_eq!(prefs.bindings["visibility"], [64, 29, 56]);
        assert!(prefs.bindings["chat"].is_empty());
        assert!(prefs.bindings["todo"].is_empty());
        assert_eq!(prefs.bindings["explore"], [29, 56, 66]);
    }

    #[test]
    fn local_preferences_default_only_when_absent() {
        let old = json!({"clients":{}});
        assert!(!Preferences::read(&old).unwrap().game_mode);
        assert!(Preferences::read(&json!({"desktopPreferences":null})).is_err());
        assert!(
            Preferences::read(&json!({"desktopPreferences":{"gameMode":"on","bindings":{}}}))
                .is_err()
        );
    }
}
