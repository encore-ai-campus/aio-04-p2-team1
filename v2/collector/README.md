# collector — Rust local collector (v2 수집 경로, macOS first)

관제센터로 세션/상태 이벤트와 스킬 정보를 보내는 독립 실행 수집기.
v1 수집 경로는 `connector/`(Python), v2는 이 Rust 워크스페이스 —
같은 `/api/v1` ingest를 사용하므로 서버·UI는 공용이다.
설계 문서: [`docs/localcenter/`](../../docs/localcenter/README.md)

## 구현 순서

1. **macOS** ← 현재
2. Windows
3. Linux

## 현재 상태 (Phase 1)

| 영역 | 상태 |
|---|---|
| 워크스페이스·CI 골격 | ✅ (CI 워크플로는 후속) |
| 이벤트 타입·id Python 패리티 | ✅ 골든 테스트 |
| 로컬/서버 설정 병합·클램프 | ✅ |
| 상태 저장(원자적·손상 백업·락) | ✅ |
| 자격증명 저장(0600 파일) | ✅ (Keychain 후속) |
| HTTP 클라이언트·재시도·리다이렉트 거부 | ✅ |
| Claude Code 소스(JSONL→이벤트 diff) | ✅ |
| opencode 소스(session_v2 SQLite→이벤트 diff) | ✅ |
| Codex 소스(rollout JSONL) | ✅ (core fields, tool-step pairing 후속) |
| opencode 소스(session_v2 SQLite→이벤트 diff) | ✅ |
| Codex 소스(rollout JSONL) | ✅ (core fields, tool-step pairing 후속) |
| 스킬 인벤토리·경로 jail | ✅ (동기화 루프는 후속) |
| 스킬 sync 루프(4개 소스) | ✅ |
| 스킬 op 실행(install/uninstall/upload 등) | ✅ |
| daemon: poll/heartbeat/status/config hot-reload/단일 인스턴스 | ✅ (poll 주기 변경은 재시작 필요) |
| macOS launchd / Linux systemd / Windows 작업 스케줄러 | ✅ |

## 빌드·테스트

```bash
cd v2/collector
cargo fmt --all -- --check
cargo clippy --workspace --all-targets -- -D warnings
cargo test --workspace
cargo build --release
```

현재 테스트: **32 passed**.

## 사용

```bash
# 1) 등록 (일회용 토큰)
agentcenter-collector enroll --url https://agentcenter.example.com --token <token>

# 2) 설정 파일 (선택)
mkdir -p "$HOME/Library/Application Support/agentcenter"
cat > "$HOME/Library/Application Support/agentcenter/collector.toml" <<'TOML'
base_url = "https://agentcenter.example.com"
log_level = "info"

[sources]
claude = true
TOML

# 3) 실행/진단
agentcenter-collector run
agentcenter-collector status
agentcenter-collector doctor

# 4) 로그인 서비스 등록 (macOS)
agentcenter-collector install-service
```

기본 경로:
- config/credential: `~/Library/Application Support/agentcenter`
- state: `~/.agentcenter/collector`
- 로그(서비스): `~/.agentcenter/collector/collector.log`

## 크레이트

| 크레이트 | 책임 |
|---|---|
| `ac-core` | 이벤트/상태 타입, 결정적 이벤트 id, 오류 |
| `ac-config` | 로컬 config + 서버 config 병합/클램프 |
| `ac-state` | 소스별 상태, 원자적 저장, 인스턴스 락 |
| `ac-net` | HTTP 클라이언트, 재시도, 리다이렉트 거부 |
| `ac-sources` | 소스 trait/파서(현재 claude), diff |
| `ac-skills` | 스킬 인벤토리, 경로 jail(후속 op) |
| `ac-platform` | 자격증명·OS 경로(서비스는 후속) |
| `ac-daemon` | poll/heartbeat 루프 |
| `agentcenter-collector` | CLI |

## 다음 단계

1. 스킬 sync/op 루프 연결(claim→execute→result), 경로 jail 적용.
2. 서버 config 폴링 hot-reload, 상태 보고(StatusReport).
3. Codex/Gemini/Devin/local 소스.
4. macOS Keychain 자격증명, 릴리스 패키징.
5. Windows(작업 스케줄러·Credential Manager) → Linux(systemd·Secret Service).

## E2E 스모크

가짜 서버(로컬)로 `enroll → heartbeat`를 확인했다. 실제 서버 E2E는 스테이징 토큰 발급 후
`docs/localcenter/rollout.md` 절차로 수행한다.

## Windows 크로스빌드 (macOS → x86_64-pc-windows-gnu)

Homebrew rustc가 PATH 앞에 있으면 `can't find crate for core` 오류가 난다 — rustup
툴체인의 rustc를 명시해야 한다:

```sh
RUSTC=$HOME/.rustup/toolchains/stable-aarch64-apple-darwin/bin/rustc \
  $HOME/.cargo/bin/cargo build --release -p agentcenter-collector --target x86_64-pc-windows-gnu
```

산출물: `target/x86_64-pc-windows-gnu/release/agentcenter-collector.exe`

## 릴리스 절차 (collector-vX.Y.Z)

새 수집기 릴리스는 아래 순서를 따른다 — 순서가 어긋나면 인스톨러가 구 버전을
설치하는 회귀가 생긴다(서버 `installer.py`가 에셋 sha256을 고정하기 때문).

1. `Cargo.toml`의 `[workspace.package] version`을 범프한다.
2. 전 플랫폼 빌드 — Homebrew rustc가 아니라 rustup shim(`$HOME/.cargo/bin` 우선 PATH)을 쓴다:
   - macOS: `aarch64-apple-darwin` + `x86_64-apple-darwin` 빌드 후 `lipo -create`로 universal 결합
   - Windows: `x86_64-pc-windows-gnu`
   - Linux x86_64: `docker run --rm --platform linux/amd64 -v $PWD:/work -w /work rust:alpine` 안에서 musl 타깃 빌드
   - Linux aarch64: 같은 이미지를 `--platform linux/arm64`로 — musl 정적 타깃(`aarch64-unknown-linux-musl`)
3. `gh release create collector-vX.Y.Z`에 에셋과 SHA256SUMS를 올린다.
4. 릴리스 API의 에셋 digest와 대조해 `src/agentcenter/services/installer.py`의
   `_PINNED_RELEASE`·`_ASSET_SHA256`을 갱신한다 — 실제 올린 파일의 sha와 다르면 안 된다.
5. `tests/unit/test_installer.py`의 고정 sha도 같은 값으로 갱신한다.
6. 두 커밋(버전 범프, 인스톨러 핀)을 푸시한다 — 서버 배포 후 생성되는 설치 스크립트에 반영된다.

주의: 에셋이 릴리스에 없으면 설치 스크립트의 다운로드가 404로 죽는다. 플랫폼을
빼야 하면 `_ASSETS`·`_ASSET_SHA256` 양쪽에서 제거해 "미등록 에셋 거부"로
동작하게 해야 한다(404보다 낫다).
