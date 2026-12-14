# collector — Rust local collector (v2 수집 경로)

관제센터로 세션/상태 이벤트와 스킬 정보를 보내는 독립 실행 수집기.
agentcenter의 유일한 로컬 수집기이며 서버 `/api/v1` ingest를 사용한다.
설계 문서: [`docs/localcenter/`](../../docs/localcenter/README.md)

## 지원 플랫폼

macOS universal, Windows x86_64, Linux x86_64/aarch64를 빌드 대상으로 한다.
macOS 실환경 수집은 검증됐고, Windows·Linux 실기 E2E는 아직 미검증이다.

## 현재 상태

| 영역 | 상태 |
|---|---|
| 워크스페이스 골격 | ✅ |
| 이벤트 타입·결정적 id | ✅ 골든 테스트 |
| 로컬/서버 설정 병합·클램프·hot-reload | ✅ |
| 상태 저장(원자적·손상 백업·락) | ✅ |
| 자격증명 저장(플랫폼 config dir의 0600 파일) | ✅ (OS 키체인 연동은 후속) |
| HTTP 클라이언트·재시도·리다이렉트 거부 | ✅ |
| 세션 소스(claude/codex/devin/gemini/opencode/goose/crush/omp) | ✅ |
| 프로세스 스캔·hosthealth·장기 실행 추적·작업 목록 수집 | ✅ |
| 스킬 인벤토리·경로 jail·inspection | ✅ |
| 스킬 sync/op 루프(claim→execute→result) | ✅ |
| daemon: poll/heartbeat/status/config hot-reload/단일 인스턴스 | ✅ |
| macOS launchd / Linux systemd user / Windows Startup 폴더 | ✅ |

## 빌드·테스트

```bash
cd v2/collector
cargo fmt --all -- --check
cargo clippy --workspace --all-targets -- -D warnings
cargo test --workspace
cargo build --release
```

현재 테스트 수는 이 README에 고정하지 않는다. clean checkout에서는 `.gitignore` 규칙(`*credential*`, `*.pem`) 때문에 `crates/ac-platform/src/credential.rs`와 `crates/ac-skills/tests/fixtures/edge-cases/keys.pem`이 저장소에 추적되지 않아 `cargo test --workspace`가 실패한다 — 추적 누락이 수정되기 전까지는 두 파일을 로컬에서 복원해야 한다.

## 사용

```bash
# 1) 등록 — 브라우저 승인(권장) 또는 일회용 토큰/install key
agentcenter-collector enroll --url https://agentcenter.example.com --device
agentcenter-collector enroll --url https://agentcenter.example.com --token <token>

# 2) 설정 파일 (선택, macOS 경로 예시)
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

# 4) 로그인 서비스 등록 (macOS launchd / Linux systemd user / Windows Startup 폴더)
agentcenter-collector install-service
```

기본 경로:
- config/credential: macOS `~/Library/Application Support/agentcenter`, Linux `$XDG_CONFIG_HOME/agentcenter`(보통 `~/.config/agentcenter`), Windows `%APPDATA%\agentcenter`
- state: macOS `~/.agentcenter/collector`, 그 외 플랫폼 state dir의 `agentcenter/collector`
- 로그(서비스): macOS `~/.agentcenter/collector/collector.log`

## 크레이트

| 크레이트 | 책임 |
|---|---|
| `ac-core` | 이벤트/상태 타입, 결정적 이벤트 id, 오류 |
| `ac-config` | 로컬 config + 서버 config 병합/클램프 |
| `ac-state` | 소스별 상태, 원자적 저장, 인스턴스 락 |
| `ac-net` | HTTP 클라이언트, 재시도, 리다이렉트 거부, enroll/device-code 채널 |
| `ac-sources` | 세션 소스 파서, procscan/hosthealth/longrun, 작업 목록, diff |
| `ac-rules` | 스킬 inspection 규칙 엔진 |
| `ac-skills` | 스킬 인벤토리, 경로 jail, op 실행, 패키지 digest |
| `ac-platform` | 자격증명 저장, OS 경로, 머신 fingerprint/호스트 정보 |
| `ac-daemon` | poll/heartbeat/status/config/skills/host_metric 루프 |
| `agentcenter-collector` | CLI와 OS별 로그인 서비스 등록 |

## 다음 단계

1. Windows·Linux 실기 enroll→수집 E2E.
2. OS 비밀 저장소 연동(macOS Keychain, Windows Credential Manager, Linux Secret Service).
3. clean checkout에서 깨지는 두 추적 누락 파일(`credential.rs`, `keys.pem`) 정리.
4. CI의 전 플랫폼 빌드·테스트 자동화 확대.

## E2E 스모크

가짜 서버(로컬)로 `enroll → heartbeat`를 확인했고, macOS 실환경 수집은 검증됐다.
Windows·Linux 실기 E2E는 아직 수행하지 않았다.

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
