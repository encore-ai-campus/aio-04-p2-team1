# 관제 UI 행동 명세 (spec 005 US5 — T045)

실행은 Playwright 확정 후 — 본 문서는 UI-012~015·019 시나리오의
행동 계약을 고정한다. 구현체는 `web/src/hooks/useEventStream.ts`(SSE),
`web/src/api/hooks.ts`(폴링 조회)를 사용한다.

## UI-012 — 연결 상태 표시

- `GET /agents`의 `connection_state`(online/stale/offline/unregistered)를
  에이전트 행에 표시. 색상 외에 텍스트 라벨 병기(UI-019 색상 독립).
- heartbeat 중단 후 서버 판정이 offline로 바뀌면 UI는 다음 폴링에서
  갱신된다 — Run 상태(running 등)와 혼동 표시 금지(연결≠실행 분리).

## UI-014 — 중복·역순 이벤트

- SSE 프레임은 `receive_cursor`(`id:`) 기준으로만 정렬 표시한다.
- 같은 커서 재수신·역순 프레임은 `useEventStream`가 버린다
  (`receive_cursor <= lastCursor` 드롭) — 목록에 중복 행 없음.
- `occurred_at`(원본 시각)과 `received_at`(서버 수신)이 다를 수 있음을
  표시 계층이 구분한다.

## UI-015 — 커서 만료 복구

- SSE가 410 `cursor_expired`를 받으면:
  1. `resyncing` 상태 표시(갱신 중 스피너/문구).
  2. `GET /events?limit=200`으로 최신 페이지를 받아 갭을 메운다.
  3. 마지막 receive_cursor부터 스트림 재구독 — 중복 없음.
- 재동기화 실패 시 마지막 에러를 표시하고 백오프 재시도.

## UI-019 — 접근성

- 이벤트 목록은 `role="log"`+`aria-live="polite"`(기존 EventStream
  패턴 유지). 신규 스트림 뷰도 동일 계약.
- 연결 상태·수준은 색상 단독 표현 금지 — 텍스트 라벨 병기.
- 키보드 탐색: 목록 항목 포커스 가능, 상태 필터는 네이티브 컨트롤.
- 초점 복원: 상세→목록 복귀 시 스크롤/포커스 위치 유지.

## 데이터 계약 요약

- 목록: `GET /agents`, `GET /runs`, `GET /events` —
  `{items, next_cursor}` 커서 페이지(default 50/max 200).
- 상세: `GET /runs/{id}` — run+session+agent+configuration+usage+history.
- 스트림: `GET /events/stream` — `id:`=receive_cursor,
  `event:`=type, `data:`=event JSON. Last-Event-ID/`?cursor=` 재개,
  410 `cursor_expired`.
