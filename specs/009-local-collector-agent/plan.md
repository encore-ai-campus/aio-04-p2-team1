# Implementation Plan: 로컬 PC 수집기 에이전트

**Branch**: `009-local-collector-agent` | **Date**: 2026-12-04 | **Spec**: [spec.md](spec.md)

**Input**: Feature specification from `/specs/009-local-collector-agent/spec.md`

## Summary

개인PC에 설치하는 통합 로컬 수집기. 기존 `CollectorEngine` 서브클래스 5종(claude/codex/gemini/devin/local-agent)을 단일 `pc_collector` 데몬이 소스별 스레드로 내장 실행한다(event_prefix가 도구별 고유라 전용 수집기와 event_id 동일 → 서버 멱등으로 공존 안전). 서버에는 3개 신규 계약을 추가한다: ① org 단위 `collector_config` 문서 + `GET /connectors/self/config`(수집기 주기 조회·hot-reload) + 운영자 PUT, ② enrollment 토큰의 machine_id optional화 → `POST /connectors/enroll`이 머신 자동 생성(수동 무인 설치 등록). 현재 웹 원클릭 설치는 키를 내장하지 않고 device-code 승인을 사용한다, ③ `POST /connectors/self/status` 상태 스냅샷 → 머신 상세 API/UI 표시. skill-actions는 기존 별도 큐 유지.

## Technical Context

**Language/Version**: Python ≥3.12 (수집기 stdlib-only 원칙 유지), TypeScript/React (web UI 상태 표시)

**Primary Dependencies**: FastAPI(서버), 기존 `connector/collector_common.py` CollectorEngine + `connector/adapters/*`, React+Vite(web)

**Storage**: PostgreSQL/SQLite 스키마 이중 정의 (`store/schema_pg.py` + `schema_sqlite.py` + `migrations.py`)

**Testing**: pytest(tests/unit), vitest(web), ruff, mypy

**Target Platform**: macOS/Linux 개인PC 1차 (Windows 후속), 서버 Docker

**Project Type**: web-service + connector daemon

**Performance Goals**: config 폴링 ≤5분 주기, 수집기 추가 메모리 <100MB, 이벤트 처리량은 기존 수집기와 동등

**Constraints**: 수집기는 stdlib-only 유지(배포 단순화), argv 미수집·comm-only 원칙, 비밀값 로그 금지, deny-by-default 권한, 서버 config는 힌트이며 로컬 env(bootstrap)가 항상 우선

**Scale/Scope**: 조직당 머신 수십 대, 소스 5종, config 문서 단일 행/조직

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*

| 원칙 | 판정 | 근거 |
|---|---|---|
| I. 문서 우선 | PASS | spec/plan/contracts가 v1.0.2 문서 구조와 충돌 없음 — 신규 API는 docs 갱신 태스크로 연결 |
| II. Deny-by-default | PASS | config/status는 `/connectors/self/*`로 connector credential 전용, org 스코프는 토큰에서 도출. 머신 자동 생성도 토큰의 org_id만 사용, 클라이언트 주장 org 미신뢰 |
| III. Null/Unknown 정직성 | PASS | 소스별 상태는 enabled/disabled/unknown 구분, 미수집 지표는 null 유지. 오프라인 판정은 기존 conn_stale/offline_after 재사용 |
| IV. 불변 자산 | N/A | 자산 다운로드 없음 (config 문서만) |
| V. 변경 상태·멱등·감사 | PASS | config PUT에 Idempotency-Key, 감사 `collector_config_updated`; enroll은 기존 비밀발급 멱등 예외 준수. status POST는 멱등(최신 스냅샷 덮어쓰기) |
| VI. 관제 데이터 진실성 | PASS | heartbeat last_seen_at 서버 수신 기준 유지, status의 소스 상태는 "수집기 자기보고"로 명시 구분(실시간 관측 아님) |
| VII. 테스트·검수 증거 | PASS | tasks에서 UT/IT ID 관리, 실패 경로(config 검증 실패·enroll 재사용·status 위조 필드) 필수 포함 |

## Project Structure

### Documentation (this feature)

```text
specs/009-local-collector-agent/
├── plan.md              # This file
├── research.md          # Phase 0 output
├── data-model.md        # Phase 1 output
├── quickstart.md        # Phase 1 output
├── contracts/           # Phase 1 output
│   ├── collector-config.md
│   ├── self-enroll.md
│   └── collector-status.md
└── tasks.md             # Phase 2 output (/speckit-tasks)
```

### Source Code (repository root)

```text
connector/
├── pc_collector.py            # 신규 — 통합 데몬 오케스트레이터
├── pc_config.py               # 신규 — config 스키마 검증·머지·hot-reload
├── collector_common.py        # 기존 — CollectorEngine/HTTP/lock 재사용
├── adapters/                  # 기존 — 5종 어댑터 그대로
├── claude_code_collector.py   # 기존 — 엔진 클래스 재사용(스크립트는 유지)
├── codex_collector.py
├── gemini_collector.py
├── devin_collector.py
├── local_agent_collector.py   # 기존 — LocalAgentCollector 엔진 재사용
└── skill_actions.py           # 기존 — 별도 큐 유지, pc_collector가 함께 구동

src/agentcenter/
├── api/routers/
│   ├── collector_config.py    # 신규 — GET self config + GET/PUT org config
│   ├── enrollments.py         # 수정 — machine_id optional, 머신 자동 생성
│   ├── collector_status.py    # 신규 — POST self status
│   └── machines.py            # 수정 — 상세 응답에 collector_status 포함
├── services/
│   ├── collector_config.py    # 신규 — config 검증·버전·감사
│   └── connectors.py          # 수정 — enroll 머신 자동 생성 경로
├── store/
│   ├── schema_pg.py / schema_sqlite.py  # 신규 테이블 2종
│   ├── migrations.py          # 컬럼/인덱스 보강
│   └── collector_config.py / connector_status.py  # 신규 스토어 믹스인
└── ops/                                # (install 스크립트 템플릿 위치 검토)

web/src/features/
└── machines/ (또는 infra)            # 머신 상세에 수집기 상태 패널

deploy/ 또는 scripts/
└── install-collector.sh              # 신규 — 원클릭 설치 스크립트
```

## Phase 0 — Research

→ [research.md](research.md)

## Phase 1 — Design & Contracts

→ [data-model.md](data-model.md), [contracts/](contracts/), [quickstart.md](quickstart.md)
