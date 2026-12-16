use super::*;

const J: u16 = 0x24;
const K: u16 = 0x25;
const L: u16 = 0x26;
const W: u16 = 0x11;

fn bindings(a: &[u16], b: &[u16], c: &[u16]) -> Bindings {
    ACTIONS
        .into_iter()
        .zip([a, b, c])
        .map(|(id, keys)| (id.to_owned(), keys.to_vec()))
        .collect()
}

fn events(m: &mut Matcher, edges: &[i16]) -> Vec<Event> {
    edges
        .iter()
        .filter_map(|&e| m.input(e.unsigned_abs(), e > 0))
        .collect()
}

#[test]
fn panel_typing_protects_text_and_editing_but_allows_ctrl_alt_actions() {
    let mut m = Matcher::new(bindings(&[J], &[J, K], &[29, 46])).unwrap();
    m.set_panel_open(true);
    assert!(events(&mut m, &[36, -36, 36, 37, -37, -36, 29, 46, -46, -29]).is_empty());
    m.rebind(default_bindings()).unwrap();
    assert_eq!(
        events(&mut m, &[29, 56, 65, -65, -56, -29]),
        [Event::Action("todo")]
    );
}

#[test]
fn panel_typing_never_fires_on_release_across_panel_changes() {
    let mut m = Matcher::new(bindings(&[1], &[J], &[])).unwrap();
    assert_eq!(m.input(J, true), None);
    m.set_panel_open(true);
    assert_eq!(m.input(J, false), None);
    assert_eq!(m.input(1, true), None);
    m.set_panel_open(false);
    assert_eq!(m.input(1, false), None);
    assert_eq!(events(&mut m, &[36, -36]), [Event::Action(VISIBILITY)]);
}

#[test]
fn panel_defaults_dispatch_on_release() {
    let mut m = Matcher::new(default_bindings()).unwrap();
    assert_eq!(
        events(&mut m, &[29, 56, 64, -64, 65, -65, 66, -66, -56, -29]),
        [
            Event::Action("chat"),
            Event::Action("todo"),
            Event::Action("explore")
        ]
    );
}

#[test]
fn holding_modifiers_allows_two_distinct_taps_of_visibility_key() {
    let mut m = Matcher::new(default_bindings()).unwrap();
    assert_eq!(
        events(&mut m, &[29, 56, 35, 35, -35, 35, -35, -56, -29]),
        [Event::Action(VISIBILITY), Event::Action(VISIBILITY)]
    );
}

#[test]
fn singles_repeats_and_nonoverlapping_taps() {
    let mut m = Matcher::new(bindings(&[J], &[J, K], &[])).unwrap();
    assert_eq!(
        events(&mut m, &[36, 36, -36, -36, 37, -37]),
        [Event::Action(GAME_MODE)]
    );
}

#[test]
fn longest_wins_on_first_member_release_then_requires_all_up() {
    let mut m = Matcher::new(bindings(&[J], &[J, K], &[J, K, L])).unwrap();
    assert!(events(&mut m, &[36, 37, 38, 38]).is_empty());
    assert_eq!(events(&mut m, &[-37]), [Event::Action(SETTINGS)]);
    assert!(events(&mut m, &[37, -36, 36, -37, -38, -36]).is_empty());
    assert_eq!(
        events(&mut m, &[37, 36, -36, -37]),
        [Event::Action(VISIBILITY)]
    );
}

#[test]
fn equal_size_last_completed_even_if_loser_releases_first() {
    let mut m = Matcher::new(bindings(&[J, K], &[K, L], &[])).unwrap();
    assert!(events(&mut m, &[36, 37, 38, -36]).is_empty());
    assert_eq!(events(&mut m, &[-38, -37]), [Event::Action(VISIBILITY)]);
    assert_eq!(
        events(&mut m, &[38, 37, 36, -38, -36, -37]),
        [Event::Action(GAME_MODE)]
    );
}

#[test]
fn unrelated_movement_key_does_not_block_default_chords() {
    let mut m = Matcher::new(default_bindings()).unwrap();
    assert_eq!(
        events(
            &mut m,
            &[17, 29, 56, 34, -34, -56, -29, 29, 56, 35, -56, -35, -29, -17]
        ),
        [Event::Action(GAME_MODE), Event::Action(VISIBILITY)]
    );
}

#[test]
fn input_failure_discards_stale_edges_but_keeps_bindings_and_panel_protection() {
    let mut m = Matcher::new(bindings(&[J], &[K], &[])).unwrap();
    m.input(J, true);
    assert_eq!(m.input_failed(), None);
    assert_eq!(m.input(J, false), None);
    assert_eq!(events(&mut m, &[36, -36]), [Event::Action(GAME_MODE)]);
    m.set_panel_open(true);
    m.begin_recording();
    m.input(K, true);
    assert!(matches!(m.input_failed(), Some(Event::Candidate(Err(_)))));
    assert_eq!(m.input_failed(), None);
    assert!(events(&mut m, &[37, -37]).is_empty());
    m.cancel_recording();
    assert!(events(&mut m, &[37, -37]).is_empty());
    m.set_panel_open(false);
    assert_eq!(events(&mut m, &[37, -37]), [Event::Action(VISIBILITY)]);
}

