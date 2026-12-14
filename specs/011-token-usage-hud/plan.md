# Plan — Spec 011 토큰 사용량 HUD 이식

## Technical Context

- **스택**: FastAPI + SQLite/Postgres (서버), React+TS+Vite SPA (web), Python connector 데몬 (connector/)
- **신규 모듈**:
  - `connector/phosphor/` — 프로바이더 카탈로그/탐지/쿼터 fetcher/OAuth 갱신/로그 스캐너/계정수집/DevStats (로컬 머신 접근 전부)
  - `src/agentcenter/services/usage_hud/` — 스냅샷·히스토리·계정 저장, forecast, alert, 가격표, 상태피드, 이벤트 export, 설정
  - `src/agentcenter/api/routers/usage_hud.py` — org 스코프 API
  - `web/src/features/usage/` — 기존 UsagePage 확장(탭 또는 섹션 추가)
- **통신 계약**: connector → `POST /api/v1/connectors/self/usage/*` (기존 self 채널 패턴, connector credential 인증). 서버 → `GET /api/v1/usage/hud/*` (OIDC viewer+)

## Constitution 체크

- 읽기 전용 수집 원칙: connector는 자격증명·로그를 읽기만 하고 토큰 원문을 서버로 보내지 않음 ✓
- 멱등·재시도: 스냅샷 upsert(키: org+connector+provider_instance+window), 토큰 일별 집계 upsert(day|source|model) ✓
- org 격리: 모든 신규 테이블 organization_id 포함, API require_org ✓
- 로그 안전: 토큰/자격증명/로그 원문 로깅 금지 ✓
- 최소 변경: 기존 usage_records/summary는 유지, 신규는 별도 테이블·라우터·피처 디렉터리 ✓

## 구조

```
connector/phosphor/
  __init__.py
  catalog.py        # ProviderSpec/ProviderCatalog/Detector/ProviderSelection (Catalog.swift 포팅)
  models.py         # UsageWindow/Measure/ProviderSnapshot/ProviderState/TokenUsage/UsageEvent/DayKey
  http.py           # JSON GET with timeout/401→expired 매핑 (HTTP.json 포팅)
  shell.py          # subprocess run with timeout + PATH 보강 (Shell.run/which)
  sources/
    native.py       # Claude/Codex/Antigravity/Grok/GrokBot/Copilot/Muse/Custom
    extra.py        # Installed/LogUsage/GeminiAPI/Vertex/Ollama/LMStudio/OpenRouter/OpenAICost/AnthropicCost
  authrefresh.py    # TokenRefresh cooldown + codex/grok OAuth 갱신 + atomic auth.json 쓰기
  keychain.py       # macOS `security` CLI + env API 키 조회
  logscanner.py     # LogSource/LogParsers/UsageLedger/LogScanner (증분 오프셋 스캔)
  pricing.py        # PriceTable — LiteLLM JSON 파싱·후보/접미사 매칭·cost()
  accounts.py       # AccountInfo 수집(claude.json/codex API/grokbot cache/copilot/muse/antigravity) + ScreenReadings + Profiles
  devstats.py       # gh api 검색 15쿼리 + 로컬 git 커밋 + FX
  collector.py      # UsageHudCollector — 주기 실행, 스냅샷/일별토큰/계정/devstats 수집→서버 push

src/agentcenter/services/usage_hud/
  __init__.py
  models.py         # Pydantic/dataclass — snapshot/window/account/forecast/alert DTO
  store_mixins.py   # DB 접근 (아래 data-model.md)
  forecast.py       # QuotaForecast 포팅
  alerts.py         # AlertSettings/AlertEngine/AlertMemory 포팅
  pricing.py        # PriceTable 서버 캐시 + 비용 계산
  statusfeeds.py    # StatusFeeds 6종 폴링·파싱·health 매칭
  ordering.py       # RowOrdering/ProviderFamilies/ProviderVisibility/SparklineSeries
  events_export.py  # EventsExport/Staleness
  service.py        # 수집 데이터 ingest + 조회 조립 + 월합계/ROI/Efficiency

src/agentcenter/api/routers/usage_hud.py
web/src/features/usage/  (기존 페이지 확장)
```

