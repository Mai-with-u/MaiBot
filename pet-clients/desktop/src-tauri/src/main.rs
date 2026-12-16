#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

#[cfg(windows)]
mod credentials;
mod native;
#[cfg(windows)]
mod preferences;
#[cfg(windows)]
mod shortcuts;
mod skin_cache;
mod windows;

use serde_json::{json, Value};
use sha2::{Digest, Sha256};
#[cfg(windows)]
use std::collections::HashSet;
use std::{
    collections::HashMap,
    path::PathBuf,
    sync::{Arc, Mutex},
    time::Duration,
};
use tauri::{Manager, WebviewUrl, WebviewWindow, WebviewWindowBuilder};
use tokio::sync::oneshot;
use windows::{PetWindowController, RecordsWindowController};

type Reply = Result<Value, String>;
type Sender = oneshot::Sender<Reply>;
const BRIDGE: &str = include_str!("../../renderer/bridge.js");
const TRANSPORT: &str = include_str!("../../renderer/transport.js");

#[derive(Clone)]
struct Auth {
    label: String,
    server: String,
    nonce: String,
    bots: Vec<Value>,
    connected: bool,
    credential_save_failures: Vec<&'static str>,
    #[cfg(windows)]
    credentials: Option<Arc<LoginCredentials>>,
}

impl Auth {
    fn matches_nonce(&self, nonce: &str) -> bool {
        #[cfg(windows)]
        {
            nonce
                .split_once(':')
                .is_some_and(|(base, document)| base == self.nonce && hex(document, 32))
        }
        #[cfg(not(windows))]
        {
            nonce == self.nonce
        }
    }
}

#[cfg(windows)]
struct LoginCredentials {
    store: Option<credentials::Store>,
    basic: Mutex<BasicAttempt>,
    webui: Mutex<TokenAttempt>,
}
#[cfg(windows)]
struct BasicAttempt {
    value: Option<credentials::BasicLogin>,
    attempted: HashSet<String>,
    rejected: bool,
}
#[cfg(windows)]
struct TokenAttempt {
    value: Option<String>,
    explicit: bool,
    requested_by: Option<String>,
    verified: bool,
}

#[cfg(windows)]
impl TokenAttempt {
    fn can_deliver(&self) -> bool {
        self.value.is_some() && self.requested_by.is_none() && !self.verified
    }

    fn begin_verification(&mut self, nonce: &str) -> Option<String> {
        if !self.can_deliver() {
            return None;
        }
        let token = self.value.clone()?;
        self.requested_by = Some(nonce.to_owned());
        Some(token)
    }

    fn record_verified(&mut self, nonce: &str, requires_custom_token: bool) {
        if self.requested_by.as_deref() == Some(nonce) {
            self.verified = true;
            if requires_custom_token {
                self.value = None;
            }
        }
    }

    fn allows_authenticated(&self) -> bool {
        !self.explicit || self.verified
    }
}

#[derive(Clone)]
struct Session {
    generation: String,
    key: String,
    options: Value,
    native: Arc<native::NativeCapabilities>,
    frontend_ready: bool,
}

struct Pending {
    target: String,
    sender: Sender,
}

struct State {
    busy: bool,
    settings: Value,
    directory: PathBuf,
    auth: Option<Auth>,
    discovery: Option<Sender>,
    session: Option<Session>,
    pet: Option<Arc<PetWindowController>>,
    records: Option<Arc<RecordsWindowController>>,
    pending: HashMap<String, Pending>,
}

impl State {
    #[cfg(windows)]
    fn take_discovery_for(&mut self, label: &str) -> Option<Sender> {
        if self.auth.as_ref().is_some_and(|auth| auth.label == label) {
            self.discovery.take()
        } else {
            None
        }
    }

    fn register_request(
        &mut self,
        generation: Option<&str>,
        request: String,
        sender: Sender,
    ) -> Result<Auth, String> {
        if generation.is_some_and(|expected| {
            !self
                .session
                .as_ref()
                .is_some_and(|session| session.generation == expected)
        }) {
            return Err("桌宠连接已切换".into());
        }
        let auth = self
            .auth
            .as_ref()
            .filter(|auth| auth.connected)
            .ok_or("桌宠未连接，请等待连接恢复")?;
        if self.pending.len() >= 128 {
            return Err("桌宠请求过多".into());
        }
        self.pending.insert(
            request,
            Pending {
                target: auth.label.clone(),
                sender,
            },
        );
        Ok(auth.clone())
    }
}

type Shared = Mutex<State>;
struct ConnectionChange(tauri::AppHandle);
impl Drop for ConnectionChange {
    fn drop(&mut self) {
        self.0.state::<Shared>().lock().unwrap().busy = false;
    }
}

#[cfg(windows)]
async fn handle_proxy_challenges(
    window: &WebviewWindow,
    base: tauri::Url,
    login: Option<Arc<LoginCredentials>>,
) -> Result<(), String> {
    use webview2_com::{
        take_pwstr, BasicAuthenticationRequestedEventHandler,
        Microsoft::Web::WebView2::Win32::ICoreWebView2_10,
    };
    use windows_core::{Interface, HSTRING, PWSTR};
    let app = window.app_handle().clone();
    let label = window.label().to_owned();
    let (sender, receiver) = oneshot::channel();
    window
        .with_webview(move |webview| {
            let result = (|| -> windows_core::Result<()> {
                unsafe {
                    let core: ICoreWebView2_10 = webview.controller().CoreWebView2()?.cast()?;
                    let handler = BasicAuthenticationRequestedEventHandler::create(Box::new(
                        move |_, args| {
                            let Some(args) = args else {
                                return Ok(());
                            };
                            let mut uri = PWSTR::null();
                            args.Uri(&mut uri)?;
                            let Ok(mut uri) = tauri::Url::parse(&take_pwstr(uri)) else {
                                return args.SetCancel(true);
                            };
                            let root = base.path().trim_end_matches('/');
                            if uri.origin() != base.origin()
                                || !(uri.path() == root
                                    || uri.path().starts_with(&format!("{root}/")))
                            {
                                return args.SetCancel(true);
                            }
                            let mut challenge = PWSTR::null();
                            args.Challenge(&mut challenge)?;
                            let challenge = take_pwstr(challenge);
                            if !challenge
                                .get(..6)
                                .is_some_and(|v| v.eq_ignore_ascii_case("basic "))
                            {
                                return Ok(());
                            }
                            uri.set_fragment(None);
                            let mut failure = "NGINX_AUTH_REQUIRED";
                            if let Some(login) = &login {
                                let mut candidate = login.basic.lock().unwrap();
                                let can_try = !candidate.rejected
                                    && candidate.attempted.len() < 32
                                    && !candidate.attempted.contains(uri.as_str());
                                if let Some(value) = &mut candidate.value {
                                    if can_try
                                        && (value.challenge.is_empty()
                                            || value.challenge == challenge)
                                    {
                                        let response = args.Response()?;
                                        response.SetUserName(&HSTRING::from(&value.username))?;
                                        response.SetPassword(&HSTRING::from(&value.password))?;
                                        value.challenge = challenge;
                                        candidate.attempted.insert(uri.into());
                                        return Ok(());
                                    }
                                    candidate.rejected = true;
                                    failure = "NGINX_AUTH_REJECTED";
                                }
                            }
                            args.SetCancel(true)?;
                            let state = app.state::<Shared>();
                            let mut state = state.lock().unwrap();
                            if let Some(sender) = state.take_discovery_for(&label) {
                                let _ = sender.send(Err(failure.into()));
                            }
                            Ok(())
                        },
                    ));
                    let mut token = 0;
                    core.add_BasicAuthenticationRequested(&handler, &mut token)?;
                }
                Ok(())
            })()
            .map_err(error);
            let _ = sender.send(result);
        })
        .map_err(error)?;
    receiver.await.map_err(error)?
}

#[cfg(windows)]
fn credential_store(app: &tauri::AppHandle, server: &str) -> credentials::Store {
    let directory = app
        .state::<Shared>()
        .lock()
        .unwrap()
        .directory
        .join("saved-logins")
        .join(format!("{:x}", Sha256::digest(server.as_bytes())));
    credentials::Store::new(directory, server)
}

