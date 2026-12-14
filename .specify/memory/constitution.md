# agentcenter Constitution

`docs/v1.0.0/` 설계 문서 세트에서 도출한 불변 원칙. 모든 spec/plan/tasks와 구현은 이 원칙을 준수해야 한다.

## Core Principles

### I. 문서 우선 (Docs-as-Contract)

- 요구사항·API·DB·상태 계약의 단일 기준은 `docs/v1.0.0/`이다. spec 산출물은 이를 구현 단위로 분해한 것이며, 충돌 시 v1.0.0이 우선한다.
- 계약 변경은 v1.0.0 문서와 해당 spec/plan/tasks를 함께 갱신해야 한다. 문서 없이 코드만 바꾸지 않는다.
- "문서 작성 완료"와 "구현·검증 완료"는 별개다. 미검증을 완료로 주장하지 않는다.

### II. Deny-by-Default 권한·승인

- 모든 API는 인증 주체와 소유 관계에서 scope를 도출한다. 사용자 본문의 조직·머신 주장을 신뢰하지 않는다.
- 커넥터 payload의 `org_id`를 서버 권한 근거로 사용하지 않는다.
- 승인·적용·복구는 서버와 커넥터 양쪽에서 재검증한다. UI 비활성화만으로 권한을 집행하지 않는다.
- `verified_auto` capability는 실제 대상 버전·OS·자산·행위 조합 실험 후에만 부여한다. fake adapter 성공만으로 부여하지 않는다.

### III. Null/Unknown 정직성

- 미수집 토큰·모델·사용량은 0이 아니라 `null`/`unknown`으로 표시한다.
- 프로세스·탭·heartbeat만으로 `running`을 생성하지 않는다. 수동 등록을 실시간 관측으로 승격하지 않는다.
- 검사 실패·미검사·시간 초과는 `unknown`/`partial`/`failed`/`timed_out`으로 보존하고 자동 적용을 차단한다. 미탐지를 안전 보증으로 표시하지 않는다.
- 미지원·미확인 조합은 명시적으로 표시하며, 미실행·blocked를 통과로 집계하지 않는다.

### IV. 불변 자산·해시 고정·출처 추적

- 자산은 불변 `AssetVersion`으로 관리하고 `source_ref`·`content_hash`·라이선스를 고정한다.
- 검사는 고정 해시 기준으로 수행하고, 쓰기 직전 재해시·재조회로 드리프트를 탐지한다.
- 원본 보존, 후보 수정 시 새 revision·재검사, 이전 승인 `invalidated`가 원칙이다.
- 허용 출처 외 임의 URL의 분석·다운로드를 금지한다(SSRF·압축 탈출 차단).

### V. 변경 상태·멱등·감사

- 변경 상태: `planned→scanning→awaiting_approval→applying→verifying→completed` (+`blocked`/`failed`/`cancelled`/`partial`/`rollback_pending`/`rolled_back`). 승인: `pending/approved/rejected/expired/invalidated`.
- 변경 POST는 `Idempotency-Key`를 요구한다. 같은 키의 다른 본문은 409.
- 감사 로그는 append-only다. 비밀값·토큰·개인정보 원문을 로그·응답에 포함하지 않는다(마스킹 필수).
- 쓰기 후 `cancelled`로 은폐하지 않는다. 종료·승인 기록을 변조하지 않는다.

### VI. 관제 데이터의 진실성

- heartbeat는 서버 수신 시각 기준이다. 연결 상태(online/stale/offline/unregistered)와 Run 상태를 혼동하지 않는다.
- 순서 역전·재전송·서버 재시작·cursor 만료를 구분하고 과거 상태로 회귀시키지 않는다.
- 종료 Run의 뒤늦은 이벤트는 상태를 되돌리지 않는다. 정정은 별도 이력을 남긴다.

### VII. 테스트·검수 증거

- 단위·통합·UI 검수 항목은 UT-*/IT-*/UI-* ID로 관리하고 기능 ID·API·DB와 연결한다.
- 실패 경로(철회, 승인 만료, 해시 불일치, 중복 요청, 순서 역전, 부분 실패, 복구 실패)는 필수 검수 대상이다.
- 보안 결함·미확인 자동 설치·교차 조직 노출·비밀 유출·허위 정상 표시는 출시 차단이다.
- `202 Accepted`와 모델의 완료 응답만으로 완료 처리하지 않는다.

## Technology Constraints

- 백엔드: Python ≥3.12, FastAPI, LangChain/LangGraph(분석 워커), PostgreSQL, Docker. 프런트엔드: React + TypeScript + Vite + TanStack + Tailwind + React Router.
- API 접두사 `/api/v1`. 오류 형식 `{error:{code,message,request_id,details}}`. 상태코드: 401/403/404/422/409/429/503 구분.
- 웹은 OIDC HttpOnly·SameSite 세션 + CSRF, 커넥터는 별도 Bearer credential.
- 구현 참조: `/Users/sec/Documents/python-projects/workmateboard` (jobMate)의 검증된 패턴을 필요 부분만 이식한다.

## Governance

- 이 Constitution은 다른 모든 관행에 우선한다. 수정은 문서화·승인·마이그레이션 계획을 동반해야 한다.
- 복잡성은 정당화해야 하며, 단순하게 시작해 YAGNI 원칙을 따른다.
- 로그 규칙(CLAUDE.md 공통): 접근/에러/앱/인증/감사 로그 필수, 민감값 로깅 금지.

**Version**: 1.0.0 | **Ratified**: 2026-12-02 | **Last Amended**: 2026-12-02
