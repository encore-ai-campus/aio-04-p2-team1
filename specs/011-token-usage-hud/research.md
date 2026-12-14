# Research — Spec 011

## R1. connector↔server 통신 패턴

기존 `POST /connectors/self/status`, `/connectors/self/skill-ops`와 동일하게
`POST /api/v1/connectors/self/usage/report` 단일 배치 엔드포인트 사용.

- 인증: connector credential(기존 enroll credential) — body에 토큰 없음
- 페이로드: `{snapshots:[...], token_daily:[...], accounts:[...], billing_screens:{...}, devstats:{...}, detected:{...}, prefs_local:{...}}`
- 서버는 connector_id→machine_id 해석 후 org 스코프 저장
- 주기: 메인 루프 180s, accounts/devstats/billing-screens는 30min 서브타이머
- 부분 실패 허용: 섹션별 독립 처리, 실패 섹션만 다음 주기 재시도

## R2. 스냅샷 데이터 모델 (PhosphorCore Model.swift 포팅)

```python
Measure = quota | balance(left,total,unit) | meter(used,unit)
UsageWindow(label, used_percent, resets_at, window_seconds, measure,
            active_session=True, detail=None, tags=[], sparkline=[])
ProviderState = loading | ok(windows,plan) | idle(msg,plan) | unavailable(msg) | error(msg)
ProviderSnapshot(info{id,name,monogram,color_hex}, state, updated_at, plan_override, stale_note)
```

`gauged`(quota이거나 total>0인 balance), `is_weekly`, `pace_percent`, `amount_text` 계산은 서버에서 동일 포팅.

## R3. QuotaForecast 포팅 (Forecast.swift)

- 상수: lookback=3600s, longLookback=21600s(≥86400s 윈도우), minSpan=300s, minRate=0.25, minSamples=2
- 샘플 필터: lookback 이내, resetsAt 버킷 차이>300s 제외, 사용량 하락(>1%p)이면 윈도우 리셋으로 pts 초기화
- 최소제곱 기울기 → rate≥0.25면 kind=rate, hitsLimitAt 계산, beforeReset/atReset
- kind 우선순위: noSession → limitReached → measuring → steady → rate

## R4. AlertEngine 포팅 (Alerts.swift)

- 메모리: sent[key]=ts(40일 보존), last[key]=QuotaReading
- kind: warning/critical(critical 발화 시 warn 억제)/reset(prev.used≥resetFrom && (리셋시각경과||≥40%p급락))/bill(D-n)/creditExpiry(D-n)
- key에 리셋 버킷(시간 단위) 포함 → 리셋 주기마다 재발화
- 서버는 보고 수신 시 evaluate, 신규 발화분을 usage_alerts에 insert

## R5. 로컬 로그 스캐너 포팅 (LogScanner/LogParsers/UsageLedger)

- `LogSource.standard()`: claude/codex/gemini/cline/roo 5종, roots·needles·suffix·wholeFile
- 스캔: mtime≥cutoff 파일만, offset 이후 읽기, 8MB 청크, 마지막 NL까지 처리, size<offset이면 리셋
- 파서: claude(message.usage 4필드+requestId dedupe), codex(turn_context+token_count 누적 deltas, counter reset→last_token_usage), gemini(tokens input/output/thoughts/cached), cline(ui_messages.json api_req_started, loggedCost)
- Ledger: files[path]{size,mtime,offset,codex_state}, days[day][source|model]=TokenUsage, seen[day]=fnv hashes, prune 60d
- 보고: days 전체(또는 최근 35d)를 day|source|model 단위 upsert — 서버는 (day,source,model)별 합산 저장
- 상태파일: `~/.agentcenter/usage-ledger.json` (connector 로컬, 서버 미전송)

## R6. 가격표 (Pricing.swift)