#[cfg(windows)]
async fn load_credentials(
    app: &tauri::AppHandle,
    server: &str,
    input: &Value,
) -> Result<Option<Arc<LoginCredentials>>, String> {
    let username = input["basicUser"].as_str().unwrap_or_default();
    let password = input["basicPassword"].as_str().unwrap_or_default();
    let token = input["webuiToken"].as_str().unwrap_or_default().trim();
    if [username, password, token]
        .iter()
        .any(|value| value.len() > 4096 || value.contains('\0'))
        || username.contains(':')
        || username.is_empty() != password.is_empty()
    {
        return Err("请检查 Nginx 用户名和密码是否均已填写，以及密码长度是否有效".into());
    }
    let secure = credentials::can_remember(&tauri::Url::parse(server).map_err(error)?);
    let store = secure.then(|| credential_store(app, server));
    let basic = (!username.is_empty()).then(|| credentials::BasicLogin {
        username: username.into(),
        password: password.into(),
        challenge: String::new(),
    });
    let webui = (!token.is_empty()).then(|| token.to_owned());
    let explicit = webui.is_some();
    tauri::async_runtime::spawn_blocking(move || {
        let basic = basic.or_else(|| {
            store.as_ref()?.load("nginx").unwrap_or_else(|e| {
                report(e);
                None
            })
        });
        let token = webui.or_else(|| {
            store.as_ref()?.load("webui").unwrap_or_else(|e| {
                report(e);
                None
            })
        });
        Some(Arc::new(LoginCredentials {
            store,
            basic: Mutex::new(BasicAttempt {
                value: basic,
                attempted: HashSet::new(),
                rejected: false,
            }),
            webui: Mutex::new(TokenAttempt {
                value: token,
                explicit,
                requested_by: None,
                verified: false,
            }),
        }))
    })
    .await
    .map_err(error)
}
fn id() -> String {
    uuid::Uuid::new_v4().simple().to_string()
}
fn error(e: impl std::fmt::Display) -> String {
    e.to_string()
}
fn report(e: impl std::fmt::Display) {
    eprintln!("{e}");
}
fn hex(value: &str, length: usize) -> bool {
    value.len() == length
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn normalize_server(value: &str) -> Result<String, String> {
    if value.contains('\\') {
        return Err("服务器地址不能包含反斜杠".into());
    }
    let url = tauri::Url::parse(value.trim()).map_err(|_| "服务器地址无效")?;
    if !matches!(url.scheme(), "http" | "https")
        || url.host_str().is_none()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.query().is_some()
        || url.fragment().is_some()
    {
        return Err("请填写不含密码、查询参数或锚点的 HTTP(S) 地址".into());
    }
    Ok(url.as_str().trim_end_matches('/').to_string())
}

fn local(window: &WebviewWindow, role: &str) -> Result<(), String> {
    let url = window.url().map_err(error)?;
    let expected = match role {
        "login" => "/login/login.html",
        "pet" => "/pet/index.html",
        "records" => "/pet/exploration.html",
        #[cfg(windows)]
        "settings" => "/settings/settings.html",
        _ => return Err("未知窗口".into()),
    };
    let trusted = url.scheme() == "tauri" && url.host_str() == Some("localhost")
        || url.scheme() == "http" && url.host_str() == Some("tauri.localhost");
    if window.label() != role || !trusted || url.path() != expected {
        return Err("此页面无权调用该接口".into());
    }
    Ok(())
}

fn local_window(
    app: &tauri::AppHandle,
    role: &str,
    title: &str,
    width: f64,
    height: f64,
) -> Result<WebviewWindow, String> {
    let path = match role {
        "login" => "login/login.html",
        "pet" => "pet/index.html",
        "records" => "pet/exploration.html",
        #[cfg(windows)]
        "settings" => "settings/settings.html",
        _ => return Err("未知窗口".into()),
    };
    let mut builder = WebviewWindowBuilder::new(app, role, WebviewUrl::App(path.into()))
        .title(title)
        .inner_size(width, height)
        .initialization_script(BRIDGE)
        .data_directory(
            app.state::<Shared>()
                .lock()
                .unwrap()
                .directory
                .join("local-webview"),
        )
        .background_throttling(tauri::utils::config::BackgroundThrottlingPolicy::Disabled)
        .visible(false)
        .on_navigation(move |url| {
            (url.scheme() == "tauri" && url.host_str() == Some("localhost")
                || url.scheme() == "http" && url.host_str() == Some("tauri.localhost"))
                && url.path() == format!("/{path}")
        })
        .on_new_window(|_, _| tauri::webview::NewWindowResponse::Deny);
    #[cfg(target_os = "windows")]
    {
        // Local windows share one WebView2 profile and must use identical browser arguments.
        builder = builder.additional_browser_args("--autoplay-policy=no-user-gesture-required");
    }
    builder = builder
        .on_permission_request(|_, _| tauri::webview::PermissionResponse::Deny)
        .on_download(|_, _| false);
    if role == "pet" {
        #[cfg(windows)]
        {
            builder = builder.initialization_script(include_str!("../../renderer/panels.js"));
        }
        builder = builder
            .transparent(true)
            .decorations(false)
            .always_on_top(true)
            .skip_taskbar(true)
            .shadow(false)
            .resizable(false);
    } else if role == "records" {
        builder = builder.decorations(false).min_inner_size(680.0, 480.0);
    } else if role == "settings" {
        builder = builder.min_inner_size(360.0, 300.0);
    } else {
        builder = builder.resizable(false);
    }
    builder.build().map_err(error)
}

fn show_login(app: &tauri::AppHandle) -> Result<(), String> {
    if let Some(window) = app.get_webview_window("login") {
        window.show().map_err(error)?;
        window.set_focus().map_err(error)?;
        return Ok(());
    }
    let window = local_window(app, "login", "连接桌宠 · MaiBot", 400.0, 300.0)?;
    let handle = app.clone();
    window.on_window_event(move |event| {
        if matches!(event, tauri::WindowEvent::CloseRequested { .. })
            && handle.state::<Shared>().lock().unwrap().session.is_none()
        {
            handle.exit(0);
        }
    });
    window.show().map_err(error)
}

async fn save_settings(app: &tauri::AppHandle) -> Result<(), String> {
    write_settings(app, None).await
}

async fn write_settings(app: &tauri::AppHandle, preferences: Option<Value>) -> Result<(), String> {
    static WRITES: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());
    let _guard = WRITES.lock().await;
    let (path, content) = {
        let state = app.state::<Shared>();
        let state = state.lock().unwrap();
        let mut snapshot = state.settings.clone();
        if let Some(value) = &preferences {
            snapshot["desktopPreferences"] = value.clone();
        }
        (
            state.directory.join("settings.json"),
            serde_json::to_vec_pretty(&snapshot).map_err(error)?,
        )
    };
    // 写盘放到线程池；所有设置写入由一个异步锁串行化，避免拖动与切换同时覆盖临时文件。
    tauri::async_runtime::spawn_blocking(move || {
        let temp = path.with_extension("json.tmp");
        std::fs::write(&temp, content).map_err(error)?;
        std::fs::rename(temp, path).map_err(error)
    })
    .await
    .map_err(error)??;
    if let Some(value) = preferences {
        app.state::<Shared>().lock().unwrap().settings["desktopPreferences"] = value;
    }
    Ok(())
}

fn transport_eval(app: &tauri::AppHandle, method: &str, args: Value) -> Result<(), String> {
    let auth = app
        .state::<Shared>()
        .lock()
        .unwrap()
        .auth
        .as_ref()
        .ok_or("请先通过 WebUI 登录")?
        .clone();
    transport_for(app, &auth, method, args)
}

fn transport_for(
    app: &tauri::AppHandle,
    auth: &Auth,
    method: &str,
    args: Value,
) -> Result<(), String> {
    let window = app
        .get_webview_window(&auth.label)
        .ok_or("认证窗口已关闭")?;
    #[cfg(windows)]
    let guard = format!(
        "window.__petTransportDocumentNonce?.startsWith({}) && \
         window.__petTransport?.nonce === window.__petTransportDocumentNonce",
        json!(format!("{}:", auth.nonce))
    );
    #[cfg(not(windows))]
    let guard = format!("window.__petTransport?.nonce === {}", json!(auth.nonce));
    window
        .eval(format!(
            "if ({guard}) window.__petTransport[{method:?}](...{args});"
        ))
        .map_err(error)
}

#[cfg(windows)]
fn token_delivery_script(auth_page: &tauri::Url, nonce: &str, token: &str) -> String {
    let origin = json!(auth_page.origin().ascii_serialization());
    let path = json!(auth_page.path());
    let nonce = json!(nonce);
    let token = json!(token);
    // Eval is queued. Check the actual receiving document before calling into it with a token.
    format!(
        "(() => {{
            'use strict';
            if (window === window.top && window.origin === {origin} &&
                window.location.origin === {origin} && window.location.pathname === {path} &&
                window.__petTransportDocumentNonce === {nonce}) {{
                const transport = window.__petTransport;
                if (transport?.nonce === {nonce}) transport.verifyToken({token});
            }}
        }})();"
    )
}

async fn wait_reply(
    app: &tauri::AppHandle,
    request: String,
    receiver: oneshot::Receiver<Reply>,
    seconds: u64,
) -> Reply {
    let result = tokio::time::timeout(Duration::from_secs(seconds), receiver).await;
    app.state::<Shared>()
        .lock()
        .unwrap()
        .pending
        .remove(&request);
    match result {
        Ok(Ok(value)) => value,
        Ok(Err(_)) => Err("连接已切换，请确认操作结果".into()),
        Err(_) => Err("请求超时，结果尚未确认；请刷新后再操作".into()),
    }
}

