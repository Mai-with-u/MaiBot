use std::collections::HashMap;

pub type Bindings = HashMap<String, Vec<u16>>;
pub const GAME_MODE: &str = "gameMode";
pub const VISIBILITY: &str = "visibility";
pub const SETTINGS: &str = "settings";
pub const PANELS: [&str; 3] = ["chat", "todo", "explore"];
pub const ACTIONS: [&str; 6] = [
    GAME_MODE, VISIBILITY, SETTINGS, PANELS[0], PANELS[1], PANELS[2],
];

pub fn default_bindings() -> Bindings {
    ACTIONS
        .into_iter()
        .zip([0x22, 0x23, 0x43, 0x40, 0x41, 0x42])
        .map(|(action, key)| (action.to_owned(), vec![0x1d, 0x38, key]))
        .collect()
}

fn same_chord(keys: &[u16], other: &[u16]) -> bool {
    keys.len() == other.len() && keys.iter().all(|k| other.contains(k))
}

pub fn add_panel_defaults(bindings: &mut Bindings) {
    let mut defaults = default_bindings();
    for action in PANELS {
        if !bindings.contains_key(action) {
            let mut keys = defaults.remove(action).unwrap();
            if bindings.values().any(|other| same_chord(&keys, other)) {
                keys.clear();
            }
            bindings.insert(action.into(), keys);
        }
    }
}

pub fn validate_bindings(bindings: &Bindings) -> Result<(), String> {
    if let Some(action) = bindings.keys().find(|id| !ACTIONS.contains(&id.as_str())) {
        return Err(format!("未知快捷键动作：{action}"));
    }
    for (index, id) in ACTIONS.iter().enumerate() {
        let Some(keys) = bindings.get(*id).filter(|keys| !keys.is_empty()) else {
            continue;
        };
        if keys.len() > 3 {
            return Err("每个快捷键最多使用三个按键".into());
        }
        for (i, key) in keys.iter().enumerate() {
            if *key >= 0x200 || matches!(key & 0xff, 0 | 0xff) {
                return Err(format!("无效的物理键码：{key:#x}"));
            }
            if keys[..i].contains(key) {
                return Err("同一个按键不能在组合中重复".into());
            }
        }
        for other in &ACTIONS[..index] {
            if bindings.get(*other).is_some_and(|b| same_chord(keys, b)) {
                return Err("此组合已绑定到其他动作，请先清除原绑定".into());
            }
        }
    }
    Ok(())
}

