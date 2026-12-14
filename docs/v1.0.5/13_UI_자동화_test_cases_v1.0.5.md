# 13. UI_자동화_test_cases

| 항목 | 값 |
|---|---|
| 문서 버전 | 1.0.5 |
| 기준일 | 2026-12-11 |
| 제품 | agentcenter |
| 문서 상태 | AS-BUILT — 대상 UI(`web/`)는 9개 실제 뷰이나 브라우저 자동화 테스트 미구축 |
| 테스트 상태 | UI-001~UI-020 전부 **미실행**. `web/`의 vitest는 **591건(63 파일)**이며 model 순수 로직뿐 아니라 여러 component/page의 **server-rendered static markup** 테스트를 포함한다. 그러나 실제 브라우저 DOM 상호작용·네트워크·SSE 검증은 없고 e2e runner·`tests/ui/` 디렉터리도 없음 |

## 1. 범위와 판정

대상은 `web/`의 React+TypeScript SPA(Vite)다. 현재 `App.tsx`의 실제 뷰는 9개다 —
관제센터, 세션/실행 내역(`#sessions`·`#runs` 모드), 런타임, 실행 분석, 인프라,
활동 로그, 토큰 사용량, 스킬 매니저, Skill Radar. 사이드바는 관제센터 /
실행 관측(세션·런타임·실행 분석) / 운영 관리(인프라·활동 로그) /
자산·분석(토큰 사용량·스킬 매니저·Skill Radar) 4그룹이고 헤더 EN/KO 언어 토글
(`i18n/` 모듈, localStorage `agentcenter-lang`)이 있다(18 문서 참조).
`#device`는 인프라 별칭이고 `#ops`·`#approvals`는 별도 뷰가 아니라 대시보드로 fallback한다.

v1.0.3에서 `web`에 vitest가 도입돼 `features/*/model.test.ts` 12개 파일 269건이
표시 포맷·집계·분류의 순수 로직을 검증하기 시작했다(`cd web && npm test`).
현재는 **591건(63 파일)**이며 model 외에도 component/page를 `renderToStaticMarkup` 등으로
검사하는 테스트가 있다. 그래도 Playwright/Cypress 등 실제 브라우저 자동화 러너와
e2e 테스트 코드는 없어 아래 UI-001~UI-020은 전부 **미실행**이다. vitest 통과를
브라우저 자동화 통과로 집계하지 않는다. 아래 기대결과는 합격 기준이며 실제 관찰 결과가 아니다.
수동 확인이나 코드 리뷰를 자동화 통과로 집계하지 않는다.

주의: 여러 케이스는 아직 라우트가 연결되지 않은 변경 운영(`#ops`), 제거된 승인 센터,
존재하지 않는 MCP 상세/diff/머신 철회/수동 에이전트 수정 화면을 전제로 한다.
현재 UI에서 실행할 수 없는 부분은 성공·실패가 아니라 **blocked/미적용**으로 기록하고,
화면이 다시 연결되거나 케이스가 현재 화면 기준으로 재작성된 뒤 재개한다.

행동 계약의 일부는 `specs/005-agent-observability/ui_scenarios.md`가 고정한다
(UI-012 연결 상태 표시, UI-014 중복·역순 드롭, UI-015 410 resync, UI-019 접근성).

심각도 P0는 권한·무결성·거짓 정상·복구 실패의 출시 차단 수준, P1은 주요 기능·표시 회귀다.
각 케이스는 독립 fixture에서 수행하고 결과에는 request_id, 대상 해시, 비밀 제거 증거를 남긴다.

## 2. 케이스

### UI-001 로그인·권한 안내
- 요구: AC-AUTH-01; 심각도: P0; 상태: 미실행.
- 전제: 세션 없음·조회자·승인자 UI 모형.
- 입력·절차: 보호화면 진입 후 각 역할로 변경 운영(`#ops`) 탐색.
- 기대결과·증거: 인증 유도·권한 부족 명시; 숨김 버튼만으로 서버통제 대체 안 함.
  각 페이지는 401/403 시 로그인 링크(`/api/v1/auth/oidc/login`) 안내를 표시한다(18 §6).
  자동화 미구축 — runner 선정 후 구현.

