# 08. 단위_test_cases

| 항목 | 값 |
|---|---|
| 문서 버전 | 1.0.5 |
| 기준일 | 2026-12-11 (2026-12-09 커넥터·관측 영역 갱신, 20·21·22번 문서 정합성 보완) |
| 제품 | agentcenter |
| 문서 상태 | AS-BUILT — 케이스별 실제 테스트 파일·실행 결과 반영 |
| 테스트 상태 | `tests/unit` 수집 1160건, 전체 스위트 1616건 통과·0 failed·6 skipped(2026-12-09 `uv run --python 3.12 --extra dev pytest -q` 최종 실측). 2026-12-09 최신 전체 실행 기록은 **1616 passed·6 skipped**(21번 검증 이력, `data/test-runs/fix3-full-final.log`)이며 이 문서 갱신에서 전체 스위트를 재실행한 값은 아니다. Rust 수집기 `cargo test --workspace` 137 passed(3 ignored live) 별도 통과. 판정 근거: `docs/ops/test-results.md` §2, `specs/003-change-operations/gate-review.md`, `specs/004-conflict-merge/G4_EVIDENCE.md`, `specs/005-agent-observability/g5_evidence.md` |

## 1. 범위와 판정

v1.0.0의 UT-001~UT-032 설계 케이스를 현재 `tests/unit/` 구현에 매핑한 AS-BUILT 문서다.
v1.0.3에서 커넥터 수집기 단위 테스트 5종(`test_{claude_code,codex,devin,gemini,local_agent}_collector.py`),
설치 키 테스트(`test_enrollments.py` 내 install_keys 22건),
`tests/architecture/test_layering.py` 계층 경계 테스트가 추가됐고,
v1.0.4에서는 `source_registry.py` 도구 표(`TOOL_SPECS`)·공통 기반, PC·사용량 HUD 수집기,
기타 로컬 세션 소스(opencode/goose/crush/omp) 단위 테스트가 추가됐다.
아래 §3 표에 반영했다.
Rust 수집기 `v2/collector/`는 cargo 테스트 137건(passed, 3 ignored live)을 별도 보유한다(수집은
`cargo test --workspace` — pytest 스위트와 분리 집계).
순수 정책·정규화·상태 전이·해시 결합·시계 경계의 결정적 검증이며 외부 서비스·실제 모델 호출 없이
모형 의존성으로 수행한다. `tests/` 루트의 `test_api.py`·`test_security.py`·`test_store.py`(19건)는
단위가 아닌 스모크·저장소 계층 검증으로 별도 집계한다.

상태 값: **통과** = 대응 테스트가 존재하고 전체 스위트 통과에 포함.
**통과(간접)** = 전용 단위 파일은 없으나 인접 단위·계약·통합 테스트로 동일 기대를 검증.
미실행·blocked는 통과로 집계하지 않는다(03_개발로드맵 §4 원칙).

심각도 P0는 권한·무결성·거짓 정상·복구 실패의 출시 차단 수준, P1은 주요 기능·표시 회귀다.
각 테스트는 독립 fixture(`tests/conftest.py`·`tests/unit/conftest.py`)에서 수행하고
비밀 canary는 마스킹 검증에 사용한다.

## 2. 케이스

### UT-001 조직 접근 판정
- 요구: AC-AUTH-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_tenancy_policy.py`. 조직 간·scope 정책 판정 단위 검증.

### UT-002 프로젝트·머신 범위
- 요구: AC-AUTH-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_tenancy_policy.py`. project/machine scope 불일치 거부.

### UT-003 커넥터 바인딩
- 요구: AC-AUTH-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_connector_binding.py`. credential 바인딩·위조 주장 거부.
  v1.0.3 추가: `api/routers/observability_ingest.py::_reject_claimed_bindings`가
  payload의 `organization_id`/`machine_id`/`connector_id` 주장이 credential 바인딩과
  다르면 403 `forbidden` + `observability_ingest_rejected`(deny) 감사를 남긴다 —
  일치하는 에코 주장만 허용.

### UT-004 능력 조합별 판정
- 요구: AC-SM-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_capability_gate.py`, `tests/unit/test_asset_version.py`.
  client/OS/자산별 능력 조합과 unknown version 거부.

