//! `Spool` 내구성/상한 동작 검증. macOS 호스트에서 실행됨.

use std::fs;
use std::path::Path;

use agentcenter_collector::spool::Spool;
use tempfile::TempDir;

const NO_BYTES_CAP: u64 = 0; // 0 = 무제한

fn spool(dir: &Path, max_items: usize, max_bytes: u64) -> Spool {
    Spool::open(dir, max_items, max_bytes).expect("open")
}

#[test]
fn enqueue_then_pending_roundtrip() {
    let tmp = TempDir::new().unwrap();
    let sp = spool(tmp.path(), 10, NO_BYTES_CAP);

    let seq = sp.enqueue(b"hello").unwrap();
    let items = sp.pending().unwrap();

    assert_eq!(items.len(), 1);
    assert_eq!(items[0].seq, seq);
    assert_eq!(items[0].bytes, b"hello");
    assert!(items[0].path.exists());
    assert_eq!(
        items[0].path.file_name().and_then(|n| n.to_str()),
        Some(format!("{seq:020}.batch").as_str())
    );

    let stats = sp.stats().unwrap();
    assert_eq!(stats.items, 1);
    assert_eq!(stats.bytes, 5);
}

#[test]
fn reopen_preserves_items() {
    let tmp = TempDir::new().unwrap();
    let first_seq;
    {
        let sp = spool(tmp.path(), 10, NO_BYTES_CAP);
        first_seq = sp.enqueue(b"one").unwrap();
        sp.enqueue(b"two").unwrap();
    }

    // 프로세스 재시작 모사: 새 Spool 인스턴스.
    let sp = spool(tmp.path(), 10, NO_BYTES_CAP);
    let items = sp.pending().unwrap();
    assert_eq!(items.len(), 2);
    assert_eq!(items[0].seq, first_seq);
    assert_eq!(items[0].bytes, b"one");
    assert_eq!(items[1].bytes, b"two");

    // 재오픈 후 seq가 기존 최대값을 이어간다(덮어쓰기 없음).
    let next = sp.enqueue(b"three").unwrap();
    assert!(next > first_seq);
    assert_eq!(sp.pending().unwrap().len(), 3);
}

#[test]
fn ack_removes_item() {
    let tmp = TempDir::new().unwrap();
    let sp = spool(tmp.path(), 10, NO_BYTES_CAP);

    let a = sp.enqueue(b"a").unwrap();
    let b = sp.enqueue(b"b").unwrap();

    sp.ack(a).unwrap();
    let remaining = sp.pending().unwrap();
    assert_eq!(remaining.len(), 1);
    assert_eq!(remaining[0].seq, b);
    assert!(!tmp.path().join(format!("{a:020}.batch")).exists());

    // 재-ack은 멱등이어야 한다.
    sp.ack(a).unwrap();
    assert_eq!(sp.stats().unwrap().items, 1);
}

#[test]
fn pending_is_sorted_by_seq() {
    let tmp = TempDir::new().unwrap();
    let sp = spool(tmp.path(), 10, NO_BYTES_CAP);

    let mut seqs = Vec::new();
    for i in 0..5u8 {
        seqs.push(sp.enqueue(&[i]).unwrap());
    }
    seqs.sort_unstable();

    let items = sp.pending().unwrap();
    let got: Vec<u64> = items.iter().map(|it| it.seq).collect();
    assert_eq!(got, seqs);
    assert!(items.windows(2).all(|w| w[0].seq < w[1].seq));

    // 제로 패딩 덕분에 사전순 파일명 정렬도 seq 순서와 같다.
    let mut names: Vec<String> = fs::read_dir(tmp.path())
        .unwrap()
        .map(|e| e.unwrap().file_name().into_string().unwrap())
        .filter(|n| n.ends_with(".batch"))
        .collect();
    names.sort();
    let expected: Vec<String> = seqs.iter().map(|s| format!("{s:020}.batch")).collect();
    assert_eq!(names, expected);
}

#[test]
fn max_items_evicts_oldest_first() {
    let tmp = TempDir::new().unwrap();
    let sp = spool(tmp.path(), 3, NO_BYTES_CAP);

    let mut seqs = Vec::new();
    for i in 0..5u8 {
        seqs.push(sp.enqueue(&[i]).unwrap());
    }

    let items = sp.pending().unwrap();
    assert_eq!(items.len(), 3);
    let survivors: Vec<u64> = items.iter().map(|it| it.seq).collect();
    assert_eq!(survivors, seqs[2..].to_vec());
    assert_eq!(sp.stats().unwrap().items, 3);

    // 삭제된 오래된 파일은 실제로 사라져야 한다.
    assert!(!tmp.path().join(format!("{:020}.batch", seqs[0])).exists());
    assert!(!tmp.path().join(format!("{:020}.batch", seqs[1])).exists());
}

#[test]
fn max_bytes_evicts_and_cleans_temps() {
    let tmp = TempDir::new().unwrap();
    // 항목당 10바이트, 3건(30B)까지 허용 → 4번째에서 가장 오래된 1건 삭제.
    let sp = spool(tmp.path(), 0, 30);

    let mut seqs = Vec::new();
    for i in 0..4u8 {
        seqs.push(sp.enqueue(&[b'x' + i; 10]).unwrap());
    }

    let stats = sp.stats().unwrap();
    assert_eq!(stats.items, 3);
    assert_eq!(stats.bytes, 30);
    let items = sp.pending().unwrap();
    assert_eq!(items.len(), 3);
    assert_eq!(
        items.iter().map(|it| it.seq).collect::<Vec<_>>(),
        seqs[1..].to_vec()
    );
    // 가장 오래된(첫) 파일이 지워졌는지 확인.
    assert!(!tmp.path().join(format!("{:020}.batch", seqs[0])).exists());
    drop(sp);

    // 크래시 잔재 `.tmp-*`는 open에서 정리된다.
    let stale = tmp.path().join(".tmp-00000000000000000001-999-0");
    fs::write(&stale, b"partial").unwrap();
    assert!(stale.exists());

    let reopened = spool(tmp.path(), 0, 30);
    assert!(!stale.exists());
    assert_eq!(reopened.stats().unwrap().items, 3);
}

