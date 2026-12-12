//! Windows-only native window operations used by the desktop pet.
//!
//! The pet is already a transparent WebView2 window.  Game mode changes only
//! its native hit-test behavior; it must not replace the WebView2 compositor
//! or the alpha region used by ordinary mode.

use tauri::WebviewWindow;

type WindowResult<T> = Result<T, String>;

#[cfg(windows)]
fn run_on_main_thread(
    window: &WebviewWindow,
    operation: impl FnOnce(win32::Win32::Foundation::HWND) -> WindowResult<()> + Send + 'static,
) -> WindowResult<()> {
    let (sender, receiver) = std::sync::mpsc::sync_channel(1);
    let callback_window = window.clone();
    window
        .run_on_main_thread(move || {
            let result = (|| {
                let hwnd = callback_window.hwnd().map_err(|error| error.to_string())?;
                operation(win32::Win32::Foundation::HWND(hwnd.0))
            })();
            let _ = sender.send(result);
        })
        .map_err(|error| error.to_string())?;
    receiver.recv().map_err(|error| error.to_string())?
}

/// Toggle native hit-test pass-through without changing the rendered window.
#[cfg(windows)]
pub fn set_game_mode(window: &WebviewWindow, enabled: bool) -> WindowResult<()> {
    use win32::Win32::UI::WindowsAndMessaging::{
        GetWindowLongPtrW, SetLayeredWindowAttributes, SetWindowLongPtrW, SetWindowPos,
        GWL_EXSTYLE, LWA_ALPHA, SWP_FRAMECHANGED, SWP_NOACTIVATE, SWP_NOMOVE, SWP_NOSIZE,
        SWP_NOZORDER, WS_EX_LAYERED, WS_EX_NOACTIVATE, WS_EX_TRANSPARENT,
    };
    run_on_main_thread(window, move |hwnd| {
        unsafe {
            let current = GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
            let mask = (WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE).0 as isize;
            let requested = if enabled {
                current | mask
            } else {
                current & !mask
            };
            let _previous = SetWindowLongPtrW(hwnd, GWL_EXSTYLE, requested);
            if GetWindowLongPtrW(hwnd, GWL_EXSTYLE) != requested {
                return Err("无法应用桌宠游戏模式窗口样式".into());
            }
            if enabled {
                SetLayeredWindowAttributes(
                    hwnd,
                    win32::Win32::Foundation::COLORREF(0),
                    255,
                    LWA_ALPHA,
                )
                .map_err(|e| e.to_string())?;
            }
            SetWindowPos(
                hwnd,
                None,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
            )
            .map_err(|error| error.to_string())?;
        }
        Ok(())
    })
}

/// Do not activate the overlay or let Tao rebuild its extended styles.
#[cfg(windows)]
pub fn set_visible(window: &WebviewWindow, visible: bool) -> WindowResult<()> {
    use win32::Win32::UI::WindowsAndMessaging::{
        SetWindowPos, SWP_HIDEWINDOW, SWP_NOACTIVATE, SWP_NOMOVE, SWP_NOSIZE, SWP_NOZORDER,
        SWP_SHOWWINDOW,
    };

    run_on_main_thread(window, move |hwnd| {
        unsafe {
            let visibility = if visible {
                SWP_SHOWWINDOW
            } else {
                SWP_HIDEWINDOW
            };
            SetWindowPos(
                hwnd,
                None,
                0,
                0,
                0,
                0,
                visibility | SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER,
            )
            .map_err(|e| e.to_string())?;
        }
        Ok(())
    })
}
