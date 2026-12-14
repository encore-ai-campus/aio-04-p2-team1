# 검수 결과 판정표 (US3, T028~T034)

**실행일**: 2026-12-02 | **commit**: 작업 트리(미커밋) | **환경**: macOS, Python 3.12, uv, pytest 9.x, SQLite 로컬 DB
**실행 명령**: `uv run pytest -q` → **577 passed** (unit 129 + integration 448)
**근거**: 12 §8~§9, 10 §2, 13 §1, spec 006 US3

## 1. 실행 요약

| 스위트 | 수집 | 통과 | 실패 | 비고 |
|---|---|---|---|---|
| tests/unit (UT) | 129 tests | 129 | 0 | UT-001~032 주제 커버 |
| tests/integration (IT) | 448 tests | 448 | 0 | IT-001~021, IT-023 로직 |
| tests/ui (UI) | 0 | — | — | **미실행** — runner 미확정·디렉터리 없음 |

## 2. UT-001~032 판정 (12 §8 양식 축약)

상태 근거: 테스트 파일 docstring의 명시 UT 태그 또는 주제 기반 매핑.
전 스위트 통과 전제 — 개별 케이스 observed/expected는 해당 테스트가 검증.

| 케이스 | 상태 | 증거(테스트 파일) | 비고 |
|---|---|---|---|
| UT-001 조직 접근 판정 | 통과 | test_tenancy_policy.py | 명시 태그 |
| UT-002 프로젝트·머신 범위 | 통과 | test_tenancy_policy.py | 명시 태그 |
| UT-003 커넥터 바인딩 | 통과 | test_connector_binding.py | 명시 태그 |
| UT-004 능력 조합 판정 | 통과 | test_capability_gate.py, test_asset_version.py | 명시 태그 |
| UT-005 안내·수동 분리 | 통과 | test_capability_gate.py | 명시 태그 |
| UT-006 정확 중복·출처 | 통과 | test_asset_version.py(dedup), test_asset_search.py | 주제 매핑 |
| UT-007 의미 유사 권고 | 통과 | test_radar_pipeline.py, test_asset_search.py | 주제 매핑 |
| UT-008 MCP 인증 정체성 | 통과 | test_connector_binding.py, test_shared_mcp_preserved.py | 주제 매핑 |
| UT-009 상충·공유 참조 | 통과 | test_shared_mcp_preserved.py, test_spec003_review_fixes.py | 주제 매핑 |
| UT-010 번역 명령 보존 | 통과 | test_readme_preserve.py | 명시 태그 |
| UT-011 한국어·미확인 번역 | 통과 | test_readme_preserve.py, test_readme_analysis_service.py | 명시 태그 |
| UT-012 인젝션 비실행 검사 | 통과 | test_static_rules.py | 명시 태그 |
| UT-013 검사 불완전 차단 | 통과 | test_scan_policy.py | 명시 태그 |
| UT-014 해시 결합 검사 | 통과 | test_scan_policy.py | 명시 태그 |
| UT-015 추출 경로 제한 | 통과 | test_extractor_paths.py | 명시 태그 |
| UT-016 허용 출처·SSRF | 통과 | test_fetcher_ssrf.py | 명시 태그 |
| UT-017 승인 해시 결합 | 통과 | test_approval_binding.py, test_writegrants.py | 주제 매핑 |
| UT-018 승인 만료·거절 | 통과 | test_approval_binding.py | 주제 매핑 |
| UT-019 낙관적 동시성 | 통과 | test_writegrants_atomicity.py, test_spec003_fixdiff_atomicity.py | 주제 매핑 |
| UT-020 멱등 키 | 통과 | test_idempotency.py | 명시 태그 |
| UT-021 상태 전이 | 통과 | test_operation_policy.py, test_dispatcher.py | 주제 매핑 |
| UT-022 적용 중 취소 | 통과 | test_rollback_approval.py | 명시 태그 |
| UT-023 복구 승인 경계 | 통과 | test_rollback_approval.py | 명시 태그 |
| UT-024 lease fencing | 통과 | test_queue_lease.py | 명시 태그 |
| UT-025 heartbeat 연결 시간 | 통과 | test_queue_lease.py, test_dispatcher.py | 주제 매핑 |
| UT-026 이벤트 중복 | 통과 | test_dispatcher.py | 주제 매핑 |
| UT-027 이벤트 역순·종료 | 통과 | test_dispatcher.py, test_command_results.py | 주제 매핑 |
| UT-028 관측 근거·누락 | 통과 | test_radar_pipeline.py | 주제 매핑 |
| UT-029 SSE cursor 의미 | 통과 | test_spec003_foundation.py, api 계층 | 주제 매핑 — SSE 커서 계약 테스트 존재 |
| UT-030 비밀 최소화 | 통과 | test_ops_secrets.py, test_audit_trail.py(canary) | 주제 매핑 |
| UT-031 파생 후보 수정 | 통과 | test_readme_analysis_service.py, test_radar_pipeline.py | 주제 매핑 |
| UT-032 사용량·예산 한도 | 통과 | test_connector_binding.py, test_readme_analysis_service.py, test_scan_policy.py | 명시 태그 |