### UI-002 머신·프로젝트 선택
- 요구: AC-SM-01; 심각도: P0; 상태: 미실행.
- 전제: M1/P1과 M2/P2 서로 다른 설치목록.
- 입력·절차: 대상 선택 변경 후 적용 검토 진입(변경 운영 `#ops` 상세 모달).
- 기대결과·증거: 현재 대상·client version·scope 지속 표시; 이전 대상 승인 재사용 없음.

### UI-003 지원 경계
- 요구: AC-SM-01; 심각도: P0; 상태: 미실행.
- 전제: verified_auto와 guided/manual/unknown version.
- 입력·절차: 각 조합 자산 상세·버튼 확인.
- 기대결과·증거: verified_auto 쓰기만 활성; ChatGPT 웹 안내·수동 및 미확인 설명. 현재 verified_auto 조합 0건(deny-by-default)이므로 실데이터 기준으로는 전부 비활성 표시가 기대값.

### UI-004 검색·추천 근거
- 요구: AC-SM-02; 심각도: P1; 상태: 미실행.
- 전제: 허용 출처 결과·빈 결과·오류 모형.
- 입력·절차: 이름/한국어·유형·provider 필터와 다음 cursor(스킬 매니저 `#skills`).
- 기대결과·증거: 조건 유지·추천 근거/권한/대체안 표시; 빈 결과와 오류 구별.

### UI-005 README 한국어·원문
- 요구: AC-SM-03; 심각도: P1; 상태: 미실행.
- 전제: 영문·중문·한국어·부분 번역 응답.
- 입력·절차: 언어 전환·원문 링크·코드 복사.
- 기대결과·증거: 명령·경로·모델ID 보존; 출처·버전·해시·불완전 표시.
  v1.0.3 비고: UI 언어 토글(EN/KO)은 표시 로케일(`i18n/` 모듈)이며 README 번역 언어와 별개다 —
  혼동하지 않도록 검증 시 구분한다.

### UI-006 위험과 검사 한계
- 요구: AC-SM-04; 심각도: P0; 상태: 미실행.
- 전제: low/unknown·failed/timed_out·부분 scan.
- 입력·절차: 스캔 보고서 펼치기(변경 운영 상세 모달의 스캔 요약)·적용 시도.
- 기대결과·증거: 근거·규칙버전·미검사 항목·오탐/미탐 한계; 실패를 안전 뱃지로 표시 안 함.

### UI-007 중복·인증 구분
- 요구: AC-SM-05; 심각도: P0; 상태: 미실행.
- 전제: 동명·정확중복·유사·같은URL 다른auth.
- 입력·절차: 충돌 목록과 MCP 상세 열기.
- 기대결과·증거: 종류·인증 scope 차이·참조 관계 표시; 토큰 평문 없음·자동삭제 없음.

### UI-008 통합 diff 검토
- 요구: AC-SM-06; 심각도: P0; 상태: 미실행.
- 전제: Skill A/B 및 revision별 후보.
- 입력·절차: diff 열기→후보수정→승인 시도.
- 기대결과·증거: 원본·출처·제약 유지, 수정 후 새 검사·승인 요구; 코드자동병합 없음.

### UI-009 변경 승인 범위
- 요구: AC-AUDIT-01; 심각도: P0; 상태: 폐기(2026-12-10).
- 사유: 승인 센터 메뉴와 `features/approvals/` 화면이 제거됐다. `#approvals`는
  별도 뷰가 아니라 대시보드로 fallback해야 한다.
- 후속 회귀 기준: 운영 관리 메뉴에 승인 센터 링크가 없어야 하고, 변경 운영 상세에
  승인 센터로 이동하는 링크가 없어야 한다. 백엔드 승인 결정 API는 변경 운영
  apply/rollback 보안 게이트로 유지되므로 API 계약 테스트 대상이다.

