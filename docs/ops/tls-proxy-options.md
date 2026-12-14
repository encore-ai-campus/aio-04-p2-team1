# TLS reverse proxy 선택지 비교 (T015)

**작성일**: 2026-12-02 | **상태**: 최소 구성안(Caddy) 적용, 최종 제품 미정
**근거**: 16 §3 "TLS reverse proxy — 제품·호스트·인증서 자동화 방식은 미정"

## 요구사항

- api 서비스 앞단에서 TLS 종료 + HTTP→HTTPS 리다이렉트
- `/health/*`·`/api/v1/*`·`/app`(SPA) 경로 프록시
- SSE/스트리밍(커넥터 이벤트) 타임아웃 여유
- ACME 자동 인증서 발급·갱신(운영 부담 최소화)
- compose 네트워크 분리 준수(api는 edge에만 노출, 직접 포트 없음)

## 선택지 비교

| 후보 | 장점 | 단점 | 판정 |
|---|---|---|---|
| **Caddy 2** | Caddyfile 5줄로 HTTPS 자동화, ACME 내장, SSE 기본 지원 | 커스텀 설정은 Caddyfile 문법 학습 필요 | ✅ **채택(최소 구성안)** |
| Nginx + certbot | 생태계·문서 풍부, 운영자 친숙 | 인증서 갱신 cron·배포 별도 관리, 설정 장황 | 대안 — 팀이 Nginx 숙련 시 전환 가능 |
| Traefik/Coolify 내장 | 기존 Coolify 배포와 통합 | compose 제안 구조와 중복, 라벨 설정 학습 | 현행 단일 Dockerfile 배포와 병행 시 검토 |
| Cloudflare Tunnel | 오리진 노출 0, DDoS 방어 | 외부 의존·트널 장애 도메인, egress 정책 재검토 필요 | 파일럿 후 보안 검토 과제 |

## 적용 구성 (deploy/Caddyfile)

- `{$PUBLIC_DOMAIN}` 기반 자동 HTTPS(80/443 포트만 공개)
- `reverse_proxy api:8080` + `flush_interval -1`(SSE 즉시 전송)
- HSTS·nosniff·no-referrer 헤더, JSON access log(stdout — 비밀·본문 미포함)

## 미결 사항 (decision-log.md D-02 참조)

- 최종 프록시 제품·호스팅 위치: **미정 — 책임: 운영 리드, 결정 시점: 파일럿 전**
- 인증서 자동화 방식(ACME vs 수동): Caddy 채택 시 ACME 자동
- 내부망 전용 배포 시 TLS 우회 여부: 내부 CA 또는 사설 CA 필요 — 미정
