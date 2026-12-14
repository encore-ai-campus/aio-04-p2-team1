//! `crate::state` 계약 — 원자적 저장, 손상 폴백, 시그니처.

use agentcenter_collector::state::CollectorState;

fn populated() -> CollectorState {
    let mut st = CollectorState::new();
    st.marks.insert("claude:a".into(), "sig-1".into());
    st.marks.insert("codex:b".into(), "sig-2".into());
    st.cursors.insert("claude:a".into(), 4096);
    st.cursors.insert("codex:b".into(), 0);
    st
}

#[test]
fn new_state_is_empty() {
    let st = CollectorState::new();
    assert!(st.marks.is_empty());
    assert!(st.cursors.is_empty());
}

#[test]
fn save_load_roundtrip_preserves_both_maps() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("nested/state.json");
    let st = populated();
    st.save_atomic(&path).unwrap();

    let loaded = CollectorState::load(&path);
    assert_eq!(loaded, st);
}

#[test]
fn reopen_keeps_marks_and_cursors_across_saves() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("state.json");

    let mut first = CollectorState::load(&path);
    first.marks.insert("k".into(), "v1".into());
    first.cursors.insert("k".into(), 10);
    first.save_atomic(&path).unwrap();

    let mut second = CollectorState::load(&path);
    assert_eq!(second.marks.get("k").map(String::as_str), Some("v1"));
    assert_eq!(second.cursors.get("k"), Some(&10));

    second.marks.insert("k".into(), "v2".into());
    second.cursors.insert("k".into(), 20);
    second.save_atomic(&path).unwrap();

    let third = CollectorState::load(&path);
    assert_eq!(third.marks.get("k").map(String::as_str), Some("v2"));
    assert_eq!(third.cursors.get("k"), Some(&20));
}

#[test]
fn missing_file_loads_empty_without_error() {
    let dir = tempfile::tempdir().unwrap();
    let st = CollectorState::load(&dir.path().join("does-not-exist.json"));
    assert_eq!(st, CollectorState::new());
}

#[test]
fn corrupt_file_falls_back_to_default() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("state.json");
    std::fs::write(&path, b"{not json at all").unwrap();
    assert_eq!(CollectorState::load(&path), CollectorState::new());

    std::fs::write(&path, b"{\"version\":1,\"marks\":{\"a\":1}}").unwrap();
    assert_eq!(CollectorState::load(&path), CollectorState::new());
}

#[test]
fn signature_tracks_content_changes() {
    let mut st = populated();
    let original = st.signature();

    assert_eq!(st.signature(), original, "same content → same signature");
    assert_eq!(st.clone().signature(), original);

    st.marks.insert("claude:a".into(), "sig-1b".into());
    let mark_changed = st.signature();
    assert_ne!(mark_changed, original);

    let mut other = st.clone();
    other.cursors.insert("claude:a".into(), 4097);
    assert_ne!(other.signature(), mark_changed);

    let mut removed = st.clone();
    removed.marks.clear();
    assert_ne!(removed.signature(), mark_changed);
}

#[test]
fn signature_survives_save_load() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("state.json");
    let st = populated();
    st.save_atomic(&path).unwrap();
    assert_eq!(CollectorState::load(&path).signature(), st.signature());
}

#[test]
fn save_is_atomic_and_leaves_no_tmp_files() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("state.json");

    populated().save_atomic(&path).unwrap();
    populated().save_atomic(&path).unwrap();

    let leftovers: Vec<_> = std::fs::read_dir(dir.path())
        .unwrap()
        .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
        .filter(|name| name.ends_with(".tmp"))
        .collect();
    assert!(leftovers.is_empty(), "leftover tmp files: {leftovers:?}");

    let raw = std::fs::read_to_string(&path).unwrap();
    assert!(serde_json::from_str::<serde_json::Value>(&raw).is_ok());
}

#[test]
fn save_overwrites_previous_contents() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("state.json");

    populated().save_atomic(&path).unwrap();
    let mut fresh = CollectorState::new();
    fresh.marks.insert("only".into(), "one".into());
    fresh.save_atomic(&path).unwrap();

    let loaded = CollectorState::load(&path);
    assert_eq!(loaded, fresh);
    assert!(!loaded.marks.contains_key("claude:a"));
}
