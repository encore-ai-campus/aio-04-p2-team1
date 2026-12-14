# Research: 에이전트 작업 목록 수집·표시

Phase 0 리서치 — 모든 항목은 실제 코드·실데이터로 검증됨 (2026-12-12).

## R1. omp 작업 목록 추출 의미론 (핵심 참조 구현)

**Decision**: omp 추출기는 omp 자체의 `getLatestTodoPhasesFromEntries`(`packages/coding-agent/src/tools/todo.ts`)를 Rust로 정확히 이식한다.

검증된 정식 알고리즘 (omp `session-entries.ts` 실제 코드 확인 — v2 정정):

1. **리프 해석** (`resolveSessionLeafId` 포트 — naive "마지막 엔트리" 규칙이 아님):
   ```
   last = 파일 순서상 마지막 엔트리
   leaf = last.activeLeafId (필드가 존재하면) 그렇지 않으면 last.id
   leaf가 null이면 → 분기 없음(클리어된 세션), 추출 중단
   leaf == last.id 이거나 leaf가 id 집합에 존재하면 → 그것이 리프
   아니면(캡처된 리프가 롤백 등으로 소실) → 최신 자기선택 엔트리로 폴백:
     뒤에서부터 activeLeafId 필드가 없는(자기 자신을 선택하는) 첫 엔트리의 id
   ```
   근거: 늦게 도착한 usage·백그라운드 결과 엔트리는 append 시점의 활성 리프를
   `activeLeafId`에 캡처해 기록한다 — 이들은 분기를 진행시키지 않는다.
   실측: 12,063 엔트리 중 196개(model_usage)가 activeLeafId 보유 — 실재하는 패턴.
2. **분기 복원**: 리프에서 `parentId`를 따라 루트까지 역행(방문 집합으로 사이클 방어 —
   손상 파일 대비)한 것이 활성 분기. 파일 단순 역순 스캔은 버려진 분기를 주울 위험(실측:
   11,755 엔트리 세션의 체인 길이 11,552)
2. **분기를 뒤에서부터(최신→과거) 탐색**, 첫 매칭 엔트리가 정본:
   - `type=custom, customType=user_todo_edit` → `data.phases` (사용자 수동 편집 — 도구 결과보다 우선)
   - `type=message, role=toolResult, toolName=todo, isError≠true, details.op≠"view"` → `details.phases`
   - (view는 읽기라 상태 무관, 에러 배치는 원자적으로 폐기돼 커밋 없음 — 둘 다 제외가 omp 정답)
3. **정규화**: 레거시 `blocked` 상태는 `pending`으로 읽는다(`withoutBlocked`).
4. **스키마**: `phases: [{name: string, tasks: [{content: string, status, details?, notes?}]}]`,
   status ∈ `pending | in_progress | completed | abandoned`
5. **지문(v2 정정)**: wire fingerprint는 `sha256(compact JSON)` — omp의 원문 JSON
   fingerprint를 그대로 쓰면 phases가 클 때 페이로드가 두 배로 부풀어 폐기.
   정규화 구조(배열 순서 유지, 키 생성 순서 고정)는 동일하게 쓰되 해시만 전송한다.
   서버는 불투명 키로만 취급(재계산 불필요 — 절단 전 값이라 어차피 검증 불가).
6. 실측 확인: 실제 세션에서 todo toolResult 50건, `details:{op,phases,storage}` 구조 확인.
   `todo_hud_state` 커스텀 엔트리는 HUD 표시상태 메타데이터일 뿐 정본이 아니다
   (다만 fingerprint에 전체 구조가 JSON으로 박혀 있어 보조 검증재로 쓸 수 있다).

**Alternatives considered**:
- `todo_hud_state` fingerprint만 파싱 — 기각: HUD가 한 번도 표시 안 된 세션(비대화형 실행)에서는
  엔트리가 없을 수 있고, omp가 정본으로 쓰는 경로가 아님
- TODO.md 파싱 — 기각: TODO.md는 import/export 통로일 뿐 세션 상태의 정본이 아님

## R2. 전송 방식 — first-class 이벤트 타입

**Decision**: 새 정식 이벤트 타입 `task_snapshot`을 도입한다. `custom:*` 패스스루는 쓰지 않는다.

