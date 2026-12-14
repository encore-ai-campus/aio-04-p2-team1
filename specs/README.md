# agentcenter Spec Kit 산출물 인덱스

이 디렉터리의 spec/plan/tasks는 제품 요구를 구현 단위로 분해한 기록이다. 001~006은 초기 v1.0.0 설계 세트에서 출발했고, 007~014는 그 뒤 추가된 UI·수집기·스킬·HUD·런타임·하드닝 요구를 다룬다.

**계약 우선순위**: 현재 구현 상태의 단일 기준은 커밋된 코드와 `docs/v1.0.5/` AS-BUILT 문서다. spec 문서는 요구 의도와 추적 ID의 근거로 사용한다. spec과 코드·v1.0.5 문서가 충돌하면 코드가 현재 사실이고, 문서와 spec을 함께 갱신해 정합성을 회복한다. 과거 v1.0.0 문서는 초기 설계 이력으로만 본다.

## Spec ↔ 문서 ↔ 마일스톤 매핑

| Spec | 범위 | 마일스톤/게이트 | 핵심 기준 |
|---|---|---|---|
| [001-platform-foundation](001-platform-foundation/) | 인증·조직·머신·커넥터 등록, 작업큐/outbox/멱등, artifact 저장소 | M1 / G1 | AC-AUTH-01 |
| [002-asset-manager](002-asset-manager/) | 자산 import·AssetVersion, 인벤토리 스냅샷, README 분석, 위험 검사 | M2 / G2 | AC-SM-01~04 |
| [003-change-operations](003-change-operations/) | 승인 기반 변경, apply 권한 원장, 커넥터 명령 프로토콜, 취소·복구 | M3 / G3 | AC-AUDIT-01 |
| [004-conflict-merge](004-conflict-merge/) | 중복·상충 검사, 머지 제안·revision, 다중 대상 적용 | M4 / G4 | AC-SM-05, AC-SM-06 |
| [005-agent-observability](005-agent-observability/) | 에이전트·Run·이벤트 정규화, heartbeat·연결 상태, SSE | M5 / G5 | AC-OBS-01, AC-OBS-02 |
| [006-pilot-ops](006-pilot-ops/) | 배포·migration·비밀 주입, 백업·격리 복원, 검수·파일럿·운영 전환 | M6 / G6 | IT-023 포함 |
| [007-workmate-ui-port](007-workmate-ui-port/) | workmateboard UI 이식과 관제센터 화면 확장 | 후속 UI 트랙 | spec.md US |
| [008-modularization](008-modularization/) | 대형 모듈 분해와 TDD 리팩터링 | 후속 구조 트랙 | spec.md US |
| [009-local-collector-agent](009-local-collector-agent/) | 로컬 PC 수집기 에이전트와 통합 설치·수집 경로 | 후속 수집 트랙 | spec.md US |
| [010-local-skill-manager](010-local-skill-manager/) | 로컬 스킬 매니저, 인벤토리·검사·관리 작업 | 후속 스킬 트랙 | spec.md US |
| [011-token-usage-hud](011-token-usage-hud/) | phosphor-hud 토큰 사용량 HUD 이식 | 후속 사용량 트랙 | spec.md US |
| [012-agent-runtime](012-agent-runtime/) | 에이전트 런타임(tool loop·세션 메모리·RAG·LangGraph·승인) — spec 자체가 계약(contracts/runtime-api.md) | 런타임 트랙 | spec contracts/runtime-api.md, data-model.md |
| [013-code-hardening](013-code-hardening/) | 코드 하드닝·보안·리팩터링 | 후속 하드닝 트랙 | spec.md US |
| [014-agent-task-list](014-agent-task-list/) | 에이전트 작업 목록 수집·표시 | 후속 관측 트랙 | spec.md US |

## 의존 순서

초기 마일스톤 의존성은 다음과 같다.

```text
001 (G1) → 002 (G2) → 003 (G3) → 004 (G4)
   └──────────→ 005 (G5) ──→ 006 (G6)
```

- 005의 이벤트 수집은 001의 커넥터 인증을 사용하지만 003의 변경 적용과는 독립 진행 가능하다.
- 006은 M3~M5 산출물의 배포·복원·검수를 포함하므로 초기 마일스톤의 마지막 관문이다.
- 007~014는 초기 마일스톤 이후 추가된 독립 트랙이다. 각 spec의 plan/tasks가 실제 의존성을 정의한다.

## 파일 구성 규칙

- 각 spec 디렉터리: `spec.md`(사용자 스토리·요구사항), `plan.md`(기술 계획), `tasks.md`(실행 태스크, WBS/UT/IT/UI ID 매핑).
- `NEEDS CLARIFICATION` 표기 항목은 구현 전 결정이 필요한 미정 항목이다.
- 신규 spec 추가 시 이 표에 행을 추가하고 번호를 이어간다.
