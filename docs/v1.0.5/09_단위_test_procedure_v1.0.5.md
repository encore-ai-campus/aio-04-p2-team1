# 09. 단위_test_procedure

| 항목 | 값 |
|---|---|
| 문서 버전 | 1.0.5 |
| 기준일 | 2026-12-11 |
| 제품 | agentcenter |
| 문서 상태 | AS-BUILT — 실행 가능한 pytest 절차로 갱신 |
| 테스트 상태 | `tests/unit` 1160건 + `tests/architecture` 1건 통과(전체 1616건, 0 failed, 6 skipped, 2026-12-09 최종 실측) |

## 1. 목적과 준비

08 문서 UT-001~UT-032에 대응하는 단위 테스트의 실행 절차다. 현재 `tests/unit/`에 구현이
존재하며 `uv run pytest`로 즉시 실행된다. v1.0.3에서 커넥터 수집기 테스트 5종과
계층 경계 테스트(`tests/architecture/test_layering.py`)가 추가됐다.

준비물: `uv`(Python >=3.12), 저장소 루트, `pyproject.toml`의 dev extra(pytest·pytest-asyncio·ruff·mypy).
`.python-version` 핀이 없으므로 인터프리터를 명시한다 — 기본 `uv run`이 Python 3.15를 선택하면
editable 설치가 `agentcenter`를 import하지 못한다(2026-12-03 재현). 모든 명령에 `--python 3.12`를 붙인다.

## 2. 공통 실행 순서

1. 실행 commit·인터프리터 버전·의존성 lock을 기록한다. `git rev-parse HEAD`와 `uv --version`을 함께 남긴다.
2. 환경 준비: `uv sync --extra dev --python 3.12`(또는 `uv run --python 3.12 --extra dev ...` 직접 실행).
3. 전체 단위 실행: `uv run --python 3.12 --extra dev pytest tests/unit -q`.
   계층 경계는 `uv run --python 3.12 --extra dev pytest tests/architecture -q`로 별도 실행한다
   (`tests/unit`에 속하지 않으므로 전체 스위트 실행 시에만 함께 돈다).
4. 단일 파일/케이스 회귀: `uv run --python 3.12 --extra dev pytest tests/unit/test_tenancy_policy.py -q`,
   함수 지정은 `pytest tests/unit/test_x.py::test_name -q`.
5. 결과 해석: `N passed` 외에 `failed`/`error`/`skipped`를 구분한다. skip은 미검증으로 별도 기록한다.
6. 실패 시 `-x --tb=short`로 첫 실패만 재현하고, fixture는 `tests/conftest.py`의 독립 상태를 사용한다.
7. 정리: 테스트는 임시 SQLite·tmp_path만 사용하며 실제 머신·외부 서비스를 변경하지 않는다.
   수집기 테스트는 `connector/`의 스캔 함수를 tmp 디렉터리 fixture로 실행하며
   실제 `~/.claude`·`~/.codex` 등 사용자 홈을 읽지 않는다.

## 3. 케이스별 수행·관찰 절차

각 케이스의 실제 수행은 대응 테스트 함수가 구현한다. 아래는 실행 대상과 판정 기준의 대응표다.
상태는 2026-12-09 전체 스위트 통과 기준.

### UT-001 조직 접근 판정 → `tests/unit/test_tenancy_policy.py` — 통과
조직 A/B 자산에 대한 정책 판정 함수에 cross-org ID를 입력해 거부·비노출을 확인한다.

### UT-002 프로젝트·머신 범위 → `tests/unit/test_tenancy_policy.py` — 통과
P1·M1 권한으로 P2/M2 쓰기 판정이 scope 불일치로 거부되는지 확인한다.

### UT-003 커넥터 바인딩 → `tests/unit/test_connector_binding.py` — 통과
payload의 org/machine 주장이 서버 바인딩과 불일치할 때 위조로 거부되는지 확인한다.
v1.0.3 추가 검증 대상: `observability_ingest`의 `_reject_claimed_bindings` —
`organization_id`/`machine_id`/`connector_id` 클레임 불일치 시 403과
`observability_ingest_rejected`(deny) 감사 기록(통합 계층에서 재확인).

### UT-004 능력 조합별 판정 → `tests/unit/test_capability_gate.py`, `test_asset_version.py` — 통과
install/remove/telemetry 조합별 capability 판정과 unknown version 거부를 확인한다.

### UT-005 안내·수동 분리 → `tests/unit/test_capability_gate.py` — 통과
guided/manual/investigating/unsupported가 자동 적용 불가로 분류되고 근거가 구분되는지 확인한다.

