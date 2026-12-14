# Spec 011 — 토큰 사용량 HUD 이식 (phosphor-hud → agentcenter)

## 배경

phosphor-hud는 macOS 메뉴바 SwiftUI 앱으로, AI 코딩 도구들의 **쿼터/토큰 사용량을 한 화면에 집계**한다.
agentcenter의 "토큰 사용량" 서브메뉴(`#usage`, 현재 `usage_records` Run별 집계만 표시)에
phosphor-hud의 전체 기능을 이식한다.

원본: `/Users/sec/Documents/python-projects/phosphor-hud` (Swift, ~9,800 LOC)

## 핵심 아키텍처 결정

phosphor-hud는 **로컬 머신의 자격증명·로그·CLI를 직접 읽는 단일 머신 앱**이다.
agentcenter는 **서버 + 웹 SPA + PC별 connector** 구조이므로 기능을 세 계층으로 분해한다:

| 계층 | 담당 | 이유 |
|---|---|---|
| **connector** (`connector/phosphor/`) | 프로바이더 탐지, 라이브 쿼터 fetch(자격증명 로컬 보관), 로컬 로그 스캔, OAuth 토큰 갱신, accounts.json/billing-screens.json/providers.json 읽기, `gh`/`git` 기반 DevStats, custom provider 명령 실행 | 자격증명·로그·CLI가 각 PC에만 존재 — 서버가 절대 볼 수 없음 |
| **server** (`src/agentcenter/`) | 스냅샷/히스토리/계정정보 저장, forecast 계산, alert 평가, 상태피드 폴링, 가격표(LiteLLM), 이벤트 export, 순서/그룹/숨김 설정, 집계 API | 다중 머신·다중 유저 집계는 서버 고유 역할 |
| **web** (`web/src/features/usage/`) | 프로바이더 쿼터 카드, burn-rate 예측선, 스파크라인, 토큰/비용 차트, DevStats 스트립, 알림 피드, 서비스 상태 점, 멀티계정, 드래그 정렬 | 기존 usage 페이지 확장 |

**원칙**: 토큰·자격증명·로그 원문은 서버로 보내지 않는다. connector는 **집계된 숫자만** 보고한다
(기존 수집기와 동일한 프라이버시 계약 — `collector_common`의 "로그에 민감값 금지" 규칙 계승).

## 이식 대상 기능 인벤토리 (원본 → 이식처)

### A. 프로바이더 카탈로그·탐지 (PhosphorCore/Catalog.swift)
- `ProviderCatalog.all`: ~30개 ProviderSpec (id/name/monogram/colorHex/category/sources/detect/status/billingURL/apiKeyEnv)
- `Detector`: PATH 바이너리 + `/Applications` 앱 번들 + 홈 상대경로 탐지
- `ProviderSelection`: 사용자 override 우선, 없으면 detected 기준
- → **server**: 카탈로그 Python 포팅(공유 데이터), **connector**: 탐지 실행→결과 보고, **web**: More Providers 토글 UI

### B. 라이브 쿼터 소스 7종 (Providers.swift, ExtraSources.swift)
| 프로바이더 | 수집 방식 | 비고 |
|---|---|---|
| claude | `api.anthropic.com/api/oauth/usage` | `~/.claude/.credentials.json` 또는 macOS Keychain `Claude Code-credentials`(+config dir 해시키 변형). 만료+refreshToken 있으면 "기다림" 상태, 로컬 로그로 폴백. `cedar_ember` 리셋 크레딧(옵트인) |
| codex | `chatgpt.com/backend-api/wham/usage` | `~/.codex/auth.json`(CODEX_HOME/profiles 지원), OAuth refresh, `ChatGPT-Account-Id` 헤더 |
| antigravity | `agy -p /usage --output-format json` 서브프로세스 | 모델 턴 없음, 쿼터 리포트만 |
| grok | `cli-chat-proxy.grok.com/v1/billing` | `~/.grok/auth.json` + xAI OAuth refresh |
| grokbot | `~/Library/Application Support/Grok Bot/sand-client-persistence/*.blob` | base32 키 디코딩, weekly-usage.cache 읽기전용 |
| copilot | `api.github.com/copilot_internal/user` | `gh auth token` 재사용 |
| muse | `muse usage --json` 서브프로세스 | `~/.config/muse/auth.json` 로그인 여부 |
| custom | `~/.config/phosphor/providers.json`의 command | JSON windows(quota/balance/meter) 출력 계약 |

