use super::{
    matcher::{Event, Matcher},
    Bindings, RecordingCandidate,
};
use std::{
    cell::RefCell,
    collections::HashSet,
    mem::size_of,
    rc::Rc,
    sync::{Arc, Mutex},
};
use win32::{
    core::{w, Error},
    Win32::{
        Foundation::{HWND, LPARAM, LRESULT, WPARAM},
        System::Threading::GetCurrentThreadId,
        UI::{
            Input::{
                KeyboardAndMouse::{GetKeyNameTextW, MapVirtualKeyW, MAPVK_VK_TO_VSC_EX},
                *,
            },
            Shell::{DefSubclassProc, RemoveWindowSubclass, SetWindowSubclass},
            WindowsAndMessaging::*,
        },
    },
};

pub fn key_label(code: u16) -> String {
    let mut text = [0; 128];
    // Bit 24 of the key-name lParam is the E0 flag, immediately above the scan code.
    let n = unsafe { GetKeyNameTextW(i32::from(code) << 16, &mut text) };
    if n > 0 {
        String::from_utf16_lossy(&text[..n as usize])
    } else {
        format!("Scan {code:#05x}")
    }
}

struct Keyboard {
    matcher: Matcher,
    devices: HashSet<(usize, u16)>,
    original_flags: RAWINPUTDEVICE_FLAGS,
    hwnd: usize,
    active: bool,
}

impl Keyboard {
    fn set_active(&mut self, active: bool) -> Result<(), String> {
        if active == self.active {
            return Ok(());
        }
        let mut registration = keyboard_registration()?;
        let flags = |enabled| {
            if enabled {
                self.original_flags | RIDEV_INPUTSINK
            } else {
                self.original_flags
            }
        };
        // Never replace a registration subsequently changed by the host.
        if registration.hwndTarget.0 as usize != self.hwnd
            || registration.dwFlags | RIDEV_DEVNOTIFY != flags(self.active)
        {
            return Err("桌宠键盘注册已被更改".into());
        }
        registration.dwFlags = flags(active);
        unsafe { RegisterRawInputDevices(&[registration], size_of::<RAWINPUTDEVICE>() as u32) }
            .map_err(|e| format!("更新后台快捷键注册失败：{e}"))?;
        self.active = active;
        self.devices.clear();
        self.matcher.clear_pressed();
        Ok(())
    }
}

type Shared = Arc<Mutex<Result<Keyboard, String>>>;

