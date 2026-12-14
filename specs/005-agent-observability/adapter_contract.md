# 관제 이벤트 어댑터 계약 (spec 005 — T026/T054 산출물)

`spec.md` Edge Cases의 NEEDS CLARIFICATION 3건에 대한 구현 결정 기록.
코드 단일 기준은 `src/agentcenter/services/run_projection.py`의 상수와
`src/agentcenter/services/ingestion.py`의 검증 규칙이다 — 이 문서와
코드가 어긋나면 코드를 수정하고 이 문서를 갱신한다.

## 1. 이벤트 type ↔ Run 상태 매핑표

| event type | Run 상태 투영 | 비고 |
|---|---|---|
| `session_started` | (Run 아님) agent_session.started_at | 세션 수명주기 |
| `session_ended` | (Run 아님) agent_session.ended_at | 세션 수명주기 |
| `run_created` | run upsert; payload.status 또는 기본 `queued` | 실행 단위 생성 |
| `run_state_changed` | payload.status ∈ 9종 enum → 투영 | 주 상태 전이 |
| `run_completed` | `completed` (terminal) | |
| `run_failed` | `failed` (terminal) | |
| `run_cancelled` | `cancelled` (terminal) | |
| `usage_reported` / `usage_recorded` | 상태 변경 없음 → usage_records만 | null≠0 |
| 기타/미지 type (`custom:*` 포함) | 이력만 보존, 투영 없음 | 확장 여지 |

Run 상태 enum: `unknown/idle/queued/running/waiting_input/waiting_approval/
completed/failed/cancelled`. terminal = completed·failed·cancelled —
불변이며 뒤늦은 이벤트는 events 이력에만 남는다.

역순·epoch 규칙:
- 같은 `source_epoch`에서 `source_sequence` 감소 → 역순: 이력만, 상태·
  모델 필드 불변.
- `source_epoch` 변경 → 새 스트림 세대로 투영 허용(커넥터 재시작 계약).
- sequence/epoch 결측 → 순서 비교 불가 → 투영 허용(보수적 수용).

## 2. batch 부분 수용 정책 (결정)

- 봉투 오류(`events` 배열 부재, 배치 크기 초과, JSON 파싱 실패,
  바인딩 주장 불일치) → 요청 전체 4xx 거부.
- 항목 단위 스키마 위반 → 해당 항목만 `rejected`, 유효분은 처리.
  응답은 항상 200 + `results[]`에 항목별
  `accepted|duplicate|conflict|rejected|unresolved`와 사유.
- `conflict`(같은 event_id·다른 payload)는 저장하지 않고
  `audit_logs`에 `observability.event_conflict`(decision=deny) 기록.

## 3. 크기·속도 상한 (T054 — 운영 설정 확정안)

| 설정 | 기본값 | env |
|---|---|---|
| `observability_batch_max_events` | 200 events/요청 | `AGENTCENTER_OBSERVABILITY_BATCH_MAX_EVENTS` |
| `observability_event_payload_max_bytes` | 32 KiB/이벤트 | `AGENTCENTER_OBSERVABILITY_EVENT_PAYLOAD_MAX_BYTES` |
| `observability_event_retention_days` | 30일 | `AGENTCENTER_OBSERVABILITY_EVENT_RETENTION_DAYS` |
| `observability_batch_per_minute` | 600 req/분/connector | `AGENTCENTER_OBSERVABILITY_BATCH_PER_MINUTE` |
| `sse_poll_seconds` / `sse_keepalive_seconds` | 1.0 / 15.0 | `AGENTCENTER_SSE_*` |

- 페이지 크기: 목록 API 공통 default 50 / max 200
  (`_LIMIT_DEFAULT`/`_LIMIT_MAX`, 06 §1 커서 규약).
- SSE 동시 연결 상한은 아직 미설정 — 단일 uvicorn 워커 기준 이벤트 루프
  점유를 고려해 리버스 프록시 측 연결 제한을 권장(12 §9 파일럿 기준선 후
  수치 확정).
- 30/90/300초 heartbeat 경계는 `conn_stale_after_seconds`/
  `conn_offline_after_seconds`로 주입 가능(UT-025 경계와 정합).

## 3-1. 수집 검증 상한·레이트리밋·보존 (구현 결정)

- `observability_batch_per_minute`은 `/heartbeats`·`/events/batch` 모두에
  connector_id 단위 슬라이딩 윈도우(appctx._rate_hit)로 적용한다 —
  0 이하로 설정하면 해제. 인메모리라 단일 프로세스 인스턴스 기준이며,
  다중 인스턴스 배포에서는 인스턴스별 독립 집계된다(프록시 측 제한 병행).
- 이벤트 type은 ≤128자·CR/LF 금지, id/session_id/run_id/source_epoch/
  agent_id/project_id는 ≤256자, occurred_at은 ISO8601 파싱 가능해야
  한다 — 위반 항목은 rejected(부분 수용). SSE emit 측에서도 type의
  CR/LF를 제거·128자로 캡하는 이중 방어를 둔다.
- events 보존(30일)은 상주 워커가 없어 ops 스크립트로 제공한다:
  `uv run python scripts/purge_observability_events.py [--retention-days N]
  [--dry-run] [--db <sqlite|pg-dsn>]` — cron/systemd timer 주기 실행 권장.
  삭제는 events 원문만 — receive_cursor 단조성·SSE 410 재동기화 경로는
  유지되고 usage_records/runs/agent_sessions는 보존한다.

## 4. heartbeat Idempotency-Key (결정)

`POST /heartbeats`는 Idempotency-Key를 **요구하지 않는다**(선택 적용).
근거: last_seen_at 갱신은 본질적으로 멱등이며, 재연결 폭주 시 422로
차단하면 안 된다. `POST /events/batch`는 FR-OBS-020에 따라 필수.

## 5. agent 해석 우선순위 (구현 결정)

1. 이벤트 최상위 `agent_id` — 조직 내 존재 검증, 틀리면 추측 바인딩 없이
   미해석 처리.
2. `payload.client_name` — (org,machine,client_name)의 connector-mode
   agent 조회, 없으면 evidence=observed로 실측 생성.
3. 둘 다 없으면 이벤트는 저장하되 `resolved_*`를 비워 투영하지 않는다
   (`unresolved`) — fabricated binding 금지.

## 6. project_id 해석 (구현 결정)

- 이벤트 최상위 `project_id`(또는 `payload.project_id`)가 조직 내 실제
  프로젝트를 가리키면 agent_session.project_id에 바인딩한다 — 최초
  바인딩만 유지하고 이후 이벤트로 덮어쓰지 않는다. 조직에 없는
  프로젝트 주장은 바인딩하지 않는다(GET /runs?project_id= 필터의
  실제 데이터 소스).