#[test]
fn recording_review_survives_another_keyboard_disconnecting() {
    let mut m = Matcher::new(default_bindings()).unwrap();
    m.begin_recording();
    assert_eq!(events(&mut m, &[36, -36]), [Event::Candidate(Ok(vec![J]))]);
    m.input(W, true);
    m.forget_keys(&[W]);
    assert!(events(&mut m, &[37, -37]).is_empty());
}

#[test]
fn recording_waits_for_release_and_stays_suspended_after_candidate() {
    let mut m = Matcher::new(bindings(&[J], &[], &[])).unwrap();
    events(&mut m, &[36]);
    m.begin_recording();
    assert!(events(&mut m, &[36, 37, -36, -37, 36, 37, -36]).is_empty());
    assert_eq!(events(&mut m, &[-37]), [Event::Candidate(Ok(vec![J, K]))]);
    assert!(events(&mut m, &[36, -36]).is_empty());
    m.cancel_recording();
    assert_eq!(events(&mut m, &[36, -36]), [Event::Action(GAME_MODE)]);
}

#[test]
fn recording_review_stays_suspended_until_save_succeeds_or_user_cancels() {
    let previous = bindings(&[J], &[], &[]);
    let mut m = Matcher::new(previous.clone()).unwrap();
    m.begin_recording();
    assert_eq!(events(&mut m, &[37, -37]), [Event::Candidate(Ok(vec![K]))]);
    m.rebind(bindings(&[K], &[], &[])).unwrap();
    assert!(events(&mut m, &[37, -37]).is_empty());
    m.rebind(previous).unwrap();
    assert!(events(&mut m, &[36, -36]).is_empty());
    m.cancel_recording();
    assert_eq!(events(&mut m, &[36, -36]), [Event::Action(GAME_MODE)]);
}

#[test]
fn recording_returns_actual_overlap_not_union_or_sequence() {
    let mut m = Matcher::new(default_bindings()).unwrap();
    m.begin_recording();
    assert_eq!(
        events(&mut m, &[36, 37, -36, 38, -38, -37, 17, -17]),
        [Event::Candidate(Ok(vec![K, L]))]
    );
    m.begin_recording();
    assert_eq!(
        events(&mut m, &[36, -36, 37, -37]),
        [Event::Candidate(Ok(vec![J]))]
    );
}

#[test]
fn too_many_simultaneous_keys_reports_error_once_and_allows_retry() {
    let mut m = Matcher::new(default_bindings()).unwrap();
    m.begin_recording();
    assert!(matches!(
        events(&mut m, &[36, 37, 38, 17, -17, -38, -37, -36]).as_slice(),
        [Event::Candidate(Err(_))]
    ));
    m.begin_recording();
    assert_eq!(events(&mut m, &[17, -17]), [Event::Candidate(Ok(vec![W]))]);
}

#[test]
fn cancel_or_rebind_mid_chord_does_not_fire_stale_input() {
    let mut m = Matcher::new(bindings(&[J], &[], &[])).unwrap();
    m.begin_recording();
    events(&mut m, &[36]);
    m.cancel_recording();
    assert!(events(&mut m, &[36, -36]).is_empty());
    events(&mut m, &[36]);
    m.rebind(bindings(&[], &[J], &[])).unwrap();
    assert!(events(&mut m, &[-36]).is_empty());
    assert_eq!(events(&mut m, &[36, -36]), [Event::Action(VISIBILITY)]);
}

#[test]
fn invalid_rebind_is_atomic_clearing_and_extended_keys_are_valid() {
    let mut m = Matcher::new(bindings(&[J], &[], &[])).unwrap();
    for invalid in [
        bindings(&[J, K], &[K, J], &[]),
        bindings(&[J, J], &[], &[]),
        bindings(&[W, J, K, L], &[], &[]),
        bindings(&[0x200], &[], &[]),
        bindings(&[0x100], &[], &[]),
        bindings(&[0xff], &[], &[]),
        Bindings::from([("typo".into(), vec![J])]),
    ] {
        assert!(m.rebind(invalid).is_err());
    }
    assert_eq!(events(&mut m, &[36, -36]), [Event::Action(GAME_MODE)]);
    m.rebind(bindings(&[0x11d], &[], &[])).unwrap();
    assert_eq!(
        events(&mut m, &[29, -29, 285, -285]),
        [Event::Action(GAME_MODE)]
    );
    m.rebind(bindings(&[], &[], &[])).unwrap();
    assert!(events(&mut m, &[285, -285]).is_empty());
}
