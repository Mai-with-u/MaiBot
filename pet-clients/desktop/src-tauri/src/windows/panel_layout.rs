use super::{placement, Anchor, Area, PhysicalPosition, PhysicalSize};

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

#[cfg(test)]
mod tests {
    use super::*;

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
