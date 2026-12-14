# G3 게이트 검수 요약 — 승인 기반 변경과 복구 (spec 003)

**작성일**: 2026-12-02 · **브랜치**: `003-change-operations`
**근거 문서**: `docs/v1.0.0/03_개발로드맵_v1.0.0.md` §2 G3·§3.4·§4,
`specs/003-change-operations/{spec,plan,tasks}.md`, `docs/v1.0.0/10`(IT)·`08`(UT)·`06`(계약).

> 집계 원칙(03 §4): **미실행·blocked를 통과로 집계하지 않는다.**
> 테스트가 존재하고 실제로 통과한 경우만 PASS로 표시한다.

## 0. 테스트 실행 결과 요약

- 전체: `uv run pytest -q` → **496 passed** (경고 1, 2026-12-02 실행).
- spec 003 관련 파일 20개 선택 실행 → **190 passed**.
- 계약 대조: `tests/contract/test_change_ops_contract.py` 존재·통과(T046 완료).

## 1. 테스트 실행 결과표

### 1.1 단위 테스트 (UT)

| ID | 내용 | 매핑된 테스트 | 판정 |
|---|---|---|---|
| UT-017 | 승인 해시 결합 | `tests/unit/test_approval_binding.py` — `test_request_approval_binds_plan_version_expiry_scope`, `test_request_approval_reuses_live_pending`, `test_decision_plan_hash_mismatch_rejected` | PASS |
| UT-018 | 승인 만료·거절 | `test_approval_binding.py` — `test_decision_expired_pending`, `test_decision_reject_blocks_operation`, `test_decision_expected_version_mismatch` | PASS |
| UT-019 | 승인 결정 CAS | `test_approval_binding.py` — `test_decision_approve_then_cas_blocks_second`, `test_invalidate_pending_and_approved_only` | PASS |
| UT-020 | 멱등 키 | `tests/unit/test_idempotency.py` (Phase 2 기반, 본 스펙 범위 공용) | PASS |
| UT-021 | operation 상태 전이 표 | 전용 단위 테스트 파일(`test_state_transitions.py`) 미존재. `services/operations.py::OPERATION_TRANSITIONS`가 계약 테스트(`test_change_ops_contract.py::test_enum_vocab_matches_contract`)와 다수 통합 테스트에서 간접 검증됨 | **PARTIAL** |
| UT-022 | 적용 중 취소 분류 | `tests/unit/test_rollback_approval.py` — `test_ut022_cancel_applying_*` 5건 | PASS |
| UT-023 | 복구 승인 경계 | `test_rollback_approval.py` — `test_ut023_*` 7건(purpose 분리·hash/version 검증·restore 불가) | PASS |
| UT-024 | claim lease·fencing | `tests/unit/test_queue_lease.py`, `tests/unit/test_dispatcher.py::test_...stale fencing...`, `test_spec003_foundation.py::test_command_claim_atomic_and_fence`·`test_command_claim_expired_lease_reclaims` | PASS |
| UT-030 | 비밀 최소화(redaction) | `services/audit.py::sanitize_details` 마스킹은 통합 수준에서만 검증 — `tests/integration/test_audit_trail.py::test_audit_canary_masking`(IT-021). 전용 단위 파일(`test_redaction.py`) 없음 | **PARTIAL** |
| (참고) UT-004/005 | capability 조합 판정·안내 분리 | `tests/unit/test_capability_gate.py` — 조합별 판정·버전 미스매치·안내 전용 레벨 | PASS |

### 1.2 통합 테스트 (IT)

