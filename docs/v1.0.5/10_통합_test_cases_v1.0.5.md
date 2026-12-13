# 10. 통합_test_cases

| 항목 | 값 |
|---|---|
| 문서 버전 | 1.0.5 |
| 기준일 | 2026-12-11 |
| 제품 | agentcenter |
| 문서 상태 | AS-BUILT — 케이스별 실제 테스트 파일·실행 결과 반영 |
| 테스트 상태 | `tests/integration` 수집 161건 + `tests/contract` 41건 통과(전체 1616건, 0 failed, 6 skipped, 2026-12-09 최종 실측). IT-022 미실행, IT-023은 로직 통과·전용 PG 절차 blocked. 근거: `docs/ops/test-results.md` §3, `specs/003-change-operations/gate-review.md`, `specs/004-conflict-merge/G4_EVIDENCE.md`, `specs/005-agent-observability/g5_evidence.md` |

## 1. 범위와 판정

v1.0.0의 IT-001~IT-023을 현재 `tests/integration/`·`tests/contract/` 구현에 매핑한 AS-BUILT 문서다.
FastAPI TestClient·SQLite 테스트 DB·모형 OIDC/커넥터/모델로 계약을 검증한다.
`tests/contract/`는 OpenAPI 노출·enum 어휘·오류 계약의 정적 대조이며 통합 실행에 포함된다.
v1.0.3에서 `tests/architecture/test_layering.py`(계층 경계 1건)가 전체 스위트에 추가됐다 —
통합 계층이 아니라 정적 구조 검증이며 `pytest tests/architecture`로 단독 실행 가능하다.

상태 값: **통과** = 대응 테스트 존재·전체 스위트 통과 포함. **통과(모형 범위)** = 모형/페이크 의존성
수준에서만 검증되며 실 플랫폼·실기기 증거는 아님. **미실행**·**blocked**는 통과로 집계하지 않는다.

심각도·fixture·request_id·비밀 제거 증거 규칙은 v1.0.0 §1과 동일하다.

## 2. 케이스

### IT-001 로그인·CSRF·역할
- 요구: AC-AUTH-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/integration/test_auth_isolation.py`(6건). 세션·CSRF·역할별 401/403과 감사 비밀 부재.
  역할 모델은 `viewer < approver < operator`(`api/deps.py::ROLE_RANK`, `services/tenancy.py`) —
  admin 역할은 없으며 api_key principal은 첫 active 조직의 operator로 취급된다.

### IT-002 조직 격리 전 경로
- 요구: AC-AUTH-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/integration/test_auth_isolation.py`, `tests/integration/test_observability.py::test_cross_org_isolation`.
  조회 404·목록 제외·SSE 비노출·payload 위조 거부.
  v1.0.3 추가: `observability_ingest`의 `_reject_claimed_bindings`가 payload의
  `organization_id`/`machine_id`/`connector_id` 클레임 불일치를 403+deny 감사로 거부한다
  (`api/routers/observability_ingest.py`).

### IT-003 일회 등록·철회
- 요구: AC-AUTH-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/integration/test_enrollment_lifecycle.py`(3건). enrollment 일회성·만료·revoke 후 수신 거부.
  v1.0.3 계약 확인: `POST /api/v1/connector-enrollments`는 operator+가 대상 `machine_id`를
  조직 스코프에서 확인한 뒤 10분 일회용 토큰을 발급하고(`api/routers/enrollments.py`),
  `POST /api/v1/connectors/enroll`은 토큰 자체가 인증 — 두 경로 모두 Idempotency-Key 예외로
  비밀 원문을 멱등 응답에 저장하지 않는다.

### IT-004 자산 검색·고정 import
- 요구: AC-SM-02; 심각도: P0; 상태: **통과**.
- 증거: `tests/integration/test_asset_import.py`(4건), `tests/integration/test_inventory_snapshot.py`.
  202 접수→job 완료·고정 ref/해시·검색 필터.

### IT-005 README 비동기 번역
- 요구: AC-SM-03; 심각도: P1; 상태: **통과**.
- 증거: `tests/integration/test_readme_analysis.py`(5건). 202를 완료로 표시하지 않고 원문·버전·명령 보존.

### IT-006 검사 격리·한계
- 요구: AC-SM-04; 심각도: P0; 상태: **통과**.
- 증거: `tests/integration/test_scans.py`(11건). 스크립트 미실행·근거/범위 저장·불완전 scan의 apply 차단.

### IT-007 충돌·MCP 정체성
- 요구: AC-SM-05; 심각도: P0; 상태: **통과**.
- 증거: `tests/integration/test_conflict_merge.py`(`test_conflict_check_flow_classifies_conflicts`,
  `test_conflict_check_list_and_filters`, `test_conflict_check_stale_snapshot_limitation`),
  `tests/contract/test_conflict_merge_contract.py`. 정확 중복/유사/상충 분리·다른 인증 유지·삭제 영향.

### IT-008 Skill 파생 통합
- 요구: AC-SM-06; 심각도: P0; 상태: **통과**.
- 증거: `tests/integration/test_conflict_merge.py`(`test_merge_proposal_flow_ready_candidate`,
  `test_merge_proposal_license_mismatch_blocked`, `test_merge_proposal_patch_*`, `test_merge_apply_*`),
  `tests/integration/test_operations_lifecycle.py`. 새 revision 검사·승인 필요·원본 불변·plan_hash 결합.

### IT-009 단일 대상 변경 수명
- 요구: AC-SM-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/integration/test_operation_lifecycle.py`(6건), `test_operations_lifecycle.py`(10건).
  planned→completed 원장과 백업·재조회 증거 없는 completed 금지.