### UT-006 정확 중복과 출처 → `tests/unit/test_conflict_rules.py` — 통과
동명만 같은 자산은 비중복, source_ref+content_hash+version 일치만 exact_duplicate임을 확인한다.

### UT-007 의미 유사 권고 → `tests/unit/test_conflict_rules.py` — 통과
유사 후보가 advisory로만 생성되고 삭제·적용 호출이 없음을 확인한다.

### UT-008 MCP 인증 정체성 → `tests/unit/test_conflict_rules.py`, `test_connector_binding.py` — 통과
같은 URL·다른 인증 identity가 별개 연결로 보존되고 토큰 공유·자동 병합이 없음을 확인한다.

### UT-009 상충·공유 참조 → `tests/unit/test_conflict_rules.py` — 통과
command name·approval policy·dependency 참조 상충의 근거와 역참조가 기록됨을 확인한다.

### UT-010 번역 명령 보존 → `tests/unit/test_readme_preserve.py` — 통과
번역 결과에서 코드·환경변수·경로·모델 ID의 원문 바이트가 보존됨을 확인한다.

### UT-011 한국어·미확인 번역 → `tests/unit/test_readme_preserve.py`, `test_readme_analysis_service.py` — 통과
한국어 원문의 불필요 재번역 부재와 미확인 정보 표시를 확인한다.

### UT-012 인젝션 비실행 검사 → `tests/unit/test_static_rules.py` — 통과
비밀 전송·승인 무시 문구가 규칙 근거로만 기록되고 실행 경로를 만들지 않음을 확인한다.

### UT-013 검사 불완전 차단 → `tests/unit/test_scan_policy.py` — 통과
failed/timed_out/partial/unknown scan이 자동 적용을 차단함을 확인한다.

### UT-014 해시 결합 검사 → `tests/unit/test_scan_policy.py` — 통과
H1·규칙R1 scan 결과가 H2 자산·다른 규칙 요구에 재사용되지 않음을 확인한다.

### UT-015 추출 경로 제한 → `tests/unit/test_extractor_paths.py` — 통과
`../`·절대경로·symlink 항목이 임시 루트 밖으로 정규화되지 않음을 확인한다.

### UT-016 허용 출처·SSRF → `tests/unit/test_fetcher_ssrf.py` — 통과
비허용 스킴·사설/metadata 목적지·자격증명 포함 URL·redirect chain이 차단됨을 확인한다.
v1.0.3 추가(커넥터 측): `connector/collector_common.py`의 `_NoRedirect` opener가
3xx를 오류로 처리해 Bearer token이 다른 호스트로 새지 않음을,
`MAX_RESPONSE_BYTES`(4MiB) 초과 응답이 잘림/파싱 실패로 수렴함을
수집기 단위 테스트로 확인한다.

### UT-017 승인 해시 결합 → `tests/unit/test_approval_binding.py`, `test_writegrants.py` — 통과
승인 후 plan/config hash 변경 시 approval invalidated·쓰기 불가를 확인한다.

### UT-018 승인 만료·거절 → `tests/unit/test_approval_binding.py` — 통과
reject·만료 pending이 작업을 blocked로 두고 자동 재승인이 없음을 확인한다.

### UT-019 낙관적 동시성 → `tests/unit/test_writegrants_atomicity.py`, `test_approval_binding.py` — 통과
expected_version 불일치가 충돌로 거부되고 현 버전·승인이 불변임을 확인한다.

### UT-020 멱등 키 → `tests/unit/test_idempotency.py` — 통과
동일 principal·route·본문 재전송은 첫 응답 재사용, 다른 본문은 409임을 확인한다.
v1.0.3 추가: `idempotency_release_middleware`가 오류 종료 시 pending claim을
해제해 같은 키 재시도가 `idempotency_in_progress`로 고착되지 않음을 확인한다
(성공 경로 `store_response()` 완료 행은 release no-op).

### UT-021 상태 전이 → `tests/unit/test_operation_policy.py`, `test_dispatcher.py` — 통과(간접)
전이 정책 함수와 dispatcher의 허용/금지 전이를 확인한다. 전이표 전수 단위 파일은 없으므로
계약 테스트(`tests/contract/test_change_ops_contract.py`)와 통합 테스트가 보완한다.

### UT-022 적용 중 취소 → `tests/unit/test_rollback_approval.py` — 통과
`test_ut022_cancel_applying_*`가 partial/rollback_pending/failed 분류와 cancelled 은폐 금지를 확인한다.

### UT-023 복구 승인 경계 → `tests/unit/test_rollback_approval.py` — 통과
`test_ut023_*`가 복구 전용 승인·범위·hash 검증과 임의 복구 불가를 확인한다.

