# M1~M5 완료 상태 확인 (T006)

**확인일**: 2026-12-02 | **확인자**: spec 006 구현 작업 | **기준**: `docs/v1.0.0/03_개발로드맵_v1.0.0.md` §2 의존성

## 판정: **부분 충족 — spec 004·005 미구현으로 US3(검수)·US4(파일럿) 일부 차단**

| 마일스톤 | spec | 상태 | 근거 |
|---|---|---|---|
| M1 플랫폼 기반 | 001-platform-foundation | ✅ 구현됨 | `src/agentcenter/` 전체 골격, Store 이중 방언, OIDC·세션, audit_logs, 멱등·CSRF·에러 계약, `/health/*` |
| M2 자산 관리 | 002-asset-manager | ✅ 구현됨 | assets/asset_versions/sources/inventory_snapshots, artifact_refs, scans, readme_analysis, radar |
| M3 변경·운영 | 003-change-operations | ✅ 구현됨 | change_operations/approvals/commands/write_authorizations, recovery_epoch 차단, dispatch·lease·fence, rollback prepare/execute, IT-023 epoch 테스트 |
| M4 충돌·병합 | 004-conflict-merge | ❌ **미구현** | `specs/004-conflict-merge/` 문서만 존재, 대응 코드 없음. `merge_proposal_id` 컬럼은 스키마에 예약됨 |
| M5 에이전트 관제 | 005-agent-observability | ❌ **미구현** | `specs/005-agent-observability/` 문서만 존재. 관제 이벤트 수집·대시보드 경로 없음 |

## G6에 미치는 영향

- **US1(배포)·US2(백업·복원)**: M1~M3 구현으로 수행 가능 — 본 spec에서 구현.
- **US3(검수)**: UT/IT는 M1~M3 범위 케이스를 실행 가능. 단 UT-001~032·IT-001~023 중 M4/M5 기능에 해당하는 케이스(merge 제안, 관제 이벤트, capability 승격 근거 일부)는 **blocked — 선행 spec 004/005 구현 필요**로 기록한다. 통과로 집계하지 않는다.
- **US4(파일럿)**: 검증된 `verified_auto` 조합이 M4/M5 없이 도출 가능한지 US3 결과로 판정 — 현재는 "제한적 파일럿 계획 수립 + 실행 보류" 상태로 기록한다.
- **US5(정책)**: 지원표·약관·요금·당번·보존 정책 문서는 작성하되, 지원 조합·가격·RPO/RTO 확정은 "미정/보류"로 책임 역할·결정 시점을 기록한다(임의 약속 금지 — FR-OPS-024).

## 후속 권장

- spec 004·005 완료 후 US3 잔여 케이스 재실행 → US4 파일럿 실행 → 지원표 확정.
