# Local Collector (Rust) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** macOS·Windows·Linux에서 단일 Rust 바이너리로 에이전트 세션/상태·스킬 정보를 수집해 관제센터로 전송하고, 스킬 설치/삭제 op를 실행한다.

**Architecture:** Tokio 런타임 위에 소스별 수집 task, 스킬 인벤토리/op 루프, 상태·하트비트 task, 서버 config 폴링 task를 두고 supervisor가 격리·재시작한다. 서버는 기존 connector API를 그대로 사용하며, 이벤트 id는 Python 수집기와 동일한 결정적 규칙을 유지한다. 플랫폼 차이는 `platform` 모듈(서비스 등록·경로·자격증명)로 격리한다.

**Tech Stack:** Rust 2021(MSRV 1.80), tokio, reqwest(rustls), serde/serde_json, toml, clap, tracing, thiserror, keyring, sysinfo, fs2, sha1/hex, tempfile, wiremock/proptest(dev). Windows는 `windows-service`(선택), Unix는 `libc`.

**Spec:** [spec.md](spec.md) · **Protocol:** [protocol.md](protocol.md) · **Data:** [data-model.md](data-model.md) · **Design:** [design.md](design.md)

## Global Constraints

- `#![forbid(unsafe_code)]` — unsafe가 필요한 OS 연동은 `platform` 크레이트/모듈로 격리하고 사유를 주석에 남긴다.
- 이벤트 id는 **Python과 바이트 단위 동일**: `prefix + sha1(f"{session_key}|{etype}|{status}|{seq}|{tag}")[:32]`.
- 비밀값(credential, 토큰, 원문 프롬프트/파일 본문)을 로그·에러 메시지·상태 파일에 남기지 않는다. 예외: `run_step`의 redact+clip된 요약.
- 서버 API/스키마를 변경하지 않는다. 계약이 부족하면 서버 변경 대신 로컬에서 회피한다.
- 4xx는 재시도하지 않는다. 429/5xx만 1s/2s/4s + 지터, 최대 3회.
- 리다이렉트 거부, TLS 검증 필수.
- 상태 파일은 원자적 쓰기(temp+fsync+rename), 스키마 버전 포함.
- 세 소스는 서로의 실패에 영향을 주지 않는다(소스별 task + 격리).
- Windows/macOS/Linux 모두 CI에서 빌드·테스트한다.

## File Structure

```text
collector-rs/                      # 신규 Rust 워크스페이스(리포 루트 하위)
├── Cargo.toml                     # workspace
├── rust-toolchain.toml
├── crates/
│   ├── agentcenter-collector/     # bin + lib (얇은 진입점)
│   │   ├── src/main.rs
│   │   ├── src/cli.rs             # clap 서브커맨드
│   │   └── src/lib.rs
│   ├── ac-core/                   # 도메인 타입·에러·이벤트 id
│   │   ├── src/event.rs
│   │   ├── src/error.rs
│   │   └── src/status.rs
│   ├── ac-net/                    # HTTP 클라이언트·재시도·인증
│   │   ├── src/client.rs
│   │   └── src/retry.rs
│   ├── ac-state/                  # 상태 파일·원자적 쓰기·마이그레이션
│   │   └── src/store.rs
│   ├── ac-config/                 # 로컬/서버 설정 병합·검증
│   │   └── src/merge.rs
│   ├── ac-sources/                # 소스 trait + 파서
│   │   ├── src/lib.rs             # Source trait, scan window, session diff
│   │   ├── src/claude.rs
│   │   ├── src/codex.rs
│   │   ├── src/gemini.rs
│   │   ├── src/devin.rs
│   │   └── src/local.rs
│   ├── ac-skills/                 # 인벤토리 스캔·sync·op 실행
│   │   ├── src/inventory.rs
│   │   ├── src/ops.rs
│   │   └── src/pathjail.rs
│   ├── ac-platform/               # OS 차이(서비스·경로·자격증명·종료)
│   │   ├── src/unix.rs
│   │   ├── src/windows.rs
│   │   └── src/credential.rs
│   └── ac-daemon/                 # supervisor·task orchestration
│       ├── src/daemon.rs
│       └── src/loops.rs
└── tests/                         # 워크스페이스 통합 테스트
```

각 크레이트는 단일 책임. 파서는 순수 함수로 두고 파일 IO와 분리해 OS와 무관하게 테스트한다.

## Phases

| Phase | 내용 | 산출물 |
|---|---|---|
| P0 | 워크스페이스·CI·린트·기본 타입 | 빈 바이너리, `cargo test` green |
| P1 | 설정·자격증명·상태 저장 | enroll/run이 credential을 읽고 상태를 원자적으로 저장 |
| P2 | HTTP 클라이언트·이벤트 봉투·id 패리티 | 고정 입력에 대한 골든 id 테스트 |
| P3 | 소스 파서 5종(claude→codex→gemini→devin→local) | 각 소스 단위/골든 테스트 |
| P4 | daemon·supervisor·heartbeat·config hot-reload | 장애 격리 통합 테스트 |
| P5 | 스킬 인벤토리·sync | 해시 생략·reachable=false 테스트 |
| P6 | 스킬 op(claim→execute→result)·path jail | install/uninstall E2E, 탈출 거부 테스트 |
| P7 | 상태 보고·CLI(status/doctor)·서비스 설치 3 OS | 서비스 유닛 골든, 패키징 |
| P8 | E2E(스테이징)·마이그레이션·문서 | 릴리스 체크리스트 |

## Review Focus

구현·리뷰에서 가장 먼저 확인할 실패 모드(테스트를 해당 task에 둔다):

1. **이벤트 id 패리티 깨짐** — Python과 동시 실행 시 중복/누락. 고정 입력 골든 테스트로 바이트 비교.
2. **Windows 경로 탈출** — `..\`, 드라이브 상대경로(`C:foo`), 정션, 대소문자 무시. canonicalize + prefix + 예약 이름 테스트.
3. **부분 배치 실패 시 seq 전진** — 성공하지 않은 이벤트를 커밋해 유실. “전송 성공 후에만 상태 커밋” 테스트.
4. **장기 오프라인/절전 복귀** — epoch/seq 기준선 손상으로 중복 폭주. 재시작·시계 역행 테스트.
5. **op 실행 중 크래시** — claim_token 만료 후 result 오보고/중복 실행. claim 만료·409 테스트.

## Task Breakdown

상세 TDD 단계는 [tasks.md](tasks.md). 각 task는 실패 테스트 → 구현 → 통과 → 커밋의 5스텝을 가진다.

## Execution Handoff

- 작업 간 인터페이스 의존이 강하고(이벤트 타입·상태 스키마가 뒤 task에 직결) OS 매트릭스가 넓다.
- 권장: **subagent-driven**(task별 fresh 구현+리뷰). 플랫폼별 코드는 독립 리뷰 가치가 크다.
- 대안: native 실행 + 마지막에 3 OS 리뷰. 일정이 촉박하면 이쪽.
