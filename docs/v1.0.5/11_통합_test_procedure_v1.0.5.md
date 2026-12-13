# 11. 통합_test_procedure

| 항목 | 값 |
|---|---|
| 문서 버전 | 1.0.5 |
| 기준일 | 2026-12-11 |
| 제품 | agentcenter |
| 문서 상태 | AS-BUILT — 실행 가능한 pytest 절차로 갱신 |
| 테스트 상태 | `tests/integration` 161건 + `tests/contract` 41건 통과(전체 1616건, 0 failed, 6 skipped, 2026-12-09 최종 실측). IT-022 미실행·IT-023 전체 절차 blocked |

## 1. 목적과 준비

10 문서 IT-001~IT-023에 대응하는 통합·계약 테스트의 실행 절차다.
현재 구현은 FastAPI TestClient + 테스트 SQLite + 모형 의존성으로 동작하며
v1.0.0이 상정한 "향후 임시 PostgreSQL·모형 OIDC·모형 커넥터" 환경은
`tests/conftest.py` fixture가 이미 제공한다.

API prefix는 `/api/v1`. 변경 POST는 `Idempotency-Key`를 요구하는 라우터 계약을 따른다
(단, `claim`·`authorize-write`·enroll 계열은 계약 테스트로 고정된 예외 — DEVIATION-1 참조).
202 응답은 접수이며 job/domain resource의 최종 상태를 별도 조회한다.
v1.0.3 추가: `api/app.py`의 `idempotency_release_middleware`가 핸들러 오류 종료 시
pending 멱등 claim을 자동 해제한다 — 테스트에서 오류 경로 후 동일 키 재시도가
`idempotency_in_progress`로 고착되지 않는지 함께 관찰할 수 있다.

인터프리터 주의: `.python-version`이 없어 기본 `uv run`이 Python 3.15를 선택하면
모듈 import가 실패한다. 모든 명령에 `--python 3.12`를 지정한다.

## 2. 공통 실행 순서

1. 실행 commit·인터프리터·fixture 버전을 기록한다(`git rev-parse HEAD`, `--python 3.12`).
2. 전체 통합 실행: `uv run --python 3.12 --extra dev pytest tests/integration -q`.
3. 계약 대조: `uv run --python 3.12 --extra dev pytest tests/contract -q`.
   OpenAPI 경로·메서드·enum 어휘·오류 코드가 `docs/v1.0.5/06_API_설계서_v1.0.5.md`·`07_DB_설계서_v1.0.5.md`와 정합한지 확인한다.
4. 계층 경계(신규): `uv run --python 3.12 --extra dev pytest tests/architecture -q`.
   store/services/workers의 상위 계층 역참조가 없는지 AST로 검사한다(spec 008).
5. 단일 파일 회귀: `pytest tests/integration/test_conflict_merge.py -q` 형식.
   특정 케이스는 `::test_name` 지정.
6. 결과 해석: passed/failed/error/skipped를 구분하고 skip·xfail은 미검증으로 별도 집계한다.
7. 실패 시 `-x --tb=short`로 첫 실패 재현 → fixture가 만든 임시 DB·artifact만 정리한다.
8. 실 플랫폼 항목(IT-022, IT-023 전체 절차)은 이 절차로 실행하지 않는다 — §4의 별도 조건을 따른다.

## 3. 케이스별 수행·관찰 절차

각 케이스의 실제 수행은 대응 테스트 함수가 구현한다. 상태는 2026-12-09 전체 스위트 통과 기준.

### IT-001 로그인·CSRF·역할 → `tests/integration/test_auth_isolation.py` — 통과
세션 없는 GET /me, CSRF 없는 변경, 읽기 사용자의 승인 시도가 각각 401/403으로 거부되고
감사 기록에 비밀이 없음을 확인한다. 역할 순위는 viewer < approver < operator
(`api/deps.py::ROLE_RANK`) — admin 역할은 존재하지 않는다.

### IT-002 조직 격리 전 경로 → `tests/integration/test_auth_isolation.py`, `test_observability.py` — 통과
org-A 세션으로 B의 assets/operations/runs/audit/jobs·SSE를 조회해 404·목록 제외·스트림 비노출을 확인한다.
v1.0.3 추가 관찰점: connector 자격증명으로 `organization_id`/`machine_id`/`connector_id`를
본문에 주장(claim)해 바인딩과 다르게 보내면 403 `forbidden` + `observability_ingest_rejected`
(deny) 감사가 남는다(`api/routers/observability_ingest.py::_reject_claimed_bindings`).

