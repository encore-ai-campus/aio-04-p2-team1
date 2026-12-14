# 14. UI_자동화_test_procedure

| 항목 | 값 |
|---|---|
| 문서 버전 | 1.0.5 |
| 기준일 | 2026-12-11 |
| 제품 | agentcenter |
| 문서 상태 | AS-BUILT — 대상 UI 구현됐으나 브라우저 자동화 절차 미수행 |
| 테스트 상태 | UI-001~UI-020 전부 **미실행**. vitest **591건(63 파일)**은 있으나 실제 브라우저 e2e runner·테스트 코드·`tests/ui/` 없음 |

## 1. 목적과 준비

13 문서 UI-001~UI-020의 실행 절차다. 대상인 `web/` React SPA는 9개 실제 뷰를 가진다.
`#device`는 인프라 별칭이고 `#runs`는 세션/실행 내역의 실행 모드 별칭이며,
`#ops`·`#approvals`는 별도 뷰가 아니라 대시보드로 fallback한다.
SSE 클라이언트(`web/src/hooks/useEventStream.ts`)·API 훅(`web/src/api/hooks.ts`)·
페이지별 `features/<name>/{api,model,Page}.tsx` 구조가 존재한다.

v1.0.3에서 `web/package.json`에 `test: vitest run`이 추가돼
`src/features/*/model.test.ts` 11개 파일 256건이 순수 로직을 검증했다.
현재 vitest는 **591건(63 파일)**이며 model 순수 로직뿐 아니라 component/page를
server-side static markup으로 검사하는 테스트도 포함한다
(`cd web && npm test` — `npm run typecheck`, `npm run build`도 사용 가능).
그러나 Playwright·Cypress 등 **실제 브라우저** 자동화 러너와 e2e 테스트 파일은 없다.

따라서 본 문서의 절차는 **미수행 설계**다. 최근 클린 워크트리에서 실행 가능한 검증은
백엔드 pytest(**3418건 통과·0 failed·10 skipped**)와 `web`의
`npm test`·`npm run typecheck`·`npm run build`다.

향후 자동화 도입 시 준비물:

1. runner 선정 — 후보는 Playwright(권장: SSE·라우트 인터셉트·네트워크 모형에 적합).
   `web/package.json` devDependencies에 추가하고 스크립트(`test:e2e` 등)를 정의한다.
   기존 vitest와 공존 여부(vitest browser mode 대안 포함)를 함께 결정한다.
2. 테스트 전용 origin — Vite dev/preview 서버 또는 빌드 산출물(`vite build` → `dist/`)을
   서빙하고 `/api/v1`·`/api/v1/events/stream`을 모형 서버로 라우팅한다.
   배포 형태는 단일 컨테이너(Dockerfile의 bash supervisor)가 `dist/`를 `/app`에
   마운트하므로, e2e는 dev 서버 또는 빌드 산출물 서빙 둘 다를 대상으로 한다.
3. fixture — 조직 A/B·프로젝트·머신·역할(viewer/approver/operator)·모형 이벤트 스트림을
   `tests/conftest.py`의 백엔드 fixture와 대응시키거나 별도 모형 서버 fixture를 만든다.
4. 식별자 — 접근성 역할·텍스트 기반 조회를 우선하고, 필요 시 컴포넌트에 `data-testid`를 추가한다.
   v1.0.0이 상정한 testid(operation-state, events-resync 등)는 현재 `web/src`에 없으므로
   구현 시 추가하고 화면설계서와 정렬한다.
5. 언어 상태 — `i18n/` 모듈의 localStorage `agentcenter-lang`(ko/en)를 fixture로 고정해
   시간 표기(`fmtTime`/`fmtClock`의 로컬 타임존+지역 약칭)와 UI 문구를 결정적으로 만든다.

## 2. 공통 실행 순서 (미수행 — 도입 후 적용)

1. 구현 commit·브라우저/runner 버전·모형 fixture 버전을 기록한다.
2. 조직 A/B·역할·대상 scope를 fixture로 고정하고 케이스마다 독립 상태를 만든다.
3. 요청/행동 전에 기대 부수효과 수·최종 상태·비노출 항목을 기록한다.
4. 정상 렌더만 보지 말고 네트워크 요청 본문·스트림 프레임·최종 API 재조회 응답을 함께 대조한다.
5. 결과·증거(스크린샷·trace·HAR — 비밀 canary 제외)를 케이스 ID로 연결해 기록한다.
6. 임시 fixture·브라우저 컨텍스트만 정리한다. 실제 머신·실제 플랫폼에는 접근하지 않는다.

## 3. 케이스별 수행·관찰 절차

