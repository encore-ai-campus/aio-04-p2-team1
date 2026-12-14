# agentcenter v1.0.1 개발 문서

| 항목 | 값 |
|---|---|
| 문서 버전 | 1.0.1 |
| 기준일 | 2026-12-03 |
| 기준 폴더 | `docs/v1.0.1/` |
| 제품 | Skill Manager & Agent 관제센터 |
| 상태 | AS-BUILT 구현 문서. 코드 구현과 미검증 실환경 항목을 분리 기록 |

## 1. 목적과 읽는 순서

이 문서 세트는 v1.0.0 설계를 현재 저장소의 실제 구현에 맞춰 갱신한 개발 기준이다.
구현 근거는 `src/agentcenter/`, `connector/`, `web/`, `deploy/`, `scripts/`, `tests/`와
`specs/001`~`006`의 spec·plan·tasks다.

권장 순서는 기본기획서 → 시스템 상세설계서 → 개발 로드맵 → 기능별 상세설계서 → 상세기획서다.
코드가 있는 기능은 `구현완료`, 외부 서비스·OS·클라이언트에서 재현하지 않은 조합은 `미검증`으로 쓴다.

## 2. 문서 목록

| 번호 | 문서 | 내용 |
|---|---|---|
| 01 | [기본기획서](01_기본기획서_v1.0.1.md) | 제품 범위, 사용자, 구현 기능, 플랫폼 지원 수준 |
| 02 | [시스템 상세설계서](02_시스템상세설계서_v1.0.1.md) | AS-BUILT 구조, 상태 흐름, 저장소, 배포 |
| 03 | [개발 로드맵](03_개발로드맵_v1.0.1.md) | 완료 마일스톤과 남은 검증·운영 과제 |
| 04 | [기능별 상세설계서](04_기능별상세설계서_v1.0.1.md) | 요구 ID별 API·서비스·검증 상태 |
| 05 | [상세기획서](05_상세기획서_v1.0.1.md) | 실제 사용자 여정, 지원 정책, 완료 기준 |

v1.0.0의 06~19 문서는 설계 참고자료이며 v1.0.1의 구현 상태를 증명하지 않는다.
API와 DB의 최종 사실은 현재 코드와 스키마가 우선한다.

## 3. 기준 계약과 우선순위

1. 실행 계약은 FastAPI 라우터와 서비스·스토어 구현을 기준으로 한다.
2. 요구 의도와 추적 ID는 `specs/001`~`006`을 기준으로 한다.
3. tasks 체크박스가 코드와 다르면 둘을 함께 기록한다.
4. 실제 플랫폼 지원은 실측 증거가 있을 때만 검증 완료로 승격한다.
5. 변경 API는 조직 scope, 역할, CSRF 또는 Bearer 인증과 `Idempotency-Key` 계약을 따른다.

`specs/004-conflict-merge/tasks.md`는 40개 항목이 미체크지만,
충돌 검사·병합 제안·적용 코드와 테스트가 저장소에 존재한다.
따라서 기능은 구현완료, 작업표 정합성은 미완료로 구분한다.

## 4. 구현 추적

| 영역 | 구현 근거 | v1.0.1 상태 |
|---|---|---|
| 플랫폼 기반 | `api/app.py`, auth, store, queue, artifacts | 구현완료 |
| 자산 관리 | assets, inventory, analyses, scans 서비스·라우터 | 구현완료 |
| 변경 작업 | operations, approvals, commands, write grants | 구현완료 |
| 충돌·병합 | conflicts 라우터와 conflict/merge 서비스 | 구현완료, tasks 미정리 |
| 관측 | agents/runs/events/SSE/ingest, React 대시보드 | 구현완료 |
| 파일럿 운영 | ops, deploy, scripts, runbook | 구현완료, 실환경 일부 미검증 |
| Skill Radar | radar 수집·분석 API와 `SkillRadar.tsx` | 구현완료 |
| 외부 플랫폼 커넥터 | `connector/adapters/claude_code.py` 등 | 코드 존재, 조합별 미검증 |

## 5. 공통 불변 조건

- 조직 간 데이터는 404 방식으로 격리하고 역할은 viewer < approver < operator 순서다.
- 상태 변경 요청은 해당 라우터 계약에 따라 `Idempotency-Key`를 요구한다.
- 승인에는 목적·계획 해시·만료를 결합하고 실행 직전에 다시 검증한다.
- 커넥터 쓰기는 lease·fencing token·recovery epoch·단기 write grant를 검증한다.
- 원문 자산과 병합 후보의 계보를 보존하며 부분 실패를 성공으로 축약하지 않는다.
- 토큰·세션·API 키·개인정보 원문을 로그와 감사 상세에 남기지 않는다.
- 관측의 configured·observed·manual·inferred를 구분하고 heartbeat를 실행 상태로 해석하지 않는다.

## 6. 검증 현황

저장소에는 단위·계약·통합 테스트가 있으며 사용자 제공 기준은 약 683건 통과,
ruff와 mypy clean이다.
이번 문서 갱신 환경에서는 의존성 다운로드 DNS 차단으로 전체 명령을 재실행하지 못했다.
따라서 기존 통과 사실과 이번 세션의 재검증 실패 원인을 구분한다.

미검증 항목은 실제 Claude·ChatGPT·Gemini 조합, 모바일 OS,
UI 자동화 전체 케이스, PostgreSQL 운영 복구 재연, 장기 파일럿 지표다.

## 7. 배포 현실과 갱신 규칙

현행은 이 Mac의 Coolify에서 단일 배포되고,
`https://jobmate.tail9fdb3c.ts.net/agentcenter/`를 Tailscale Funnel → Traefik 경로로 사용한다.
계획 호스트명은 `agentcenter.tail9fdb3c.ts.net`이며 아직 현행 주소로 기록하지 않는다.
Google OIDC를 사용하고 SQLite가 기본이며 PostgreSQL dialect도 구현되어 있다.

요구나 구현이 바뀌면 관련 spec·plan·tasks와 이 문서를 함께 갱신한다.
미실행·blocked·미검증을 통과로 합산하지 않으며 증거 없는 플랫폼 지원을 선언하지 않는다.
