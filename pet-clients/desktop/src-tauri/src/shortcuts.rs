//! Physical scan-code shortcuts. Missing actions and empty key lists are unbound.
//! Start on the Tao UI thread. On settings close/hide, call `cancel_recording`.
//! A candidate is a preview: dispatch resumes only on successful rebind or cancel.

mod matcher;
mod windows;

pub use matcher::{
    add_panel_defaults, default_bindings, validate_bindings, Bindings, ACTIONS, GAME_MODE, PANELS,
    SETTINGS, VISIBILITY,
};

#[derive(Debug, Clone, serde::Serialize)]
pub struct RecordingCandidate {
    pub keys: Vec<u16>,
    pub labels: Vec<String>,
    pub error: Option<String>,
}

pub use windows::{key_label, ShortcutService};