### UT-005 안내·수동 분리
- 요구: AC-SM-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_capability_gate.py`. guided/manual/investigating/unsupported 쓰기 거부와 근거 구분.

### UT-006 정확 중복과 출처
- 요구: AC-SM-05; 심각도: P1; 상태: **통과**.
- 증거: `tests/unit/test_conflict_rules.py`(`test_exact_duplicate_*`, `test_same_name_only_is_not_duplicate`),
  `tests/unit/test_asset_version.py`. source_ref+content_hash+version 일치만 정확 중복.

### UT-007 의미 유사 권고
- 요구: AC-SM-05; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_conflict_rules.py`(similarity advisory 전용 — 삭제·적용 경로 없음),
  `tests/unit/test_radar_pipeline.py`(주제 유사 추천은 권고 등급).

### UT-008 MCP 인증 정체성
- 요구: AC-SM-05; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_conflict_rules.py`(`test_same_endpoint_different_auth_is_separate`),
  `tests/unit/test_connector_binding.py`. 인증 주체·scope 상이 시 별개 보존.

### UT-009 상충·공유 참조
- 요구: AC-SM-05; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_conflict_rules.py`(command_names/approval_policy/dependency_refs 상충 근거·역참조).

### UT-010 번역 명령 보존
- 요구: AC-SM-03; 심각도: P1; 상태: **통과**.
- 증거: `tests/unit/test_readme_preserve.py`. 명령·경로·모델 ID 등 보호 토큰 바이트 보존.

### UT-011 한국어·미확인 번역
- 요구: AC-SM-03; 심각도: P1; 상태: **통과**.
- 증거: `tests/unit/test_readme_preserve.py`, `tests/unit/test_readme_analysis_service.py`.
  한국어 원문 재번역 회피·없는 정보 미확인 표시.

### UT-012 인젝션 비실행 검사
- 요구: AC-SM-04; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_static_rules.py`(32건). 정적 규칙이 구간·근거를 기록하고 실행 경로를 만들지 않음.

### UT-013 검사 불완전 차단
- 요구: AC-SM-04; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_scan_policy.py`. failed/timed_out/partial/unknown을 안전으로 변환하지 않고 차단.

### UT-014 해시 결합 검사
- 요구: AC-SM-04; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_scan_policy.py`. scan 결과의 content_hash·규칙 버전 결합, 캐시 승계 차단.

### UT-015 추출 경로 제한
- 요구: AC-SM-04; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_extractor_paths.py`(17건). `../`·절대경로·symlink 루트 탈출 거부.

### UT-016 허용 출처·SSRF
- 요구: AC-SM-02; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_fetcher_ssrf.py`(20건). allowlist·사설/metadata IP·redirect chain·자격증명 URL 차단.
  v1.0.3 추가: 커넥터 측 `connector/collector_common.py::CollectorHTTP`는 리디렉션을
  거부하는 `_NoRedirect` opener와 응답 본문 4MiB 상한(`MAX_RESPONSE_BYTES`)을 둔다 —
  Bearer token의 리다이렉트 추종 유출·무제한 응답 블록 방지(collector 단위 테스트가 커버).

### UT-017 승인 해시 결합
- 요구: AC-AUDIT-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_approval_binding.py`(`test_decision_plan_hash_mismatch_rejected` 등),
  `tests/unit/test_writegrants.py`. plan/config hash 결합 승인.

### UT-018 승인 만료·거절
- 요구: AC-AUDIT-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_approval_binding.py`(`test_decision_expired_pending`,
  `test_decision_reject_blocks_operation`, `test_decision_expected_version_mismatch`).

### UT-019 낙관적 동시성
- 요구: AC-AUDIT-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_writegrants_atomicity.py`, `tests/unit/test_spec003_fixdiff_atomicity.py`,
  `tests/unit/test_approval_binding.py`(decision CAS). expected_version 불일치 409·승인 불변.