// This data (including the HWND) never leaves its owner thread. The subclass
// carries no borrowed Rust pointers across the Win32 boundary.
struct Listener {
    state: Shared,
    hwnd: HWND,
    stop_message: u32,
    action: Box<dyn Fn(&'static str)>,
    candidate: Box<dyn Fn(RecordingCandidate)>,
}
thread_local! { static LISTENER: RefCell<Option<Rc<Listener>>> = const { RefCell::new(None) }; }

pub struct ShortcutService {
    state: Shared,
    // An opaque destination for SendNotifyMessageW, never dereferenced.
    hwnd: usize,
    stop_message: u32,
}

fn keyboard_registration() -> Result<RAWINPUTDEVICE, String> {
    let mut count = 0;
    let size = size_of::<RAWINPUTDEVICE>() as u32;
    if unsafe { GetRegisteredRawInputDevices(None, &mut count, size) } == u32::MAX {
        return Err(format!(
            "Read Raw Input registrations: {}",
            Error::from_thread()
        ));
    }
    let mut entries = vec![RAWINPUTDEVICE::default(); count as usize];
    if count > 0 {
        let read =
            unsafe { GetRegisteredRawInputDevices(Some(entries.as_mut_ptr()), &mut count, size) };
        if read == u32::MAX {
            return Err(format!(
                "Read Raw Input registrations: {}",
                Error::from_thread()
            ));
        }
        entries.truncate(read as usize);
    }
    entries
        .into_iter()
        .find(|d| d.usUsagePage == 1 && d.usUsage == 6 && !d.hwndTarget.is_invalid())
        .ok_or_else(|| {
            "Tao has no registered keyboard target; start shortcuts after event loop initialization"
                .into()
        })
}

impl ShortcutService {
    pub fn start(
        bindings: Bindings,
        on_action: impl Fn(&'static str) + Send + Sync + 'static,
        on_candidate: impl Fn(RecordingCandidate) + Send + Sync + 'static,
    ) -> Result<Self, String> {
        let matcher = Matcher::new(bindings)?;
        let mut previous = keyboard_registration()?;
        // Tao 0.37 registers keyboards with DEVNOTIFY. Windows can omit this
        // flag on readback; preserve hotplug notifications on start and stop.
        previous.dwFlags |= RIDEV_DEVNOTIFY;
        let hwnd = previous.hwndTarget;
        if unsafe { GetWindowThreadProcessId(hwnd, None) != GetCurrentThreadId() } {
            return Err("Start global shortcuts on the Tao UI thread".into());
        }
        if LISTENER.with_borrow(|s| s.is_some()) {
            return Err("Global shortcuts already started".into());
        }
        let stop_message = unsafe { RegisterWindowMessageW(w!("MaiBot.DesktopPet.StopShortcuts")) };
        if stop_message == 0 {
            return Err(format!(
                "Register shortcut shutdown message: {}",
                Error::from_thread()
            ));
        }
        let mut keyboard = Keyboard {
            matcher,
            devices: HashSet::new(),
            original_flags: previous.dwFlags,
            hwnd: hwnd.0 as usize,
            active: false,
        };
        if !unsafe { SetWindowSubclass(hwnd, Some(observe), stop_message as usize, 0) }.as_bool() {
            return Err("Cannot observe the Tao keyboard window".into());
        }
        if let Err(e) = keyboard.set_active(keyboard.matcher.has_bindings()) {
            unsafe { RemoveWindowSubclass(hwnd, Some(observe), stop_message as usize) }
                .ok()
                .map_err(|rollback| {
                    format!("Register background keyboard: {e}; remove observer: {rollback}")
                })?;
            return Err(format!("Register background keyboard: {e}"));
        }
        let state = Arc::new(Mutex::new(Ok(keyboard)));
        let listener = Rc::new(Listener {
            state: state.clone(),
            hwnd,
            stop_message,
            action: Box::new(on_action),
            candidate: Box::new(on_candidate),
        });
        LISTENER.with_borrow_mut(|s| *s = Some(listener));
        Ok(Self {
            state,
            hwnd: hwnd.0 as usize,
            stop_message,
        })
    }

    fn update(&self, f: impl FnOnce(&mut Keyboard) -> Result<(), String>) -> Result<(), String> {
        let mut state = self.state.lock().expect("shortcut matcher poisoned");
        f(state.as_mut().map_err(|e| e.clone())?)
    }
    pub fn rebind(&self, bindings: Bindings) -> Result<(), String> {
        self.update(|keyboard| {
            super::validate_bindings(&bindings)?;
            keyboard.set_active(bindings.values().any(|keys| !keys.is_empty()))?;
            keyboard.matcher.rebind(bindings)
        })
    }
    pub fn set_panel_open(&self, open: bool) -> Result<(), String> {
        self.update(|keyboard| {
            keyboard.matcher.set_panel_open(open);
            Ok(())
        })
    }
    pub fn begin_recording(&self) -> Result<(), String> {
        self.update(|keyboard| {
            keyboard.set_active(true)?;
            keyboard.matcher.begin_recording();
            Ok(())
        })
    }
    pub fn cancel_recording(&self) -> Result<(), String> {
        self.update(|keyboard| {
            keyboard.set_active(keyboard.matcher.has_bindings())?;
            keyboard.matcher.cancel_recording();
            Ok(())
        })
    }
}

impl Drop for ShortcutService {
    fn drop(&mut self) {
        let mut state = self.state.lock().expect("shortcut matcher poisoned");
        if let Ok(keyboard) = state.as_mut() {
            if let Err(error) = keyboard.set_active(false) {
                eprintln!("Restore Tao keyboard registration: {error}");
            }
        }
        *state = Err("Global shortcuts stopped".into());
        drop(state);
        let token = Arc::as_ptr(&self.state) as usize;
        if let Err(e) = unsafe {
            SendNotifyMessageW(
                HWND(self.hwnd as _),
                self.stop_message,
                WPARAM(token),
                LPARAM(0),
            )
        } {
            // The UI window may already have processed WM_NCDESTROY.
            if unsafe { IsWindow(Some(HWND(self.hwnd as _))) }.as_bool() {
                eprintln!("Stop global shortcuts: {e}");
            }
        }
    }
}

impl Listener {
    fn detach(&self) {
        LISTENER.with_borrow_mut(|s| s.take());
        unsafe {
            if !RemoveWindowSubclass(self.hwnd, Some(observe), self.stop_message as usize).as_bool()
            {
                eprintln!("Cannot remove Tao keyboard observer");
            }
        }
        *self.state.lock().expect("shortcut matcher poisoned") =
            Err("Global shortcut window closed".into());
    }

    fn raw_input(&self, lp: LPARAM) -> Option<Event> {
        let mut state = self.state.lock().expect("shortcut matcher poisoned");
        let keyboard = state.as_mut().ok()?;
        if !keyboard.active {
            return None;
        }
        let event = Self::process_key(keyboard, lp)?;
        if matches!(event, Event::Candidate(_)) && !keyboard.matcher.has_bindings() {
            if let Err(error) = keyboard.set_active(false) {
                eprintln!("{error}");
                return Some(Event::Candidate(Err("结束后台按键录制失败，请取消录制")));
            }
        }
        Some(event)
    }