### C. 추가 소스 (ExtraSources.swift)
- `InstalledSource`: 설치됨 표시 + billing-screens.json의 plan/price/bill
- `LogUsageSource`: gemini/cline/roo 로컬 로그 토큰 (TODAY/7D/7D EST)
- `GeminiAPISource`: GEMINI_API_KEY로 models 목록 확인(키 유효성만)
- `VertexSource`: gcloud 프로젝트 확인
- `OllamaSource`: `/api/tags`+`/api/ps` → INSTALLED/LOADED/VRAM
- `LMStudioSource`: `127.0.0.1:1234/v1/models`
- `OpenRouterSource`: `/api/v1/key`+`/credits` → CREDIT/KEY 잔액 + 1D/30D 사용량
- `OpenAICostSource`: `/v1/organization/costs` 월 사용액 (OPENAI_ADMIN_KEY)
- `AnthropicCostSource`: `/v1/organizations/cost_report` 월 비용 (ANTHROPIC_ADMIN_KEY)
- API 키: env(`OPENROUTER_API_KEY` 등) 또는 Keychain `Phosphor: <id>` — Python에선 `security` CLI로 동일 조회

### D. OAuth 토큰 갱신 (AuthRefresh.swift + TokenRefresh.swift)
- codex(`auth.openai.com/oauth/token`)/grok(`auth.x.ai/oauth2/token`) refresh
- cooldown: 0→1m→5m→15m→1h 백오프, permanent hold 6h
- auth.json 원자적 쓰기(unknown 필드 보존), in-flight 경합 시 디스크 재읽기로 공식 CLI 갱신 우선
- → **connector**

### E. 로컬 로그 토큰 수집 (LogParsers/LogScanner/UsageLedger/UsageLogs/Pricing)
- 소스: claude(`~/.claude/projects/**/*.jsonl`), codex(`~/.codex/sessions`), gemini(`~/.gemini/tmp`), cline/roo(VS Code hosts `globalStorage/*/tasks/*/ui_messages.json`)
- 증분 스캔: 파일별 offset/mtime 마크, needle 사전필터, 8MB 청크, FNV dedupe, 35일 윈도우/60일 프룬, 최초 스캔 7일
- `UsageLedger`: day→"source|model"→TokenUsage 집계, dailyTotals/summary/modelBreakdown
- `PriceTable`: LiteLLM `model_prices_and_context_window.json` 후보/접미사 매칭 → API-equivalent 비용
- → **connector**: 원시 토큰 집계를 서버로 보고(day|source|model→tokens), **server**: 가격표 보관·비용 계산·차트용 집계

### F. 쿼터 히스토리·예측 (History.swift + Forecast.swift)
- `UsageSample` jsonl 누적(t/provider/window/used%/resetsAt), 최근 8h 메모리+30일 디스크, 1h 버킷 스파크라인 14일
- `QuotaForecast`: lookback 1h(≥1d 윈도우는 6h), minSpan 5min, minRate 0.25 →%/h
  - kind: rate(예측 소진 시각)/steady/measuring/limitReached/noSession
  - resetsAt 리셋 주기 불일치 샘플 제외, 사용량 하락 시 리셋으로 간주해 윈도우 리셋
- → **server**: 머신+프로바이더+윈도우별 샘플 저장·forecast 계산·스파크라인 제공

### G. 계정 정보 (Accounts.swift)
- `AccountInfo`: plan/monthlyPrice/currency/nextBill/credits[](title/amount/expires)/source/fromScreen/staleReasons
- 프로바이더별: claude(`~/.claude.json` oauthAccount + 선택적 cedar_ember), codex(subscriptions+checkout_pricing_config+rate-limit-reset-credits+wham/usage credits), grok/grokbot/copilot/antigravity/muse(부분), catalog 프로바이더(billing-screens.json만)
- `ScreenReadings`: `~/.config/phosphor/billing-screens.json` 병합(override 필드, checkedAt, staleness: nextBill 경과/>30일/날짜없음)
- `Profiles`: `accounts.json` 멀티계정(claude@work, codex@work — configDir/home/keychainService)
- → **connector**: 로컬 파일·API로 수집→보고, **server**: billing-screens.json 내용 수신·저장·staleness 계산·월 합계

