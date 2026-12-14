"""토큰 사용량 HUD 서비스 계층 (spec 011 — phosphor-hud 이식).

- store_mixins: usage_* 11종 테이블 upsert/query 프리미티브
- models: snapshot/window/account/forecast/alert DTO (dataclass)
- forecast: QuotaForecast 포팅 (burn-rate 예측)
- ordering: RowOrdering/ProviderFamilies/ProviderVisibility/SparklineSeries 포팅
"""