### IT-010 승인 후 해시·drift
- 요구: AC-AUDIT-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/integration/test_hash_drift_block.py`(7건). plan_hash·configuration drift·승인 만료·
  capability 하향·connector 철회 각각 쓰기 0회 차단.

### IT-011 dispatch 원자성·재시작
- 요구: AC-AUDIT-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/integration/test_queue_dispatch.py`, `test_hash_drift_block.py::test_apply_idempotent_replay_no_duplicate_commands`.
  커밋 전후 중단·재기동 시 승인 없는 command 없음·중복 쓰기 없음.

### IT-012 claim 경쟁·lease
- 요구: AC-AUDIT-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/integration/test_command_claim_lease.py`(9건). 동시 claim 단일 승자·lease 만료 재claim·
  stale fence·타 커넥터 claim 차단·중복 결과 1회 반영.

### IT-013 승인·capability·철회 경합
- 요구: AC-AUDIT-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/integration/test_hash_drift_block.py`(승인 만료·capability 하향·철회·drift 주입),
  `test_change_ops_review_fixes.py`(19건), `test_fixdiff_grant_revoke.py`. authorize-write의
  one-step grant·step/purpose 재사용 거부 검증. grant 응답↔물리 쓰기 사이 짧은 race 창은
  원자성 비보장으로 문서화됨(v1.0.0 IT-013 한계 유지).

### IT-014 다중 머신 부분 실패
- 요구: AC-AUDIT-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/integration/test_partial_failure.py`(3건), `test_command_results.py::test_results_partial_classification_two_targets`.
  M1 성공·M2 실패·M3 미적용 → 전체 partial·대상별 결과·자동 전면복구 금지.

### IT-015 취소·재시도
- 요구: AC-AUDIT-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/integration/test_cancel_retry.py`(5건). 적용 전 cancelled·적용 중 재조회 분류·
  재시도 새 operation+`parent_operation_id`.

