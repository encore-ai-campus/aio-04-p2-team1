# Implementation Plan: 자산 관리자 — 자산·설명·검사 (M2 / 게이트 G2)

**Branch**: `002-asset-manager` | **Date**: 2026-12-02 | **Spec**: [spec.md](spec.md)

**Input**: Feature specification from `/specs/002-asset-manager/spec.md`

## Summary

허용 출처의 Skill·MCP·플러그인을 SSRF·압축 안전 검사를 거쳐 불변 `AssetVersion`으로 등록하고, 커넥터 인벤토리 스냅샷·검색·추천, 영문·중문 README의 한국어 분석, 정적 규칙+LLM 보조 위험 검사, 그리고 `planned` 변경 계획 생성·스캔 연계를 구현한다. 모든 분석 입력은 비신뢰 데이터이며 워커는 패키지를 설치·실행하지 않는다. 세부 계약은 `docs/v1.0.0/04_기능별상세설계서_v1.0.0.md` §3~§6, `06_API_설계서_v1.0.0.md` §3~§4, `07_DB_설계서_v1.0.0.md` §4~§6이 정본이다. 선행 `001-platform-foundation`의 인증·scope·큐·artifact·멱등을 그대로 사용한다.

## Technical Context

**Language/Version**: Python >=3.12, `uv`

**Primary Dependencies**: FastAPI, PostgreSQL(psycopg), LangChain(모델 호출 표준화 — 요약·번역·검사 보조), LangGraph(분석·검토 흐름 상태 관리), httpx/async HTTP 클라이언트(허용 출처 fetch), 안전한 압축 추출 라이브러리(또는 자체 검증기), Docker

**Storage**: PostgreSQL(`07_DB_설계서` §4~§6 테이블), artifact 본문은 `001`의 ArtifactStore(로컬 FS/S3 추상화)

**Testing**: `pytest` — 단위(정적 규칙·해시·경로 검증·정책), 통합(FastAPI+PG+가짜 분석 워커+모형 LLM). 문서상 모든 테스트는 미실행 상태이며 `08_단위_test_cases`·`10_통합_test_cases` ID에 연결. 실제 LLM 호출 없이 모형 provider fixture 사용

**Target Platform**: Linux 서버 Docker(`api`/`worker`/`postgres`), 분석 워커는 별도 격리 프로세스(고객 머신·운영 비밀 접근 불가)

**Project Type**: web-service 백엔드. 프런트엔드는 후속 스펙

**Performance Goals**: 분석 한도(문서 크기·파일 수·시간·모델 호출·비용)는 환경별 필수 설정(`01` §9, M2.5), 수치는 파일럿 전 확정. 목록 limit 기본 50/최대 200

**Constraints**: SSRF 방어(DNS 재해석·리다이렉트 전 구간·사설/메타데이터 IP 차단), 압축 폭탄·경로 탈출 차단, 비신뢰 문서의 프롬프트 인젝션 격리, 원격 MCP 내부 코드 미확인 명시, 모델 비용 자동 증가 금지

**Scale/Scope**: 카탈로그 자산 수·import 빈도는 파일럿 규모 전제. 다중 대상 변경·승인 원장은 M3 범위

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*

`.specify/memory/constitution.md`는 작성 완료 상태이며 7개 원칙을 정의한다. 본 계획은 이를 다음과 같이 적용한다(`001-platform-foundation/plan.md`의 매핑과 동일 원칙):

| 원칙 | 본 계획 적용 |
|---|---|
| I. 문서 우선 | API·스키마·상태 enum을 `docs/v1.0.0` 계약과 1:1 대응, `awaiting_approval`/`blocked` 전이 포함 |
| II. Deny-by-Default | 미검증 capability·불완전 검사·unknown 위험의 쓰기 차단(정책 스텁 — 평가 로직은 M3), 허용 출처 외 fetch 금지 |
| III. Null/Unknown 정직성 | null/unknown과 0 구분, 미검사 항목·읽은 범위·미확인 라이선스 명시 표시 |
| IV. 불변 자산·해시 고정 | AssetVersion 불변 INSERT, content_hash·rule_version·plan_hash 결합 저장 |
| V. 멱등·감사 | 모든 변경 POST Idempotency-Key, 비밀 원문 로그 금지 |
| VI. 관제 데이터의 진실성 | 관제 도메인 미포함 — 스냅샷의 observed_at/received_at 구분 원칙만 전제 |
| VII. 테스트·검수 증거 | UT-010~016·032, IT-004~006·IT-009(부분) ID 연결, 실패 경로(스캔 실패·예산 소진·해시 불일치) 필수 검수 |

위반 없음.

## Project Structure

### Documentation (this feature)

```text
specs/002-asset-manager/
├── spec.md   # 이번 작성
├── plan.md   # 이 파일
└── tasks.md  # /speckit-tasks 출력 (WBS M2.1~M2.5·UT/IT ID 매핑)
```

### Source Code (repository root) — `001-platform-foundation` 확장

