# 로컬 수집기 (Rust) — 기획·설계 문서

관제센터(서버)로 **에이전트 상태·동작 정보와 스킬 정보**를 보내는 **Rust 단일 실행 바이너리** 수집기의 기획 문서와 상세 설계서다.

- 대상 독자: 구현 엔지니어, 리뷰어, 운영자
- 상태: **Draft v1** (승인 전)
- 관련 기존 문서: [`specs/009-local-collector-agent`](../../specs/009-local-collector-agent/spec.md), [`specs/010-local-skill-manager`](../../specs/010-local-skill-manager/spec.md)

## 읽는 순서

| 순서 | 문서 | 내용 |
|---|---|---|
| 1 | [spec.md](spec.md) | 무엇을 왜 만드는가 — 사용자 스토리, 요구사항, 수용 기준 |
| 2 | [clarify.md](clarify.md) | 확정한 결정과 가정(질문/답 형식) |
| 3 | [research.md](research.md) | 현재 Python 수집기·서버 계약에서 확인한 사실 |
| 4 | [protocol.md](protocol.md) | 서버 API 계약(엔드포인트·payload·멱등·재시도) |
| 5 | [data-model.md](data-model.md) | Rust 타입·설정·상태 파일 JSON 스키마 |
| 6 | [plan.md](plan.md) | 구현 계획(파일 구조·단계·리뷰 초점) |
| 7 | [design.md](design.md) | 상세 설계(모듈·동시성·오류·보안·배포) |
| 8 | [test-plan.md](test-plan.md) | TDD 전략, 픽스처, 계약/통합/E2E 테스트 |
| 9 | [tasks.md](tasks.md) | 순서가 있는 TDD 작업 목록 |
| 10 | [rollout.md](rollout.md) | 설치·전환·롤백·운영 |

## 구현 순서

1. **macOS** (launchd, 0600 자격증명) ← 1차 구현 완료(claude·opencode 수집, v2 검증)
2. Windows (작업 스케줄러, Credential Manager)
3. Linux (systemd user, Secret Service/0600)

## 한 장 요약

```
┌─────────────── 개인 PC ───────────────┐        ┌─────────── 관제센터 ───────────┐
│ agentcenter-collector (Rust, 단일 bin) │        │ FastAPI / Postgres             │
│                                        │ HTTPS  │                                │
│  sources: claude, codex, gemini,       │ ─────▶ │ POST /events/batch             │
│           devin, local sessions        │        │ POST /heartbeats               │
│  skills:  inventory scan + op 실행     │ ◀───── │ POST /connectors/self/status   │
│  state:   ~/.agentcenter/collector/    │        │ GET  /connectors/self/config   │
│  auth:    connector credential         │        │ POST /connectors/self/skills/  │
│  service: launchd / systemd / schtasks │        │      sync, skill-ops/*         │
└────────────────────────────────────────┘        └────────────────────────────────┘
```

## 범위

**포함**
- 로컬 세션/에이전트 상태·동작 이벤트 수집(5개 소스)
- 이벤트 배치 전송·하트비트·수집기 상태 보고
- 스킬 인벤토리 동기화, 스킬 설치/삭제/읽기/쓰기/활성화 op 실행
- 서버 주도 설정 hot-reload, 자동 등록(enrollment), OS 서비스 등록
- macOS·Windows·Linux 동시 지원(Windows는 작업 스케줄러 기본, MSI는 후속)

**제외**
- 서버 API 변경(기존 계약을 그대로 구현)
- LLM 호출·비용 산정(usage는 보고만)
- 스킬 마켓/레지스트리(로컬 디렉터리와 git URL만 다룸)

## 다음 단계

1. `spec.md`의 FR과 수용 기준을 리뷰·승인한다.
2. `tasks.md`를 `writing-plans`/`test-driven-development` 절차로 실행한다(작업별 RED→GREEN→REFACTOR).
3. 스테이징 서버에서 `test-plan.md`의 계약·E2E를 통과시킨 뒤 `rollout.md` 순서로 배포한다.
