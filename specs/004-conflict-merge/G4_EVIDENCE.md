# G4 게이트 증거 — spec 004 중복·상충·통합 (M4)

검증 기준선: `uv run --extra dev pytest tests -q` → **586 passed**
(기존 554 + 신규 32: unit 18 + integration 10 + contract 4).
`ruff check src tests` clean, `mypy src/agentcenter` clean.

## UT 매핑 (단위)

| UT | 내용 | 증거 |
|----|------|------|
| UT-006 | 동명만 같은 자산은 중복 아님 — exact_duplicate는 source_ref+content_hash 일치·서로 다른 version만 | tests/unit/test_conflict_rules.py::test_exact_duplicate_*, test_same_name_only_is_not_duplicate |
| UT-007 | semantic_similar은 advisory 전용 — 삭제·적용 경로 없음 | test_similarity_* + integration test_conflict_check_flow(sim.review_status=='advisory') |
| UT-008 | 같은 endpoint·다른 인증 identity는 별개 보존 — 토큰 공유·자동 병합 없음 | test_same_endpoint_different_auth_is_separate + integration noted conflict(evidence.differing_fields만 기록, identity 값 비노출) |
| UT-009 | config/policy/dependency 상충 근거·역참조 기록 | test_command_names/approval_policy/dependency_refs + integration kinds ⊇ {config,policy,dependency} |
| UT-031 | PATCH → revision+1·새 후보·옛 검사/승인 재사용 금지 | test_merge_proposal_patch_bumps_revision_and_invalidates + test_merge_apply_plan_hash_binds_revision |

## IT 매핑 (통합)

| IT | 내용 | 증거 |
|----|------|------|
| IT-007 | conflict-check 202→job→분류 결과 조회, limitations 동반 | test_conflict_check_flow_classifies_conflicts, test_conflict_check_list_and_filters, test_conflict_check_stale_snapshot_limitation |
| IT-008 | merge-proposals 202→후보 생성→merge_apply operation 연계·plan_hash 결합·PATCH 차단 | test_merge_proposal_flow_ready_candidate, test_merge_proposal_license_mismatch_blocked, test_merge_proposal_patch_*, test_merge_apply_* |

## 계약 (contract)

- tests/contract/test_conflict_merge_contract.py — 06_API §3 경로 OpenAPI 노출, POST 202 필수 키(check_id/proposal_id·job_id·resource_*), 07_DB §5 enum 정합.
- tests/contract/test_asset_apis_contract.py — CONTRACT_ACTIONS에 merge_apply 추가(06_API §4.1·06 §capability enum 정본과 일치 확인).

## 원본 보존·재검사·대상별 결과 증거

- 원본 asset_versions 불변: merge_proposals._build_candidate는 후보를 별도 asset(`merge-proposal:{id}`)·별도 asset_version(source_ref=`…:r{revision}`)으로만 생성 — integration test에서 원본 content_hash 불변 assert.
- 재검사 강제: PATCH → revision+1·status=draft·candidate 비움·연결 operation planned/scanning/awaiting_approval → blocked + approvals invalidated; apply 경로는 dispatch._recheck_snapshot_and_plan이 proposal ready·candidate 일치를 재검증하고 plan_hash 불일치 시 configuration_drift/plan_hash_mismatch로 승인 무효화.
- 대상별 결과: merge_apply는 기존 M3 operation_targets/commands 파이프라인 재사용 — targets[].result·shared_dependency 판정은 spec 003 계약 그대로(merge_apply diff의 제거 대상에 대해 동일 규칙 재검증, services/merge_apply._shared_dependency_survivors).
- 판정 한계: conflict_checks.limitations·merge_proposals.limitations에 list_incomplete/auth_scope_unknown/stale_snapshot/source_version_missing/license_mismatch/license_missing/restriction_phrase_missing/source_scan_incomplete 기계 코드 기록 — 무충돌 확정 없음(FR-012).

## 미실행/blocked 집계 (03 §4)

- semantic_similar의 LLM 보조 provider는 훅만 제공 — 기본 경로는 규칙 점수만 사용(결정적). 실 LLM 호출 경로는 미실행(계약상 advisory 힌트, 점수 불변 테스트로 대체).
- merge_apply의 물리 쓰기(커넥터 명령)는 M3 dispatch 계약 재사용 — 본 spec 테스트는 operation 생성·승인 결합·drift 차단까지 검증(커넥터 E2E는 spec 003 테스트가 커버).
- 다중 대상 부분 실패·rollback 연계(IT-014 패턴, tasks T029/T035)는 M3 operation 파이프라인 재사용으로 커버된다고 판단 — 별도 신규 테스트 없음(기존 test_partial_failure/test_rollback_flow 통과로 회귀 확인).