### IT-003 일회 등록·철회 → `tests/integration/test_enrollment_lifecycle.py` — 통과
enrollment 토큰 재사용·만료 후 등록·revoke 후 poll/heartbeat/event/result 제출 거부를 확인한다.
v1.0.3 계약: `POST /api/v1/connector-enrollments`는 operator+가 조직 스코프에서 확인한
`machine_id`에 묶인 10분 일회용 토큰을 발급하고, `POST /api/v1/connectors/enroll`이 토큰을
원자 소비해 credential 원문을 1회만 반환한다. 두 경로는 Idempotency-Key 비적용 예외다.

### IT-004 자산 검색·고정 import → `tests/integration/test_asset_import.py` — 통과
POST /asset-imports의 202·job 폴링 완료·고정 source_ref/content_hash 생성·검색 필터를 확인한다.

### IT-005 README 비동기 번역 → `tests/integration/test_readme_analysis.py` — 통과
POST /readme-analyses 202→job 완료 조회에서 원문·버전·명령 보존과 부분 입력 표시를 확인한다.

### IT-006 검사 격리·한계 → `tests/integration/test_scans.py` — 통과
악성 README·스크립트 fixture로 스캔 격리·근거/범위 저장·failed/불완전 scan의 apply 차단을 확인한다.

### IT-007 충돌·MCP 정체성 → `tests/integration/test_conflict_merge.py`, `tests/contract/test_conflict_merge_contract.py` — 통과
POST /conflict-checks 202→job→결과 조회에서 정확 중복/유사/상충 분리·다른 인증 유지·삭제 영향을 확인한다.

### IT-008 Skill 파생 통합 → `tests/integration/test_conflict_merge.py`, `test_operations_lifecycle.py` — 통과
POST /merge-proposals→PATCH→재scan→승인→merge_apply 흐름에서 새 revision 검사·원본 불변·
plan_hash 결합·license mismatch 차단을 확인한다.

### IT-009 단일 대상 변경 수명 → `tests/integration/test_operation_lifecycle.py`, `test_operations_lifecycle.py` — 통과
operations→scan→approval-request→approve→apply→claim→results 전 구간의 원장과
백업·재조회 증거 없는 completed 금지를 확인한다.

### IT-010 승인 후 해시·drift → `tests/integration/test_hash_drift_block.py` — 통과
승인 후 artifact/plan/expected_configuration 변조와 쓰기 직전 drift 주입이 각각 409 차단·쓰기 0회임을 확인한다.

### IT-011 dispatch 원자성·재시작 → `tests/integration/test_queue_dispatch.py`, `test_hash_drift_block.py` — 통과
outbox 커밋 전후 중단·재기동 fixture에서 승인 없는 command 부재·유실·중복 쓰기 없음을 확인한다.

### IT-012 claim 경쟁·lease → `tests/integration/test_command_claim_lease.py` — 통과
두 worker 동시 claim의 단일 승자·lease 만료 재claim·이전 fence 결과 거부·중복 결과 1회 반영을 확인한다.

### IT-013 승인·capability·철회 경합 → `tests/integration/test_hash_drift_block.py`, `test_change_ops_review_fixes.py`, `test_fixdiff_grant_revoke.py` — 통과
승인 만료·철회·capability 하향·해시 drift·lease 만료·epoch 불일치 주입 시 authorize-write 거부와
해당 단계 쓰기 0회·one-step grant의 step/purpose 재사용 거부를 확인한다.
권한 응답↔물리 쓰기 사이의 짧은 race 창은 원자성 비보장으로 기록한다(v1.0.0 한계 유지).

### IT-014 다중 머신 부분 실패 → `tests/integration/test_partial_failure.py`, `test_command_results.py` — 통과
M1 성공·M2 실패·M3 미적용 결과가 전체 partial·대상별 result·백업 해시로 기록되고
자동 전면복구가 없음을 확인한다.

### IT-015 취소·재시도 → `tests/integration/test_cancel_retry.py` — 통과
적용 전 작업은 cancelled, 적용 중 일부 성공 작업은 재조회 후 partial 등으로 기록되고
재시도가 새 operation+`parent_operation_id`를 갖는지 확인한다.

### IT-016 명시적 복구 → `tests/integration/test_rollback_flow.py` — 통과
POST rollback→별도 승인→복구 실행→재조회→rolled_back 흐름과 복구 실패 시 증거 보존·
snapshot 소실 시 restore_impossible을 확인한다.

### IT-017 관제 중복·역순·단절 → `tests/integration/test_observability.py` — 통과
이벤트 batch의 중복·seq 역순·epoch 변경·heartbeat 중단·재전송에서 중복 집계 없음·
terminal 불변·stale/offline과 run 분리·손실 표시를 확인한다.
v1.0.3 추가: collector 측 결정적 event_id(`connector/collector_common.py::_event_id`)와
4MiB 응답 상한·리다이렉트 거부는 커넥터 단위 테스트가 커버한다(08 §3).

