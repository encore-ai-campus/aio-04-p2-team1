# Tasks — Spec 011 토큰 사용량 HUD 이식

## Phase 1 — Setup
- [ ] T001 spec 문서 커밋

## Phase 2 — Foundational (server)
- [ ] T002 schema: usage_provider_snapshots/usage_quota_samples/usage_token_daily/usage_accounts/usage_billing_screens/usage_devstats/usage_alerts/usage_alert_memory/usage_prefs/usage_price_table/usage_service_health — sqlite+pg+migrations
- [ ] T003 store 믹스인 `services/usage_hud/store_mixins.py` (upsert/query 프리미티브)
- [ ] T004 공용 포팅 모듈: `services/usage_hud/{models,forecast,ordering,sparkline}.py` + pytest

## Phase 3 — US1 프로바이더 쿼터 (connector fetch + server ingest + web cards)
- [ ] T005 connector `phosphor/{models,catalog,http,shell,keychain}.py`
- [ ] T006 connector native sources 7종 (claude/codex/antigravity/grok/grokbot/copilot/muse/custom)
- [ ] T007 connector authrefresh.py (codex/grok OAuth + cooldown + atomic write)
- [ ] T008 connector collector.py — 180s 루프, report POST, 상태파일
- [ ] T009 pc_collector/local_agent_collector에 UsageHudCollector 탑재
- [ ] T010 server ingest: `POST /connectors/self/usage/report` + 스냅샷/샘플 저장 + forecast 계산
- [ ] T011 `GET /usage/hud/providers` (forecast/sparkline/health/group/monthly_total 조립)
- [ ] T012 web: 프로바이더 카드 그리드(윈도우 바/plan/forecast/스파크라인/상태점)
- [ ] T013 i18n ko/en + vitest

## Phase 4 — US2 예측 (forecast·스파크라인·pace)
- [ ] T014 forecast 서버 계산 검증(샘플 시계열→kind/rate/hitsLimitAt) + pace_percent/amount_text/is_weekly
- [ ] T015 스파크라인 데이터(시간버킷 다운샘플) + 웹 SVG 스파크라인 컴포넌트
- [ ] T016 웹 forecast 문구(rate %/h, runs out at, measuring/steady/noSession/limitReached)

## Phase 5 — US3 로컬 로그 토큰·비용
- [ ] T017 connector `phosphor/{logscanner,pricing}.py` (parsers/ledger/scanner + LiteLLM price table)
- [ ] T018 connector 일별 토큰 보고 + 로컬 ledger 상태파일
- [ ] T019 server `usage_token_daily` upsert + 서버 가격표 캐시(일1회 fetch) + 비용 계산
- [ ] T020 `GET /usage/hud/tokens` (daily+summary+prices_fetched_at)
- [ ] T021 web: 14일 stacked 차트 + 모델별 브레이크다운 + 토큰/비용 토글 + Today/7D/30D 합계

## Phase 6 — US4 계정·구독 정보
- [ ] T022 connector `phosphor/accounts.py` (claude/codex/grokbot/copilot/antigravity/muse/catalog + profiles)
- [ ] T023 connector billing-screens.json 읽기·보고
- [ ] T024 server accounts/billing_screens 저장 + ScreenReadings.merge + Staleness 포팅
- [ ] T025 `GET /usage/hud/accounts` + 월 합계(pricedIDs 로직) + events-export 엔드포인트
- [ ] T026 web: 계정 패널(plan/가격/결제일/크레딧/staleness) + 월 합계 + export 버튼

## Phase 7 — US5 알림·활동 피드
- [ ] T027 server `alerts.py` (AlertSettings/AlertEngine/AlertMemory 포팅) + 보고 시 evaluate
- [ ] T028 server combat-log narrate 포팅(스냅샷 diff → 이벤트 문구)
- [ ] T029 `GET /usage/hud/alerts` + prefs API(alert_settings 포함)
- [ ] T030 web: 알림 피드 + 활동 로그 + 알림 설정 UI

## Phase 8 — US6 서비스 상태·DevStats·ROI
- [ ] T031 server `statusfeeds.py` (6피드 폴링·파싱·health 매칭, 5분 태스크)
- [ ] T032 connector `phosphor/devstats.py` (gh 검색 15쿼리 + 로컬 git + FX)
- [ ] T033 server devstats 저장 + Efficiency/ROI/PRBenchmark 포팅
- [ ] T034 `GET /usage/hud/devstats` + providers 응답 health 병합
- [ ] T035 web: 상태 점 + DevStats 스트립 + 상세 팝오버

## Phase 9 — US7 멀티계정·커스텀·정렬
- [ ] T036 connector extra sources 9종 (installed/logusage/geminiapi/vertex/ollama/lmstudio/openrouter/openaicost/anthropicc ost) + profiles 인스턴스화
- [ ] T037 `ProviderRegistry` 포팅: 탐지 결과 보고·enabled 계산·More Providers 오버라이드
- [ ] T038 server prefs API + RowOrdering/ProviderFamilies/ProviderVisibility 포팅
- [ ] T039 web: Google AI 그룹 카드·드래그 정렬·숨김·그룹 접기·More Providers 토글·provider_overrides
- [ ] T040 claudeFallback/attachLogSpend/keepLastGoodOnBlip 포팅(서버 decorate 로직)

## Phase 10 — Polish
- [ ] T041 docs v1.0.2 반영 (API/DB/배포/기능 문서)
- [ ] T042 i18n 패리티 검증 + 전체 pytest/vitest/tsc/ruff/mypy
- [ ] T043 적대적 리뷰(codex) + 수정
- [ ] T044 커밋·develop 머지·푸시·배포 안내
