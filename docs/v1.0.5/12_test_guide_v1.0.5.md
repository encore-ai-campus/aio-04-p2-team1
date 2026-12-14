# 12. 테스트 가이드

| 항목 | 값 |
|---|---|
| 문서 버전 | 1.0.5 |
| 기준일 | 2026-12-11 |
| 제품 | agentcenter |
| 문서 상태 | AS-BUILT — 실제 테스트 구조·실행 명령·검증 상태 반영 |
| 테스트 상태 | 백엔드 1616건 통과·0 failed·6 skipped(2026-12-09 최종 실측), Rust 수집기 cargo test 137 passed(3 ignored live) 통과, 웹 vitest 591건 통과(63 파일, 2026-12-14), ruff·mypy·tsc·vite build clean. 브라우저 UI 자동화 미구축 |

## 1. 현재 상태와 적용 범위

이 문서는 agentcenter의 실제 테스트 구조와 실행 방법을 기록한다.
백엔드 pytest 스위트와 프런트엔드 vitest(모델 순수 로직) 계층은 구현·실행 완료 상태이며,
브라우저 기반 UI 자동화 계층은 runner 미확정으로 미구축이다.
모든 통과 주장은 2026-12-09 `develop` 브랜치 실측에 근거한다.

프런트엔드는 `web/`의 React+TypeScript SPA(Vite)로, `web/package.json`에
`dev`/`build`/`preview`/`typecheck`/`test`(vitest run) 스크립트가 있다.
vitest는 `*.test.ts(x)` 63개 파일·591건을 검증한다(2026-12-14) — `src/features/*/model.test.ts`의 표시 포맷·집계·분류 순수 로직 외에 API 훅·지표 헬퍼와 여러 component/page의 정적 렌더링 테스트를 포함한다.
실제 브라우저 DOM 상호작용·네트워크 동작은 커버하지 않는다.

## 2. 문서와 책임

| 검증층 | 위치 | 규모(수집) | 상태 | 책임·범위 |
|---|---|---|---|---|
| 단위 | `tests/unit/` | 1160 | 통과 | 정책·상태 전이·정규화·해시·시계·커넥터 수집기·설치 키 변환의 결정적 검증 (08/09) |
| 통합 | `tests/integration/` | 161 | 통과(IT-022 미실행·IT-023 일부 blocked) | TestClient+테스트 DB+모형 의존성의 계약 검증 (10/11) |
| 계약 | `tests/contract/` | 41 | 통과 | OpenAPI 노출·enum·오류 코드 정적 대조 |
| 계층 경계 | `tests/architecture/` | 1 | 통과 | store/services/workers 역참조 금지 AST 검사 (spec 008) |
| 스모크·저장소 | `tests/test_*.py` | 19 | 통과 | 앱 조합·보안 기본·Store 계층 |
| Rust 수집기 | `v2/collector/` (cargo) | 137 (3 ignored) | 통과 | ac-* 크레이트 스냅샷 diff·파서·네트워크·상태·스킬 pathjail |
| 웹 단위 | `web/src/**/*.test.ts(x)` | 591 (63 파일, 2026-12-14) | 통과 | 순수 로직·API 훅·component/page 정적 렌더링 (vitest) |
| UI 브라우저 자동화 | (없음) | 0 | 미구축 | 행동·표시 계약 — 13/14 설계만 존재 |

개발자는 fixture와 테스트를 작성하고, 검증자는 pytest/vitest 출력·게이트 문서의 증거로 판정한다.
운영자는 IT-022 실 플랫폼 실험과 IT-023 전용 PG 복원 환경을 별도 승인 하에 준비한다.

## 3. 요구 추적

v1.0.0 §3의 AC 매핑은 유지하되, 각 케이스의 실제 테스트 파일은
08 §2·10 §2 표의 "증거" 항목이 정본이다. 요구 변경 시 케이스 문서(08/10/13)와
spec·plan·tasks를 함께 갱신한다(`specs/004-conflict-merge/tasks.md` 미체크-코드 존재 괴리 전례 참조).