### UI-010 승인 무효화 경합
- 요구: AC-AUDIT-01; 심각도: P0; 상태: 미실행.
- 전제: API 또는 시드 데이터로 승인된 apply approval이 있는 작업을 변경 운영(`#ops`) 상세에 표시한 뒤 plan 수정·만료·drift.
- 입력·절차: 낡은 `#ops` 상세에서 적용 실행을 클릭해 409 수신.
- 기대결과·증거: 무효/만료/계획 변경/drift 등 원인별 안내·새 검토 필요성과 최신 상태 재조회; 성공 토스트와 자동 재시도 없음.

### UI-011 부분 실패·복구
- 요구: AC-AUDIT-01; 심각도: P0; 상태: 미실행.
- 전제: M1 성공 M2 실패 M3 미적용.
- 입력·절차: 변경 운영(`#ops`) 상세 모달·대상별 결과·rollback 진입.
- 기대결과·증거: partial·대상별 증거·복구 한계 표시, 새 복구승인 전 실행 안 함.
  v1.0.3 비고: `features/ops/OperationsPage.tsx` 상세 모달이 스캔 요약·승인 목록·
  연결된 audit-logs(최대 100건)·상태별 액션 버튼(스캔 실행/승인 요청 생성/
  적용 실행/취소/롤백 준비/재시도)을 제공한다 — 액션별 Idempotency-Key 재사용 계약 포함.

### UI-012 연결과 실행 분리
- 요구: AC-OBS-02; 심각도: P0; 상태: 미실행(행동 계약 고정됨).
- 전제: running Run과 heartbeat 단절 모형.
- 입력·절차: 90초 stale·300초 offline 갱신.
- 기대결과·증거: `connection_state`(online/stale/offline/unregistered)만 갱신되고 Run 상태를
  완료/실패로 변환하지 않음·마지막 수신시각 표시. `specs/005-agent-observability/ui_scenarios.md` §UI-012.

### UI-013 관측 모델·누락
- 요구: AC-OBS-01; 심각도: P1; 상태: 미실행.
- 전제: 설정모델·응답모델·수동상태·token null.
- 입력·절차: 실행 내역(`#runs`)·세션(`#sessions`) 필터·행 상세·사용량 합계(토큰 사용량 `#usage`) 확인.
- 기대결과·증거: 출처·unknown·미수집 표시; null=0/수동=실측으로 계산하지 않음.
  v1.0.3 비고: 토큰 사용량 페이지는 `GET /api/v1/usage/summary?days=`의
  totals/daily/by_provider/by_model/providers_daily/trend를 표시한다 —
  `features/usage/model.ts`의 집계 로직은 vitest로 검증되나 화면 표시는 미검증.

### UI-014 SSE 중복·역순
- 요구: AC-OBS-02; 심각도: P0; 상태: 미실행(행동 계약 고정됨).
- 전제: 동일 이벤트 반복과 completed 뒤 running.
- 입력·절차: 스트림 수신·재연결·상세 이력 확인.
- 기대결과·증거: `useEventStream`이 `receive_cursor <= lastCursor` 프레임을 드롭해 행·카운트
  중복 없음·종료 상태 불변; `occurred_at`과 `received_at` 구분 표시(ui_scenarios §UI-014).

### UI-015 SSE 만료 복구
- 요구: AC-OBS-02; 심각도: P1; 상태: 미실행(행동 계약 고정됨).
- 전제: Last-Event-ID 만료와410 응답.
- 입력·절차: 재연결 후 허용 snapshot 응답 지연·성공 주입.
- 기대결과·증거: 410 `cursor_expired` 수신 시 resyncing 표시→`GET /events?limit=200` 갭 메우기→
  마지막 cursor부터 재구독, 중복 없음·허위 최신 표시 없음(ui_scenarios §UI-015).

### UI-016 연결 철회
- 요구: AC-AUTH-01; 심각도: P0; 상태: 미실행.
- 전제: 등록 머신(인프라 `#infra`)과 유효 credential 모형.
- 입력·절차: 철회 확인→완료→늦은 poll/event 응답 수신.
- 기대결과·증거: 철회 상태 명확·신규 작업 차단, 늦은 이벤트로 online 복원 없음.

