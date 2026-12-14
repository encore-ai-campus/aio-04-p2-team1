# skill-manager-integration skill UI → agentcenter 이식 지도

작성일: 2026-12-09 · 상태: 1~3차 완료, 4차 판단 완료
원칙: Demo UI 구조·표시 계약을 agentcenter 실제 데이터에 연결. Mock/Replay 데이터 소스는 이식하지 않음.

## 영역별 대응표

| Demo 컴포넌트 | 역할 | agentcenter 대응 위치 | 이식 방식 |
|---|---|---|---|
| `detail/SkillDetailModal.tsx` | 설치 Skill 상세 모달 | `features/skills/components/SkillDetail.tsx` | 기존 모달에 Demo의 섹션 구조 반영 |
| `detail/KoreanContent.tsx` | 한국어 설명·사용법 5상태 계약 | SkillDetail 내부 섹션 신설 | 실데이터 없으면 "미제공" 표시 계약만 이식 |
| `detail/RegistrationBlocks.tsx` | 등록 차단 사유 표시 | SkillDetail 또는 별도 패널 | 차단 사유 데이터 소스 확인 필요 |
| `detail/ValidationLimits.tsx` | 검증 한계 고지 | SkillDetail 하단 | 정적 문구 이식 가능 |
| `installed/InstalledSkills.tsx` | 설치됨 목록 | `features/skills/SkillManager.tsx` | 이미 유사 — 표시 요소만 보강 |
| `inspection/InspectionPanel.tsx` | 보안검사 결과 표시 | skill-actions scan 결과 UI | scan 결과 필드 계약 확인 필요 |
| `operations/InstallExampleModal.tsx` | 설치 예시 모달 | `components/InstallDialog.tsx` | 유사 기능 존재 — UX 비교 후 부분 반영 |
| `catalog/CatalogSkills.tsx` | 카탈로그 스킬 목록 | radar/SkillRadar 또는 신규 탭 | agentcenter는 radar가 카탈로그 역할 — 통합 방식 결정 필요 |
| `comparison/*` (5개) | 중복 비교·검색 Replay·Mock 병합 | 해당 개념 없음 | 실데이터 없는 영역 — 후순위/보류 |
| `integration/IntegrationPanel.tsx` | 통합 패널 | 해당 개념 없음 | Mock 전용 — 이식 대상 아님 |
| `radar/RadarDiscovery.tsx`, `ReplayRadar.tsx` | 레이더 탐색·Replay | `features/radar/SkillRadar.tsx` | 이미 실구현 — Demo 표시 요소만 선별 반영 |
| `OutOfScope.tsx` | 범위 외 안내 | 없음 | 필요 시 정적 페이지 |

## 진행 순서 (권장)

1. **SkillDetail 보강** — KoreanContent 계약 섹션 + ValidationLimits + 등록 차단 사유 (실데이터 없으면 미제공 계약 표시)
2. **InspectionPanel** — scan 결과 표시 계약 (백엔드 scan 결과 필드 확인 후)
3. **SkillManager 목록 표시 보강** — Demo의 상태 배지·근거 표시 요소
4. **카탈로그/비교/통합** — 실데이터 연결 가능 여부 개별 검토 (Mock 전용은 이식 제외)

## 진행 결과

- **1차 완료**: `SkillDetail.tsx` 탭 구조 재구성 — 개요(SKILL.md 읽기/편집+출처·해시·권한 미제공)/검사 결과(미제공 계약)/변경 이력(세션 op 기록)/사용 안내(한국어 미제공 계약). 삭제 모달에 queued≠완료 문구.
- **2차 완료**: `SkillActions.tsx` Findings → Demo InspectionPanel 구조 (고위험/스캔/발견/중하 통계 + 안전 고지). insp-stats CSS 추가.
- **3차 완료**: `SkillManager.tsx` 목록 행에 parse_error danger 배지 + has_skill_md=false "SKILL.md 없음" 배지.
- **4차 판단**: catalog→agentcenter radar/assets가 이미 실구현(이식 불필요), comparison(중복 비교)·integration(통합 패널)은 백엔드 계약 없어 이식 보류 — Mock 전용 개념.

## 공통 원칙

- Mock/Replay 데이터 소스·fixture는 이식하지 않음 — agentcenter 실 API만 사용
- 한국어 계약 필드(핵심기능·통제카테고리 등)는 백엔드 미제공 시 "미제공" 상태로 표시 (Demo 계약과 동일)
- 각 단계별로 web 테스트/build 통과 후 별도 커밋