**Rationale**:
- 서버 `events` 테이블은 type이 자유 문자열이라 custom도 저장은 되지만, `run_step`과 동급의
  payload 계약 검증(`ingestion.py`의 `_validate_run_step_payload` 패턴)을 적용하려면
  정식 타입이 맞다. 쓰레기 payload를 영구 저장하지 않는 것이 constitution III에 부합.
- 조회는 이벤트 이력 검색이 아니라 Run 단위 현재 상태 질의가 주 usage — 투영 테이블이 필요하고,
  투영은 타입을 명시적으로 알아야 한다. custom은 "투영하지 않는다"는 뜻의 경로라 요구와 모순.
- 이벤트 이력(events 테이블) + 현재 상태 투영(신규 테이블) 이원은 기존
  `run_state_changed` → events + runs.status 투영과 동일한 확립된 패턴.

**Alternatives considered**: `custom:task_snapshot` (서버 무수정 착수 가능하나 투영 불가·검증 없음 — 기각),
run_step 재사용 (의미론이 다름 — step은 발생한 실행, task는 계획 상태 — 기각)

## R3. 서버 저장 — 최신 상태 투영 테이블

**Decision**: `run_task_states` 투영 테이블 신설 (run당 1행, latest-wins) + events 테이블에 이력 보존.

**Rationale**:
- 기존 스키마 확인: `runs`(상태 투영), `events`(append-only 이력, receive_cursor 단조), `usage_records` 구조.
  작업 목록의 주 읽기 패턴 "이 Run의 현재 목록"은 이벤트 이력 scan으로는 부적합 — 투영이 정답.
- 종료 가드: constitution VI — 종료 Run에 뒤늦은 이벤트로 상태를 되돌리지 않는다.
  기존 run_state 투영과 같은 규칙을 `run_task_states` upsert에 적용.
- 부재 의미론: 투영 행 없음 = 미수집(구버전 수집기/미지원 에이전트), 행 있고 phases 빈 배열 = 목록 비워짐.
  둘은 API 응답에서 구분된다(FR-008).

## R4. 수집기 dedupe — 기존 signature 패턴 재사용

**Decision**: `SessionTrack`에 task fingerprint 필드를 추가하고, 스캔 시 fingerprint가 바뀐 세션만
`task_snapshot` 이벤트를 발행한다.

**Rationale**: `ac-state`의 `SessionTrack{signature,...}`가 이미 "변할 때만 발행"을 구현하고 있고
(diff_snapshots), 작업 목록은 세션 상태와 무관하게 바뀔 수 있어 별도 fingerprint 트랙이 필요하다.
새 메커니즘을 만들 이유가 없다.

## R5. 에이전트별 데이터 소스 (실측 완료)

| 에이전트 | 소스 | 실측 결과 | 추출 방식 |
|---|---|---|---|
| omp | 세션 JSONL toolResult/`user_todo_edit` | ✅ 실데이터 확인(50건/세션) | R1 알고리즘 이식 |
| opencode | `~/.local/share/opencode/opencode.db` todo 테이블 | ✅ 실제 row 확인 | SQL read-only. `(session_id, position)` PK, content/status/priority 직접 매핑. 수집기에 SQLite 읽기 기반(`localdb.rs`)이 이미 있음 |
| Claude Code | 트랜스크립트 JSONL TodoWrite tool_use input | ✅ 형식 확정(로컬 실사용 파일 부족 — 코드 패스는 확립) | 최신 TodoWrite 호출의 `input.todos` 배열. phase 없음 → 단일 phase로 정규화 |
| codex | rollout `update_plan` 호출 | ⚠️ 존재하나 최근 100세션 사용 0건 | 실사용이 드물어 우선순위 최하. 구현은 claude와 동형(최신 호출 상태) |
| gemini/antigravity | 미검증 | ❓ conversations 디렉터리가 로컬에서 비어 있음 | 조사 후 결정 — 미지원 명시 표기가 기본 |

## R6. 웹 표시 — 기존 runs 기능 확장

**Decision**: `web/src/features/runs/`에 TaskList 패널을 추가하고, 진행 요약은 RunsPage 목록에 칩으로.

- 기존 `StepTrace.tsx`가 run_step 이벤트를 방어적 파싱(`parseRunStep` — 유효하지 않으면 null)해
  표시하는 패턴을 그대로 따른다. 작업 목록도 동일하게 방어적 렌더링.
