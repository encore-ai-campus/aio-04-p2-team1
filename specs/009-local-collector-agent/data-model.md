# Phase 1 — Data Model: 로컬 PC 수집기 에이전트

## 신규 테이블

### `collector_configs` (org 단위 설정 문서)

| 컬럼 | 타입 | 제약 | 설명 |
|---|---|---|---|
| organization_id | TEXT | PK | 조직 ID (org_resource 스코프) |
| config_json | TEXT | NOT NULL DEFAULT '{}' | 설정 문서 JSON (아래 스키마) |
| version | INTEGER | NOT NULL DEFAULT 1 | 단조 증가 버전 — 매 PUT마다 +1 |
| updated_by | TEXT | NULL | 마지막 수정자 principal_id |
| updated_at | TEXT | NOT NULL | RFC3339 |

`config_json` 스키마 (서버가 검증·기본값 채움, 수집기도 재검증):

```json
{
  "min_agent_version": "0.1.0",
  "sources": {
    "claude": true, "codex": true, "gemini": true,
    "devin": true, "local_agent": true
  },
  "poll_seconds": 30,
  "heartbeat_seconds": 60,
  "skill_actions": { "enabled": true }
}
```

- `sources.<tool>`: bool — false면 해당 엔진 스레드 미기동(기존 스레드는 다음 config 주기에 정지)
- `poll_seconds`/`heartbeat_seconds`: 10~3600 범위 클램프
- 알 수 없는 최상위 키·소스 키는 무시(전방 호환)
- `skill_actions.enabled=false`면 SkillActionRunner 폴링 중단(큐는 서버에 유지)

### `connector_enrollments` 변경

| 컬럼 | 변경 | 설명 |
|---|---|---|
| machine_id | NULL 허용으로 완화 | NULL = 미바인딩 토큰 → enroll 시 머신 자동 생성 |

### `connectors` 컬럼 추가 (마이그레이션)

| 컬럼 | 타입 | 설명 |
|---|---|---|
| agent_version | TEXT NULL | 수집기 자기보고 버전 |
| collector_status | TEXT NULL | 최신 상태 스냅샷 JSON |
| collector_status_at | TEXT NULL | 상태 보고 서버 수신 시각 |

`collector_status` JSON 스키마 (수집기 자기보고 — 실시간 관측 아님):

```json
{
  "agent": "pc-collector",
  "agent_version": "0.2.0",
  "reported_at": "2026-12-04T07:00:00Z",
  "sources": {
    "claude":     {"state": "active", "sessions": 3, "last_error": null},
    "codex":      {"state": "active", "sessions": 1, "last_error": null},
    "gemini":     {"state": "disabled", "sessions": 0, "last_error": null},
    "devin":      {"state": "unknown", "sessions": null, "last_error": null},
    "local_agent":{"state": "active", "sessions": 2, "last_error": null}
  },
  "skill_actions": {"pending": 0, "running": 0, "last_error": null},
  "host_label": "studio-mac"
}
```

- `state`: `active | disabled | error | unknown` — disabled는 config로 꺼진 것, unknown은 아직 보고 없음
- `sessions`: int|null — 최근 사이클 관측 세션 수 (미수집 시 null, 0 아님)

## 상태 전이

- **enrollment token**: `issued → consumed | expired` (기존 유지, machine_id NULL 허용 추가)
- **machine (자동 생성)**: `created → active` — enroll 성공 시 바로 active, 이후 일반 머신과 동일 생명주기
- **collector_status**: 최신 스냅샷 덮어쓰기(append-only 아님) — `collector_status_at`이 신선도 기준

## 검증 규칙

- `collector_configs.config_json`: 서버 PUT 시 스키마 검증(알 수 없는 키 허용·무시, 범위 클램프), version은 서버 발급
- `POST /connectors/self/status`: 본문 크기 상한(64KB), sources 키는 알려진 5종만 저장(알 수 없는 소스는 버림), 문자열 필드 길이 클램프(≤256), `reported_at`은 서버 수신 시각으로 대체(클라이언트 주장 시각 미신뢰 — heartbeat와 동일 원칙)
- enroll `machine.name`: 1~128자, 제어문자 제거, `os`는 1~64자 — 표시용 메타데이터
