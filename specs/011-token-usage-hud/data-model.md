# Data Model — Spec 011

모든 테이블 `organization_id` 포함. SQLite/Postgres 양방언(schema_sqlite.py/schema_pg.py 동기 수정 + migrations.py).

## usage_provider_snapshots — 최신 쿼터 스냅샷 (upsert)

| 컬럼 | 타입 | 설명 |
|---|---|---|
| organization_id | TEXT | org |
| connector_id | TEXT | 보고한 connector |
| machine_id | TEXT | denormalized |
| provider_instance | TEXT | `claude`, `codex@work` 등 |
| provider_id | TEXT | base id (`codex@work`→`codex`) |
| state | TEXT | loading/ok/idle/unavailable/error |
| state_message | TEXT | idle/unavailable/error 메시지 |
| plan | TEXT | plan명 |
| windows_json | TEXT | UsageWindow[] JSON (measure/forecast 제외 원본) |
| detected_evidence | TEXT | 탐지 근거("bin claude") |
| enabled_override | INTEGER NULL | 사용자 토글 |
| updated_at | TEXT | 서버 수신 시각 |

PK: (organization_id, connector_id, provider_instance)

## usage_quota_samples — 쿼터 시계열 (forecast·스파크라인용)

| 컬럼 | 타입 | 설명 |
|---|---|---|
| organization_id, connector_id, provider_instance, window_label | TEXT | 키 |
| sampled_at | TEXT | ISO8601 |
| used_percent | REAL | 0-100 |
| resets_at | TEXT NULL | |
| window_seconds | REAL NULL | |

PK: (organization_id, connector_id, provider_instance, window_label, sampled_at)
인덱스: 조회용 (org, provider_instance, window_label, sampled_at DESC)
보존: 30일 — 일일 프룬 태스크 또는 조회 시 필터(초기엔 조회 필터, 프룬은 후속)

## usage_token_daily — 로컬 로그 토큰 일별 집계

| 컬럼 | 타입 | 설명 |
|---|---|---|
| organization_id, connector_id | TEXT | |
| day | TEXT | yyyy-MM-dd (로컬 tz는 connector 보고값) |
| source | TEXT | claude/codex/gemini/cline/roo |
| model | TEXT | |
| input_tokens, output_tokens, cache_read_tokens, cache_write_tokens | INTEGER | |
| logged_cost | TEXT NULL | cline/roo 자체 비용(USD decimal string) |
| updated_at | TEXT | |

PK: (organization_id, connector_id, day, source, model)
비용은 서버가 가격표로 계산(보고 시 estimated_cost_text 컬럼에 저장해 조회 단순화 가능 — 계산 시점 가격 스냅샷).

## usage_accounts — 계정/구독 정보

| 컬럼 | 타입 | 설명 |
|---|---|---|
| organization_id, connector_id, provider_instance | TEXT | PK |
| account_json | TEXT | AccountInfo 전체 (plan/price/currency/nextBill/credits/source/fromScreen/screenSource/screenCheckedAt/staleReasons) |
| updated_at | TEXT | |

## usage_billing_screens — billing-screens.json 내용 (머신별)

| 컬럼 | 타입 | 설명 |
|---|---|---|
| organization_id, connector_id, provider_id | TEXT | PK |
| reading_json | TEXT | {checkedAt, source, plan, monthlyPrice, currency, nextBill, credits[], override[]} |
| updated_at | TEXT | |

## usage_devstats — DevStats (머신별)

| 컬럼 | 타입 | 설명 |
|---|---|---|
| organization_id, connector_id | TEXT | PK |
| devstats_json | TEXT | DevCounts + localCommits |
| fx_json | TEXT | {rates, date} |
| problem | TEXT | gh 미설치/미로그인 등 |
| fetched_at | TEXT | |

## usage_alerts — 발화된 알림

| 컬럼 | 타입 | 설명 |
|---|---|---|
| id | TEXT PK | uuid |
| organization_id, connector_id | TEXT | |
| kind | TEXT | warning/critical/reset/bill/credit_expiry |
| provider_instance, window_label | TEXT | |
| title, body | TEXT | |
| fired_at | TEXT | |

인덱스: (org, fired_at DESC). 보존 90일.

## usage_alert_memory — AlertMemory (머신별 JSON blob)

| organization_id, connector_id | TEXT PK |
| memory_json | TEXT | {sent:{key:ts}, last:{key:QuotaReading}} |
| updated_at | TEXT |

## usage_prefs — 사용자 설정 (org+user 스코프)

| organization_id, user_id | TEXT PK |
| row_order_json | TEXT | 커스텀 정렬 키 배열 |
| hidden_json | TEXT | 숨긴 provider_instance[] |
| collapsed_groups_json | TEXT | |
| provider_overrides_json | TEXT | {id:bool} |
| alert_settings_json | TEXT | AlertSettings |
| show_unavailable, show_devstats, chart_cost, claude_reset_credits | INTEGER/REAL | 플래그 |
| updated_at | TEXT |

## usage_price_table — LiteLLM 가격표 캐시

| key | TEXT PK | ('litellm') |
| prices_json | TEXT | {model: {input,output,cacheRead,cacheWrite}} 정규화본 |
| fetched_at, source_url | TEXT | |

## usage_service_health — 상태피드 스냅샷 (전역, org 무관 캐시)

| feed | TEXT PK | anthropic/openai/github/xai/windsurf/googleCloud |
| feed_status_json | TEXT | FeedStatus |
| fetched_at, error | TEXT | |

health 매칭 결과는 조회 시 계산(프로바이더별 StatusRef로).