### UI-017 고객 간 노출
- 요구: AC-AUTH-01; 심각도: P0; 상태: 미실행.
- 전제: A 사용자·B operation/job ID.
- 입력·절차: URL 직접 진입·필터·SSE로 B 데이터 주입 시도.
- 기대결과·증거: 404/접근안내·B 세부 미노출; 클라이언트 캐시도 조직전환 시 분리.

### UI-018 감사 추적·마스킹
- 요구: AC-AUDIT-01; 심각도: P0; 상태: 미실행.
- 전제: 계획·승인·command 결과·canary 응답.
- 입력·절차: 변경 운영 상세 모달의 연결 audit-logs·활동 로그(`#audit`)·오류 상세·복사 기능 확인.
- 기대결과·증거: request_id·행위·대상·해시 연결; 키·원문대화·개인경로 미노출.
  v1.0.3 비고: 활동 로그 페이지는 `GET /api/v1/audit-logs`의 행위자 유형/행위/결정
  서버 필터+datalist 제안을 제공하고 operator+만 접근한다(`features/audit/`).

### UI-019 키보드·색상 독립
- 요구: AC-OBS-02; 심각도: P1; 상태: 미실행(행동 계약 고정됨).
- 전제: 관제·승인 대화상자·오류 화면.
- 입력·절차: 키보드만 탐색·확대·초점 이동.
- 기대결과·증거: 이벤트 목록 `role="log"`+`aria-live="polite"`, 연결 상태·수준은 색상 단독 표현 금지·
  텍스트 라벨 병기·키보드 탐색 가능·초점 복원(ui_scenarios §UI-019).
  v1.0.3 비고: 모달은 네이티브 `<dialog>`+`showModal()` 사용(18 §7) — 초점 복귀 계약 포함 검증.

### UI-020 모바일 조회·수동 경계
- 요구: AC-OBS-01; 심각도: P1; 상태: 미실행.
- 전제: 좁은 화면·ChatGPT/Gemini 웹 수동 등록 화면과 모형 manual-agents/agents API, 수동 확인 사용자.
- 입력·절차: UI 생성·수정으로 `POST /api/v1/manual-agents`, `PATCH /api/v1/manual-agents/{agent_id}`의
  `machine_id/client_name/provider_family/surface/model_label/reported_work_status/expected_version` 전송을 검사하고
  `GET /api/v1/agents` 재조회 뒤 상세·필터·확인 이력을 확인한다.
- 기대결과·증거: evidence=manual과 서버 기록 confirmed_by/last_confirmed_at 표시, response_model=null을
  미확인으로 표시하며 실측 Run을 생성하지 않는다. 서버 확인자·시각을 임의 편집하지 못하고
  수동 상태를 실시간 관측으로 표현하지 않는다. 머신 OS와 조회기기 구분·모바일 타 앱 관측 미주장.
  (백엔드 계약은 IT-019 통합 테스트로 검증됨 — `test_manual_agents_lifecycle`)
  현재 비고: 실행 분석 상단에는 간단한 수동 에이전트 생성 폼이 있으나 machine/model만 입력하고
  client/provider/surface는 `codex`/`openai`/`cli`로 고정된다. 생성 결과는 서버가 등록하며 화면이 목록을
  자동 재조회하지 않고, PATCH 수정 화면·ChatGPT/Gemini 웹 선택·서버 확인자/시각 편집 UI는 없다(18 §3.10, §8).

## 3. 실행 기록 계약

실행일·구현 commit·환경·fixture 버전·실행자·실제 결과·증거 경로·결함 ID는 아직 없다.
미실행을 통과로 집계하지 않으며 blocked는 차단 원인과 재개 조건을 별도 기록한다.
분석 모델 응답은 결정적 정책 검증의 대체 증거가 아니다.
vitest 통과(**591건, 63 파일**)는 순수 로직·정적 렌더링 검증이며 본 문서의 UI-001~020 브라우저 판정과 무관하다.
재개 조건: 브라우저 자동화 runner 선정(후보: Playwright)·테스트 배치·
모형 API/스트림 서버 구성 — 14 문서 §1 참조.
