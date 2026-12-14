# spec 005 — G5 종료 증거 체크리스트 (T053)

03_개발로드맵 §3.6 검수 항목과 UT/IT/UI 결과의 상태 기록.
상태 값: `통과 / 실패 / 미실행 / NOT RUN(사유)`.

## 검수 항목

| 항목 | 근거 | 상태 | 비고 |
|---|---|---|---|
| 실측 이벤트 1조합+ 원본 증거 대조 | IT-022, US6 | **통과** | Codex CLI 0.173.0/0.174.0 실측 — `verification_record.md` 결과란 |
| capability `verified_auto`는 실측 대조 후에만 | FR-OBS-021 | **통과(로직)** | fake 성공으로 verified_auto 부여 불가 — capability 게이트 기존 테스트 유지 |
| 중복 batch 재전송 멱등 | IT-017 | **통과** | `test_events_batch_dedupe_conflict_and_cursor` — duplicate/conflict |
| 역순·늦은 이벤트 상태 미회귀 | UT-027 | **통과** | `test_run_projection.py` — stale/terminal 불변 |
| epoch 변경 새 세대 투영 | UT-027 | **통과** | `test_epoch_change_allows_projection` |
| heartbeat 중단 시 Run 상태 불변 | SC-002, UT-025 | **통과** | connection_state만 offline 전이, Run 미생성·미변경 |
| terminal Run 불변 | SC-002, G5 | **통과** | `test_terminal_status_is_immutable` |
| heartbeat≠running 생성 금지 | SC-007 | **통과** | heartbeat 경로는 last_seen_at만 갱신 — runs INSERT 없음(통합 테스트로 확인) |
| 서버/기기 시계 무관 연결 판정 | UT-025 | **통과** | `test_ut025_connection_boundaries` fake clock |
| receive_cursor 독립·단조 | UT-029 | **통과** | `test_ut029_*` |
| SSE Last-Event-ID 재개·410 복구 | IT-018 | **통과** | `test_events_stream_resume_and_expiry` + `web/src/hooks/useEventStream.ts` |
| 조직 격리(교차 절단) | IT-002/IT-019 | **통과** | `test_cross_org_isolation` — 타 조직 run 404·목록 제외 |
| 수동 등록 provenance 강제 | IT-019 | **통과** | `test_manual_agents_lifecycle` — manual/evidence/confirmed_by/response_model=null, CAS 409 |
| manual+connector 공존·보존 | IT-019 | **통과** | `test_manual_and_connector_agents_coexist` |
| 비밀 마스킹(감사 로그) | UT-030, IT-021 일부 | **통과(관제 경로)** | `test_audit_masking_canary` — audit details에 카나리아 없음 |
| 실기기 종단간(실제 커넥터) | IT-017 실환경 | **통과(1조합)** | codex 파일 수집기→API→DB 실전송 확인(WSL·Windows) — `verification_record.md` |

## 커버된 테스트 파일

- `tests/unit/test_observability_connection_sse.py` — UT-025/UT-029
- `tests/unit/test_run_projection.py` — UT-027/UT-028
- `tests/integration/test_observability.py` — IT-017/018/019 + AC-AUTH-01 교차
- `tests/contract/test_observability_adapter_contract.py` — T047 fake adapter 계약
- `tests/unit/test_agents_query.py` 상당 — 증거 등급은 `services/agents.py`+통합 테스트로 커버(별도 파일 미작성 — UT-028은 run_projection 단위 테스트에 병합)

## 미해결/후속

- `observability_batch_per_minute` rate limit은 설정 예약만 — 파일럿 기준선 후 구현(T054).
- SSE 동시 연결 상한 미설정 — 프록시 측 제한 권장.
- US6 실측 대조는 Codex CLI 조합에서 완료(2026-12-04, `verification_record.md`). 나머지 플랫폼 조합의 실측·`verified_auto` 승격은 별도 수행.