### H. 알림 (Alerts.swift + Store.checkAlerts)
- `AlertSettings`: warn 70%/critical 90%/reset(from 50%)/bill(D-1)/creditExpiry(D-3), alerts.json
- `AlertEngine`: 쿼터 임계·리셋 감지(이전값 대비 하락+리셋 시각 경과 또는 ≥40%p 급락), 청구일·크레딧 만료, AlertMemory로 사이클당 1회
- macOS UNUserNotification → **web**: 인앱 알림 피드 + 기존 알림 채널 연동(가능하면)

### I. 서비스 상태 (ServiceStatus.swift + StatusMonitor)
- 6개 공개 피드: anthropic/openai/github/xai/windsurf/googleCloud statuspage + google cloud incidents.json
- HealthLevel 5단계, 컴포넌트/인시던트 키워드 매칭 → 프로바이더별 health
- 5분 폴링 → **server** 측 폴링러(공개 엔드포인트라 서버가 직접 조회 가능)

### J. DevStats·ROI (DevStats.swift + DevStatsView + PRBenchmark + ROI)
- `gh api` 검색 15쿼리: merged/opened/commits today/7d/30d + 주간 버킷 4개
- 로컬 git 커밋: `~/Projects|Developer|code|src` 직계 저장소, author=email, 7d/30d
- FX: open.er-api.com 일 1회 캐시
- `PRBenchmark`: LinearB 티어(elite>2.0/good/fair/needs focus) + 보간 top%
- `ROI`: 구독 월비(통화별)→USD 환산, apiValue/spend 비율, PR당 비용·토큰·가치
- `Efficiency`: 로그 커버리지 기간(7d/30d)에 맞춰 apiValue·tokens·merged 정합
- → **connector**: gh/git/FX 수집→보고, **server**: Efficiency·ROI 계산, **web**: 스트립+상세 팝오버

### K. 전투 로그 (Store.narrate)
- 스냅샷 diff 기반 이벤트: "joins the raid"/"gone offline"/"resurrected"/"defeated"/"Exhausted"/"low HP"/"runs dry"
- → **server**: 스냅샷 비교로 동일 문구 생성, **web**: 활동 피드로 표시

### L. UI 기능 (Views.swift/App.swift/Grouping.swift)
- 프로바이더 행: 모노그램+색, plan 배지, 윈도우 바(quota/balance/meter), used%, 리셋 카운트다운, pace 마커, forecast 텍스트, 스파크라인, amountText, detail/tags
- Google AI 패밀리 그룹(antigravity+gemini+gemini-app+google-ai-credits+gemini-api+vertex) — 그룹 헤더·접기·멤버 정렬
- 드래그 정렬(RowOrdering: 커스텀 순서>기본>이름, 그룹 키 `group:google`), 숨김 ProviderVisibility, collapsedGroups
- UsageChart: 14일 stacked bar, tokens/cost 토글
- 월 구독 합계(pricedIDs: billingScreen 소스+native 또는 fromScreen 있는 것만, 패밀리는 billingProvider만 1회)
- claudeFallback: 토큰 대기 시 마지막 라이브 reading(cached 표시)+로그 폴백(TODAY/7D TOK/7D EST)
- attachLogSpend: 7D EST(API 환산 $)/7D TOK 미터 행 추가
- keepLastGoodOnBlip: 429/5xx 시 마지막 정상 스냅샷 유지
- Connect: 서비스별 공식 CLI 로그인 유도(claude auth login 등) — **web**: 상태 표시+안내(실제 로그인은 해당 PC에서 사용자 수행), connector가 로그인 완료 감지
- L10n: en/ko — agentcenter 기존 i18n 체계 재사용
- Theme/HUD 크롬(WindowSnap/click-through/opacity/드래그 리사이즈/모노 HUD 테마): **macOS 앱 전용 — 이식 제외**(웹 페이지 특성상 해당 없음). 대신 agentcenter 기존 다크 테마 유지.

## User Scenarios

### US1: 프로바이더 쿼터 현황 (P1)
사용자가 토큰 사용량 페이지에서 각 AI 도구의 5H/7D 등 쿼터 윈도우를 프로바이더 카드로 본다.
used%, 리셋까지 남은 시간, pace, plan명을 확인. connector가 로컬 자격증명으로 라이브 조회해 보고.