| ID | 내용 | 매핑된 테스트 | 판정 |
|---|---|---|---|
| IT-009 | 단일 대상 변경 수명 planned→completed | `tests/integration/test_operation_lifecycle.py::test_full_lifecycle_to_apply` 외 deny·reject·격리 케이스 | PASS |
| IT-010 | 승인 후 해시·drift 차단 | `tests/integration/test_hash_drift_block.py` — plan_hash·configuration drift·승인 만료·capability 하향·connector 철회 각각 쓰기 0회 차단 | PASS |
| IT-011 | dispatch 원자성·재시작 | `test_hash_drift_block.py::test_apply_idempotent_replay_no_duplicate_commands`(docstring IT-011/012 명시) + `tests/integration/test_queue_dispatch.py`(outbox tx·재시작) | PASS |
| IT-012 | claim 경쟁·lease | `tests/integration/test_command_claim_lease.py` — 동시 claim 단일 승자·lease 만료 재claim·stale fence·타 커넥터 claim 차단 | PASS |
| IT-013 | 승인·capability·철회 경합 | `test_hash_drift_block.py`(capability_downgrade·connector_revoked·expired_approval) + `test_operation_lifecycle.py`(승인 없음/pending apply 거부·reject 차단) + `test_writegrants.py`(단계 한정 grant·재발급 CAS). grant/쓰기 호출 기록의 IT-013 증거 묶음 연결은 문서 절차(11) 수준 — 코드 증거는 위 테스트로 충족 | PASS |
| IT-014 | 다중 머신 부분 실패 | `tests/integration/test_partial_failure.py` 3건 + `test_command_results.py::test_results_partial_classification_two_targets` | PASS |
| IT-015 | 취소·재시도 | `tests/integration/test_cancel_retry.py` — 적용 전/중 취소 분류·`parent_operation_id` 재시도 5건 | PASS |
| IT-016 | 명시적 복구(rollback) | `tests/integration/test_rollback_flow.py` — prepare(쓰기 0)→승인→execute→재조회→rolled_back, snapshot 소실 시 restore_impossible | PASS |
| IT-020 | 공유 MCP 제거 보존 | `tests/integration/test_shared_mcp_preserved.py` — shared_dependency 409·disconnect 의미·타 인증 보존·§8 capability 기록 훅. **fake/모형 수준** — 실제 MCP 서비스 대상 실행 아님 | PASS(모형 범위) |
| IT-021 | 감사·보존·오류 | `tests/integration/test_audit_trail.py` — actor 분리·필터·canary 마스킹·교차 조직 비노출 | PASS |
| IT-022 | 실제 플랫폼 옵트인(Windows Skill) | **NOT RUN** — 절차 문서만 존재: `docs/experiments/IT-022_windows_skill.md`. capability 실측 레코드(`capability_records`의 `verified_auto` 조합)는 **공란** — 실험 승인·실행 전까지 어떤 조합도 verified_auto가 아님(deny-by-default 유지) | **NOT RUN** |
| IT-023 | 격리 복원 후 과거 권한 재생 차단 | `tests/integration/test_recovery_epoch.py` — epoch 상승 시 과거 command·apply dispatch·rollback execute 모두 외부 쓰기 0회 차단 3건 | PASS |

## 2. G3 종료 증거 대응 (03 §2 G3 + §3.4)

G3 검수 항목: "승인된 단일 대상 변경 — 설치·재조회·삭제·복구·중복 방지 실험".

| G3 증거 요구 | 대응 증거 | 판정 |
|---|---|---|
| 승인 없는 쓰기 불가 | `test_operation_lifecycle.py::test_apply_without_approval_denied`·`test_apply_pending_approval_denied`·`test_decision_reject_blocks_operation`; `test_writegrants.py` 전 케이스(epoch·plan_hash·capability·fence·승인 만료 각각 거부); capability 게이트 deny-by-default(`test_capability_gate.py`) | 충족 |
| 중복 방지 | `test_apply_idempotent_replay_no_duplicate_commands`(명령 중복 0), `test_results_duplicate_submission_idempotent`, `test_request_approval_reuses_live_pending`, `(connector_id,operation_target_id)`·`(command_id,step_key)` UNIQUE(`test_spec003_foundation.py`), decision CAS(`test_decision_approve_then_cas_blocks_second`) | 충족 |
| 부분 실패 증거 | `test_partial_failure.py`(M1 성공·M2 실패·M3 미실행 → partial + 대상별 result), `test_results_partial_classification_two_targets`, `shared_dependency` 409(`test_results_shared_dependency_blocked`, `test_shared_mcp_preserved.py`) | 충족 |
| 원복 재현 | `test_rollback_flow.py::test_it016_rollback_prepare_execute_full_flow`(prepare 쓰기 0→승인→execute→재조회→rolled_back 불변) + `test_it016_rollback_restore_impossible_when_artifact_deleted`(복원 불가 명시) | 충족(모형 커넥터) |
| Windows Skill 실측(G3 최소 요건의 실 플랫폼 축) | IT-022 미실행 — 절차·기록 양식만 문서화. capability 실측 레코드 공란 | **미충족 — G3 완전 종료 전 별도 승인 실험 필요** |

