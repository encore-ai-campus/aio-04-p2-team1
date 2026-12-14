# Quickstart — Spec 011 검증

## E2E 시나리오

1. **connector 보고→웹 표시**: connector가 usage/report POST → `GET /usage/hud/providers`에 스냅샷+forecast+sparkline 노출 → 웹 카드 표시
2. **토큰 집계→비용**: token_daily 보고 → 가격표 적용 → `usage/hud/tokens`에 cost_usd → 차트 표시
3. **알림**: 임계치 스냅샷 연속 보고 → usage_alerts에 warning/critical 행 생성
4. **계정**: accounts+billing_screens 보고 → staleness 계산 → 웹 패널 표시
5. **DevStats**: devstats 보고 → efficiency 계산(월 구독 합계 필요) → 스트립 표시
6. **상태피드**: 서버 폴링 → health 매칭 → providers 응답에 health 포함

## 회귀 확인
- 기존 `GET /usage/summary` + UsagePage 기존 차트 무손상
- 신규 테이블 마이그레이션 SQLite/PG 양쪽
- connector 구버전(usage/report 미지원) → 서버 404/무시, 기존 수집기 동작 유지