### UT-020 멱등 키
- 요구: AC-AUDIT-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_idempotency.py`(10건). 동일 본문 재사용·상이 본문 409.
  v1.0.3 추가: `api/app.py`의 `idempotency_release_middleware`(가장 바깥 미들웨어)가
  `store_response()` 없이 종료된 핸들러의 pending claim을 자동 해제해
  `idempotency_in_progress` 409 고착을 방지한다 — `release_pending_claims` 경유.

### UT-021 상태 전이
- 요구: AC-AUDIT-01; 심각도: P0; 상태: **통과(간접)**.
- 증거: `tests/unit/test_operation_policy.py`(26건), `tests/unit/test_dispatcher.py`.
  `services/operations.py::OPERATION_TRANSITIONS`는 계약 테스트(`test_change_ops_contract.py`)와
  다수 통합 테스트로 간접 검증 — 허용/금지 전이 전수 표의 전용 단위 파일은 없음(G3 gate-review §4.3).

### UT-022 적용 중 취소
- 요구: AC-AUDIT-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_rollback_approval.py`(`test_ut022_cancel_applying_*` 5건).
  신규 쓰기 중지 후 partial/rollback_pending/failed 분류, cancelled 은폐 금지.

### UT-023 복구 승인 경계
- 요구: AC-AUDIT-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_rollback_approval.py`(`test_ut023_*` 7건 — purpose 분리·hash/version 검증·restore 불가).

### UT-024 lease fencing
- 요구: AC-AUDIT-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_queue_lease.py`, `tests/unit/test_dispatcher.py`(stale fencing),
  `tests/unit/test_spec003_foundation.py`(claim 원자성·만료 lease 재claim).

### UT-025 heartbeat 연결 시간
- 요구: AC-OBS-02; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_observability_connection_sse.py`(`test_ut025_connection_boundaries`, fake clock
  89/90/299/300초 경계). online/stale/offline 판정과 run 상태 분리.

### UT-026 이벤트 중복
- 요구: AC-OBS-02; 심각도: P1; 상태: **통과**.
- 증거: `tests/unit/test_observability_fixes.py`, `tests/unit/test_dispatcher.py`(단위 수준 정규화).
  connector_id+event_id 범위 중복 제거는 IT-017 통합(`test_events_batch_dedupe_conflict_and_cursor`)에서 재확인.

### UT-027 이벤트 역순·종료
- 요구: AC-OBS-02; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_run_projection.py`(`test_epoch_change_allows_projection`,
  `test_terminal_status_is_immutable`). 지연 이벤트·epoch 변경 시 종료 상태 불변.

### UT-028 관측 근거·누락
- 요구: AC-OBS-01; 심각도: P1; 상태: **통과**.
- 증거: `tests/unit/test_run_projection.py`(UT-028 병합 — observed/manual/inferred 구분, null≠0),
  `tests/unit/test_agents_query.py`.

### UT-029 SSE cursor 의미
- 요구: AC-OBS-02; 심각도: P1; 상태: **통과**.
- 증거: `tests/unit/test_observability_connection_sse.py`(`test_ut029_*` — receive_cursor 독립·단조,
  보존 경계 밖 Last-Event-ID → 410 resync).