## 4. 테스트 데이터와 모형 계약

- 모든 데이터는 합성값이다. 실제 API 키·고객 대화·사용자 홈 경로를 fixture에 넣지 않는다.
- `tests/conftest.py`가 테스트 DB·조직·역할·모형 의존성을 제공하고 각 테스트는 독립 상태를 만든다.
- 수집기 테스트(`v2/collector/` Rust 인라인 `#[cfg(test)]`)는 tmp 디렉터리에 합성 transcript/db를 만들어
  스캔→이벤트 변환을 검증한다 — 실제 `~/.claude`·`~/.codex`·`~/.local/share/devin` 등을 읽지 않는다.
- 비밀 canary는 `test_audit_trail.py`·`test_ops_secrets.py`가 마스킹을 검증하는 데 사용한다.
- 수집기 payload의 비밀 마스킹(`v2/collector/crates/ac-sources/src/claude.rs::redact_secrets`)과
  감사 `redacted_details` 마스킹(`services/audit.py::sanitize_details`)은 UT-030 계열로 검증된다.
- 모형 어댑터·가짜 시계·실패 주입은 spec 003~005 테스트가 커버한다. 실제 플랫폼 성공을
  모형 성공으로 승계하지 않는다(IT-020 모형 범위 표기, verified_auto deny-by-default).

## 5. 실행 명령

인터프리터 핀이 없으므로 `--python 3.12`를 명시한다(3.15 선택 시 import 실패 재현됨).

```bash
# 전체 스위트 (백엔드)
uv run --python 3.12 --extra dev pytest -q

# 계층별
uv run --python 3.12 --extra dev pytest tests/unit -q
uv run --python 3.12 --extra dev pytest tests/integration -q
uv run --python 3.12 --extra dev pytest tests/contract -q
uv run --python 3.12 --extra dev pytest tests/architecture -q   # 계층 경계 (spec 008)

# 단일 파일·케이스 회귀
uv run --python 3.12 --extra dev pytest tests/unit/test_tenancy_policy.py -q
uv run --python 3.12 --extra dev pytest tests/unit/test_device_enroll.py -q
uv run --python 3.12 --extra dev pytest tests/integration/test_conflict_merge.py::test_merge_apply_plan_hash_binds_revision -q

# 정적 검사
uv run --python 3.12 --extra dev ruff check src tests
uv run --python 3.12 --extra dev ruff format --check src tests   # 포맷 기준은 CI 정책에 따름
uv run --python 3.12 --extra dev mypy src/agentcenter

# 웹 (web/ 디렉터리에서)
cd web
npm test            # vitest run — 전체 591건(63 파일)
npm run typecheck   # tsc --noEmit
npm run build       # tsc --noEmit && vite build → dist/

# Rust 수집기 (v2/collector/ 디렉터리에서)
cd v2/collector
cargo test --workspace
cargo clippy --workspace --all-targets -- -D warnings
cargo fmt --all -- --check
cargo check --target x86_64-pc-windows-gnu   # Windows 타겟 정적 검증
```

실측(2026-12-09): pytest 1616 passed / 0 failed / 6 skipped / ruff All checks passed /
mypy no issues / vitest 591 passed(63 files, 2026-12-14 재실측) /
`npx tsc --noEmit` clean / `npx vite build` 성공(dist 약 362KB JS) /
cargo test 137 passed(3 ignored live).

브라우저 UI 자동화는 `web/`에 e2e 러너가 없다. 향후 도입 시 runner 선정(Playwright 후보)·
테스트 배치·모형 API/스트림 서버 구성을 먼저 확정하고 13/14 문서를 갱신한다.
vitest의 model.test.ts 계층은 이 공백을 부분적으로만 메운다(렌더링·SSE·라우팅 미커버).

## 6. 모형 검증과 실제 플랫폼 검증의 분리