결론: 계약·모형 수준 증거는 충족. 실 플랫폼(Windows) 재현 증거가 비어 있어
G3는 "모형 검증 완료, 실측 보류" 상태로 기록한다.

## 3. 계약 편차 (DEVIATION)

`tests/contract/test_change_ops_contract.py` 모듈 docstring 기준 — 코드를
고치지 않고 테스트로 고정한 편차 4건:

- **DEVIATION-1** (§1.2 멱등성): `claim`·`authorize-write`는 Idempotency-Key
  없이 200. claim은 순수 CAS 멱등(fence 정확성 우선), grant 원문은 멱등
  캐시에 저장하지 않고 `(command_id,step_key)` UNIQUE 원장이 도메인 멱등
  제공 — routers/commands.py docstring에 근거 명시.
- **DEVIATION-2** (§4.1 approval-requests "201"): 동일
  operation+purpose+plan_hash의 생존 pending 재요청은 새 행 없이
  200+`created:false`로 수렴 — 중복 승인 원장 방지 취지에 부합하는 확장.
- **DEVIATION-3** (§1.1 오류 코드): `approval_decided`·`approval_missing`·
  `conflict`·`invalid_limit`·`idempotency_key_required` 등 구현 고유 코드가
  문서 예시 목록 밖에 존재 — 목록이 열거형이 아님을 확인하는 수준에서 검증.
- **DEVIATION-4** (§4.1 cancel): cancel은 동기 200으로 재조회 후 실제 상태
  반환 — §4.1이 202를 명시하지 않고 즉시 상태 반환을 규정하므로 정합으로 판단.
- 추가 구현 확장: `POST /operations/{id}/retry`는 §4.1 표에 없는 경로 —
  계약 테스트에서 존재만 검증하고 문서 계약으로 취급하지 않음.

## 4. 미해결·보류 항목

### 4.1 spec.md NEEDS CLARIFICATION (spec.md §[NEEDS CLARIFICATION])

1. **승인 유효기간 최종값** — 24시간은 초기안(`approval_ttl_hours` 기본값).
   운영 정책 확정은 G6(03 §6 미정 항목).
2. **요청/승인 분리 정책** — 개인 자기 승인 허용 여부가 조직 정책으로
   명시돼야 하며 기본값 미정(05 §2, 03 §6).
3. **capability 실측 레코드** — Windows Skill install/remove의
   `verified_auto` 조합은 IT-022 실험 후에만 확정 가능. 현재 capability
   테이블은 비어 있다고 가정(deny-by-default).
4. **authorize-write grant TTL 수치** — "짧은 만료"의 구체 TTL
   (`write_grant_ttl_seconds`)과 단계 저널 보존 기간은 구현 시 운영
   설정으로 확정(17 §4).

### 4.2 코드 내 DEFER 주석

spec 003 신규 코드(`services/{approvals,writegrants,recovery,dispatch,
results,capability_exp}.py`, `api/routers/{approvals,commands,audit}.py`,
`adapters/`)에는 DEFER 없음. 기존 코드의 DEFER는 대부분 M1/M2 범위:

- `services/operations.py:414`, `api/routers/scans.py:139`,
  `services/catalog.py:266`, `services/readme_analysis.py:499` — 조직별
  동시 job 수 제한(레이트 리밋) 스펙 미정.
- `services/inventory.py:239,338,342,420`,
  `api/routers/operations.py:84` — 계약 편차(NULL↔"" 변환, observed_at
  길이만 검사, entries JSON, 머신별 최신 스냅샷 SQL 윈도우) — M2 유산,
  본 스펙 범위 밖.

### 4.3 테스트 공백

- UT-021 전용 상태 전이 단위 테스트 부재(PARTIAL) — 허용/금지 전이 전수
  표는 통합·계약 테스트로만 간접 검증.
- UT-030 전용 redaction 단위 테스트 부재(PARTIAL) — canary 마스킹은
  IT-021 통합에서만 검증.
- IT-022 실 플랫폼 실험 NOT RUN — `docs/experiments/IT-022_windows_skill.md`
  절차·기록 양식 준비 완료, 승인·실행·§8 증거 기록 필요.