#[test]
fn stats_are_zero_when_empty() {
    let tmp = TempDir::new().unwrap();
    let sp = spool(tmp.path(), 5, NO_BYTES_CAP);
    let stats = sp.stats().unwrap();
    assert_eq!(stats.items, 0);
    assert_eq!(stats.bytes, 0);
    assert!(sp.pending().unwrap().is_empty());
}

#[test]
fn id_is_stable_across_pending_calls_and_reopen() {
    let tmp = TempDir::new().unwrap();
    let first_id;
    let seq;
    {
        let sp = spool(tmp.path(), 10, NO_BYTES_CAP);
        seq = sp.enqueue(b"one").unwrap();
        first_id = sp.pending().unwrap()[0].id.clone();
        // 재전송 경로(pending 반복)에서도 같은 키를 써야 서버 멱등 처리가 산다.
        assert_eq!(sp.pending().unwrap()[0].id, first_id);
    }

    // `.id`가 배치 옆에 0600으로 영속되고, 재오픈 후에도 그대로다.
    let id_path = tmp.path().join(format!("{seq:020}.id"));
    assert_eq!(fs::read_to_string(&id_path).unwrap(), first_id);
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = fs::metadata(&id_path).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600, "id 파일은 0600이어야 한다");
    }

    let reopened = spool(tmp.path(), 10, NO_BYTES_CAP);
    assert_eq!(reopened.pending().unwrap()[0].id, first_id);
}

#[test]
fn id_is_never_reused_after_drain_and_reopen() {
    let tmp = TempDir::new().unwrap();
    let (first_seq, first_id);
    {
        let sp = spool(tmp.path(), 10, NO_BYTES_CAP);
        first_seq = sp.enqueue(b"one").unwrap();
        first_id = sp.pending().unwrap()[0].id.clone();
        sp.ack(first_seq).unwrap();
        assert!(sp.pending().unwrap().is_empty());
    }

    let sp = spool(tmp.path(), 10, NO_BYTES_CAP);
    let second_seq = sp.enqueue(b"two").unwrap();
    let second_id = sp.pending().unwrap()[0].id.clone();

    // seq는 스풀이 비면 1로 되돌아간다 — 그래서 seq 기반 키는 재사용된다.
    assert_eq!(second_seq, first_seq);
    // id는 배치마다 새로 발급되므로 재사용되지 않는다.
    assert_ne!(second_id, first_id, "Idempotency-Key가 재사용됐다");
    assert_eq!(second_id.len(), 36, "uuid v4 형식이어야 한다: {second_id}");
}

#[test]
fn ack_removes_id_file() {
    let tmp = TempDir::new().unwrap();
    let sp = spool(tmp.path(), 10, NO_BYTES_CAP);
    let seq = sp.enqueue(b"a").unwrap();

    let id_path = tmp.path().join(format!("{seq:020}.id"));
    assert!(id_path.exists());

    sp.ack(seq).unwrap();
    assert!(!id_path.exists(), "ack 후 id 파일이 남았다");
    assert!(!tmp.path().join(format!("{seq:020}.batch")).exists());

    // 재-ack도 멱등.
    sp.ack(seq).unwrap();
}

#[test]
fn open_cleans_orphan_id_files() {
    let tmp = TempDir::new().unwrap();
    let seq;
    {
        let sp = spool(tmp.path(), 10, NO_BYTES_CAP);
        seq = sp.enqueue(b"a").unwrap();
    }
    // 배치만 사라진 크래시 잔재 + 배치가 애초에 없는 고아 id.
    fs::remove_file(tmp.path().join(format!("{seq:020}.batch"))).unwrap();
    let orphan = tmp.path().join(format!("{:020}.id", seq + 5));
    fs::write(&orphan, b"6f1c1c5e-0000-4000-8000-000000000000").unwrap();

    let sp = spool(tmp.path(), 10, NO_BYTES_CAP);
    assert!(!sp.pending().unwrap().iter().any(|it| it.id.is_empty()));
    assert!(
        !tmp.path().join(format!("{seq:020}.id")).exists(),
        "배치 없는 id는 정리돼야 한다"
    );
    assert!(!orphan.exists(), "고아 id는 정리돼야 한다");
    assert_eq!(sp.stats().unwrap().items, 0);
}

#[test]
fn missing_id_is_backfilled_and_persisted() {
    let tmp = TempDir::new().unwrap();
    let seq;
    {
        let sp = spool(tmp.path(), 10, NO_BYTES_CAP);
        seq = sp.enqueue(b"legacy").unwrap();
    }
    // 구버전 스풀(또는 크래시) — `.id`가 없다.
    let id_path = tmp.path().join(format!("{seq:020}.id"));
    fs::remove_file(&id_path).unwrap();

    let sp = spool(tmp.path(), 10, NO_BYTES_CAP);
    let issued = sp.pending().unwrap()[0].id.clone();
    assert_eq!(fs::read_to_string(&id_path).unwrap(), issued);
    // 다음 읽기에서도 같은 id(마이그레이션이 영속됐다).
    assert_eq!(sp.pending().unwrap()[0].id, issued);
}