### UT-030 비밀 최소화
- 요구: AC-AUDIT-01; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_ops_secrets.py`(16건 — 시크릿 파일 참조·마스킹),
  `tests/integration/test_audit_trail.py::test_audit_canary_masking`(canary 비노출, IT-021).
  오류·감사·event payload의 비밀·대화 원문 제외.
  v1.0.3 추가: `services/audit.py::sanitize_details`가 `redacted_details` 기록 시점에
  `sensitive_fields._SECRET_FIELD_RE` 매치 키의 값을 `"***"`로 재귀 마스킹하고,
  `connector/collector_common.py::_redact_secrets`가 PEM·Authorization·JWT·토큰 접두사·
  `NAME=value` 형태의 비밀값을 payload 발행 전에 마스킹한다 — 관측 payload의 비밀 유출
  경로가 `_clip` 단일 지점으로 모인다.

### UT-031 파생 후보 수정
- 요구: AC-SM-06; 심각도: P0; 상태: **통과**.
- 증거: `tests/unit/test_spec004_review_fixes.py`(`test_merge_proposal_patch_bumps_revision_and_invalidates`),
  G4 증거: PATCH → revision+1·draft 복귀·candidate 비움·승인 무효화, 원본 asset_versions 불변.

### UT-032 사용량·예산 한도
- 요구: AC-SM-04; 심각도: P1; 상태: **통과**.
- 증거: `tests/unit/test_connector_binding.py`, `tests/unit/test_readme_analysis_service.py`,
  `tests/unit/test_scan_policy.py`. 예산 소진 시 추가 호출 0회·미완료 차단 근거 기록.

## 3. v1.0.0 범위 밖 신규 단위 영역

spec 003~011 구현으로 추가된 테스트 파일(수집 건수는 `def test_` 기준 근사치, 2026-12-09 스냅샷이며 동시 작업으로 증가할 수 있다):

| 영역 | 테스트 파일(건수) | 내용 |
|---|---|---|
| 변경 작업 기반 | test_spec003_foundation(16), test_spec003_fixdiff_atomicity(10), test_spec003_review_fixes(8), test_operation_policy(26), test_writegrants(11), test_writegrants_atomicity(14), test_rollback_approval(13) | command 원장·UNIQUE·write grant CAS·복구 승인·전이 정책 |
| 충돌·병합 | test_conflict_rules(18), test_spec004_review_fixes(6) | 분류 규칙·제안 revision·승인 무효화 |
| 관측 | test_observability_connection_sse(5), test_observability_fixes(16), test_run_projection(7), test_agents_query(4) | 연결 판정·SSE cursor·투영·manual provenance |
| 운영 | test_ops_backup_restore(12), test_ops_recovery_epoch(8), test_ops_secrets(16) | 백업/복원·epoch·시크릿 파일 |
| Skill Radar | test_radar_pipeline(12) | 수집→분석→랭킹 파이프라인(규칙 기반) |
| 자산·인벤토리 | test_asset_version(6), test_asset_search(5), test_catalog_import(12), test_inventory(11), test_artifact_store(15), test_readme_preserve(12), test_readme_analysis_service(14) | 버전·검색·카탈로그·추출물·README 분석 |
| 커넥터 수집기 (v1.0.3 신규) | test_claude_code_collector(37), test_codex_collector(54), test_devin_collector(22), test_gemini_collector(59), test_local_agent_collector(78), test_devin_adapter(10) | 로컬 도구 transcript/db 스캔→이벤트 변환·결정적 event_id·usage 델타·인스턴스 락·비밀 마스킹·출처(unknown/conflict) 판별 |
| 수집기 도구 표·공통 기반 (v1.0.4) | test_source_registry(11), test_collector_foundation(10) | `TOOL_SPECS` 도구 표·`scanner_ref` 해석·순환 로그 보관, 수집기 config/connector_status 스키마·마이그레이션·stop 이벤트 |
| PC·사용량 HUD 수집기 (spec 009) | test_pc_collector(35), test_phosphor_collector(19) | 호스트 지표 수집·`ps` 부재 fail-open, HUD `token_daily`·가격표·프로바이더 환경변수 격리 |
| 기타 로컬 세션 소스 | test_local_session_sources(18) | opencode/goose/crush/omp 스캔·경로/symlink/파일 크기 상한 처리 |
| 설치 키·enroll (v1.0.3 신규) | test_enrollments.py 내 install_keys 22건 | `acik_` 발급·원자 claim·revoked/만료/max_uses·폴백·rate limit·`_optional_int` 검증 |
| 계층 경계 (v1.0.3 신규) | tests/architecture/test_layering.py(1) | store→services/api/workers·services→api 역참조 금지 AST 검사 (spec 008) |
| 보안·정책 | test_static_rules(32), test_scan_policy(12), test_extractor_paths(17), test_fetcher_ssrf(20), test_tenancy_policy(12), test_capability_gate(14), test_connector_binding(7), test_approval_binding(13), test_idempotency(10), test_queue_lease(6), test_dispatcher(7), test_windows_skill_adapter(18) | 스캔·추출·SSRF·테넌시·capability·멱등·lease·어댑터 계약 |

## 4. 실행 기록

- 2026-12-09 DOC-02 갱신(스냅샷): 위 커넥터·수집기 관련 11개 파일을 Windows Python 3.12에서
  `TEMP`/`TMP=data/test-runs`, `-p no:cacheprovider`, `-B -X utf8`로 실행해
  **444 passed, 2 skipped(23.68초)**, 수집 **446건**. 같은 날 11:52 1차 실행은
  415 passed·417건이었고, 이후 다른 담당이 같은 파일에 테스트를 추가해 증가한 것이며 실패가 아니다.
  수치는 시점 스냅샷이므로 인용 전에 `--collect-only`로 재확인한다.
  표의 괄호 숫자는 종전과 같은 `def test_` 기준 근사치이며, 파라미터화로 수집 건수가 더 많은
  파일은 `def 수/수집 수`로 병기한다: claude 37/61, codex 54/69, devin 22/23, gemini 59/96,
  local_agent 78/79, devin_adapter 10/10, source_registry 11/20, pc_collector 35/41,
  phosphor 19/19, local_session_sources 18/18, collector_foundation 10/10.
  근거 로그는 `data/test-runs/doc02-1209.log`·`doc02-1209.xml`이다.
  이 갱신은 전체 스위트를 다시 돌린 결과가 아니며, 전체 최신 수치는 21번의
  `fix3-full-final`(1616 passed·6 skipped) 기록을 인용한다.
- 2026-12-09 DOC-02 갱신(스냅샷): 위 커넥터·수집기 관련 11개 파일을 Windows Python 3.12에서
  `TEMP`/`TMP=data/test-runs`, `-p no:cacheprovider`, `-B -X utf8`로 실행해
  **444 passed, 2 skipped(23.68초)**, 수집 **446건**. 같은 날 11:52 1차 실행은
  415 passed·417건이었고, 이후 다른 담당이 같은 파일에 테스트를 추가해 증가한 것이며 실패가 아니다.
  수치는 시점 스냅샷이므로 인용 전에 `--collect-only`로 재확인한다.
  표의 괄호 숫자는 종전과 같은 `def test_` 기준 근사치이며, 파라미터화로 수집 건수가 더 많은
  파일은 `def 수/수집 수`로 병기한다: claude 37/61, codex 54/69, devin 22/23, gemini 59/96,
  local_agent 78/79, devin_adapter 10/10, source_registry 11/20, pc_collector 35/41,
  phosphor 19/19, local_session_sources 18/18, collector_foundation 10/10.
  근거 로그는 `data/test-runs/doc02-1209.log`·`doc02-1209.xml`이다.
  이 갱신은 전체 스위트를 다시 돌린 결과가 아니며, 전체 최신 수치는 21번의
  `fix3-full-final`(1616 passed·6 skipped) 기록을 인용한다.
- 2026-12-07 본 문서 기준 실측: `uv run --python 3.12 --extra dev pytest -q` → **1366 passed**.
  수집 분포: unit 1160 / integration 161 / contract 41 / architecture 1 / tests 루트 19.
- `uv run --python 3.12 --extra dev ruff check src tests` → All checks passed.
- `uv run --python 3.12 --extra dev mypy src/agentcenter` → no issues(149 files).
- 주의: `.python-version` 핀이 없어 기본 `uv run`이 Python 3.15를 선택하면 editable 설치가
  `agentcenter` 모듈을 찾지 못해 수집이 실패한다(2026-12-03 재현). 실행 시 `--python 3.12` 지정 권장.
- 과거 게이트 기록: G3 시점 496 passed(`specs/003-change-operations/gate-review.md`),
  G4 시점 586 passed(`specs/004-conflict-merge/G4_EVIDENCE.md`), spec 006 US3 시점 577 passed
  (`docs/ops/test-results.md`). 모두 미실행·blocked를 통과로 집계하지 않는 원칙 유지.
- 미실행 잔여: 없음(단위 계층). UT-021·UT-030은 전용 파일 부재로 간접 검증 상태를 유지한다
  (UT-030의 v1.0.3 추가 통제는 수집기 `_redact_secrets`·`sanitize_details` 코드 근거이며
  전용 신규 단위 파일은 없음).
