# Test Plan — TDD 전략

Iron Law: **실패하는 테스트 없이 프로덕션 코드를 쓰지 않는다.** 각 task는 RED(테스트 작성·실패 확인) → GREEN(최소 구현) → REFACTOR(전체 suite green) → 커밋 순서로 진행한다.

## 1. 테스트 피라미드

| 계층 | 도구 | 대상 | 비중 |
|---|---|---|---|
| 단위 | `cargo test`, `proptest` | 이벤트 id, diff, 설정 병합, 경로 jail, 파서 | 70% |
| 계약 | `wiremock` | HTTP 요청 형식·재시도·에러 매핑 | 15% |
| 통합 | `tempfile` + 가짜 서버 | 소스 스캔→상태→배치→커밋 | 10% |
| E2E | 스테이징 서버 | enroll→수집→스킬 install/uninstall | 5% |

## 2. 픽스처

```text
crates/ac-sources/tests/fixtures/
├── claude/
│   ├── simple.jsonl              # assistant/user 1쌍
│   ├── tool_use_result.jsonl     # 도구 호출+결과, is_error
│   ├── long_tail.jsonl           # 512KB 초과 tail 경계
│   ├── broken_line.jsonl         # 깨진 JSON 라인
│   └── sidechain.jsonl           # isSidechain 제외
├── codex/
│   ├── call_output.jsonl
│   ├── failed_call.jsonl
│   └── long_name.jsonl
├── gemini/
│   └── sessions.db               # SQLite 픽스처(스키마 고정)
├── devin/
│   └── sessions.db
└── skills/
    ├── agents/ok-skill/SKILL.md
    ├── agents/.disabled/off-skill/SKILL.md
    ├── agents/symlink-skill -> ../outside
    └── agents/no-skill-md/README.md
```

- 픽스처는 바이너리/SQLite를 포함하므로 `git lfs` 없이 작게 유지(< 1MB).
- 각 파서는 **골든 이벤트 id**를 테스트에 하드코딩해 Python과의 패리티를 고정한다.

## 3. 핵심 테스트 케이스

### 3.1 이벤트 id 패리티 (필수)
```rust
#[test]
fn event_id_matches_python_golden() {
    assert_eq!(
        event_id("claude-", "sess-1", "run_state_changed", "running", 7, "running|doing"),
        "claude-<고정값>"
    );
}
```
- Python `_event_id`로 생성한 값을 골든으로 고정. 5개 소스 prefix 각각.
- property test: 동일 입력 → 동일 id, tag 변경 → id 변경.

### 3.2 diff
- 새 세션 → started+state 1회.
- 시그니처 동일 → 이벤트 없음(heartbeat 제외).
- 토큰 증가분만 usage, 감소 무시.
- 사라진 세션 → ended 1회, 이후 없음.
- 재등장 → started부터.
- 시계 역행 → 음수 duration은 이벤트에 넣지 않음.

### 3.3 상태 저장
- 원자적 쓰기: 쓰기 중 crash 시뮬레이션 → 이전 파일 유효.
- 스키마 미래 버전 → 백업 후 초기화.
- 파일 손상(JSON 깨짐) → `.corrupt-<ts>` 백업 + 기본값.
- 동시 접근 → 인스턴스 락 실패.

### 3.4 HTTP 계약 (wiremock)
- batch 본문 JSON이 골든과 일치(필드 순서 무관).
- 200 → 상태 커밋.
- 429 → 1s/2s/4s 재시도(가짜 시계).
- 500 3회 → 실패, 상태 미커밋.
- 400/422 → 즉시 실패, 재시도 0회.
- 302 → 오류, Authorization 재전송 없음.
- 응답 4MB 초과 → 오류.
- TLS 실패 → 오류(재시도 없음).

### 3.5 스킬
- sync 해시 동일 → POST 생략.
- `reachable=false` 전송.
- 경로 jail: `..`, 절대경로, `C:foo`, `\\server\share`, `\\?\`, `CON`, 후행 점/공백, 정션, 심볼릭 링크 — 전부 거부(OS별 조건부).
- upload 파일 수/크기 초과 → 실패.
- `install_git`: http URL, 비허용 호스트, 포트 22, `ref` 옵션 주입(`--upload-pack=x`) 거부.
- claim 409 → 실행하지 않고 다음 poll.
- result 409 → 재시도 없음.
- read_file 512KB 초과 → clip.

### 3.6 플랫폼
- launchd/systemd/schtasks 템플릿 골든.
- SIGTERM/Ctrl-C → 5초 내 flush 후 종료 코드 0.
- 자격증명: Unix 0600, Windows DPAPI 라운드트립.
- 경로: macOS/Linux/Windows 기본 경로 해석(주입 가능한 `env`로 테스트).

## 4. TDD 절차 (모든 task 공통)

1. **RED**: 테스트를 작성한다. 이름은 행동을 서술(`rejects_parent_dir_escape`).
2. **Verify RED**: `cargo test -p <crate> <test> -- --exact` → 기능 부재로 실패하는지 확인.
3. **GREEN**: 테스트를 통과하는 최소 구현.
4. **Verify GREEN**: 해당 테스트 + 전체 `cargo test` green, `cargo clippy -- -D warnings`.
5. **REFACTOR**: 중복 제거, 이름 정리. 테스트 유지.
6. **Commit**: task 단위 커밋.

## 5. CI 매트릭스

```yaml
strategy:
  matrix:
    os: [macos-14, ubuntu-22.04, windows-2022]
steps:
  - cargo fmt --check
  - cargo clippy --all-targets -- -D warnings
  - cargo test --workspace
  - cargo build --release
```

- Linux는 musl 타깃 추가 빌드.
- `cargo audit`(또는 `cargo deny check`) 주 1회.

## 6. 수용 기준 매핑

| FR | 테스트 |
|---|---|
| FR-001 (서브커맨드) | CLI 통합 테스트(`--help`, 잘못된 인자) |
| FR-002 (credential 저장) | 권한/DPAPI 테스트 |
| FR-003 (이벤트 id) | 골든 패리티 |
| FR-004 (소스 on/off) | supervisor 통합 |
| FR-005 (이벤트 타입) | 소스별 diff 테스트 |
| FR-006 (heartbeat/status) | wiremock 계약 |
| FR-007 (인벤토리) | 해시 생략·reachable |
| FR-008 (op) | claim/result/경로 jail |
| FR-009 (config hot-reload) | config loop 통합 |
| FR-010 (락/종료) | 락·신호 테스트 |
| FR-011 (로그/status) | 마스킹·status 출력 |
| FR-012 (서비스 3 OS) | 템플릿 골든 |
| FR-013 (재시도) | 가짜 시계 |
| FR-014 (TLS/리다이렉트) | wiremock |
| FR-015 (소스 격리) | 한 소스 panic → 다른 소스 계속 |

## 7. 커버리지·품질 게이트

- 라인 커버리지 ≥ 80%(`cargo llvm-cov`), 파서·jail·id는 ≥ 95%.
- `clippy -D warnings`, `fmt --check`, `unsafe_code` 금지.
- 실패 테스트를 약화/삭제해 통과시키지 않는다. 불가피하면 사유를 PR에 남긴다.