fn queue_page(
    app: &tauri::AppHandle,
    generation: &str,
    role: &str,
    command: Value,
) -> Result<(String, oneshot::Receiver<Reply>), String> {
    let request = id();
    let (sender, receiver) = oneshot::channel();
    let window = {
        let state = app.state::<Shared>();
        let mut state = state.lock().unwrap();
        if !state
            .session
            .as_ref()
            .is_some_and(|session| session.generation == generation)
        {
            return Err("桌宠连接已切换，已取消旧指令".into());
        }
        let window = app.get_webview_window(role).ok_or("桌宠页面已关闭")?;
        state.pending.insert(
            request.clone(),
            Pending {
                target: role.into(),
                sender,
            },
        );
        window
    };
    let script = format!(
        "window.__desktopPetDispatch({});",
        json!({"id":request,"command":command})
    );
    if let Err(e) = window.eval(script) {
        app.state::<Shared>()
            .lock()
            .unwrap()
            .pending
            .remove(&request);
        return Err(error(e));
    }
    Ok((request, receiver))
}

async fn page(app: &tauri::AppHandle, generation: &str, role: &str, command: Value) -> Reply {
    let timeout = if command["type"] == "skin" && command["skin_assets"] == true {
        24
    } else {
        15
    };
    let (request, receiver) = queue_page(app, generation, role, command)?;
    wait_reply(app, request, receiver, timeout).await
}

async fn request(app: &tauri::AppHandle, method: &str, path: &str, payload: Value) -> Reply {
    request_for(app, None, method, path, payload).await
}

async fn request_for(
    app: &tauri::AppHandle,
    generation: Option<&str>,
    method: &str,
    path: &str,
    payload: Value,
) -> Reply {
    let request = id();
    let (sender, receiver) = oneshot::channel();
    let auth = app.state::<Shared>().lock().unwrap().register_request(
        generation,
        request.clone(),
        sender,
    )?;
    if let Err(e) = transport_for(
        app,
        &auth,
        "request",
        json!([request, method, path, payload]),
    ) {
        app.state::<Shared>()
            .lock()
            .unwrap()
            .pending
            .remove(&request);
        return Err(e);
    }
    wait_reply(app, request, receiver, 65).await
}

fn send_event(app: &tauri::AppHandle, event: Value) -> Reply {
    let auth = app
        .state::<Shared>()
        .lock()
        .unwrap()
        .auth
        .as_ref()
        .filter(|auth| auth.connected)
        .cloned()
        .ok_or("桌宠未连接服务器")?;
    transport_for(app, &auth, "sendEvent", json!([event]))?;
    Ok(Value::Null)
}

fn authenticated_window(window: &WebviewWindow, nonce: &str) -> Result<Auth, String> {
    let url = window.url().map_err(error)?;
    let state = window.state::<Shared>();
    let state = state.lock().unwrap();
    let auth = state.auth.as_ref().ok_or("没有进行中的认证")?;
    let base = tauri::Url::parse(&auth.server).map_err(error)?;
    let root = base.path().trim_end_matches('/');
    if window.label() != auth.label
        || !auth.matches_nonce(nonce)
        || url.origin() != base.origin()
        || !root.is_empty() && url.path() != root && !url.path().starts_with(&format!("{root}/"))
    {
        return Err("认证来源不匹配".into());
    }
    Ok(auth.clone())
}

fn clear_failed_discovery(app: &tauri::AppHandle, label: &str) {
    let state = app.state::<Shared>();
    let mut state = state.lock().unwrap();
    if state.auth.as_ref().is_some_and(|auth| auth.label == label) {
        state.discovery.take();
        state.auth = None;
    }
}

#[cfg(windows)]
fn fail_token_discovery(window: &WebviewWindow, label: &str, reason: &str) {
    let sender = window
        .state::<Shared>()
        .lock()
        .unwrap()
        .take_discovery_for(label);
    if let Some(sender) = sender {
        let _ = window.destroy();
        let _ = sender.send(Err(reason.into()));
    }
}

async fn discover(app: &tauri::AppHandle, server: &str, _input: &Value) -> Reply {
    let server = normalize_server(server)?;
    #[cfg(windows)]
    let credentials = load_credentials(app, &server, _input).await?;
    let (sender, receiver) = oneshot::channel();
    let label = format!("auth-{}", id());
    let nonce = id();
    let previous = {
        let state = app.state::<Shared>();
        let mut state = state.lock().unwrap();
        if state.session.is_some() {
            return Err("请先切换连接".into());
        }
        if let Some(pending) = state.discovery.take() {
            let _ = pending.send(Err("登录已取消".into()));
        }
        let old = state.auth.take();
        state.discovery = Some(sender);
        state.auth = Some(Auth {
            label: label.clone(),
            nonce: nonce.clone(),
            server: server.clone(),
            bots: vec![],
            connected: false,
            credential_save_failures: vec![],
            #[cfg(windows)]
            credentials: credentials.clone(),
        });
        old
    };
    if let Some(previous) = previous {
        if let Some(window) = app.get_webview_window(&previous.label) {
            window.destroy().map_err(error)?;
        }
    }
    let url = tauri::Url::parse(&(server.clone() + "/auth")).map_err(error)?;
    let origin = url.origin().ascii_serialization();
    // 远端只获得一个传输回调；文件、剪贴板、屏幕和通用桌宠 IPC 均不授权。
    app.add_capability(
        json!({"identifier":label,"windows":[label],"local":false,
        "remote":{"urls":[format!("{origin}/*")]},"permissions":["allow-transport-message"]})
        .to_string(),
    )
    .map_err(error)?;
    let directory = app
        .state::<Shared>()
        .lock()
        .unwrap()
        .directory
        .join("web-sessions")
        .join(format!("{:x}", Sha256::digest(server.as_bytes())));
    let create_directory = directory.clone();
    tauri::async_runtime::spawn_blocking(move || std::fs::create_dir_all(create_directory))
        .await
        .map_err(error)?
        .map_err(error)?;
    let transport_config = json!({"nonce":nonce,"server":server});
    #[cfg(windows)]
    let script = format!(
        "(() => {{
            if (window !== window.top) return;
            const config = {transport_config};
            // PageFinished can rerun this in the same document, but a reload gets a new nonce.
            if (window.__petTransportDocumentNonce === undefined) {{
                const bytes = window.crypto.getRandomValues(new Uint8Array(16));
                const documentId = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
                Object.defineProperty(window, '__petTransportDocumentNonce', {{value: config.nonce + ':' + documentId}});
            }}
            config.nonce = window.__petTransportDocumentNonce;
            window.__petTransportConfig = config;
        }})();\n{TRANSPORT}"
    );
    #[cfg(not(windows))]
    let script = format!("window.__petTransportConfig={transport_config};\n{TRANSPORT}");
    // On Windows, register the Basic auth handler before the first network request.
    #[cfg(windows)]
    let initial_url = tauri::Url::parse("about:blank").map_err(error)?;
    #[cfg(not(windows))]
    let initial_url = url;
    let mut builder = WebviewWindowBuilder::new(app, &label, WebviewUrl::External(initial_url))
        .title("登录 WebUI · MaiBot")
        .inner_size(920.0, 720.0)
        .data_directory(directory)
        .background_throttling(tauri::utils::config::BackgroundThrottlingPolicy::Disabled)
        .initialization_script(&script)
        .on_navigation(|url| {
            matches!(url.scheme(), "http" | "https") || url.as_str() == "about:blank"
        })
        .on_new_window(|_, _| tauri::webview::NewWindowResponse::Deny)
        .on_permission_request(|_, _| tauri::webview::PermissionResponse::Deny)
        .on_download(|_, _| false);
    // WKWebView 的持久存储由系统管理，Cookie 保持同源隔离。
    #[cfg(target_os = "macos")]
    {
        let digest = Sha256::digest(server.as_bytes());
        let mut store = [0_u8; 16];
        store.copy_from_slice(&digest[..16]);
        builder = builder.data_store_identifier(store);
    }
    let loaded_script = script.clone();
    builder = builder.on_page_load(move |window, payload| {
        if matches!(payload.event(), tauri::webview::PageLoadEvent::Finished) {
            if let Err(e) = window.eval(&loaded_script) {
                report(e);
            }
        }
    });
    let window = match builder.build() {
        Ok(window) => window,
        Err(e) => {
            clear_failed_discovery(app, &label);
            return Err(error(e));
        }
    };
    let handle = app.clone();
    let auth_label = label.clone();
    #[cfg(windows)]
    {
        let initialized = async {
            handle_proxy_challenges(
                &window,
                tauri::Url::parse(&server).map_err(error)?,
                credentials,
            )
            .await?;
            window.navigate(url).map_err(error)
        }
        .await;
        if let Err(error) = initialized {
            clear_failed_discovery(app, &label);
            let _ = window.destroy();
            return Err(error);
        }
    }
    window.on_window_event(move |event| {
        if let tauri::WindowEvent::CloseRequested { api, .. } = event {
            api.prevent_close();
            if let Some(window) = handle.get_webview_window(&auth_label) {
                let _ = window.hide();
            }
            let state = handle.state::<Shared>();
            let mut state = state.lock().unwrap();
            if state
                .auth
                .as_ref()
                .is_some_and(|auth| auth.label == auth_label)
            {
                if let Some(sender) = state.discovery.take() {
                    let _ = sender.send(Err("已取消 WebUI 登录".into()));
                }
            }
        }
    });
    // 用户登录可以慢于网络超时；关闭认证窗口可随时取消。
    match tokio::time::timeout(Duration::from_secs(600), receiver).await {
        Ok(Ok(result)) => {
            if result.is_err() && app.get_webview_window(&label).is_some() {
                let _ = window.destroy();
            }
            result
        }
        _ => {
            clear_failed_discovery(app, &label);
            let _ = window.destroy();
            Err("WebUI 登录已超时，请重新连接".into())
        }
    }
}