```text
src/agentcenter/
├── api/routers/
│   ├── assets.py          # GET /assets, GET /assets/{id}, POST /asset-imports
│   ├── inventory.py       # GET /inventory (웹), POST /inventory-snapshots (커넥터)
│   ├── analyses.py        # POST /readme-analyses, GET /readme-analyses/{id}
│   ├── scans.py           # POST /scans, GET /scans/{id}, POST /operations/{id}/scan
│   └── operations.py      # POST /operations, GET /operations, GET /operations/{id}
├── services/
│   ├── catalog.py         # import 오케스트레이션·AssetVersion 생성·검색/추천
│   ├── fetcher.py         # 허용 출처 fetch: allowlist·스킴·SSRF·리다이렉트·한도
│   ├── extractor.py       # 안전한 압축 해제·경로/링크/한도 검증
│   ├── inventory.py       # 스냅샷 저장·구성 해시·설치 자산 투영
│   ├── readme_analysis.py # README 정규화→LLM 분석 흐름(LangGraph)
│   ├── scanner.py         # 정적 규칙 검사 + LLM 보조 분리
│   ├── rules/             # 정적 규칙 세트(버전 관리): injection·exec·info·network·supply
│   └── operations.py      # planned 계획 생성·plan_hash·스캔 연계
├── workers/
│   ├── jobs.py            # 001 queue.py 위에 kind 핸들러 등록(import/analysis/scan/op-scan)
│   └── graph.py           # LangGraph 분석 흐름 정의(비신뢰 입력 격리)
├── llm/
│   ├── provider.py        # LangChain 모델 어댑터(제공자·예산 주입)
│   └── budget.py          # 크기·시간·호출·비용 상한 검사(작업 접수+호출 직전)
└── store/repos/           # sources/assets/asset_versions/snapshots/installed_assets/
                           # readme_analyses/scan_reports/change_operations/operation_targets

tests/
├── unit/    # test_fetcher_ssrf, test_extractor_paths, test_static_rules,
│            # test_scan_policy, test_readme_preserve, test_search, test_operations
├── contract/ # API 계약(목록 cursor·오류·202 응답)
└── integration/ # IT-004·IT-005·IT-006·IT-009(계획 생성→scan 연계 부분만 —
                 # approval-requests 이후는 M3). IT-013은 authorize-write 경합으로
                 # M3 범위이므로 본 스펙에서 인용하지 않는다
```

**Structure Decision**: `001`의 계층 규칙(api→services→store, workers 격리)을 유지하고, 도메인별 `services/` 모듈과 `workers/jobs.py`의 kind 핸들러로 확장한다. 분석·검사·fetch·추출은 각각 독립 서비스로 분리해 LangGraph 흐름과 결정적 규칙을 섞지 않는다(`02` §3 "모듈 소유권", `01` §8.1 "LangChain은 결정적 처리를 대체하지 않음").

## Data Model (pointer)

정본 `docs/v1.0.0/07_DB_설계서_v1.0.0.md`. 본 기능 사용 테이블:

- §4 카탈로그·구성: `sources`, `assets`, `asset_versions`, `artifact_refs`, `inventory_snapshots`, `installed_assets`
- §5 분석·위험: `readme_analyses`, `scan_reports` (+후속 M4의 `conflict_checks`/`conflicts`/`merge_proposals`는 스키마만 존재)
- §6 변경 원장(부분): `change_operations`, `operation_targets` — `planned`/`scanning` 상태까지만 사용, 승인·commands는 M3
- §8 큐: `jobs`, `outbox`, `idempotency_records` (`001` 재사용)

공통 규칙(§1): UUID PK, timestamptz, `(organization_id, resource_id)` 복합 FK, version CAS, JSONB는 제한 필드만, 비밀 원문 저장 금지. 스키마를 본 계획에서 재정의하지 않는다.

## API Contracts (pointer)

정본 `docs/v1.0.0/06_API_설계서_v1.0.0.md`. 본 기능 범위:

- §3 자산·인벤토리·분석: `GET /inventory`, `POST /inventory-snapshots`, `GET /assets`, `GET /assets/{id}`, `POST /asset-imports`, `POST /readme-analyses`, `GET /readme-analyses/{id}`, `POST /scans`, `GET /scans/{id}`, `GET /jobs/{job_id}` (`conflict-checks`·`merge-proposals`는 M4)
- §4.1 변경 생성(부분): `POST /operations`, `GET /operations`, `GET /operations/{id}`, `POST /operations/{id}/scan` — approval-requests/decisions/apply/cancel/rollback은 M3
- §1 공통: cursor 목록, 202 비동기, Idempotency-Key, 오류 형식·상태 코드

상태 enum 정본: 스캔 `queued/running/completed/failed/timed_out`, 위험 `low/medium/high/critical/unknown`, 완전성 `complete/partial/unknown`, 작업 `planned/scanning/awaiting_approval/applying/verifying/completed/blocked/failed/rollback_pending/rolled_back/partial/cancelled`(`04` §1.1, `06` §3~§4).

## Constitution Check (post-design)

재확인 결과 위반 없음. 설계 결정 근거를 Complexity Tracking에 기록한다.

## Complexity Tracking

| Violation | Why Needed | Simpler Alternative Rejected Because |
|-----------|------------|-------------------------------------|
| 분석 워커의 LangGraph 흐름 | `02` §3·`01` §8.1이 검사·검토·승인 흐름을 LangGraph로 규정 | 단일 함수 체인은 재시도·단계 저널·미완료 보존을 표현 못 함 |
| 정적 규칙을 LLM과 분리한 별도 모듈 | `01` §4.4·`17` §7이 결정적 규칙 우선·LLM 보조를 요구 | LLM 단독 판정은 오탐·미탐 검증과 규칙 버전 추적이 불가 |
| SSRF 방어를 fetch 계층에 집중 | `17` §6이 DNS 재해석·리다이렉트·IP 검증을 요구 | 호출부마다 검사하면 우회 경로가 생김 |
| 스냅샷·분석·스캔의 해시 결합 저장 | `07` §5·`UT-014`가 결과 재사용 금지를 요구 | asset_version_id만으로는 내용 변경·규칙 변경을 구분 못 함 |
