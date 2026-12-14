# 지원표 (Support Matrix) — agentcenter (T041)

**작성일**: 2026-12-02 | **상태**: 초안 — US3 검수 결과 미확정으로 verified_auto 조합 없음
**근거**: 04 §2 capability 계약, 05 §11, spec 006 T041

## capability 정의

| capability | 의미 |
|---|---|
| verified_auto | 검증된 조합 — 자동 관리 허용(현재 **0건**) |
| guided | 안내·수동 절차로 지원 — 자동 apply 없음 |
| manual | 사용자 직접 수행, 시스템은 관측만 |
| investigating | 조사 중 — 지원 약속 없음 |
| unsupported | 지원하지 않음 — 명시적 미지원 문구 표시 |

## 조합별 지원 상태 (현재)

| 자산 유형(asset_type) | 액션 | OS | capability | 근거 |
|---|---|---|---|---|
| README/문서 번역 | translate | 전체 | guided | 검수 IT-005 부분 — verified_auto 미승격 |
| Skill/MCP 파생 | derive/integrate | 전체 | guided | IT-007~008 검수 대상, 승격 보류 |
| 단일 대상 변경 | apply/rollback | 전체 | guided | IT-009~016 검수 대상 |
| 실제 플랫폼 조합 | 전체 | Windows | unsupported | IT-022 미실행 — 별도 옵트인 필요 |
| 나머지 조합 | — | — | investigating | US3 판정표 확정 전 |

## 명시적 미지원·미확인 문구

- "미확인(unknown)"은 성공이 아니다 — 검사·관측이 완료되지 않은 상태.
- 실제 플랫폼(Windows) 조합은 승인 전까지 unsupported로 표시한다.
- 지원표는 US3 판정표 확정 후 verified_auto 조합 목록으로 갱신한다.
- 각 조합의 버전 범위·evidence_ref는 판정표의 증거 ID를 참조한다.

## 갱신 절차

US3 test-results.md 판정표 → 지원표 capability 반영 → G6에서 제한 공개 범위로 확정.