async fn connect(app: &tauri::AppHandle, input: Value) -> Reply {
    let server = normalize_server(input["server"].as_str().ok_or("缺少服务器地址")?)?;
    let bot_id = input["botId"]
        .as_str()
        .filter(|v| hex(v, 32))
        .ok_or("无效机器人 ID")?;
    let allow_screen = input["allowScreenRead"]
        .as_bool()
        .ok_or("缺少屏幕授权选择")?;
    let key = format!("{:x}", Sha256::digest(format!("{server}\n{bot_id}")));
    let (name, anchor) = {
        let state = app.state::<Shared>();
        let mut state = state.lock().unwrap();
        if state.session.is_some() || state.busy {
            return Err("桌宠已连接".into());
        }
        let auth = state
            .auth
            .as_ref()
            .filter(|auth| auth.server == server)
            .ok_or("请先通过 WebUI 登录")?;
        let bot = auth
            .bots
            .iter()
            .find(|bot| bot["bot_id"] == bot_id)
            .ok_or("请重新读取机器人列表")?;
        let name = bot["name"].as_str().ok_or("机器人名称无效")?.to_string();
        let profile = &mut state.settings["clients"][&key];
        if profile.is_null() {
            *profile = json!({"clientId":id()});
        }
        let client_id = profile["clientId"]
            .as_str()
            .ok_or("客户端配置无效")?
            .to_string();
        let anchor = if profile["anchor"].is_null() {
            None
        } else {
            Some(serde_json::from_value(profile["anchor"].clone()).map_err(error)?)
        };
        state.settings["server"] = json!(server);
        state.settings["botId"] = json!(bot_id);
        state.settings["botName"] = json!(name);
        state.session = Some(Session {
            generation: id(),
            key,
            options: json!({"botId":bot_id,"clientId":client_id,"allowScreenRead":allow_screen}),
            native: Arc::new(native::NativeCapabilities::new(allow_screen)),
            frontend_ready: false,
        });
        state.busy = true;
        (name, anchor)
    };
    let _change = ConnectionChange(app.clone());
    let result = async {
        save_settings(app).await?;
        #[cfg(windows)]
        let _preferences = preferences::CHANGES.lock().await;
        let window = local_window(app, "pet", &format!("麦麦 · {name}"), 260.0, 900.0)?;
        let controller = PetWindowController::new(window.clone(), anchor)?;
        #[cfg(windows)]
        {
            // Tao's set_focus checks its own VISIBLE flag. Initialize it once,
            // before applying native styles or publishing the controller.
            window.show().map_err(error)?;
            if preferences::game_mode(app)? {
                controller.set_game_mode(true)?;
            }
        }
        app.state::<Shared>().lock().unwrap().pet = Some(controller);
        let handle = app.clone();
        window.on_window_event(move |event| {
            #[cfg(windows)]
            if matches!(event, tauri::WindowEvent::Destroyed) {
                if let Err(e) = preferences::set_panel_open(&handle, false) {
                    report(e);
                }
            }
            if matches!(event, tauri::WindowEvent::CloseRequested { .. })
                && handle.state::<Shared>().lock().unwrap().session.is_some()
            {
                handle.exit(0);
            }
        });
        #[cfg(not(windows))]
        show_pet(app)?;
        if let Some(login) = app.get_webview_window("login") {
            login.destroy().map_err(error)?;
        }
        Ok(json!(true))
    }
    .await;
    if result.is_err() {
        {
            let state = app.state::<Shared>();
            let mut state = state.lock().unwrap();
            state.session = None;
            if let Some(controller) = state.pet.take() {
                controller.stop();
            }
        }
        if let Some(window) = app.get_webview_window("pet") {
            let _ = window.destroy();
        }
    }
    result
}

#[tauri::command]
async fn login_call(window: WebviewWindow, method: String, args: Vec<Value>) -> Reply {
    local(&window, "login")?;
    let app = window.app_handle();
    match method.as_str() {
        "profile" => {
            let state = app.state::<Shared>();
            let state = state.lock().unwrap();
            Ok(
                json!({"server":state.settings["server"],"botId":state.settings["botId"],"botName":state.settings["botName"],"rememberCredentials":cfg!(windows)}),
            )
        }
        "fit" => {
            let height = number(&args, 0)?.clamp(240.0, 680.0);
            let scale = number(&args, 1)?;
            if !(0.1..=16.0).contains(&scale) {
                return Err("无效窗口缩放比例".into());
            }
            window
                .set_size(tauri::PhysicalSize::new(
                    (400.0 * scale).round() as u32,
                    (height * scale).ceil() as u32,
                ))
                .map_err(error)?;
            Ok(Value::Null)
        }
        "discover" => discover(app, string(&args, 0)?, args.get(1).unwrap_or(&Value::Null)).await,
        #[cfg(windows)]
        "credential_status" => {
            let server = normalize_server(string(&args, 0)?)?;
            if !credentials::can_remember(&tauri::Url::parse(&server).map_err(error)?) {
                return Ok(json!({"nginx": false, "webui": false}));
            }
            let store = credential_store(app, &server);
            tauri::async_runtime::spawn_blocking(move || {
                let nginx = matches!(store.load::<credentials::BasicLogin>("nginx"), Ok(Some(_)));
                let webui = matches!(store.load::<String>("webui"), Ok(Some(_)));
                json!({"nginx": nginx, "webui": webui})
            })
            .await
            .map_err(error)
        }
        #[cfg(windows)]
        "forget_credentials" => {
            let server = normalize_server(string(&args, 0)?)?;
            let store = credential_store(app, &server);
            tauri::async_runtime::spawn_blocking(move || {
                store.forget("nginx")?;
                store.forget("webui")
            })
            .await
            .map_err(error)??;
            Ok(Value::Null)
        }
        "connect" => connect(app, args.first().ok_or("缺少连接信息")?.clone()).await,
        "cancel" => {
            if let Some(sender) = app.state::<Shared>().lock().unwrap().discovery.take() {
                let _ = sender.send(Err("已取消登录".into()));
            }
            Ok(Value::Null)
        }
        _ => Err("未知登录操作".into()),
    }
}

fn string(args: &[Value], index: usize) -> Result<&str, String> {
    args.get(index)
        .and_then(Value::as_str)
        .ok_or_else(|| "参数必须是字符串".into())
}
fn number(args: &[Value], index: usize) -> Result<f64, String> {
    args.get(index)
        .and_then(Value::as_f64)
        .filter(|v| v.is_finite())
        .ok_or_else(|| "参数必须是有限数字".into())
}

async fn todo(app: &tauri::AppHandle, action: &str, mut fields: Value) -> Reply {
    fields["action"] = json!(action);
    if action != "list" {
        fields["request_id"] = json!(id());
    }
    request(app, "POST", "/todos", fields).await
}

fn open_records(app: &tauri::AppHandle) -> Reply {
    if let Some(window) = app.get_webview_window("records") {
        window.unminimize().map_err(error)?;
        window.show().map_err(error)?;
        return Ok(Value::Null);
    }
    let window = local_window(app, "records", "探索记录 · MaiBot", 1040.0, 740.0)?;
    let controller = RecordsWindowController::new(window.clone())?;
    app.state::<Shared>().lock().unwrap().records = Some(controller);
    window.show().map_err(error)?;
    Ok(Value::Null)
}

