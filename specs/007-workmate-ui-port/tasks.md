# Tasks: workmateboard UI 이식

2026-12-10 현재 A3의 승인 센터 전용 화면은 제거됐다. A3 체크는 당시 구현 완료 이력이며 현재 요구사항이 아니다.

## Stage A — P1 (Runs; 승인 센터 기록은 폐기)

- [x] A1. `api/types`에 Run/RunDetail/Event/AuditLog/Machine/Project 타입 정리 (`web/src/api/types.ts` 또는 기존 metrics 타입 확장)
- [x] A2. `RunsPage.tsx`: run 목록(상태 뱃지·필터·cursor 페이지네이션) + run 선택 상세(세션/모델/이벤트 타임라인/usage) — `#runs`
- [x] A3. `ApprovalsPage.tsx`: `waiting_approval` run 목록 + `POST /approvals/{id}/decisions` 승인/거절(사유 입력) — `#approvals` (당시 구현; 2026-12-10 제거)
- [x] A4. App.tsx 라우트·사이드바 배선 + `tsc`/vite 빌드 검증
- [x] A5. Stage A 커밋 전 적대적 리뷰(codex) → 커밋·푸시·배포

## Stage B — P2 (세션 + 실행 분석)

- [x] B1. 세션 데이터 경로 확정(전용 API 유무) — 없으면 store/API 소규모 추가 여부 결정 후 구현
- [x] B2. `SessionsPage.tsx`: 세션 목록 + 상세(run/이벤트 타임라인) — `#sessions`
- [x] B3. `MonitorPage.tsx`: 상태 분포·실패율·모델별·일별 활동 집계 — `#monitor`
- [x] B4. 빌드 검증 + 리뷰 + 커밋·배포

## Stage C — P3 (감사 + 인프라 + 운영)

- [x] C1. `AuditPage.tsx`: audit-logs 테이블+필터(admin) — `#audit`
- [x] C2. `InfraPage.tsx`: machines/projects 목록+생성·수정 — `#infra`
- [x] C3. `OperationsPage.tsx`: operations 목록+상태 액션 — `#ops`
- [x] C4. 빌드 검증 + 리뷰 + 커밋·배포

## 병렬 전략

Stage 내 페이지 컴포넌트는 파일이 분리돼 병렬 서브에이전트 가능. App.tsx/routes·styles.css 공통 파일은 직렬로 마지막에 배선해 충돌 방지.