- 시각 언어는 omp HUD의 의미론(phase 그룹, 체크박스 상태, 진행 수치)을 가져오되
  Tailwind 기반 기존 디자인 시스템에 맞춘다 — 터미널 스파인 아트는 이식하지 않는다.
- 갱신(v2 정정): 웹은 SSE가 아니라 `useApi(..., RUNS_POLL_MS=15000)` 폴링이다
  (실제 코드 확인 — SSE 인프라 주장은 오류였음). v1은 폴링을 그대로 쓰고,
  `/runs/{id}/tasks` 응답을 기존 detail 폴링에 포함시키거나 같은 주기로 폴링한다.
  반영 지연은 "수집 2 주기 + 폴링 최대 15초"가 현실적 상한이며 SC-001도 이에 맞춘다.

## R7. 상한·캡

**Decision**: phase당 task 200개, 전체 500개, 제목 500자, phases payload 64KB — 초과분은
절단하고 `truncated: true` 플래그. ingestion의 기존 방어적 캡 패턴(`_TYPE_MAX` 등)과 동일 철학.

## 미해결 잔여 사항 (tasks 단계에서 결정)

- opencode status 어휘(`in_progress` 실측 확인)의 전체 집합 — 실데이터 추가 관찰 후 매핑표 확정
- gemini/antigravity task 개념 유무 — P3 착수 시 조사
- 비대화형 omp 실행(`-p`)에서 todo 사용 빈도 — 낮을 것으로 예상, 표시 부재가 정상인 케이스


## R8. 수집기 내부 데이터 흐름 타입 결정 (v2 — 블로커 해소)

**Decision**:
1. `ac-core/src/event.rs`에 wire 타입을 둔다: `TaskItemWire{content,status}`,
   `TaskPhaseWire{name,tasks}`, `TaskSnapshotWire{phases,fingerprint,truncated,agent_vocab,source_observed_at}`.
   `EventPayload`에 `pub task_snapshot: Option<TaskSnapshotWire>` 추가
   (`skip_serializing_if=None` — flat scalar 관례의 유일한 중첩 예외, 계약상 필요).
   `EventType::TaskSnapshot`은 수동 serde 4곳(as_str/Serialize/Deserialize/테스트)에 추가.
2. `ac-sources` 내부 모델은 wire보다 부호가 풍부: `ExtractedTasks = enum { NoData, Snapshot{phases, fingerprint, occurred_at} }`
   — NoData/Snapshot 빈배열/Snapshot 정상 3치 구분이 미발행 계약의 핵심.
3. 공유 `Snapshot` struct(claude.rs)에 `pub tasks: ExtractedTasks` 필드 추가
   (모든 에이전트 어댑터가 공유하므로 omp 전용 경로를 만들지 않는다).
   scan이 채우고 diff가 fingerprint를 `track.task_fingerprint`와 비교해 다르면
   wire 타입으로 변환해 `task_snapshot` 이벤트 발행 + 트랙 갱신.
4. `SessionTrack.task_fingerprint`: `#[serde(default)] Option<String>` —
   가산적 선택 필드라 STATE_SCHEMA bump 불필요, 구버전 state JSON과 호환.

## R9. claude tail-read 한계 (P3 수용 사항)

claude.rs는 head 128KB + tail 512KB만 읽는다(실제 확인). 최신 TodoWrite가 이 창 밖에
있으면 그 스캔에서는 미수집 — **수용한다**. 근거: 세션은 성장하며 최신 TodoWrite는
통상 최근부에 있고, 한계 초과 시 허위 표시가 아니라 not_available로 떨어져 정직성은 유지.
full-scan 옵션은 P3 착수 시 비용 측정 후 별도 결정.

## R10. opencode 확인 완료 (v2)

- todo 테이블 DDL 실측: `(session_id, content, status, priority, position, time_created, time_updated)`,
  PK `(session_id, position)` — 정렬 키는 position
- 수집기의 session_key가 DB의 session id와 동일(테스트 픽스처 "ses_1"로 확인) — 조인 불필요,
  `WHERE session_id=?` 직접 조회
- 실측 status 값: `in_progress`, `completed` — 나머지 어휘는 미지 원시값 보존 원칙으로 커버
