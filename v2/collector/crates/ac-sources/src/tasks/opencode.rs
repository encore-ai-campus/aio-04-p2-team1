//! opencode 작업 목록 추출기 — `~/.local/share/opencode/opencode.db`의
//! `todo` 테이블 직접 조회. research.md R10 실측 DDL 근거:
//! `(session_id, content, status, priority, position, time_created, time_updated)`,
//! PK `(session_id, position)` — 정렬 키는 position.
//!
//! phase 개념이 없으므로 단일 기본 phase로 정규화한다(data-model.md §정규 모델).
//! 상태값은 매핑 없이 원시 보존(data-model.md 상태 매핑 표 — omp의 blocked→pending
//! 정규화는 omp 전용이다).
//!
//! NoData 의미론 주의: row 0개는 "todo를 한 번도 안 씀"과 "모두 삭제됨"을
//! 구분할 수 없다(삭제는 row 제거라 흔적이 없다). 정직성 원칙상 미수집(NoData)으로
//! 떨어진다 — 허위 빈 목록을 주장하지 않는다.

use ac_core::{TaskItemWire, TaskPhaseWire};
use chrono::{TimeZone, Utc};
use rusqlite::Connection;

use super::{ExtractedTasks, DEFAULT_PHASE_NAME};

/// position 정렬이 끝난 row(content, status, time_updated_ms) 나열 → ExtractedTasks.
/// 순수 함수 — sqlite IO는 `scan_session_todos`에만 있다.
pub fn rows_to_tasks(rows: &[(String, String, i64)]) -> ExtractedTasks {
    if rows.is_empty() {
        return ExtractedTasks::NoData;
    }
    let tasks = rows
        .iter()
        .map(|(content, status, _)| TaskItemWire {
            content: content.clone(),
            status: status.clone(),
        })
        .collect();
    let phases = vec![TaskPhaseWire {
        name: DEFAULT_PHASE_NAME.to_string(),
        tasks,
    }];
    // occurred_at은 정본 엔트리 시각 — 여기서는 가장 최근 갱신된 row의
    // time_updated(ms epoch). 전부 비정상 값이면 None(diff가 스캔 시각으로 대체).
    let occurred_at = rows
        .iter()
        .map(|(_, _, updated)| *updated)
        .filter(|ms| *ms > 0)
        .max()
        .and_then(|ms| Utc.timestamp_millis_opt(ms).single());
    ExtractedTasks::snapshot(phases, occurred_at)
}

/// 세션의 todo row를 position 순으로 읽는다. 테이블 부재·쿼리 실패·row 0개는
/// 모두 NoData — 추출 실패가 세션 스캔 전체를 깨면 안 된다.
pub fn scan_session_todos(conn: &Connection, session_id: &str) -> ExtractedTasks {
    if !crate::localdb::table_exists(conn, "todo") {
        return ExtractedTasks::NoData;
    }
    let mut stmt = match conn.prepare(
        "select content, status, time_updated from todo \
         where session_id=? order by position",
    ) {
        Ok(stmt) => stmt,
        Err(_) => return ExtractedTasks::NoData,
    };
    let rows = stmt.query_map([session_id], |row| {
        Ok((
            row.get::<_, String>(0)?,
            row.get::<_, String>(1)?,
            row.get::<_, i64>(2)?,
        ))
    });
    let Ok(rows) = rows else {
        return ExtractedTasks::NoData;
    };
    let rows: Vec<(String, String, i64)> = rows.flatten().collect();
    rows_to_tasks(&rows)
}

// ── UT-TASK-14: opencode 추출 — 합성 sqlite 픽스처(tempfile) ──

#[cfg(test)]
mod tests {
    use super::*;

