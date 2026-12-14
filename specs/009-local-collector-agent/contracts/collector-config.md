# Contract: Collector Config 채널

## GET /api/v1/connectors/self/config

인증: `Authorization: Bearer <connector_credential>` (기존 connector credential)

응답 `200`:

```json
{
  "version": 3,
  "config": {
    "min_agent_version": "0.1.0",
    "sources": {"claude": true, "codex": true, "gemini": true, "devin": true, "local_agent": true},
    "poll_seconds": 30,
    "heartbeat_seconds": 60,
    "skill_actions": {"enabled": true}
  },
  "updated_at": "2026-12-04T07:00:00Z"
}
```

- org 행이 없으면 기본 config(version=1, 전부 enabled)를 반환 — 404가 아님
- rate limit: `_rate_limit_ingest`와 동일 정책

## GET /api/v1/collector-config

인증: session/api_key, `viewer+` (조직 스코프)

응답 `200`: `{version, config, updated_by, updated_at}` — 위와 동일 구조 + 메타

## PUT /api/v1/collector-config

인증: session/api_key, `operator+`, `Idempotency-Key` 필수

요청:

```json
{
  "config": {
    "min_agent_version": "0.1.0",
    "sources": {"claude": true, "codex": false},
    "poll_seconds": 45,
    "heartbeat_seconds": 60,
    "skill_actions": {"enabled": true}
  }
}
```

- 서버가 스키마 검증 후 정규화본 저장, `version` 단조 +1
- 범위 클램프: poll/heartbeat 10~3600초, 알 수 없는 소스 키 무시
- 감사: `collector_config_updated` (org, actor, details={version, changed_keys})
- 응답 `200`: `{version, config, updated_at}`

## 수집기 측 동작 (pc_config.py)

1. `AGENTCENTER_PC_CONFIG_SECONDS`(기본 300)마다 GET self/config
2. 응답을 로컬 스키마로 재검증 — 실패 필드는 기본값 대체, 문서 전체가 깨지면 마지막 정상 config 유지
3. 마지막 정상 config를 `state/pc-config.json`에 영속화 — 서버 불능 시 재기동 후에도 사용
4. 변경 감지(version 증가) 시 소스 스레드 enable/disable·주기 재적용 (hot-reload)
5. `AGENTCENTER_CONFIG_DISABLED=1`이면 채널 완전 비활성(기존 env 동작만)
