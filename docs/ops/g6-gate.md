# G6 출시 판정 자료 (T048·T051)

**작성일**: 2026-12-02 | **상태**: 판정 회의 미개최 — 증거 패킷 준비 완료
**근거**: 03 §2 G6 행, 03 §4 공통 완료 정의, spec 006 T048/T051

## 1. G6 요구 대비 증거

| G6 항목 | 증거 | 상태 |
|---|---|---|
| 보안 검수 | test-results.md UT-001~032·IT-001~021 통과, 비밀 마스킹 검수 통과 | 통과(부분 — spec 004 미구현분 제외) |
| 통합 검수 | tests/integration 448 passed | 통과 |
| UI 검수 | UI-001~020 | **미실행/blocked** — runner·구현 없음 |
| 복원 검수(IT-023) | test_it023_restore.py 로직 통과 | **blocked** — 전용 PG 환경 미확보 |
| 제한 공개 범위 | support-matrix.md — verified_auto 0건, guided/manual만 | 초안 확정 |
| 파일럿 측정 | pilot-results.md | **미실행** — 선행 조건 미충족 |
| 정책 결정 | pending-decisions.md 6종 | **보류** — 법무·사업 결정 대기 |
| 배포·복구 인계 | runbook-deploy/backup-restore, handover.md | 준비 완료(문서) |

## 2. 출시 차단 항목

- 실패 테스트: 0건
- P0 결함: 없음
- **G6 마감 전 해소 필요**: IT-023 전용 환경 실행, UI 검수 실행, 파일럿 실행, 미정 항목 6종 결정/보류 사유

## 3. 제한 공개 범위 (verified_auto 조합 목록)

- **현재 verified_auto: 0건** — 지원표상 모든 조합은 guided/manual/investigating.
- G6에서 공개 범위를 "안내·수동 중심 + verified_auto 없음"으로 제한하거나, 검수 추가 후 확정.

## 4. 판정 회의 입력 링크

- 검수 판정표: docs/ops/test-results.md
- 지원표: docs/ops/support-matrix.md
- 파일럿 결과: pilot/pilot-results.md(미실행)
- 정책 문서: terms-draft, pricing-limits, retention-policy, oncall-roster, support-procedure
- 미정 항목: docs/ops/pending-decisions.md
- 배포/복원: docs/ops/runbook-*.md, deploy-verification.md, restore-rehearsal.md

## 5. 판정

**보류 권고** — US3 통과분은 있으나 UI 검수·파일럿·IT-023 전용 환경·정책 결정이 미완.
각 항목의 재개 조건은 해당 문서에 기록됨. 미실행을 통과로 집계하지 않는다.