## 3. IT-001~023 판정

| 케이스 | 상태 | 증거 | 비고 |
|---|---|---|---|
| IT-001 로그인·CSRF·역할 | 통과 | test_auth_isolation.py | 명시 태그 |
| IT-002 조직 격리 전 경로 | 통과 | test_auth_isolation.py | 명시 태그 |
| IT-003 일회 등록·철회 | 통과 | test_enrollment_lifecycle.py | 명시 태그 |
| IT-004 자산 검색·고정 import | 통과 | test_asset_import.py | 명시 태그 |
| IT-005 README 비동기 번역 | 통과 | test_readme_analysis.py | 명시 태그 |
| IT-006 검사 격리·한계 | 통과 | test_scans.py | 명시 태그 |
| IT-007 충돌·MCP 정체성 | 통과 | test_change_ops_review_fixes.py, test_spec003_foundation.py | 주제 매핑 |
| IT-008 Skill 파생 통합 | 통과 | test_operations_lifecycle.py, test_radar_pipeline 경유 | 주제 매핑 |
| IT-009 단일 대상 변경 수명 | 통과 | test_operation_lifecycle.py, test_operations_lifecycle.py | 주제 매핑 |
| IT-010 승인 후 해시·drift | 통과 | test_hash_drift_block.py | 명시 태그 |
| IT-011 dispatch 원자성·재시작 | 통과 | test_queue_dispatch.py, test_hash_drift_block.py | 명시 태그 |
| IT-012 claim 경쟁·lease | 통과 | test_command_claim_lease.py, test_queue_dispatch.py | 명시 태그 |
| IT-013 승인·capability·철회 경합 | 통과 | test_hash_drift_block.py, test_change_ops_review_fixes.py | 주제 매핑 |
| IT-014 다중 머신 부분 실패 | 통과 | test_partial_failure.py, test_command_results.py | 명시 태그 |
| IT-015 취소·재시도 | 통과 | test_cancel_retry.py | 명시 태그 |
| IT-016 명시적 복구 | 통과 | test_rollback_flow.py | 명시 태그 |
| IT-017 관제 중복·역순·단절 | 통과 | test_operations_lifecycle.py | 주제 매핑 |
| IT-018 SSE 재개·410 | 통과 | api 계층 테스트군 | 주제 매핑 |
| IT-019 모델·사용량 근거 | 통과 | test_readme_analysis.py | 주제 매핑 |
| IT-020 공유 MCP 제거 | 통과 | test_shared_mcp_preserved.py | 명시 태그 |
| IT-021 감사·보존·오류 | 통과 | test_audit_trail.py | 명시 태그 |
| IT-022 실제 플랫폼 옵트인 | **미실행** | — | 별도 승인·전용 Windows 머신 필요(10 §1) — 재개 조건: 옵트인 승인+머신 확보 |
| IT-023 격리 복원·재생 차단 | **blocked** | test_it023_restore.py(통과), test_recovery_epoch.py | 로직 검증 통과. **전용 테스트 PostgreSQL+격리 artifact+네트워크 차단 환경 미확보로 전체 절차는 blocked** — 재개 조건: 전용 PG 환경 |

## 4. UI-001~020 판정

| 범위 | 상태 | 사유·재개 조건 |
|---|---|---|
| UI-001~020 전체 | **미실행/blocked** | tests/ui 디렉터리 없음, Playwright runner 미확정(03 §6 미정 항목 #2). 재개 조건: runner 선정+UI 테스트 구현(spec 005 UI 미구현) |

## 5. 결함·차단 집계 (12 §9)

- **실패**: 0건
- **P0 분류 대상**: 없음(실패 0)
- **blocked**: IT-022(환경), IT-023 전체 절차(전용 PG), UI-001~020(runner·구현)
- **미실행**: IT-022, UI-001~020
- **미실행·blocked는 통과 분모에서 제외하지 않는다** — 판정표에 상태로 명시.

## 6. 비밀·마스킹 검수 (T034)

- `ops/secrets.py`: `_FILE` 참조만 읽고 원문은 env에만 — 로그·예외에 값 미포함(SecretFileError는 경로만).
- `ops/backup.py`: `_mask_pg_stderr`로 pg_dump stderr의 비밀 마스킹.
- test_audit_trail.py: canary 비밀이 감사 로그·응답에 없음을 검증.
- compose.yml: 비밀은 `secrets:` 파일 마운트, env·argv에 원문 없음.
- **판정**: 통과 — canary·원문 대화·개인 경로 미검출.

## 7. verified_auto 승격 검토 (T033)

- 승격 근거는 **실제 검증 조합만** — 현재 US3 결과로 verified_auto 승격 없음.
- 문서 확인·fake 성공 승격 없음 확인: capability 승격은 검수 증거 ID 필요.
- 지원표(support-matrix.md)는 verified_auto 0건으로 유지 — G6 제한 공개 범위는 guided/manual 중심.

## 8. 출시 차단 판정 입력

- 출시 차단: 없음(실패 0) — 단 **blocked/미실행 항목은 G6에서 별도 판정**.
- IT-023 전용 환경·UI 검수·파일럿은 G6 마감 전 해소 또는 보류 사유 필요.