#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Event {
    Action(&'static str),
    Candidate(Result<Vec<u16>, &'static str>),
}

enum Recording {
    Off,
    Drain,
    Capture(Vec<u16>),
    TooMany,
    Review,
}

pub(crate) struct Matcher {
    chords: [Vec<u16>; ACTIONS.len()],
    held: Vec<u16>,
    ignored: Vec<u16>,
    pending: Vec<usize>,
    latched: Vec<usize>,
    panel_open: bool,
    recording: Recording,
}

fn overlaps(a: &[u16], b: &[u16]) -> bool {
    a.iter().any(|k| b.contains(k))
}

fn modifier(key: &u16) -> bool {
    matches!(
        *key,
        0x1d | 0x11d | 0x2a | 0x36 | 0x38 | 0x138 | 0x15b | 0x15c
    )
}

fn panel_chord(chord: &[u16]) -> bool {
    chord.iter().any(|&k| matches!(k, 0x1d | 0x11d))
        && chord.iter().any(|&k| matches!(k, 0x38 | 0x138))
        && chord.iter().any(|k| !modifier(k))
}

fn chord_still_down(chord: &[u16], held: &[u16]) -> bool {
    // Keep modifiers available across distinct taps of the action key.
    let modifiers_only = chord.iter().all(modifier);
    chord
        .iter()
        .any(|k| held.contains(k) && (modifiers_only || !modifier(k)))
}

impl Matcher {
    pub(crate) fn new(mut bindings: Bindings) -> Result<Self, String> {
        validate_bindings(&bindings)?;
        Ok(Self {
            chords: ACTIONS.map(|id| bindings.remove(id).unwrap_or_default()),
            held: Vec::new(),
            ignored: Vec::new(),
            pending: Vec::new(),
            latched: Vec::new(),
            panel_open: false,
            recording: Recording::Off,
        })
    }

    pub(crate) fn rebind(&mut self, bindings: Bindings) -> Result<(), String> {
        self.chords = Self::new(bindings)?.chords;
        self.reset_round();
        // A failed save leaves the settings page reviewing its candidate.
        // Keep actions suspended until the caller confirms the save or cancels.
        if self.collecting() {
            self.recording = Recording::Off;
        }
        Ok(())
    }

    pub(crate) fn has_bindings(&self) -> bool {
        self.chords.iter().any(|chord| !chord.is_empty())
    }

    fn reset_round(&mut self) {
        self.ignored.clone_from(&self.held);
        self.pending.clear();
        self.latched.clear();
    }

    pub(crate) fn set_panel_open(&mut self, open: bool) {
        self.panel_open = open;
        if open {
            self.pending.retain(|&i| panel_chord(&self.chords[i]));
        }
    }

    pub(crate) fn begin_recording(&mut self) {
        self.reset_round();
        self.recording = if self.held.is_empty() {
            Recording::Capture(Vec::new())
        } else {
            Recording::Drain
        };
    }

    pub(crate) fn cancel_recording(&mut self) {
        if !matches!(self.recording, Recording::Off) {
            self.reset_round();
            self.recording = Recording::Off;
        }
    }

    fn collecting(&self) -> bool {
        !matches!(self.recording, Recording::Off | Recording::Review)
    }

    pub(crate) fn clear_pressed(&mut self) {
        self.held.clear();
        self.reset_round();
    }

    pub(crate) fn input_failed(&mut self) -> Option<Event> {
        self.clear_pressed();
        if !self.collecting() {
            return None;
        }
        self.recording = Recording::Review;
        Some(Event::Candidate(Err("读取按键失败，请取消后重新录制")))
    }

    pub(crate) fn forget_keys(&mut self, keys: &[u16]) {
        if keys.is_empty() {
            return;
        }
        self.held.retain(|k| !keys.contains(k));
        if self.collecting() {
            self.begin_recording();
        } else {
            self.reset_round();
        }
    }

    pub(crate) fn input(&mut self, key: u16, down: bool) -> Option<Event> {
        if down {
            if self.held.contains(&key) {
                return None;
            }
            self.held.push(key);
        } else {
            let i = self.held.iter().position(|k| *k == key)?;
            self.held.remove(i);
            self.ignored.retain(|k| *k != key);
        }

        match &mut self.recording {
            Recording::Off => (),
            Recording::Drain => {
                if self.held.is_empty() {
                    self.recording = Recording::Capture(Vec::new());
                }
                return None;
            }
            Recording::Review => return None,
            Recording::TooMany => {
                if !self.held.is_empty() {
                    return None;
                }
                self.recording = Recording::Review;
                return Some(Event::Candidate(Err("最多同时按三个键，请取消后重新录制")));
            }
            Recording::Capture(best) => {
                if self.held.len() > 3 {
                    self.recording = Recording::TooMany;
                } else if self.held.is_empty() {
                    let keys = std::mem::take(best);
                    self.recording = Recording::Review;
                    return Some(Event::Candidate(Ok(keys)));
                } else if down && self.held.len() >= best.len() {
                    best.clone_from(&self.held);
                }
                return None;
            }
        }

        if down {
            // Only a fresh make can complete a chord. Extra held keys are irrelevant.
            for (i, chord) in self.chords.iter().enumerate() {
                if !chord.contains(&key)
                    || (self.panel_open && !panel_chord(chord))
                    || !chord.iter().all(|k| self.held.contains(k))
                    || overlaps(chord, &self.ignored)
                    || self
                        .latched
                        .iter()
                        .any(|&j| overlaps(chord, &self.chords[j]))
                {
                    continue;
                }
                if self.pending.iter().any(|&j| {
                    overlaps(chord, &self.chords[j]) && self.chords[j].len() > chord.len()
                }) {
                    continue;
                }
                self.pending.retain(|&j| !overlaps(chord, &self.chords[j]));
                self.pending.push(i);
            }
            return None;
        }

        self.latched
            .retain(|&j| chord_still_down(&self.chords[j], &self.held));
        let i = self
            .pending
            .iter()
            .position(|&j| self.chords[j].contains(&key))?;
        let action = self.pending.remove(i);
        if chord_still_down(&self.chords[action], &self.held) {
            self.latched.push(action);
        }
        Some(Event::Action(ACTIONS[action]))
    }
}

#[cfg(test)]
#[path = "tests.rs"]
mod tests;