#[tauri::command]
async fn pet_call(window: WebviewWindow, method: String, args: Vec<Value>) -> Reply {
    let role = window.label().to_string();
    local(&window, &role)?;
    let app = window.app_handle();
    if args.len() > 5 {
        return Err("参数过多".into());
    }
    if role == "records" {
        let controller = app
            .state::<Shared>()
            .lock()
            .unwrap()
            .records
            .clone()
            .ok_or("记录窗口已关闭")?;
        return match method.as_str() {
            "refresh" => send_event(
                app,
                json!({"type":"exploration_tasks","task_id":args.first(),"request_id":format!("records:{}",string(&args,1)?)}),
            ),
            "window_control" => controller.control(string(&args, 0)?).map(|v| json!(v)),
            "window_gesture" => {
                controller.gesture(string(&args, 0)?)?;
                Ok(Value::Null)
            }
            "window_gesture_end" => {
                controller.end();
                Ok(Value::Null)
            }
            _ => Err("记录窗口无权调用该操作".into()),
        };
    }
    if role != "pet" {
        return Err("此窗口无权调用桌宠接口".into());
    }
    let (session, controller) = {
        let state = app.state::<Shared>();
        let state = state.lock().unwrap();
        (
            state.session.clone().ok_or("桌宠未连接")?,
            state.pet.clone().ok_or("桌宠窗口未就绪")?,
        )
    };
    match method.as_str() {
        "ready" => {
            let handle = app.clone();
            let scope = session.key.clone();
            let cached = tauri::async_runtime::spawn_blocking(move || {
                handle.state::<skin_cache::SkinCache>().last_skin(&scope)
            })
            .await
            .map_err(error)?;
            if let Some(skin) = cached {
                let result = page(
                    app,
                    &session.generation,
                    "pet",
                    json!({"type":"skin", "skin":skin,
                    "skin_assets":true, "cache_only":true}),
                )
                .await;
                if result.is_err() {
                    let _ = page(
                        app,
                        &session.generation,
                        "pet",
                        json!({"type":"skin_loading","active":true}),
                    )
                    .await;
                }
            } else {
                let _ = page(
                    app,
                    &session.generation,
                    "pet",
                    json!({"type":"skin_loading","active":true}),
                )
                .await;
            }
            let auth = {
                let state = app.state::<Shared>();
                let mut state = state.lock().unwrap();
                let current = state
                    .session
                    .as_mut()
                    .filter(|value| value.generation == session.generation)
                    .ok_or("桌宠连接已切换")?;
                current.frontend_ready = true;
                state.auth.clone().ok_or("桌宠认证窗口已关闭")?
            };
            transport_for(app, &auth, "start", json!([session.options]))?;
            Ok(json!(true))
        }
        "send" => {
            let request_id = string(&args, 0)?;
            if !hex(request_id, 32) {
                return Err("无效请求 ID".into());
            }
            let result = request(
                app,
                "POST",
                &format!("/chat/{request_id}"),
                json!({"text":args.get(1),"images":args.get(2)}),
            )
            .await?;
            let _ = page(
                app,
                &session.generation,
                "pet",
                json!({"type":"accepted","request_id":request_id,"message_id":result["message_id"]}),
            )
            .await;
            Ok(result)
        }
        "todos" => {
            let completed = match args.first() {
                None => false,
                Some(v) => v.as_bool().ok_or("无效待办筛选")?,
            };
            let result = todo(app, "list", json!({"include_completed":completed})).await?;
            let mut items = result["items"]
                .as_array()
                .ok_or("待办列表格式无效")?
                .clone();
            if completed {
                items.retain(|v| v["status"] == "completed");
                items.sort_by(|a, b| {
                    a["completed_at"]
                        .as_f64()
                        .partial_cmp(&b["completed_at"].as_f64())
                        .unwrap_or(std::cmp::Ordering::Equal)
                });
            }
            Ok(json!(items))
        }
        "todo_image" => {
            let image = string(&args, 0)?;
            if !hex(image, 64) {
                return Err("无效图片 ID".into());
            }
            Ok(
                request(app, "GET", &format!("/todos/images/{image}"), Value::Null).await?
                    ["data_url"]
                    .clone(),
            )
        }
        "skin_asset" => {
            local(&window, "pet")?;
            let digest = string(&args, 0)?;
            if !hex(digest, 64) {
                return Err("无效皮肤资源 ID".into());
            }
            let prefetch = args.get(1).and_then(Value::as_bool).unwrap_or(false);
            let cache_only = args.get(2).and_then(Value::as_bool).unwrap_or(false);
            let scope = session.key.clone();
            let digest = digest.to_owned();
            let handle = app.clone();
            let hit_scope = scope.clone();
            let hit_digest = digest.clone();
            let hit = tauri::async_runtime::spawn_blocking(move || {
                handle
                    .state::<skin_cache::SkinCache>()
                    .read(&hit_scope, &hit_digest, prefetch)
            })
            .await
            .map_err(error)?;
            if let Some(hit) = hit {
                return Ok(if prefetch { Value::Null } else { json!(hit) });
            }
            if cache_only {
                return Err("本机没有该皮肤图片".into());
            }
            let data = request_for(
                app,
                Some(&session.generation),
                "GET",
                &format!("/skins/assets/{digest}"),
                Value::Null,
            )
            .await?;
            if !app
                .state::<Shared>()
                .lock()
                .unwrap()
                .session
                .as_ref()
                .is_some_and(|current| current.generation == session.generation)
            {
                return Err("桌宠连接已切换".into());
            }
            let handle = app.clone();
            tauri::async_runtime::spawn_blocking(move || {
                let url = data["data_url"].as_str().ok_or("无效皮肤资源响应")?;
                handle
                    .state::<skin_cache::SkinCache>()
                    .save(&scope, &digest, url)?;
                Ok(if prefetch { Value::Null } else { json!(url) })
            })
            .await
            .map_err(error)?
        }
        "add_todo" => Ok(todo(
            app,
            "add",
            json!({"text":args.first(),"options":args.get(1)}),
        )
        .await?["item"]
            .clone()),
        "update_todo" => Ok(todo(
            app,
            "update",
            json!({"todo_id":args.first(),"text":args.get(1),"options":args.get(2)}),
        )
        .await?["item"]
            .clone()),
        "done_todo" => todo(app, "complete", json!({"todo_id":args.first()})).await,
        "open_exploration_records" => open_records(app),
        "history" => send_event(
            app,
            json!({"type":"history","cursors":args.first(),"request_id":args.get(1)}),
        ),
        "exploration_tasks" => send_event(
            app,
            json!({"type":"exploration_tasks","task_id":args.first(),"request_id":args.get(1)}),
        ),
        "explore" => send_event(app, json!({"type":"explore","goal":args.first()})),
        "fit" => {
            let scale = number(&args, 0)?;
            let height = number(&args, 1)?;
            tauri::async_runtime::spawn_blocking(move || controller.fit(scale, height))
                .await
                .map_err(error)??;
            Ok(Value::Null)
        }
        #[cfg(windows)]
        "skin_bounds" => {
            let left = number(&args, 0)?;
            let right = number(&args, 1)?;
            let top = number(&args, 2)?;
            tauri::async_runtime::spawn_blocking(move || controller.skin_bounds(left, right, top))
                .await
                .map_err(error)??;
            Ok(Value::Null)
        }
        "region" => {
            let rects: Vec<windows::HitRect> =
                serde_json::from_value(args.first().ok_or("缺少窗口区域")?.clone())
                    .map_err(error)?;
            let scale = number(&args, 1)?;
            tauri::async_runtime::spawn_blocking(move || controller.region(rects, scale))
                .await
                .map_err(error)??;
            Ok(Value::Null)
        }
        "drag_begin" => {
            controller.drag_begin()?;
            Ok(Value::Null)
        }
        "drag_move" => {
            controller.drag_move(|event| send_event(app, event).map(|_| ()))?;
            Ok(Value::Null)
        }
        "drag_end" => {
            finish_pet_drag(app, &controller).await?;
            Ok(Value::Null)
        }
        "clicked" => send_event(app, json!({"type":"clicked"})),
        "screen_action" => send_event(app, json!({"type":"screen_action","action":args.first()})),
        "refresh_buttons" => send_event(app, json!({"type":"buttons_refresh"})),
        "click_button" => send_event(
            app,
            json!({"type":"button_click","plugin_id":args.first(),"button_id":args.get(1),"action_id":args.get(2)}),
        ),
        "copy_panel_content" => {
            session
                .native
                .copy_panel_content(string(&args, 0)?, string(&args, 1)?)
                .await?;
            Ok(Value::Null)
        }
        "exit_client" => {
            app.exit(0);
            Ok(Value::Null)
        }
        _ => Err("未知桌宠操作".into()),
    }
}