## 데이터 흐름

```
[각 PC의 connector/phosphor]
  detect → fetch snapshots(7 native + extras + custom + profiles)
  scan logs → day|source|model token totals (last 35d, dedupe)
  fetch accounts(plan/price/bill/credits) + billing-screens.json 내용
  devstats(gh+git+fx) — 30min 주기
  → POST /connectors/self/usage/report  (배치, 180s 주기; devstats/accounts는 30min)

[server]
  usage_provider_snapshots (최신 upsert) + usage_quota_samples (시계열 append)
  usage_token_daily (org,machine,day,source,model → tokens) — 서버가 가격 계산
  usage_accounts (org,machine,provider → AccountInfo JSON)
  usage_billing_screens (org,machine,provider → JSON)
  usage_devstats (org,machine → DevCounts+fx)
  usage_alerts / usage_alert_memory / usage_prefs(순서/숨김/그룹)
  → forecast 계산(샘플 기반), alert 평가, status feed 폴링, events export 생성
  → GET /api/v1/usage/hud/* 조회 API

[web 토큰 사용량 페이지]
  기존 usage_records 차트 유지 + 신규 "프로바이더 쿼터" 섹션:
  provider 카드(모노그램/색/plan/윈도우 바/forecast/스파크라인),
  14일 토큰·비용 차트, 계정 정보, 알림 피드, 상태 점, DevStats 스트립, 설정(정렬/숨김/그룹)
```

## 주요 설계 결정

1. **스냅샷 vs 이벤트**: 쿼터는 "최신 상태"가 중요 → upsert. 히스토리는 서버가 매 보고마다 샘플 append(리샘플링으로 크기 제어: 동일 분 내 중복 무시).
2. **토큰 비용은 서버에서**: connector는 원시 토큰만 보고, LiteLLM 가격표는 서버 1곳에서 관리(갱신 주기·캐시 중앙화). connector의 로컬 ledger 개념은 connector 측 상태파일로 유지(재스캔 방지).
3. **forecast는 서버에서**: 머신·프로바이더·윈도우 시계열이 서버에 모이므로 서버 계산. connector는 샘플을 별도 전송하지 않고 스냅샷만 보냄 — 서버가 보고 시점에 샘플로 기록.
4. **다중 머신**: provider_instance 키 = `provider` 또는 `provider@profile`. 머신별 스냅샷을 각각 저장하고, 웹은 머신 필터/합산 뷰 제공. 같은 provider가 여러 머신에 있으면 행 분리(머신 라벨).
5. **billing-screens.json**: connector가 로컬 파일을 읽어 내용만 서버에 push(파일 자체는 각 PC에 유지 — phosphor와 동일한 사용자 워크플로). 서버는 최신본 저장·staleness 계산.
6. **Connect**: 로그인 자체는 사용자가 해당 PC에서 수행. connector는 "로그인 필요" 상태를 보고하고, 사용자가 로그인 후 다음 주기에 자동 연결(기존 phosphor의 watchConnections와 동일 효과).
7. **상태 피드**: 서버가 5분 주기 폴링(공개 엔드포인트). connector 부하 없음.
8. **알림**: 서버 측 AlertEngine 평가 → `usage_alerts` 저장 + 웹 피드. macOS 알림 대체 없음(웹 인앱).
9. **Web**: 기존 UsagePage 하단/상단에 "프로바이더 쿼터" 섹션 추가. 14일 차트는 기존 daily 차트와 별도로 토큰 소스별 stacked bar. i18n ko/en 키 추가.

## 리스크

- Claude/Codex/Grok OAuth 엔드포인트는 비공식 — 원본과 동일하게 "변경 가능" 전제, 파싱 실패 시 error 상태로 표시(행 숨기지 않음)
- Keychain 접근은 macOS 전용 — Linux/Windows connector는 env/API키 경로만 지원(스펙에 명시)
- 로그 스캔 첫 실행은 수 분 소요 가능 — 증분 스캔·청크 처리로 대응, 진행 상태를 status에 보고
- 대량 토큰 일별 집계: 35일×수십 모델 — upsert + 인덱스로 충분