    /// research R10 실측 DDL과 동일한 shape의 합성 픽스처.
    fn fixture_db() -> (tempfile::TempDir, Connection) {
        let dir = tempfile::tempdir().unwrap();
        let conn = Connection::open(dir.path().join("opencode.db")).unwrap();
        conn.execute_batch(
            "create table todo(
                session_id text not null,
                content text not null,
                status text not null,
                priority text not null,
                position integer not null,
                time_created integer not null,
                time_updated integer not null,
                primary key(session_id, position)
            );",
        )
        .unwrap();
        (dir, conn)
    }

    fn insert(
        conn: &Connection,
        session: &str,
        content: &str,
        status: &str,
        position: i64,
        updated_ms: i64,
    ) {
        conn.execute(
            "insert into todo values(?,?,?,?,?,?,?)",
            rusqlite::params![session, content, status, "high", position, updated_ms, updated_ms],
        )
        .unwrap();
    }

    fn expect_snapshot(tasks: &ExtractedTasks) -> (Vec<(String, String)>, Option<i64>) {
        match tasks {
            ExtractedTasks::Snapshot {
                phases,
                occurred_at,
                ..
            } => {
                assert_eq!(phases.len(), 1, "phase 없는 에이전트는 단일 기본 phase");
                assert_eq!(phases[0].name, DEFAULT_PHASE_NAME);
                let items = phases[0]
                    .tasks
                    .iter()
                    .map(|t| (t.content.clone(), t.status.clone()))
                    .collect();
                (items, occurred_at.map(|t| t.timestamp_millis()))
            }
            ExtractedTasks::NoData => panic!("expected Snapshot, got NoData"),
        }
    }

    /// 세션별 row 분리 — 다른 세션의 todo는 절대 섞이지 않는다.
    #[test]
    fn extracts_only_rows_for_requested_session() {
        let (_dir, conn) = fixture_db();
        insert(&conn, "ses_a", "task-a", "in_progress", 0, 1_000);
        insert(&conn, "ses_b", "task-b", "pending", 0, 1_000);
        insert(&conn, "ses_a", "task-a2", "pending", 1, 1_000);

        let (items, _) = expect_snapshot(&scan_session_todos(&conn, "ses_a"));
        assert_eq!(
            items,
            vec![
                ("task-a".to_string(), "in_progress".to_string()),
                ("task-a2".to_string(), "pending".to_string()),
            ],
        );
    }

    /// position 정렬 — 삽입 순서가 아니라 position 키 순서다(PK 근거, R10).
    #[test]
    fn rows_are_ordered_by_position_not_insertion_order() {
        let (_dir, conn) = fixture_db();
        insert(&conn, "ses_1", "third", "pending", 2, 1_000);
        insert(&conn, "ses_1", "first", "completed", 0, 1_000);
        insert(&conn, "ses_1", "second", "in_progress", 1, 1_000);

        let (items, _) = expect_snapshot(&scan_session_todos(&conn, "ses_1"));
        let contents: Vec<&str> = items.iter().map(|(c, _)| c.as_str()).collect();
        assert_eq!(contents, vec!["first", "second", "third"]);
    }

    /// 상태 매핑 — 실측값(pending/in_progress/completed)은 그대로, 매핑표 외
    /// 미지 원시값도 변형 없이 보존(data-model.md 상태 매핑 표). omp와 달리
    /// blocked→pending 정규화를 하지 않는다.
    #[test]
    fn statuses_are_preserved_verbatim_including_unknown_values() {
        let (_dir, conn) = fixture_db();
        insert(&conn, "ses_1", "a", "pending", 0, 1_000);
        insert(&conn, "ses_1", "b", "in_progress", 1, 1_000);
        insert(&conn, "ses_1", "c", "completed", 2, 1_000);
        insert(&conn, "ses_1", "d", "blocked", 3, 1_000);
        insert(&conn, "ses_1", "e", "some_future_status", 4, 1_000);

        let (items, _) = expect_snapshot(&scan_session_todos(&conn, "ses_1"));
        let statuses: Vec<&str> = items.iter().map(|(_, s)| s.as_str()).collect();
        assert_eq!(
            statuses,
            vec![
                "pending",
                "in_progress",
                "completed",
                "blocked",
                "some_future_status"
            ],
            "opencode는 blocked 정규화 없이 원시값 보존"
        );
    }

    /// occurred_at은 가장 최근 time_updated — 정본 엔트리 시각 규칙.
    #[test]
    fn occurred_at_is_latest_time_updated() {
        let (_dir, conn) = fixture_db();
        insert(&conn, "ses_1", "a", "pending", 0, 1_700_000_000_000);
        insert(&conn, "ses_1", "b", "pending", 1, 1_700_000_005_000);

        let (_, occurred_ms) = expect_snapshot(&scan_session_todos(&conn, "ses_1"));
        assert_eq!(occurred_ms, Some(1_700_000_005_000));
    }

    /// row 0개는 NoData — 미사용과 전부 삭제를 구분할 수 없어 미수집으로 떨어진다.
    #[test]
    fn empty_session_is_nodata_not_empty_snapshot() {
        let (_dir, conn) = fixture_db();
        insert(&conn, "ses_other", "x", "pending", 0, 1_000);
        assert_eq!(scan_session_todos(&conn, "ses_1"), ExtractedTasks::NoData);
    }

    /// todo 테이블 자체가 없는 DB(구버전 스키마)도 NoData — 스캔을 깨지 않는다.
    #[test]
    fn missing_todo_table_is_nodata() {
        let dir = tempfile::tempdir().unwrap();
        let conn = Connection::open(dir.path().join("opencode.db")).unwrap();
        conn.execute_batch("create table session(id text);")
            .unwrap();
        assert_eq!(scan_session_todos(&conn, "ses_1"), ExtractedTasks::NoData);
    }

    /// fingerprint는 항상 64자 sha256 hex — dedupe 계약.
    #[test]
    fn snapshot_carries_sha256_fingerprint() {
        let (_dir, conn) = fixture_db();
        insert(&conn, "ses_1", "a", "pending", 0, 1_000);
        match scan_session_todos(&conn, "ses_1") {
            ExtractedTasks::Snapshot { fingerprint, .. } => assert_eq!(fingerprint.len(), 64),
            ExtractedTasks::NoData => panic!("expected Snapshot"),
        }
    }
}