- 모형 통과는 내부 계약 일치만 증명한다. 공식 플랫폼의 설치 허용 정책·실제 앱 인식은 증명하지 않는다.
- IT-022(Windows Skill 옵트인)와 IT-023 전체 절차(전용 PG 복원)는 별도 승인·전용 환경이 필요하다.
- Rust 수집기(`v2/collector/`) 소스 파서의 단위 테스트는
  합성 fixture 기준이다 — 실 머신에서의 종단 수집 검증은 별도 opt-in 확인이 필요하다.
- 실기기 커넥터 종단간 검증은 `specs/005-agent-observability/verification_record.md`의
  NOT RUN 절차를 동의된 환경에서 수행한다. fake adapter 성공만으로 `verified_auto`를 부여하지 않는다.
- 검증 실패·지원 불명은 guided/manual/investigating/unsupported로 남기고 자동관리 상태를 추정하지 않는다.

## 7. 상태·오류 판정 원칙 (유지)

- ChangeOperation·Run·연결 상태를 각각 기록한다. heartbeat 수신은 실행 완료 증거가 아니다.
- 완료는 대상 재조회로 확인한다. 202 접수·명령 전달·LLM 판정은 완료가 아니다.
- scan failed/timed_out/partial/unknown은 자동적용 차단이다.
- 동일 URL MCP라도 인증 주체·scope가 다르면 별개 연결이다.
- SSE 보존 cursor 만료는 410과 재동기화로 처리한다.
- 적용 중 취소는 재조회 후 partial/rollback_pending/failed로 기록하고 cancelled로 숨기지 않는다.
- 롤백은 별도 승인을 검증하고 원복 성공도 재조회 증거가 필요하다.
- authorize-write는 짧은 one-step grant를 판정하며 권한 응답↔물리 쓰기 사이의 짧은 race 창을
  원자적으로 제거한다고 주장하지 않는다.
- IT-023은 backup A 복원 후 최신 삭제표식·recovery_epoch·키 회전과 과거 권한 재생 차단을 검증한다.

## 8. 결과·증거 양식과 기록 위치

| 필드 | 기록 규칙 | 현재 위치 |
|---|---|---|
| case_id / 요구 | 08/10/13 문서의 케이스 ID | 각 문서 표 |
| status | 통과/실패/blocked/미실행 | `docs/ops/test-results.md`, 게이트 문서 |
| implementation / environment | commit·인터프리터·DB | pytest 출력·게이트 문서 헤더 |
| evidence | pytest 노드 ID·계약 대조 결과·vitest 파일 | `specs/*/gate-review.md`, `G4_EVIDENCE.md`, `g5_evidence.md` |
| defect / retest | 결함·재검증 ID·실행자·시각 | 게이트 문서 §미해결 항목 |

게이트별 판정표: G3 `specs/003-change-operations/gate-review.md`(496 passed 시점),
G4 `specs/004-conflict-merge/G4_EVIDENCE.md`(586 passed 시점),
G5 `specs/005-agent-observability/g5_evidence.md`, US3 `docs/ops/test-results.md`(577 passed 시점).

## 9. 출시 판정과 남은 결정

- 출시 차단: P0 실패·조직 간 노출·비밀 노출·미승인 쓰기·거짓 완료·복구 증거 부재.
  현재 실패 0건. blocked/미실행(IT-022, IT-023 전체 절차, 브라우저 UI 전체)은 G6에서 별도 판정한다.
- 미실행·blocked를 통과율 분모에서 임의 제외해 전체 완료처럼 보고하지 않는다.
- 남은 결정: 브라우저 UI 테스트 runner 선정, `.python-version` 핀 추가, IT-022 승인·머신 확보,
  IT-023 전용 PG 환경, 실기기 커넥터 opt-in 검증, 파일럿 지표·보존 정책.
- `verified_auto` 승격은 실측 대조 증거(`capability_records.evidence_ref`)가 있는 조합만 가능하다.