    fn process_key(keyboard: &mut Keyboard, lp: LPARAM) -> Option<Event> {
        let m = &mut keyboard.matcher;
        let devices = &mut keyboard.devices;
        let (device, key, down) = match read_key(lp) {
            Ok(edge) => edge?,
            Err(error) => {
                eprintln!("{error}");
                devices.clear();
                return m.input_failed();
            }
        };
        if down {
            if !devices.insert((device, key)) {
                return None;
            }
        } else if !devices.remove(&(device, key)) || devices.iter().any(|&(_, k)| k == key) {
            return None;
        }
        m.input(key, down)
    }
    fn remove_device(&self, device: usize) {
        let mut state = self.state.lock().expect("shortcut matcher poisoned");
        let Ok(keyboard) = state.as_mut() else { return };
        let devices = &mut keyboard.devices;
        let mut lost = Vec::new();
        devices.retain(|&(d, k)| {
            if d == device {
                lost.push(k);
            }
            d != device
        });
        lost.retain(|key| !devices.iter().any(|&(_, k)| k == *key));
        keyboard.matcher.forget_keys(&lost);
    }
    fn deliver(&self, event: Event) {
        match event {
            Event::Action(id) => (self.action)(id),
            Event::Candidate(result) => {
                let (keys, error) = match result {
                    Ok(keys) => (keys, None),
                    Err(e) => (vec![], Some(e.to_owned())),
                };
                let labels = keys.iter().copied().map(key_label).collect();
                (self.candidate)(RecordingCandidate {
                    keys,
                    labels,
                    error,
                });
            }
        }
    }
}

unsafe extern "system" fn observe(
    hwnd: HWND,
    msg: u32,
    wp: WPARAM,
    lp: LPARAM,
    id: usize,
    _: usize,
) -> LRESULT {
    if matches!(msg, WM_INPUT | WM_INPUT_DEVICE_CHANGE | WM_NCDESTROY) || msg as usize == id {
        if let Some(listener) = LISTENER.with_borrow(Clone::clone) {
            match msg {
                WM_INPUT => {
                    if let Some(event) = listener.raw_input(lp) {
                        listener.deliver(event);
                    }
                }
                WM_INPUT_DEVICE_CHANGE if wp.0 == GIDC_REMOVAL as usize => {
                    listener.remove_device(lp.0 as usize)
                }
                WM_NCDESTROY => listener.detach(),
                m if m == listener.stop_message
                    && wp.0 == Arc::as_ptr(&listener.state) as usize =>
                {
                    listener.detach()
                }
                _ => (),
            }
        }
    }
    // Including foreground WM_INPUT: Tao must still receive the original packet.
    DefSubclassProc(hwnd, msg, wp, lp)
}

fn read_key(lp: LPARAM) -> Result<Option<(usize, u16, bool)>, String> {
    let handle = HRAWINPUT(lp.0 as _);
    let header_size = size_of::<RAWINPUTHEADER>() as u32;
    let mut size = header_size;
    let mut header = RAWINPUTHEADER::default();
    let copied = unsafe {
        GetRawInputData(
            handle,
            RID_HEADER,
            Some((&raw mut header).cast()),
            &mut size,
            header_size,
        )
    };
    if copied != header_size {
        return Err(format!("Read Raw Input header: {}", Error::from_thread()));
    }
    if header.dwType != RIM_TYPEKEYBOARD.0 {
        return Ok(None);
    }
    let mut raw = RAWINPUT::default();
    size = size_of::<RAWINPUT>() as u32;
    let copied = unsafe {
        GetRawInputData(
            handle,
            RID_INPUT,
            Some((&raw mut raw).cast()),
            &mut size,
            header_size,
        )
    };
    if copied == u32::MAX || copied < header_size + size_of::<RAWKEYBOARD>() as u32 {
        return Err(format!("Read Raw Input keyboard: {}", Error::from_thread()));
    }
    Ok(decode(unsafe { raw.data.keyboard })
        .map(|(key, down)| (header.hDevice.0 as usize, key, down)))
}

fn decode(raw: RAWKEYBOARD) -> Option<(u16, bool)> {
    let flags = u32::from(raw.Flags);
    if raw.VKey >= 0xff || raw.MakeCode >= 0xff || flags & RI_KEY_E1 != 0 {
        return None;
    }
    let (base, extended) = if raw.MakeCode != 0 {
        (raw.MakeCode, flags & RI_KEY_E0 != 0)
    } else {
        let scan = unsafe { MapVirtualKeyW(u32::from(raw.VKey), MAPVK_VK_TO_VSC_EX) };
        if scan >> 8 == 0xe1 {
            return None;
        }
        (
            (scan & 0xff) as u16,
            scan >> 8 == 0xe0 || flags & RI_KEY_E0 != 0,
        )
    };
    if matches!(base, 0 | 0xff) || (extended && matches!(base, 0x2a | 0x36)) {
        return None;
    }
    Some((
        base | if extended { 0x100 } else { 0 },
        flags & RI_KEY_BREAK == 0,
    ))
}

#[cfg(test)]
#[path = "windows_tests.rs"]
mod tests;