### IT-018 SSE 재개·410 → `tests/integration/test_observability.py`, `tests/unit/test_observability_connection_sse.py` — 통과
정상 Last-Event-ID 재연결의 cursor 이후 이벤트만 수신과 만료 cursor의 410 resync 지시를 확인한다.
브라우저 클라이언트 재개는 `web/src/hooks/useEventStream.ts` 구현 —
순수 로직은 `web/src/features/*/model.test.ts`(vitest)가 커버하고 브라우저 자동화는 미실행.

### IT-019 모델·사용량 근거 → `tests/integration/test_observability.py` — 통과
requested/configured/observed 모델·null 토큰의 출처 보존과 manual-agents POST/PATCH/GET에서
evidence=manual·response_model=null·서버 기록 confirmed_by/last_confirmed_at·Run 미생성을 확인한다.
v1.0.3 추가 조회면: `GET /api/v1/sessions`·`GET /api/v1/usage/summary`(days=1..90,
viewer+)가 `api/routers/observability/{sessions,usage}.py`에 구현됐다 — 세션 뷰·토큰 사용량
페이지의 백엔드이며 기존 관측 계약 테스트가 계약을 커버한다.

### IT-020 공유 MCP 제거 → `tests/integration/test_shared_mcp_preserved.py` — 통과(모형 범위)
P1 disconnect·remove 계획·승인·재조회에서 P2 연결·프로세스·파일 무단 삭제 없음과
disconnect/파일삭제 구분을 모형 수준에서 확인한다. 실 MCP 서비스 대상은 미검증.

### IT-021 감사·보존·오류 → `tests/integration/test_audit_trail.py` — 통과
성공/거절/오류 작업의 행위자·대상·해시·결과 연결·canary 비밀 미포함·삭제표식 추적을 확인한다.
v1.0.3 확인: `redacted_details`는 `services/audit.py::sanitize_details`로 기록 시점 마스킹,
audit-logs 라우터는 읽기 전용(append-only).

### IT-022 실제 플랫폼 옵트인 → **미실행**
실행 조건: `docs/experiments/IT-022_windows_skill.md`의 승인된 Windows 검증머신·임시 전용 경로·
개별 승인. Claude Code/Gemini CLI 검증 조합의 목록·설치·삭제·원복 대조 후에만 해당 capability를
`verified_auto`로 기록한다. ChatGPT 웹은 안내·수동 유지. 현재 실행하지 않는다.
v1.0.3 비고: `connector/`의 로컬 수집기(devin·claude_code·codex·gemini/antigravity·local_agent)는
관측 전용이며 IT-022의 쓰기 검증 범위와 무관하다.

### IT-023 격리 DB·artifact 복원과 과거 권한 재생 차단 → **통과(로직) / blocked(전체 절차)**
실행된 부분: `tests/integration/test_recovery_epoch.py`(epoch 상승 시 과거 command·apply dispatch·
rollback execute의 외부 쓰기 0회), `tests/integration/test_it023_restore.py`.
미실행 부분: 전용 테스트 PostgreSQL+격리 artifact 저장소+네트워크 차단 환경에서의 backup A 실제 복원·
manifest/hash 대조·삭제표식 반영·키 회전·과거 권한 재생 차단(`docs/ops/test-results.md` §3).
재개 조건: 전용 PG 환경 확보. 운영 DB·운영 connector 연결 금지 원칙은 그대로다.

## 4. 종료·기록·재검증

- 합격: 기대 상태·부수효과·권한 범위·비노출 조건이 모두 맞고 pytest 통과 증거가 있을 때만 기록한다.
- 실패: FAILED 노드 ID·재현 명령·fixture commit을 남기며 비밀 원문은 첨부하지 않는다.
- 차단: 전용 환경 부재(IT-022·IT-023 전체 절차)·runner 미확정(UI 브라우저 계층)은 blocked/미실행으로 기록하고
  통과 분모에서 제외해 전체 완료처럼 보고하지 않는다.
- 재검증: 결함 수정 후 해당 파일 우선 실행 → `tests/integration`+`tests/contract` 회귀 → ruff/mypy.
- 현재 결과: 전체 스위트 1616건 통과·0 failed·6 skipped(2026-12-09 최종). IT-022 미실행, IT-023 전체 절차 blocked,
  브라우저 UI 자동화 전체 미실행(vitest model 계층 256건은 `web`에서 별도 실행).
