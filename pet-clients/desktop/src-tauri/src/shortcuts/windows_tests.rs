use super::*;
use std::{
    process::Command,
    sync::atomic::{AtomicUsize, Ordering},
    time::{Duration, Instant},
};
use win32::Win32::UI::Input::KeyboardAndMouse::{
    SendInput, INPUT, INPUT_0, INPUT_KEYBOARD, KEYBDINPUT, KEYEVENTF_KEYUP, VK_F23,
};

#[test]
fn physical_edges_preserve_e0_and_ignore_fake_prefixes() {
    let key = |make, flags| {
        decode(RAWKEYBOARD {
            MakeCode: make,
            Flags: flags,
            ..Default::default()
        })
    };
    assert_eq!(key(0x1d, 0), Some((0x1d, true)));
    assert_eq!(key(0x1d, 3), Some((0x11d, false)));
    for (make, flags) in [(0xff, 0), (0x1d, 4), (0x2a, 2)] {
        assert_eq!(key(make, flags), None);
    }
}

// An interactive smoke, never run by ordinary cargo test. A separate foreground
// process receives an F23 pair; the background process has a Tao-style keyboard
// registration. No input is generated unless our test window owns the foreground.
#[test]
#[ignore = "requires an unlocked interactive Windows desktop"]
fn foreground_process_keeps_keyboard_input() {
    const CHILD: &str = "MAIBOT_SHORTCUT_SMOKE_RECEIVER";
    unsafe {
        if std::env::var_os(CHILD).is_some() {
            let window = CreateWindowExW(
                Default::default(),
                w!("STATIC"),
                w!("Click here to verify shortcut pass-through"),
                WS_OVERLAPPEDWINDOW | WS_VISIBLE,
                40,
                40,
                300,
                120,
                None,
                None,
                None,
                None,
            )
            .unwrap();
            let _ = SetForegroundWindow(window);
            let start = Instant::now();
            while GetForegroundWindow() != window && start.elapsed() < Duration::from_secs(5) {
                pump(|_| {});
            }
            assert_eq!(
                GetForegroundWindow(),
                window,
                "Cannot focus test window; no input sent"
            );
            let input = |up| INPUT {
                r#type: INPUT_KEYBOARD,
                Anonymous: INPUT_0 {
                    ki: KEYBDINPUT {
                        wVk: VK_F23,
                        dwFlags: if up {
                            KEYEVENTF_KEYUP
                        } else {
                            Default::default()
                        },
                        ..Default::default()
                    },
                },
            };
            assert_eq!(
                SendInput(&[input(false), input(true)], size_of::<INPUT>() as i32),
                2
            );
            let mut edges = Vec::new();
            let start = Instant::now();
            while edges.len() < 2 && start.elapsed() < Duration::from_secs(2) {
                pump(|msg| {
                    if msg.hwnd == window
                        && msg.wParam.0 == VK_F23.0 as usize
                        && matches!(msg.message, WM_KEYDOWN | WM_KEYUP)
                    {
                        edges.push(msg.message);
                    }
                });
            }
            DestroyWindow(window).unwrap();
            assert_eq!(edges, [WM_KEYDOWN, WM_KEYUP]);
            return;
        }

        let target = CreateWindowExW(
            Default::default(),
            w!("STATIC"),
            w!("Tao-style keyboard target"),
            Default::default(),
            0,
            0,
            0,
            0,
            Some(HWND_MESSAGE),
            None,
            None,
            None,
        )
        .unwrap();
        let registration = RAWINPUTDEVICE {
            usUsagePage: 1,
            usUsage: 6,
            dwFlags: RIDEV_DEVNOTIFY,
            hwndTarget: target,
        };
        RegisterRawInputDevices(&[registration], size_of::<RAWINPUTDEVICE>() as u32).unwrap();
        let original = keyboard_registration().unwrap();
        let fired = Arc::new(AtomicUsize::new(0));
        let count = fired.clone();
        let scan = MapVirtualKeyW(u32::from(VK_F23.0), MAPVK_VK_TO_VSC_EX) as u16;
        let service = ShortcutService::start(
            Bindings::new(),
            move |_| {
                count.fetch_add(1, Ordering::Relaxed);
            },
            |_| {},
        )
        .unwrap();
        assert_eq!(keyboard_registration().unwrap(), original);
        service.begin_recording().unwrap();
        assert!(keyboard_registration()
            .unwrap()
            .dwFlags
            .contains(RIDEV_INPUTSINK));
        service.cancel_recording().unwrap();
        assert_eq!(keyboard_registration().unwrap(), original);
        let bindings = Bindings::from([("gameMode".into(), vec![scan])]);
        service.rebind(bindings.clone()).unwrap();
        assert!(keyboard_registration()
            .unwrap()
            .dwFlags
            .contains(RIDEV_INPUTSINK));
        service
            .rebind(Bindings::from([("gameMode".into(), vec![])]))
            .unwrap();
        assert_eq!(keyboard_registration().unwrap(), original);
        service.begin_recording().unwrap();
        service.rebind(bindings).unwrap();
        assert_eq!(
            keyboard_registration().unwrap(),
            RAWINPUTDEVICE {
                dwFlags: original.dwFlags | RIDEV_INPUTSINK,
                ..original
            }
        );
        let mut child = Command::new(std::env::current_exe().unwrap())
            .args([
                "foreground_process_keeps_keyboard_input",
                "--ignored",
                "--nocapture",
            ])
            .env(CHILD, "1")
            .spawn()
            .unwrap();
        let start = Instant::now();
        let success = loop {
            pump(|_| {});
            if let Some(status) = child.try_wait().unwrap() {
                break status.success();
            }
            if start.elapsed() > Duration::from_secs(8) {
                child.kill().unwrap();
                child.wait().unwrap();
                break false;
            }
        };
        pump(|_| {});
        drop(service);
        assert_eq!(keyboard_registration().unwrap(), original);
        DestroyWindow(target).unwrap();
        assert!(success, "foreground receiver did not confirm both edges");
        assert_eq!(
            fired.load(Ordering::Relaxed),
            1,
            "background shortcut must fire once"
        );
    }
}

unsafe fn pump(mut inspect: impl FnMut(&MSG)) {
    let mut msg = MSG::default();
    while PeekMessageW(&mut msg, None, 0, 0, PM_REMOVE).as_bool() {
        inspect(&msg);
        let _ = TranslateMessage(&msg);
        DispatchMessageW(&msg);
    }
    std::thread::sleep(Duration::from_millis(2));
}