각 케이스는 현재 미실행이다. 아래는 runner 도입 후 수행할 절차이며
UI-012~015·019는 `specs/005-agent-observability/ui_scenarios.md`의 행동 계약을 따른다.
현재 화면 기준 경로(해시 라우트): 관제센터 `#`, 세션/실행 내역 `#sessions`(실행 모드 별칭 `#runs`),
런타임 `#runtime`, 실행 분석 `#monitor`, 인프라 `#infra`(기기 코드 별칭 `#device`),
활동 로그 `#audit`, 토큰 사용량 `#usage`, 스킬 매니저 `#skills`, Skill Radar `#radar`.
변경 운영 `#ops`는 라우트 미연결이므로 이를 전제로 한 절차는 blocked로 기록한다.

### UI-001 로그인·권한 안내 — 미실행
보호 라우트 진입 시 인증 유도 표시, viewer/approver/operator 각각의 변경 운영(`#ops`) 접근 결과를 확인한다.
숨겨진 버튼이 서버 측 403 통제를 대체하지 않음을 네트워크 응답으로도 확인한다.
활동 로그 페이지는 operator+ 전용 안내를 별도로 표시한다(18 §6).

### UI-002 머신·프로젝트 선택 — 미실행
변경 운영 상세에서 대상 머신·프로젝트·client version·scope가 지속 표시되는지,
이전 대상의 승인 UI 상태가 재사용되지 않는지 확인한다.

### UI-003 지원 경계 — 미실행
verified_auto와 guided/manual/unknown version 조합의 자산 상세·버튼 활성 상태를 대조한다.
verified_auto 실측 조합이 0건이므로 현재 데이터 기준 전부 비활성+안내 표시가 기대값임을 기록한다.

### UI-004 검색·추천 근거 — 미실행
스킬 매니저의 이름/한국어·유형·provider 필터와 cursor 페이지네이션에서 조건 유지·추천 근거·
빈 결과와 오류 응답의 구분 표시를 확인한다.

### UI-005 README 한국어·원문 — 미실행
언어 전환·원문 링크·코드 복사에서 명령·경로·모델ID 보존과 출처·버전·해시·불완전 표시를 확인한다.
헤더 EN/KO 토글(`agentcenter-lang`)과 README 번역 언어는 별개 축임을 구분해 검증한다.

### UI-006 위험과 검사 한계 — 미실행
스캔 보고서(low/unknown·failed/timed_out·부분 scan)에서 근거·규칙 버전·미검사 항목·
오탐/미탐 한계 표시와 실패 scan의 비안전 뱃지를 확인한다.

### UI-007 중복·인증 구분 — 미실행
충돌 목록과 MCP 상세에서 동명/정확중복/유사/같은 URL 다른 인증의 구분 표시·
토큰 평문 부재·자동삭제 버튼 부재를 확인한다.

### UI-008 통합 diff 검토 — 미실행
diff 열기→후보 수정→승인 시도 흐름에서 원본·출처·제약 유지, 수정 후 새 검사·승인 요구,
코드 자동 병합 부재를 확인한다.

### UI-009 변경 승인 범위 — 폐기
승인 센터 UI는 2026-12-10에 제거됐다. 대신 운영 관리 메뉴에 승인 센터 링크가 없고
`#approvals`가 대시보드로 fallback하는지 확인한다.
승인 결정 API는 변경 운영 apply/rollback 보안 게이트로 유지되므로 UI 자동화 범위가 아니라
API 계약 테스트로 검증한다.

### UI-010 승인 무효화 경합 — 미실행
API 또는 시드 데이터로 승인된 apply approval이 있는 작업을 변경 운영(`#ops`) 상세에 표시한 뒤
plan 수정·만료·drift가 발생한 상태에서 적용 실행 클릭 시 409 수신과
무효/만료/계획 변경/drift 등 원인별 안내·새 검토 필요성과 최신 상태 재조회·
성공 토스트/자동 재시도 부재를 확인한다.

### UI-011 부분 실패·복구 — 미실행
M1 성공 M2 실패 M3 미적용 모형에서 변경 운영 상세 모달의 partial·대상별 증거·
연결 audit-logs 표시·복구 한계 표시와 새 복구 승인 전 실행 버튼 비활성/차단을 확인한다.
액션 버튼(스캔 실행/승인 요청 생성/적용 실행/취소/롤백 준비/재시도)의
상태별 활성 조건과 Idempotency-Key 재사용을 네트워크로 확인한다.

### UI-012 연결과 실행 분리 — 미실행
running Run + heartbeat 단절 모형에서 90초 stale·300초 offline 갱신 시
`connection_state` 뱃지만 바뀌고 Run 상태·카운트가 변하지 않으며 마지막 수신시각이 표시되는지 확인한다.
(계약: ui_scenarios §UI-012 — 폴링 갱신, 색상 외 텍스트 라벨 병기)