- 소스: `https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json`
- 서버가 일 1회 fetch→`usage_price_table` 캐시(실패 시 마지막본 유지)
- `candidates()`: 소문자→[]태그 제거→prefix 제거→날짜/-latest 제거→anthropic//openai//gemini/ 프리픽스 변형
- suffixMatch: 마지막 path segment 또는 `.`/`/` 접미 일치, rank(openai 직통0>openai/1>기타4>azure지역8)
- cost: input*in + output*out + cacheRead*(cr??in) + cacheWrite*(cw??in); loggedCost 우선

## R7. StatusFeeds 포팅 (ServiceStatus.swift)

- 6 feeds: statuspage summary.json(anthropic/openai/github/xai/windsurf) + googleCloud incidents.json + xai compat
- parse: components{status→HealthLevel}, incidents(미해결만, impact/severity→level)
- health 매칭: components 이름 부분일치(대소문자 무시) 또는 incidentKeywords → worst level+notes
- 서버 백그라운드 태스크 5분 주기, 결과 `usage_service_health`(org 무관 전역이 아니라 org 스코프 저장 — 피드는 공용이나 매칭은 프로바이더별)

## R8. DevStats 포팅 (DevStats.swift)

- `gh api user --jq .login` → GitHubQueries.all 15쿼리(merged/opened/commits × today/7/30 + 주간버킷 3×2)
- rate limit 고려: 순차 실행, 각 20s 타임아웃, total_count 파싱
- localCommits: `~/Projects|Developer|code|src` 직계 .git 저장소, `git log --all --since --author=email --format=%H` dedupe
- FX: open.er-api.com/v6/latest/USD 일 1회
- 서버: Efficiency(store 로직 포팅) — logs.coverageStart(30d 도달 여부)→days, apiValue=원가합, spendUSD=월구독환산, roi/costPerPR/tokensPerPR/valuePerPR

## R9. 계정 정보 수집 (Accounts.swift)

- claude: `~/.claude.json` oauthAccount{organizationType,organizationRateLimitTier,billingType,hasExtraUsageEnabled} + passesEligibilityCache + cedar_ember(옵트인)
- codex: auth.json creds → chatgpt.com/backend-api/{subscriptions,checkout_pricing_config/configs/{cur},wham/rate-limit-reset-credits,wham/usage}
- grokbot: usageFile() base32 디코딩 → value.reading.usage{percentUsed,nextResetMs,onDemand,grokPlanLabel,isSandTrial,isTeamSeat}
- copilot: copilot_internal/user{access_type_sku,copilot_plan,quota_snapshots,premium_interactions,quota_reset_date_utc}
- antigravity/muse: 정적 안내 문구
- catalog: billing-screens.json만
- ScreenReadings.merge: plan/monthlyPrice/nextBill/credits를 API 미확보분만 채움, override 목록 처리, fromScreen/staleReasons
- → connector가 provider별 account JSON을 그대로 서버에 보고, 서버는 ScreenReadings 병합+staleness 계산

## R10. Web UI 구성

기존 `UsagePage` 상단에 탭 추가: **[사용량 집계(기존) | 프로바이더 쿼터(신규)]**

신규 섹션(페이지 하단 또는 탭 내):
- 프로바이더 카드 그리드: 모노그램+색+이름+plan, 윈도우별 바(used%, 리셋 D-day, pace 마커, forecast 문구), 스파크라인(SVG polyline), 상태 점
- Google AI 패밀리 그룹 카드(멤버 들여쓰기, 접기)
- 14일 토큰/비용 stacked bar(기존 charts.tsx 재사용)+ 모델별 브레이크다운 테이블
- 계정 정보 패널: plan/가격/결제일/크레딧 목록+staleness 경고
- 알림 피드 + 활동 로그(combat log)
- DevStats 스트립: PR/커밋 수, 티어, ROI, PR당 비용 + 상세 팝오버
- 설정: 드래그 정렬, 숨김 토글, 그룹 접기, More Providers on/off, alerts.json 설정, showUnavailable, claudeResetCredits, chartCost 토글

차트는 기존 `components/charts.tsx`(LineChart/Donut/StackedBars) 재사용, 스파크라인은 경량 SVG 신규 컴포넌트.