### US2: 번 레이트 예측·소진 경고 (P1)
윈도우별 %/h 소진율과 "몇 시에 100% 도달" 예측, 리셋 전 소진 여부(beforeReset), 스파크라인.
예측 불가 시 measuring/steady/noSession 상태도 표시.

### US3: 로컬 로그 토큰·API 환산 비용 (P1)
claude/codex/gemini/cline/roo 세션 로그에서 토큰 집계 → 14일 stacked 차트,
LiteLLM 가격표 기반 API-equivalent $, 모델별 브레이크다운, 미가격 모델 표시.

### US4: 계정·구독 정보 (P2)
plan/월 가격/다음 결제일/리셋·크레딧 만료일. billing-screens.json 수동 입력분 병합,
staleness("Needs refresh") 표시, 월 구독 합계.

### US5: 알림·활동 피드 (P2)
70%/90% 임계, 리셋 감지, 결제 예정, 크레딧 만료 알림 + 전투 로그(joins/resurrected/defeated/runs dry).

### US6: 서비스 상태·DevStats·ROI (P2)
프로바이더별 statuspage 건강 상태 점, GitHub PR/커밋 통계+LinearB 티어,
구독료 대비 API 환산 가치 ROI·PR당 비용.

### US7: 멀티계정·커스텀 프로바이더·정렬 (P3)
accounts.json 추가 계정(claude@work 등), providers.json 커스텀 소스,
드래그 정렬·숨김·그룹 접기, Google AI 패밀리 그룹핑, More Providers 토글.

## Requirements (EARS)

- **US1**: connector는 180초 주기로 각 활성 프로바이더의 쿼터 스냅샷을 서버에 보고해야 한다. 서버는 머신+프로바이더 단위로 최신 스냅샷을 보관하고 `GET /api/v1/usage/providers`로 제공해야 한다.
- **US2**: 서버는 스냅샷 시계열에서 QuotaForecast와 동일 규칙(lookback 1h/6h, minSpan 5min, minRate 0.25)으로 예측을 계산해야 한다.
- **US3**: connector는 로컬 로그를 증분 스캔해 day|source|model 토큰 집계를 보고하고, 서버는 LiteLLM 가격표로 비용을 계산해 차트 데이터를 제공해야 한다.
- **US4**: connector는 계정 정보를 수집·보고하고, 서버는 billing-screens.json을 저장·병합·staleness 판정해야 한다.
- **US5**: 서버는 스냅샷/계정 변화를 AlertEngine 규칙으로 평가해 알림을 생성·저장해야 한다.
- **US6**: 서버는 6개 상태 피드를 5분 주기 폴링하고, connector는 DevStats를 수집·보고해야 한다.
- **US7**: connector는 탐지 결과·멀티계정·커스텀 소스를 보고하고, 서버는 사용자 설정(순서/숨김/그룹)을 저장해야 한다.
- 모든 신규 API는 org 스코프 + viewer 이상 권한을 적용해야 한다.
- 토큰·자격증명·로그 원문·메시지 내용은 어떤 경로로도 서버에 저장·로그하지 않는다.

## 제외 사항 (이식하지 않음)

- macOS HUD 크롬: WindowSnap, click-through, opacity, HUD 드래그/리사이즈, 5종 비주얼 테마, NSMenu 바 아이콘
- `Phosphor --demo` 데모 모드(웹에선 불필요)
- `Connect`의 Terminal 창 자동 실행 — 웹에선 안내 문구+로그인 완료 감지로 대체(실제 로그인은 해당 PC 사용자)
- 공식 로고 다운로드(브랜딩 에셋) — 모노그램+색상으로 대체

## Success Criteria

- [ ] 토큰 사용량 페이지에 프로바이더 쿼터 카드 그리드가 표시된다
- [ ] 각 윈도우에 used%, 리셋 카운트다운, pace, 예측(forecast kind별 문구)이 표시된다
- [ ] 14일 토큰/비용 stacked 차트와 모델별 브레이크다운이 표시된다
- [ ] 계정 정보(plan/가격/결제일/크레딧)와 staleness가 표시된다
- [ ] 알림 피드와 활동 로그가 표시된다
- [ ] 서비스 상태 점과 DevStats 스트립이 표시된다
- [ ] 멀티계정·커스텀 프로바이더·드래그 정렬·숨김·그룹이 동작한다
- [ ] pytest/vitest/tsc 통과, 기존 808+248 테스트 회귀 없음