### IT-016 명시적 복구
- 요구: AC-AUDIT-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/integration/test_rollback_flow.py`. prepare(쓰기 0)→별도 승인→execute→재조회→rolled_back,
  snapshot 소실 시 restore_impossible 명시.

### IT-017 관제 중복·역순·단절
- 요구: AC-OBS-02; 심각도: P0; 상태: **통과**.
- 증거: `tests/integration/test_observability.py`(17건 — `test_events_batch_dedupe_conflict_and_cursor` 등).
  중복 집계 없음·terminal 불변·epoch 변경·heartbeat 중단 시 run 분리·손실 표시.

### IT-018 SSE 재개·410
- 요구: AC-OBS-02; 심각도: P1; 상태: **통과**.
- 증거: `tests/integration/test_observability.py::test_events_stream_resume_and_expiry`,
  `tests/unit/test_observability_connection_sse.py`. 정상 cursor 재개·만료 410 후 snapshot 재동기화.
  클라이언트 측 재개 로직은 `web/src/hooks/useEventStream.ts`(브라우저 자동화 미실행 — 13/14 문서 §4 참조).
  v1.0.3에서 해당 로직의 순수 부분은 `web/src/features/*/model.test.ts`(vitest 269건)가 커버한다.

### IT-019 모델·사용량 근거
- 요구: AC-OBS-01; 심각도: P1; 상태: **통과**.
- 증거: `tests/integration/test_observability.py::test_manual_agents_lifecycle`,
  `test_manual_and_connector_agents_coexist`. evidence=manual·response_model=null·
  confirmed_by/last_confirmed_at 서버 기록·CAS 409·Run 미생성.
  v1.0.3 추가 조회면: `GET /api/v1/sessions`, `GET /api/v1/usage/summary`(days=1..90, 기본 30,
  viewer+)가 `api/routers/observability/{sessions,usage}.py`에 구현됐다 — 세션 뷰·토큰 사용량
  페이지의 데이터 소스이며 전용 신규 통합 파일은 없다(기존 관측 테스트가 계약을 커버).

### IT-020 공유 MCP 제거
- 요구: AC-SM-01; 심각도: P0; 상태: **통과(모형 범위)**.
- 증거: `tests/integration/test_shared_mcp_preserved.py`(9건). shared_dependency 409·disconnect 의미·
  타 인증 보존·§8 capability 기록 훅. 실제 MCP 서비스 대상 실행이 아닌 모형 수준(G3 gate-review 명시).

### IT-021 감사·보존·오류
- 요구: AC-AUDIT-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/integration/test_audit_trail.py`(4건). actor 분리·필터·canary 마스킹·교차 조직 비노출.
  v1.0.3 확인: `audit_logs.redacted_details`는 기록 시점에 `services/audit.py::sanitize_details`를
  경유해 비밀 키 값을 `"***"`로 마스킹하며 append-only(라우터는 읽기 전용).

### IT-022 실제 플랫폼 옵트인
- 요구: AC-SM-01; 심각도: P0; 상태: **미실행**.
- 증거: 없음. 절차·기록 양식만 존재: `docs/experiments/IT-022_windows_skill.md`.
  승인된 Windows 검증머신·임시 경로·개별 승인 필요. 어떤 조합도 `verified_auto`로 승격되지 않음(deny-by-default).
  v1.0.3 비고: `connector/`의 로컬 수집기(devin/claude_code/codex/gemini/local_agent)는
  관측 수집 전용이며 capability `verified_auto` 판정과 무관하다 — 쓰기 경로는 여전히
  WindowsSkillAdapter 계약+IT-022 실측이 선행 조건이다.

### IT-023 격리 DB·artifact 복원과 과거 권한 재생 차단
- 요구: AC-AUDIT-01, AC-AUTH-01; 심각도: P0; 상태: **통과(로직) / blocked(전체 절차)**.
- 증거: `tests/integration/test_recovery_epoch.py`(3건 — epoch 상승 시 과거 command·apply dispatch·
  rollback execute 외부 쓰기 0회), `tests/integration/test_it023_restore.py`(1건).
  `docs/ops/test-results.md` §3: 로직 검증 통과이나 전용 테스트 PostgreSQL+격리 artifact+네트워크 차단
  환경 미확보로 backup A 실제 복원·삭제표식 대조 절차는 blocked. 재개 조건: 전용 PG 환경.

## 3. v1.0.0 범위 밖 신규 통합·계약 영역

| 영역 | 테스트 파일(건수) | 내용 |
|---|---|---|
| 변경 작업 수명주기 | test_change_ops_review_fixes(19), test_operations_lifecycle(10), test_operation_lifecycle(6), test_command_results(9), test_fixdiff_grant_revoke(2) | spec 003 리뷰 수정·전체 수명·결과 분류·grant 회수 |
| claim·lease·경합 | test_command_claim_lease(9), test_queue_dispatch(2), test_spec003_fixdiff2_races(5) | 동시 claim·만료 재claim·fence·outbox·레이스 |
| 부분 실패·취소·복구 | test_partial_failure(3), test_cancel_retry(5), test_rollback_flow(2), test_recovery_epoch(3), test_it023_restore(1) | 대상별 결과·재시도·rollback·epoch·복원 |
| 충돌·병합 | test_conflict_merge(13) + contract test_conflict_merge_contract(4) | conflict-check·merge-proposal·merge_apply 계약 |
| 관측 | test_observability(17) + contract test_observability_adapter_contract(3) | events 배치·SSE·manual agents·adapter 계약 |
| 계약 | test_change_ops_contract(19), test_asset_apis_contract(12), test_error_contract(2), test_openapi_contract(1) | OpenAPI 노출·enum·오류 코드 정합 |
| 기타 | test_scans(11), test_readme_analysis(5), test_asset_import(4), test_inventory_snapshot(4), test_audit_trail(4), test_auth_isolation(6), test_enrollment_lifecycle(3), test_shared_mcp_preserved(9), test_hash_drift_block(7) | 스캔·분석·import·감사·인증·MCP 보존 |

## 4. 실행 기록

- 2026-12-09 최종 실측: `uv run --python 3.12 --extra dev pytest -q` → **1616 passed, 0 failed, 6 skipped**.
  수집 분포: unit 1160 / integration 161 / contract 41 / architecture 1 / tests 루트 19.
- `ruff check src tests` clean, `mypy src/agentcenter` clean(149 files).
- `.python-version` 미지정 — Python 3.15 선택 시 수집 실패 재현됨. `--python 3.12` 사용.
- 과거 게이트: G3 496 passed(20개 spec003 파일 190)·G4 586 passed(신규 32)·US3 577 passed —
  `specs/003-change-operations/gate-review.md`, `specs/004-conflict-merge/G4_EVIDENCE.md`,
  `docs/ops/test-results.md`.
- 미실행·blocked: IT-022(실 플랫폼 옵트인 미승인), IT-023 전체 절차(전용 PG 미확보),
  브라우저 UI 자동화 전체(UI-001~020, 13/14 문서 — vitest model 단위 테스트 256건은 별도 계층).
