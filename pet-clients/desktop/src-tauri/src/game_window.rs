//! Windows-only native window operations used by the desktop pet.
//!
//! The pet is already a transparent WebView2 window.  Game mode changes only
//! its native hit-test behavior; it must not replace the WebView2 compositor
//! or the alpha region used by ordinary mode.

use tauri::WebviewWindow;
use win32::Win32::Foundation::{COLORREF, HWND};
use win32::Win32::UI::WindowsAndMessaging::{
    GetWindowLongPtrW, SetLayeredWindowAttributes, SetWindowLongPtrW, SetWindowPos, GWL_EXSTYLE,
    LWA_ALPHA, SWP_FRAMECHANGED, SWP_HIDEWINDOW, SWP_NOACTIVATE, SWP_NOMOVE, SWP_NOSIZE,
    SWP_NOZORDER, SWP_SHOWWINDOW, WS_EX_LAYERED, WS_EX_NOACTIVATE, WS_EX_TRANSPARENT,
};

type WindowResult<T> = Result<T, String>;

pub(super) fn run_on_main_thread<T: Send + 'static>(
    window: &WebviewWindow,
    operation: impl FnOnce(HWND) -> WindowResult<T> + Send + 'static,
) -> WindowResult<T> {
    let (sender, receiver) = std::sync::mpsc::sync_channel(1);
    let callback_window = window.clone();
    window
        .run_on_main_thread(move || {
            let result = (|| {
                let hwnd = callback_window.hwnd().map_err(|error| error.to_string())?;
                operation(HWND(hwnd.0))
            })();
            let _ = sender.send(result);
        })
        .map_err(|error| error.to_string())?;
    receiver.recv().map_err(|error| error.to_string())?
}

fn apply_style(hwnd: HWND, style: isize) -> WindowResult<()> {
    unsafe {
        SetWindowLongPtrW(hwnd, GWL_EXSTYLE, style);
        if GetWindowLongPtrW(hwnd, GWL_EXSTYLE) != style {
            return Err("无法应用桌宠游戏模式窗口样式".into());
        }
        if style & WS_EX_LAYERED.0 as isize != 0 {
            SetLayeredWindowAttributes(hwnd, COLORREF(0), 255, LWA_ALPHA)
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
        .map_err(|e| e.to_string())
    }
}

/// Return the actual previous pass-through state, which can differ from the
/// saved preference while a panel is accepting keyboard input.
pub fn set_game_mode(window: &WebviewWindow, enabled: bool) -> WindowResult<bool> {
    run_on_main_thread(window, move |hwnd| {
        let current = unsafe { GetWindowLongPtrW(hwnd, GWL_EXSTYLE) };
        let mask = (WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE).0 as isize;
        let requested = if enabled {
            current | mask
        } else {
            current & !mask
        };
        if current != requested {
            if let Err(error) = apply_style(hwnd, requested) {
                apply_style(hwnd, current)
                    .map_err(|restore| format!("{error}；恢复窗口样式失败：{restore}"))?;
                return Err(error);
            }
        }
        Ok(current & mask == mask)
    })
}

/// Do not activate the overlay or let Tao rebuild its extended styles.
pub fn set_visible(window: &WebviewWindow, visible: bool) -> WindowResult<()> {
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