#[tauri::command]
fn page_result(
    window: WebviewWindow,
    id: String,
    result: Value,
    error: Option<String>,
) -> Result<(), String> {
    local(&window, window.label())?;
    let state = window.state::<Shared>();
    let mut state = state.lock().unwrap();
    if state
        .pending
        .get(&id)
        .is_some_and(|pending| pending.target == window.label())
    {
        let pending = state.pending.remove(&id).unwrap();
        let _ = pending.sender.send(match error {
            Some(e) => Err(e.chars().take(2000).collect()),
            None => Ok(result),
        });
    }
    Ok(())
}

#[tauri::command]
async fn page_open_external(window: WebviewWindow, value: String) -> Result<(), String> {
    local(&window, window.label())?;
    if value.len() > 8192 {
        return Err("链接过长".into());
    }
    let url = tauri::Url::parse(&value).map_err(error)?;
    if !matches!(url.scheme(), "http" | "https")
        || !url.username().is_empty()
        || url.password().is_some()
    {
        return Err("只允许 HTTP(S) 链接".into());
    }
    tauri::async_runtime::spawn_blocking(move || open::that_detached(value).map_err(error))
        .await
        .map_err(error)?
}

fn show_pet(app: &tauri::AppHandle) -> Result<(), String> {
    let controller = app
        .state::<Shared>()
        .lock()
        .unwrap()
        .pet
        .clone()
        .ok_or("桌宠窗口未就绪")?;
    controller.set_visible(true)
}

async fn finish_pet_drag(
    app: &tauri::AppHandle,
    controller: &PetWindowController,
) -> Result<(), String> {
    if let Some(end) = controller.drag_end()? {
        let generation = {
            let state = app.state::<Shared>();
            let mut state = state.lock().unwrap();
            let session = state.session.clone().ok_or("桌宠未连接")?;
            if !state
                .pet
                .as_ref()
                .is_some_and(|pet| std::ptr::eq(pet.as_ref(), controller))
            {
                return Err("桌宠窗口已切换".into());
            }
            state.settings["clients"][&session.key]["anchor"] =
                serde_json::to_value(end.anchor).map_err(error)?;
            session.generation
        };
        let saved = save_settings(app).await;
        if !app
            .state::<Shared>()
            .lock()
            .unwrap()
            .session
            .as_ref()
            .is_some_and(|s| s.generation == generation)
        {
            saved?;
            return Err("桌宠连接已变化，取消旧指令".into());
        }
        // Ending the gesture is independent of persisting the anchor.
        let sent = end.event.map(|event| send_event(app, event)).transpose();
        if let (Err(save), Err(send)) = (&saved, &sent) {
            return Err(format!("{save}；发送拖动结束事件失败：{send}"));
        }
        saved?;
        sent?;
    }
    Ok(())
}

async fn queue_pet_visibility(
    app: &tauri::AppHandle,
    session: &Session,
    visible: bool,
) -> Result<(String, oneshot::Receiver<Reply>), String> {
    let controller = app
        .state::<Shared>()
        .lock()
        .unwrap()
        .pet
        .clone()
        .ok_or("桌宠已关闭")?;
    if !visible {
        finish_pet_drag(app, &controller).await?;
    }
    controller.set_visible(visible)?;
    queue_page(
        app,
        &session.generation,
        "pet",
        json!({"type":"visibility","visible":visible}),
    )
}

async fn execute(app: &tauri::AppHandle, session: Session, nonce: &str, command: Value) -> Reply {
    {
        let state = app.state::<Shared>();
        let state = state.lock().unwrap();
        if !state
            .auth
            .as_ref()
            .is_some_and(|v| v.matches_nonce(nonce) && v.connected)
            || !state
                .session
                .as_ref()
                .is_some_and(|v| v.generation == session.generation)
        {
            return Err("连接已变化，取消旧指令".into());
        }
    }
    match command["type"].as_str().ok_or("缺少指令类型")? {
        "skin" => {
            // 传输层超时会先放行下一条指令，原生导入和写盘仍须按顺序完成。
            static SKIN_COMMANDS: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());
            let _guard = SKIN_COMMANDS.lock().await;
            let mut command = command;
            let scope = session.key.clone();
            if command["skin_assets"] != true && command["skin"]["id"] != "builtin" {
                page(
                    app,
                    &session.generation,
                    "pet",
                    json!({"type":"skin_loading","active":true}),
                )
                .await?;
                let handle = app.clone();
                let key = scope.clone();
                command = tauri::async_runtime::spawn_blocking(move || {
                    match handle
                        .state::<skin_cache::SkinCache>()
                        .import_inline(&key, &command["skin"])
                    {
                        Ok(resources) => {
                            command["skin"]["resources"] = resources;
                            command["skin_assets"] = json!(true);
                            command["cache_only"] = json!(true);
                        }
                        Err(err) => report(format!("无法缓存整套皮肤：{err}")),
                    }
                    command
                })
                .await
                .map_err(error)?;
            }
            let keep = command["skin_assets"] == true || command["skin"]["id"] == "builtin";
            let manifest = keep.then(|| command["skin"].clone());
            let result = page(app, &session.generation, "pet", command).await?;
            if let Some(manifest) = manifest {
                let handle = app.clone();
                tauri::async_runtime::spawn_blocking(move || {
                    if let Err(err) = handle
                        .state::<skin_cache::SkinCache>()
                        .remember(&scope, &manifest)
                    {
                        report(format!("无法保存当前皮肤：{err}"));
                    }
                })
                .await
                .map_err(error)?;
            }
            Ok(result)
        }
        "capture_screen" | "sample_screen" | "applications" => {
            session.native.execute(&command).await
        }
        "show" | "hide" => {
            let (request, receiver) =
                queue_pet_visibility(app, &session, command["type"] == "show").await?;
            wait_reply(app, request, receiver, 15).await
        }
        "exploration_tasks"
            if command["request_id"]
                .as_str()
                .is_some_and(|id| id.starts_with("records:")) =>
        {
            if app.get_webview_window("records").is_some() {
                page(app, &session.generation, "records", command).await
            } else {
                Ok(json!({}))
            }
        }
        "history" | "skin_loading" | "animation" | "reply" | "notice" | "thinking_caption"
        | "thinking" | "idle" | "failed" | "accepted" | "buttons" | "button_result"
        | "screen_state" | "exploration_state" | "exploration_result" | "exploration_tasks"
        | "todo_refresh" => page(app, &session.generation, "pet", command).await,
        _ => Err("不支持的服务器指令".into()),
    }
}

struct JsonByteBudget {
    remaining: usize,
}

