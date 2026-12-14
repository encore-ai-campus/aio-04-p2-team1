# Data Model: 에이전트 작업 목록 — v2 리뷰 반영판

## 정규 모델 (에이전트 중립)

```
TaskSnapshot
├── agent_vocab         string  — 출처 에이전트 어휘 식별자 (collector CLIENT_NAME과 동일: "omp" | "opencode" | "claude-code" | "codex")
├── fingerprint         string  — sha256 hex, 절단 전 정규 구조 기준 (계약서 규격)
├── phases              Phase[] — 빈 배열 = "목록 비워짐" (미수집과 구분)
├── truncated           bool
├── occurred_at         string  — 스캔 시각(수집기 클럭 — 계약서 task-snapshot-event.md 개정 반영) (없으면 스캔 시각)
└── source_observed_at  string  — 수집기 스캔 시각

Phase   = { name: string, tasks: TaskItem[] }
TaskItem = { content: string, status: string }
```

- omp 원본의 `details`/`notes` 필드는 **수집하지 않는다** (FR-012 최소 수집 — 화이트리스트는 content·status뿐)
- 작업 제목(content)이 곧 식별자 — 제목 변경은 삭제+생성으로 보이며 의도된 의미론이다.
  stable id를 가진 소스가 미래에 나타나도 wire에는 content만 실는다(fingerprint 안정성)

## 상태 매핑

| 정규 상태 | omp | opencode (실측값) | claude-code(TodoWrite) | codex(update_plan) |
|---|---|---|---|---|
| pending | pending | pending | pending | pending |
| in_progress | in_progress | in_progress | in_progress | in_progress |
| completed | completed | completed | completed | completed |
| abandoned | abandoned | — | — | — |

- omp 레거시 `blocked` → 수집 시 `pending` 정규화 (omp `withoutBlocked` 동치)
- 매핑표 외 원시값은 변형 없이 보존, UI는 "알 수 없는 상태" 스타일

## 저장 — `run_task_states` DDL (단일 권위)

### SQLite (`schema_sqlite.py`)

```sql
CREATE TABLE IF NOT EXISTS run_task_states (
  run_id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  agent_vocab TEXT NOT NULL DEFAULT '',
  fingerprint TEXT NOT NULL DEFAULT '',
  phases_json TEXT NOT NULL DEFAULT '[]',
  truncated INTEGER NOT NULL DEFAULT 0,
  task_total INTEGER NOT NULL DEFAULT 0,
  task_done INTEGER NOT NULL DEFAULT 0,
  occurred_at TEXT NOT NULL DEFAULT '',
  source_observed_at TEXT NOT NULL DEFAULT '',
  last_event_id TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_run_task_states_org
  ON run_task_states(organization_id, updated_at);
```

### PostgreSQL (`schema_pg.py`)

동일 구조. 차이는 dialect 관례만: `INTEGER` 그대로(boolean 아님 — SQLite와 의미 유지),
텍스트 타입 동일. 기존 스키마가 FK 제약을 쓰지 않는 관례를 따라 FK는 두지 않는다
(삭제 전파는 기존 정리 로직과 같은 방식 — runs 삭제 시 정리 대상에 포함).

### 마이그레이션

- 신규 DB: 두 schema 파일의 CREATE TABLE IF NOT EXISTS로 자동 생성
- 기존 DB: `_run_migration(<다음 버전>, "run_task_states", fn)` 등록 —
  fn은 양쪽 dialect에서 위 DDL을 실행. additive라 롤백 스크립트는 두지 않는다
  (테이블 drop이 필요하면 수동 운영 절차)
- ordering 컬럼은 `occurred_at` — 비교는 전이 규칙 참조

## 투영 갱신 전이 규칙 (v2 단순화 — 종료 타임스탬프 비교 폐기)

```
입력: 검증 통과한 task_snapshot 이벤트 E
현재: run_task_states 행 R (없을 수 있음)

1. R 없음            → 삽입
2. R 있음, E.fingerprint == R.fingerprint → 무시 (중복 재전송 방어)
3. R 있음, E.occurred_at >= R.occurred_at → 갱신
4. R 있음, E.occurred_at <  R.occurred_at → 이력만 저장, 투영 불변
   (재시작·재전송으로 뒤늦게 도착한 과거 상태가 현재를 덮지 않는다)
```

**종료 Run 특례를 두지 않는다 — 폐기된 초안의 timestamp 비교 가드 대신 이 근거:**

1. 종료 세션은 수집기 스캔 대상에서 빠지므로 종료 후 신규 스냅샷은 정상 경로에 존재하지 않는다
2. 보호 대상인 Run 상태(terminal 불변)와 작업 목록은 다르다 — 종료 직후 도착하는
   "종료 직전 최종 목록"은 퇴행이 아니라 정확한 최종 상태의 지연 도착이다. 막으면
   US1 승인 시나리오 3(종료 시 마지막 목록 보존)이 깨진다
3. 위 규칙 3·4가 시간 순서를 강제하므로, 과거 스냅샷 재전송은 어차피 투영을 못 바꾼다

## 읽기 모델

### collection_state 3치 (FR-008 v2)

```
collected      — 투영 행 있음 (phases 빈 배열이면 "비워진 목록"이라는 수집된 사실)
not_available  — 투영 행 없음 + 에이전트가 미지원 목록에 없음
unsupported    — 투영 행 없음 + agent_vocab이 서버의 미지원 레지스트리에 있음
```

- 미지원 레지스트리: 서버 상수 테이블 (초기값: 조사 미완료인 `gemini`/`antigravity` 계열)
- **정직성 한계 명시**: "지원하지만 아직 todo를 안 쓴 세션"과 "수집기가 구버전"은
  서버가 구분할 수 없다 — 둘 다 not_available로 표시하고 UI 카피는 원인을 단정하지 않는다
  ("수집된 작업 목록이 없습니다" — 왜인지는 말하지 않음). FR-008의 원래 요구는
  이 한계 내에서만 충족된다

### 조회

- `GET /api/v1/runs/{id}/tasks` — 투영 행 + collection_state. 감사 로그는 기존
  run 상세 조회와 동일 정책(별도 추가하지 않음)
- `GET /api/v1/runs` 목록 — `task_progress: {done, total} | null`, LEFT JOIN 1회로
  일괄 조회 (per-row N+1 금지). null이면 미표시

## 버전 스큐 정책

- **배포 순서 강제: 서버 먼저, 수집기 나중.** 신 수집기+구 서버 조합은 지원하지 않는다
- 그럼에도 발생하면: 구 서버는 자유 문자열 type을 events 이력으로 저장하므로 payload는
  보존된다. 서버 업그레이드 시 1회성 재투영 마이그레이션이 events에서
  `type='task_snapshot'`을 occurred_at 순으로 읽어 투영을 재구축한다 — 영구 공백 방지
- 구 수집기+신 서버: 해당 이벤트가 없을 뿐 무해 — not_available로 정직 표시
