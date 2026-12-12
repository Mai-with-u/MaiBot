use super::{
    game_window, native, placement, Anchor, Area, PhysicalPosition, PhysicalSize, WebviewWindow,
    WindowResult,
};

#[derive(Clone, Copy)]
pub(super) struct Viewport {
    pub position: PhysicalPosition<i32>,
    pub size: PhysicalSize<u32>,
    pub local: Anchor,
}

// Move the transparent viewport, never the saved grip point. Leave room on
// either side of the sprite even when the work area exceeds the viewport.
pub(super) fn viewport(area: Area, anchor: Anchor, scale: f64) -> Viewport {
    let height = (area.height / scale).min(900.0);
    let (mut origin, mut size) = placement(anchor, height, scale);
    size.width = size.width.min(area.width as u32);
    origin.x = origin.x.clamp(
        area.x as i32,
        (area.x + area.width) as i32 - size.width as i32,
    );
    origin.y = ((anchor.y - (height * 0.65) * scale).round() as i32).clamp(
        area.y as i32,
        (area.y + area.height) as i32 - size.height as i32,
    );
    let local = Anchor {
        x: (anchor.x - origin.x as f64) / scale,
        y: (anchor.y - origin.y as f64) / scale,
    };
    Viewport {
        position: origin,
        size,
        local,
    }
}

pub(super) fn apply(
    window: &WebviewWindow,
    previous: Option<Viewport>,
    next: Viewport,
) -> WindowResult<()> {
    use win32::Win32::UI::WindowsAndMessaging::{
        SetWindowPos, SWP_NOACTIVATE, SWP_NOMOVE, SWP_NOSIZE, SWP_NOZORDER,
    };
    let moved = previous.map(|v| v.position) != Some(next.position);
    let resized = previous.map(|v| v.size) != Some(next.size);
    if moved || resized {
        game_window::run_on_main_thread(window, move |hwnd| {
            let mut flags = SWP_NOACTIVATE | SWP_NOZORDER;
            if !moved {
                flags |= SWP_NOMOVE;
            }
            if !resized {
                flags |= SWP_NOSIZE;
            }
            unsafe {
                SetWindowPos(
                    hwnd,
                    None,
                    next.position.x,
                    next.position.y,
                    next.size.width as i32,
                    next.size.height as i32,
                    flags,
                )
            }
            .map_err(|e| e.to_string())
        })?;
    }
    if previous.map(|v| v.local) != Some(next.local) {
        native(window.eval(format!(
            "window.dispatchEvent(new CustomEvent('desktop-anchor',{{detail:{}}}))",
            serde_json::json!(next.local)
        )))?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::super::SkinBounds;
    use super::*;

    #[test]
    fn restored_anchor_keeps_sprite_visible_without_moving_valid_edge_positions() {
        for scale in [1., 1.25, 2.] {
            let area = Area {
                x: -1920.,
                y: 0.,
                width: 1920.,
                height: 1040.,
                scale,
            };
            let restored = area.clamp(Anchor { x: -10., y: 60. }, SkinBounds::INITIAL);
            assert_eq!(
                restored,
                Anchor {
                    x: -75. * scale,
                    y: 136. * scale
                }
            );
            let valid = Anchor {
                x: area.x + 80. * scale,
                y: 140. * scale,
            };
            assert_eq!(area.clamp(valid, SkinBounds::INITIAL), valid);
        }
    }

    #[test]
    fn skin_bounds_keep_tall_and_off_center_canvases_in_the_work_area() {
        for scale in [1., 1.25, 2.] {
            let area = Area {
                x: 48.,
                y: 0.,
                width: 1600.,
                height: 1040.,
                scale,
            };
            for left in [95., 110., 130.] {
                let bounds = SkinBounds {
                    left,
                    right: 220. - left,
                    top: 264.,
                };
                for x in [130., 1648.] {
                    let anchor = area.clamp(Anchor { x, y: 136. }, bounds);
                    let view = viewport(area, anchor, scale);
                    assert!(view.local.x >= left);
                    assert!(view.local.x + bounds.right <= view.size.width as f64 / scale);
                    assert_eq!(view.local.y, bounds.top);
                }
            }
        }
    }

    #[test]
    fn panel_viewport_keeps_anchor_on_scaled_and_negative_monitors() {
        for scale in [1.0, 1.25, 1.5, 2.0] {
            let area = Area {
                x: -1920.,
                y: -200.,
                width: 1920.,
                height: 1040.,
                scale,
            };
            for x in [-1875., -960., -40.] {
                for y in [-40., 300., 840.] {
                    let Viewport {
                        position: origin,
                        size,
                        local,
                    } = viewport(area, Anchor { x, y }, scale);
                    assert!(origin.x >= -1920 && origin.x + size.width as i32 <= 0);
                    assert!(origin.y >= -200 && origin.y + size.height as i32 <= 840);
                    assert_eq!(origin.x as f64 + local.x * scale, x);
                    assert_eq!(origin.y as f64 + local.y * scale, y);
                }
            }
        }
    }
}