### UI-013 관측 모델·누락 — 미실행
설정 모델·응답 모델·수동 상태·token null fixture에서 실행 내역·세션·토큰 사용량 화면의
필터·행 상세·사용량 합계가 출처·unknown·미수집을 구분 표시하고
null=0/수동=실측으로 계산하지 않는지 확인한다.
집계 표시(7/30/90일 선택·KPI·차트)는 `usage/summary` 응답과 `model.ts` 기대값을 대조한다.

### UI-014 SSE 중복·역순 — 미실행
동일 이벤트 반복·completed 뒤 running 프레임 주입 후 목록 행·카운트 중복 없음·
종료 상태 불변·지연 이벤트의 이력 추가만 표시되는지 확인한다.
(계약: ui_scenarios §UI-014 — receive_cursor 단조 드롭)

### UI-015 SSE 만료 복구 — 미실행
Last-Event-ID 만료로 410 `cursor_expired` 수신 시 resyncing 표시→`GET /events?limit=200` 갭 메우기→
마지막 cursor부터 재구독까지 중복 없음·허위 최신 표시 없음을 확인한다.
(계약: ui_scenarios §UI-015)

### UI-016 연결 철회 — 미실행
인프라 화면의 등록 머신 철회 확인→완료 후 늦은 poll/event 응답 수신에서
철회 상태 명확·신규 작업 차단·늦은 이벤트로 online 복원 없음을 확인한다.

### UI-017 고객 간 노출 — 미실행
A 사용자 세션으로 B의 operation/job ID URL 직접 진입·필터·SSE 주입 시
404/접근 안내·B 세부 미노출·조직 전환 시 클라이언트 캐시 분리를 확인한다.

### UI-018 감사 추적·마스킹 — 미실행
계획·승인·command 결과·canary 응답 fixture에서 작업→감사 연결(변경 운영 상세의
audit-logs 표·활동 로그 페이지)·오류 상세·복사 기능의
request_id·행위·대상·해시 연결과 키·원문 대화·개인 경로 미노출을 확인한다.
`redacted_details`의 `"***"` 마스킹이 화면에 그대로 표시됨을 확인한다.

### UI-019 키보드·색상 독립 — 미실행
관제·승인 대화상자(네이티브 `<dialog>`)·오류 화면을 키보드만으로 탐색·확대·초점 이동해
텍스트 상태·접근 가능 이름·초점 복원·읽기 순서를 확인하고 위험 상태가 색상에만
의존하지 않음을 확인한다. 이벤트 목록 `role="log"`+`aria-live="polite"` 계약 포함.
(계약: ui_scenarios §UI-019)

### UI-020 모바일 조회·수동 경계 — 미실행
좁은 뷰포트에서 ChatGPT/Gemini 웹 수동 등록 생성·수정 시
`POST /api/v1/manual-agents`·`PATCH /api/v1/manual-agents/{agent_id}` 요청 본문(
`machine_id/client_name/provider_family/surface/model_label/reported_work_status/expected_version`)을
네트워크로 검사하고 `GET /api/v1/agents` 재조회 응답과 화면의 evidence=manual·
response_model=null·confirmed_by/last_confirmed_at 표시를 대조한다.
수동 변경이 실측 Run을 만들지 않고 확인자·시각을 클라이언트가 결정하지 않음을 확인한다.
(백엔드 계약 자체는 IT-019 통합 테스트로 통과 — `test_manual_agents_lifecycle`)
현재 실행 분석 상단의 간단한 생성 폼은 machine/model만 입력하고 client/provider/surface를
`codex`/`openai`/`cli`로 고정해 `POST /api/v1/manual-agents`를 보낸다. PATCH 수정 화면과
ChatGPT/Gemini 웹 선택 UI는 없으므로 이 절차의 전체 요구사항은 현재 UI에서 blocked다(18 §3.10, §8).

## 4. 종료·기록·재검증

- 합격: 예상 상태·부수효과·권한 범위·비노출 조건이 모두 맞고 스크린샷/trace/네트워크 증거가 있을 때만 기록한다.
- 실패: 기대/실제 diff·재현 fixture·request_id·결함 ID를 남기며 비밀 원문은 첨부하지 않는다.
- 차단: runner·모형 서버·fixture 부재는 blocked로 기록하며 미지원 조합을 성공으로 대체하지 않는다.
- 재검증: 결함 수정 후 해당 ID와 연결된 UI 회귀 + 관련 IT(IT-017~019 등) 회귀를 우선 수행한다.
  `web`의 model.ts 변경 시 `npm test`(vitest) 회귀를 함께 수행한다.
- 정리 실패: 임시 fixture·브라우저 프로필 잔여와 수동 확인 필요 사항을 기록한다.
- 현재 결과: 전 케이스 미실행, 브라우저 runner 미구축. vitest **591건(63 파일)**은 순수 로직·정적 렌더링 계층으로
  본 문서 판정과 별도 집계한다. 재개 조건은 §1의 준비물 충족.