### UT-024 lease fencing → `tests/unit/test_queue_lease.py`, `test_spec003_foundation.py` — 통과
만료 작업자의 old fence 결과·쓰기 거부와 최신 claim 유효성을 확인한다.

### UT-025 heartbeat 연결 시간 → `tests/unit/test_observability_connection_sse.py` — 통과
fake clock으로 89/90/299/300초 경계의 online/stale/offline 전이와 run 불변을 확인한다.

### UT-026 이벤트 중복 → `tests/unit/test_observability_fixes.py` — 통과
동일 connector_id/event_id의 중복 반영 방지와 커넥터별 고유 범위를 확인한다(배치 수준은 IT-017).
수집기 측은 결정적 `_event_id`(내용 태그 포함 sha1)로 동일 내용 재전송이 duplicate로 수렴함을
`test_*_collector.py`가 검증한다.

### UT-027 이벤트 역순·종료 → `tests/unit/test_run_projection.py` — 통과
seq 역순·지연 이벤트·epoch 변경에서 종료 상태 불변과 이력 보존을 확인한다.

### UT-028 관측 근거·누락 → `tests/unit/test_run_projection.py`, `test_agents_query.py` — 통과
configured/observed/manual/inferred 구분과 token null의 0 미환산을 확인한다.

### UT-029 SSE cursor 의미 → `tests/unit/test_observability_connection_sse.py` — 통과
receive_cursor 단조성과 보존 경계 밖 Last-Event-ID의 410 resync 지시를 확인한다.

### UT-030 비밀 최소화 → `tests/unit/test_ops_secrets.py` — 통과
시크릿 파일 참조·마스킹·예외 경로의 비밀 미포함을 확인한다(canary 종단 확인은 IT-021).
v1.0.3 추가 확인 지점: `services/audit.py::sanitize_details`의 재귀 마스킹과
`connector/collector_common.py::_redact_secrets`(PEM·Bearer·JWT·토큰 접두사·
`NAME=value`)가 관측 payload 발행 전 단일 지점에서 적용됨을 수집기 테스트가 검증한다.

### UT-031 파생 후보 수정 → `tests/unit/test_spec004_review_fixes.py` — 통과
merge proposal PATCH가 revision+1·draft 복귀·승인 무효화를 만들고 원본을 보존함을 확인한다.

### UT-032 사용량·예산 한도 → `tests/unit/test_connector_binding.py`, `test_scan_policy.py` — 통과
예산 소진 시 추가 호출 0회·미완료·차단 근거 기록과 저위험 강등 없음을 확인한다.

### 신규 영역 — 커넥터 수집기 (UT ID 없음, v1.0.3)

아래 파일들은 UT-001~032 표에 없는 신규 단위 영역이다. 각각의 상세 케이스는 파일 내
테스트 함수가 정본이다.

| 파일 | 검증 요약 |
|---|---|
| `tests/unit/test_claude_code_collector.py` | Claude Code transcript 스캔→이벤트 변환, 세션 수명주기·상태 매핑 |
| `tests/unit/test_codex_collector.py` | Codex rollout(jsonl/zst)+codex.db 스레드 카탈로그 스캔, ChatGPT 스레드 귀속 |
| `tests/unit/test_devin_collector.py` | Devin ATIF transcript+session_locks+sessions.db 스캔, 재개형 세션 상태 |
| `tests/unit/test_gemini_collector.py` | Gemini/Antigravity 대화 db+presence lock 스캔, protobuf best-effort degrade |
| `tests/unit/test_local_agent_collector.py` | 호스트 하트비트·프로세스 스캔(comm만)·usage 미emit 이중계산 방지·인스턴스 락 |
| `tests/unit/test_devin_adapter.py` | `connector/adapters/devin.py` 어댑터 계약 |
| `tests/architecture/test_layering.py` | store/services/workers→상위 계층 역참조 금지 (spec 008 FR-002) |

## 4. 종료·기록·재검증

- 합격: 케이스 ID·테스트 파일·통과 결과가 08 문서 표와 일치할 때만 기록한다.
- 실패: pytest 출력의 FAILED/ERROR 노드 ID·재현 명령·fixture 버전을 남기고 비밀 원문은 첨부하지 않는다.
- 차단: 인터프리터·의존성 부재는 blocked로 기록한다. Python 3.15 선택 문제는
  `--python 3.12` 또는 `.python-version` 핀으로 해소한다.
- 재검증: 결함 수정 후 해당 파일 우선 실행 → 전체 `pytest -q` 회귀 → ruff/mypy 재확인.
- 현재 결과: 전체 스위트 1616건 통과·0 failed·6 skipped(2026-12-09 최종). UT-021·UT-030 간접 검증 표기 유지. 잔여 미실행 없음.