impl std::io::Write for JsonByteBudget {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        if buf.len() > self.remaining {
            self.remaining = 0;
            return Err(std::io::Error::other("json byte budget exceeded"));
        }
        self.remaining -= buf.len();
        Ok(buf.len())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

fn exceeds_json_limit(value: &Value, limit: usize) -> bool {
    let mut budget = JsonByteBudget { remaining: limit };
    serde_json::to_writer(&mut budget, value).is_err()
}

#[tauri::command]
async fn transport_message(window: WebviewWindow, nonce: String, mut payload: Value) -> Reply {
    let auth = authenticated_window(&window, &nonce)?;
    if exceeds_json_limit(&payload, 65 * 1024 * 1024) {
        return Err("传输消息过大".into());
    }
    let app = window.app_handle();
    match payload["type"].as_str().ok_or("消息缺少类型")? {
        #[cfg(windows)]
        "token_required" => {
            let auth_page = tauri::Url::parse(&(auth.server.clone() + "/auth")).map_err(error)?;
            let current = window.url().map_err(error)?;
            if current.origin() != auth_page.origin() || current.path() != auth_page.path() {
                return Err("仅 WebUI 登录页可验证凭据".into());
            }
            if let Some(credentials) = &auth.credentials {
                let token = credentials.webui.lock().unwrap().begin_verification(&nonce);
                if let Some(token) = token {
                    window
                        .eval(token_delivery_script(&auth_page, &nonce, &token))
                        .map_err(error)?;
                    return Ok(json!(true));
                }
            }
            return Ok(json!(false));
        }
        #[cfg(windows)]
        "token_verified" => {
            if let Some(credentials) = &auth.credentials {
                let requires_custom_token =
                    payload["requires_custom_token"].as_bool() == Some(true);
                credentials
                    .webui
                    .lock()
                    .unwrap()
                    .record_verified(&nonce, requires_custom_token);
            }
        }
        #[cfg(windows)]
        "token_invalid" => {
            fail_token_discovery(
                &window,
                &auth.label,
                "WebUI 密码无效或已更改，请在连接页重新填写",
            );
        }
        "ready" => {
            let state = app.state::<Shared>();
            let mut state = state.lock().unwrap();
            let current = state
                .auth
                .as_mut()
                .filter(|current| current.label == auth.label)
                .ok_or("登录已切换")?;
            current.connected = false;
            #[cfg(windows)]
            if let Some(credentials) = &current.credentials {
                let attempt = credentials.webui.lock().unwrap();
                return Ok(
                    json!({"tryToken":attempt.can_deliver(),"forceToken":!attempt.allows_authenticated()}),
                );
            }
            return Ok(json!({"tryToken":false,"forceToken":false}));
        }
        "authenticated" => {
            #[cfg(windows)]
            if auth.credentials.as_ref().is_some_and(|credentials| {
                !credentials.webui.lock().unwrap().allows_authenticated()
            }) {
                const REASON: &str = "输入的 WebUI 密码尚未验证，请在连接页重新填写";
                fail_token_discovery(&window, &auth.label, REASON);
                return Err(REASON.into());
            }
            let bots = match payload["bots"].take() {
                Value::Array(bots) => bots,
                _ => return Err("机器人列表无效".into()),
            };
            if bots.len() > 1000
                || bots.iter().any(|bot| {
                    !bot["bot_id"].as_str().is_some_and(|v| hex(v, 32))
                        || !bot["name"].as_str().is_some_and(|v| v.len() <= 800)
                })
            {
                return Err("机器人列表无效".into());
            }
            #[cfg(windows)]
            if let Some(credentials) = auth.credentials.clone() {
                let basic = {
                    let mut attempt = credentials.basic.lock().unwrap();
                    if !attempt.attempted.is_empty() && !attempt.rejected {
                        attempt.value.take()
                    } else {
                        None
                    }
                };
                let token = {
                    let mut attempt = credentials.webui.lock().unwrap();
                    if attempt.verified {
                        attempt.value.take()
                    } else {
                        None
                    }
                };
                if basic.is_some() || token.is_some() {
                    let candidates: Vec<_> = [
                        basic.is_some().then_some("Nginx"),
                        token.is_some().then_some("WebUI"),
                    ]
                    .into_iter()
                    .flatten()
                    .collect();
                    let saved = tauri::async_runtime::spawn_blocking(move || {
                        let mut failures = vec![];
                        let Some(store) = &credentials.store else {
                            return failures;
                        };
                        if let Some(basic) = basic {
                            if let Err(e) = store.save("nginx", &basic) {
                                report(format!("无法加密保存 Nginx 凭据：{e}"));
                                failures.push("Nginx");
                            }
                        }
                        if let Some(token) = token {
                            if let Err(e) = store.save("webui", &token) {
                                report(format!("无法加密保存 WebUI 凭据：{e}"));
                                failures.push("WebUI");
                            }
                        }
                        failures
                    })
                    .await;
                    let failures = saved.unwrap_or_else(|e| {
                        report(format!("无法加密保存登录凭据：{e}"));
                        candidates
                    });
                    let state = app.state::<Shared>();
                    let mut state = state.lock().unwrap();
                    let current = state
                        .auth
                        .as_mut()
                        .filter(|current| current.label == auth.label)
                        .ok_or("登录已切换")?;
                    current.credential_save_failures.extend(failures);
                }
            }
            let session_page =
                tauri::Url::parse(&(auth.server.clone() + "/api/host/desktop-pet/session"))
                    .map_err(error)?;
            if window.url().map_err(error)?.path() != session_page.path() {
                // 认证后卸载完整 WebUI，仅保留同源轻量文档承载浏览器认证的 HTTP/WSS。
                window.navigate(session_page).map_err(error)?;
                return Ok(Value::Null);
            }
            let options = {
                let state = app.state::<Shared>();
                let mut state = state.lock().unwrap();
                let current = state
                    .auth
                    .as_mut()
                    .filter(|current| current.label == auth.label)
                    .ok_or("登录已切换")?;
                current.bots.clone_from(&bots);
                let failures = std::mem::take(&mut current.credential_save_failures);
                if let Some(sender) = state.discovery.take() {
                    let _ = sender.send(Ok(json!({"bots":bots,"credentialSaveFailures":failures})));
                }
                state
                    .session
                    .as_ref()
                    .filter(|s| s.frontend_ready)
                    .map(|s| s.options.clone())
            };
            window.hide().map_err(error)?;
            if let Some(options) = options {
                transport_eval(app, "start", json!([options]))?;
            }
        }
        "auth_required" => {
            app.state::<Shared>()
                .lock()
                .unwrap()
                .auth
                .as_mut()
                .filter(|current| current.label == auth.label)
                .ok_or("登录已切换")?
                .connected = false;
            window.show().map_err(error)?;
            // 重新打开同一个登录页，沿用认证缓存；不清 Cookie，也不把密码转交主进程。
            let url = tauri::Url::parse(&(auth.server + "/auth")).map_err(error)?;
            if window.url().map_err(error)?.path() != url.path() {
                window.navigate(url).map_err(error)?;
            }
        }
        "state" => {
            let connected = payload["connected"].as_bool().ok_or("状态无效")?;
            let generation = {
                let state = app.state::<Shared>();
                let mut state = state.lock().unwrap();
                state
                    .auth
                    .as_mut()
                    .filter(|current| current.label == auth.label)
                    .ok_or("登录已切换")?
                    .connected = connected;
                state
                    .session
                    .as_ref()
                    .filter(|session| session.frontend_ready)
                    .map(|session| session.generation.clone())
            };
            if let Some(generation) = generation {
                let handle = app.clone();
                let text = payload["text"].take();
                tauri::async_runtime::spawn(async move {
                    let _ = page(
                        &handle,
                        &generation,
                        "pet",
                        json!({"type":"connection","connected":connected,"text":text}),
                    )
                    .await;
                });
            }
        }
        "response" => {
            let request = payload["id"].as_str().ok_or("缺少请求 ID")?;
            let state = app.state::<Shared>();
            let mut state = state.lock().unwrap();
            if state
                .pending
                .get(request)
                .is_some_and(|pending| pending.target == auth.label)
            {
                let pending = state.pending.remove(request).unwrap();
                let result = if payload["ok"] == true {
                    Ok(payload["data"].take())
                } else {
                    Err(payload["error"]
                        .as_str()
                        .unwrap_or("远端请求失败")
                        .chars()
                        .take(2000)
                        .collect())
                };
                let _ = pending.sender.send(result);
            }
        }
        "command" => {
            let session = app
                .state::<Shared>()
                .lock()
                .unwrap()
                .session
                .clone()
                .ok_or("桌宠已断开")?;
            let request = payload["id"]
                .as_str()
                .filter(|v| v.len() <= 128)
                .ok_or("指令 ID 无效")?
                .to_string();
            let command = payload["command"].take();
            let handle = app.clone();
            tauri::async_runtime::spawn(async move {
                let generation = session.generation.clone();
                let result = execute(&handle, session, &nonce, command).await;
                let current = handle
                    .state::<Shared>()
                    .lock()
                    .unwrap()
                    .auth
                    .as_ref()
                    .is_some_and(|v| v.matches_nonce(&nonce));
                let session_current = handle
                    .state::<Shared>()
                    .lock()
                    .unwrap()
                    .session
                    .as_ref()
                    .is_some_and(|v| v.generation == generation);
                if current && session_current {
                    let args = match result {
                        Ok(value) => json!([request, value, null]),
                        Err(e) => json!([request, null, e]),
                    };
                    if let Err(e) = transport_eval(&handle, "commandResult", args) {
                        report(e);
                    }
                }
            });
        }
        _ => return Err("未知传输消息".into()),
    }
    Ok(Value::Null)
}

fn change_connection(app: &tauri::AppHandle) -> Result<(), String> {
    {
        let state = app.state::<Shared>();
        let mut state = state.lock().unwrap();
        if state.busy {
            return Err("桌宠正在连接，请稍后再切换".into());
        }
        state.busy = true;
    }
    let _change = ConnectionChange(app.clone());
    let _ = transport_eval(app, "stop", json!([]));
    {
        let state = app.state::<Shared>();
        let mut state = state.lock().unwrap();
        state.session = None;
        state.pending.clear();
        if let Some(controller) = state.pet.take() {
            controller.stop();
        }
        if let Some(controller) = state.records.take() {
            controller.end();
        }
        if let Some(auth) = state.auth.as_mut() {
            auth.connected = false;
        }
    }
    for role in ["pet", "records"] {
        if let Some(window) = app.get_webview_window(role) {
            window.destroy().map_err(error)?;
        }
    }
    show_login(app)
}

fn main() {
    // 原生 Wayland 不支持桌宠依赖的全局定位，Linux 使用 X11/XWayland。
    #[cfg(target_os = "linux")]
    std::env::set_var("GDK_BACKEND", "x11");
    tauri::Builder::default()
        .invoke_handler(tauri::generate_handler![
            login_call,
            pet_call,
            page_result,
            page_open_external,
            #[cfg(windows)]
            preferences::preferences_call,
            transport_message
        ])
        .setup(|app| {
            let directory = match std::env::var_os("MAIBOT_PET_DATA_DIR") {
                Some(path) => PathBuf::from(path),
                None => app.path().app_data_dir()?,
            };
            std::fs::create_dir_all(&directory)?;
            app.manage(skin_cache::SkinCache::new(directory.join("skin-cache")));
            let settings = match std::fs::read(directory.join("settings.json")) {
                Ok(bytes) => {
                    let data: Value = serde_json::from_slice(&bytes)?;
                    if !data["clients"].is_object() {
                        return Err("桌宠设置格式无效".into());
                    }
                    data
                }
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                    json!({"server":"","botId":"","botName":"","clients":{}})
                }
                Err(e) => return Err(e.into()),
            };
            app.manage(Mutex::new(State {
                busy: false,
                settings,
                directory,
                auth: None,
                discovery: None,
                session: None,
                pet: None,
                records: None,
                pending: HashMap::new(),
            }));
            show_login(app.handle()).map_err(std::io::Error::other)?;
            use tauri::menu::{Menu, MenuItem};
            let show = MenuItem::with_id(app, "show", "显示桌宠", true, None::<&str>)?;
            let change =
                MenuItem::with_id(app, "change", "更换连接 / 屏幕授权", true, None::<&str>)?;
            let auth = MenuItem::with_id(app, "auth", "打开 WebUI 登录", true, None::<&str>)?;
            let quit = MenuItem::with_id(app, "quit", "退出", true, None::<&str>)?;
            #[cfg(windows)]
            let menu = {
                let (settings, game_mode) = preferences::install(app)?;
                Menu::with_items(app, &[&show, &settings, &game_mode, &change, &auth, &quit])?
            };
            #[cfg(not(windows))]
            let menu = Menu::with_items(app, &[&show, &change, &auth, &quit])?;
            tauri::tray::TrayIconBuilder::new()
                .icon(app.default_window_icon().unwrap().clone())
                .menu(&menu)
                .tooltip("MaiBot 桌宠")
                .on_menu_event(|app, event| {
                    let result = match event.id.as_ref() {
                        #[cfg(windows)]
                        action @ ("settings" | "gameMode") => {
                            preferences::dispatch(app.clone(), action.to_owned());
                            Ok(())
                        }
                        "change" => change_connection(app),
                        "quit" => {
                            app.exit(0);
                            Ok(())
                        }
                        "auth" => {
                            let label = app
                                .state::<Shared>()
                                .lock()
                                .unwrap()
                                .auth
                                .as_ref()
                                .map(|v| v.label.clone());
                            if let Some(window) = label.and_then(|v| app.get_webview_window(&v)) {
                                window.show().map_err(error)
                            } else {
                                show_login(app)
                            }
                        }
                        _ => {
                            if app.get_webview_window("pet").is_some() {
                                let session = app
                                    .state::<Shared>()
                                    .lock()
                                    .unwrap()
                                    .session
                                    .clone()
                                    .filter(|s| s.frontend_ready);
                                if let Some(session) = session {
                                    let handle = app.clone();
                                    tauri::async_runtime::spawn(async move {
                                        let result: Result<(), String> = async {
                                            #[cfg(windows)]
                                            let guard = preferences::CHANGES.lock().await;
                                            let (request, receiver) =
                                                queue_pet_visibility(&handle, &session, true).await?;
                                            #[cfg(windows)]
                                            drop(guard);
                                            wait_reply(&handle, request, receiver, 15).await?;
                                            Ok(())
                                        }
                                        .await;
                                        if let Err(e) = result {
                                            report(e);
                                        }
                                    });
                                    Ok(())
                                } else {
                                    show_pet(app)
                                }
                            } else {
                                show_login(app)
                            }
                        }
                    };
                    if let Err(e) = result {
                        report(e);
                    }
                })
                .build(app)?;
            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("无法启动 MaiBot 桌宠");
}

#[cfg(test)]
mod tests {
    use super::*;

    fn connected_state() -> State {
        State {
            busy: false,
            settings: Value::Null,
            directory: PathBuf::new(),
            auth: Some(Auth {
                label: "auth-current".into(),
                server: "https://example.test/webui".into(),
                nonce: "auth-nonce".into(),
                bots: vec![],
                connected: true,
                credential_save_failures: vec![],
                #[cfg(windows)]
                credentials: None,
            }),
            discovery: None,
            session: Some(Session {
                generation: "current-generation".into(),
                key: "current-key".into(),
                options: Value::Null,
                native: Arc::new(native::NativeCapabilities::new(false)),
                frontend_ready: true,
            }),
            pet: None,
            records: None,
            pending: HashMap::new(),
        }
    }

    #[test]
    #[cfg(windows)]
    fn token_rejection_only_takes_its_own_discovery() {
        let mut state = connected_state();
        let (sender, mut receiver) = oneshot::channel();
        state.discovery = Some(sender);

        assert!(state.take_discovery_for("auth-previous").is_none());
        assert!(matches!(
            receiver.try_recv(),
            Err(oneshot::error::TryRecvError::Empty)
        ));
        state
            .take_discovery_for("auth-current")
            .unwrap()
            .send(Err("rejected".into()))
            .unwrap();
        assert_eq!(receiver.try_recv().unwrap(), Err("rejected".into()));
        assert!(state.discovery.is_none());
    }

    #[test]
    #[cfg(windows)]
    fn explicit_webui_password_requires_verification_from_its_document() {
        for requires_custom_token in [false, true] {
            let mut attempt = TokenAttempt {
                value: Some("test-password".into()),
                explicit: true,
                requested_by: None,
                verified: false,
            };
            assert!(!attempt.allows_authenticated());
            assert!(attempt.can_deliver());
            attempt.record_verified("login-document", requires_custom_token);
            assert!(!attempt.allows_authenticated());

            assert!(attempt.begin_verification("login-document").is_some());
            assert!(!attempt.can_deliver());
            attempt.record_verified("redirected-document", requires_custom_token);
            assert!(!attempt.allows_authenticated());
            assert_eq!(attempt.value.as_deref(), Some("test-password"));
            attempt.record_verified("login-document", requires_custom_token);
            assert!(attempt.allows_authenticated());
            assert!(!attempt.can_deliver());

            assert_eq!(
                attempt.value.take().as_deref(),
                (!requires_custom_token).then_some("test-password")
            );
            attempt.record_verified("reconnected-document", requires_custom_token);
            assert!(attempt.allows_authenticated());
        }
    }

    #[test]
    #[cfg(windows)]
    fn no_explicit_webui_password_still_allows_cookie_authentication() {
        for value in [None, Some("remembered-password".into())] {
            let attempt = TokenAttempt {
                value,
                explicit: false,
                requested_by: None,
                verified: false,
            };
            assert!(attempt.allows_authenticated());
        }
    }

    #[test]
    fn stale_generation_does_not_register_a_remote_request() {
        let mut state = connected_state();
        let (stale, _) = oneshot::channel();
        assert!(state
            .register_request(Some("previous-generation"), "old".into(), stale)
            .is_err());
        assert!(state.pending.is_empty());

        let (current, _) = oneshot::channel();
        let auth = state
            .register_request(Some("current-generation"), "new".into(), current)
            .unwrap();
        assert_eq!(auth.label, "auth-current");
        assert_eq!(state.pending["new"].target, auth.label);
    }

    #[test]
    #[cfg(windows)]
    fn token_delivery_is_guarded_by_the_exact_document_and_auth_page() {
        let mut state = connected_state();
        let auth = state.auth.take().unwrap();
        let auth_page = tauri::Url::parse(&format!("{}/auth", auth.server)).unwrap();
        let nonce = "auth-nonce:0123456789abcdef0123456789abcdef";
        assert!(auth.matches_nonce(nonce));
        assert!(!auth.matches_nonce("auth-nonce"));
        assert!(!auth.matches_nonce("auth-nonce:invalid-document-id"));
        assert!(!auth.matches_nonce("other-nonce:0123456789abcdef0123456789abcdef"));

        let script = token_delivery_script(&auth_page, nonce, "test-token");
        let call = script
            .find(r#"transport.verifyToken("test-token")"#)
            .unwrap();
        let guard = &script[..call];
        assert!(guard.contains("window === window.top"));
        assert!(guard.contains(r#"window.origin === "https://example.test""#));
        assert!(guard.contains(r#"window.location.origin === "https://example.test""#));
        assert!(guard.contains(r#"window.location.pathname === "/webui/auth""#));
        assert!(guard.contains(&format!(
            "window.__petTransportDocumentNonce === {}",
            json!(nonce)
        )));
        assert!(guard.contains(&format!("transport?.nonce === {}", json!(nonce))));
    }

    #[test]
    fn exceeds_json_limit_matches_serialized_length_without_allocation() {
        let value = json!({
            "type": "command",
            "text": "hello \"world\" \n 测试",
            "items": [1, 2, true, null, {"nested": "abc"}]
        });
        let exact = value.to_string().len();
        assert!(!exceeds_json_limit(&value, exact));
        assert!(exceeds_json_limit(&value, exact - 1));
    }
}
