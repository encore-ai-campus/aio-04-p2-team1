# Tasks: 자산 관리자 — 자산·설명·검사 (M2 / 게이트 G2)

**Input**: Design documents from `/specs/002-asset-manager/`

**Prerequisites**: `specs/001-platform-foundation`의 Foundational 완료(인증·scope·큐·outbox·멱등·ArtifactStore·감사 로그). 세부 계약 정본: `docs/v1.0.0/04_기능별상세설계서_v1.0.0.md` §3~§6, `06_API_설계서_v1.0.0.md` §3~§4, `07_DB_설계서_v1.0.0.md` §4~§6.

**Tests**: 문서상 모든 케이스는 미실행 상태. 구현 시 `08_단위_test_cases`(UT-004~UT-016, UT-032)·`10_통합_test_cases`(IT-004~IT-009 부분, IT-013 부분) ID에 연결한다.

**Organization**: 사용자 스토리(US1~US5)별 그룹화. 각 스토리는 독립 구현·검증 가능.

## Format: `[ID] [P?] [Story] Description`

- **[P]**: 병렬 가능(서로 다른 파일·의존 없음)
- **[Story]**: US1~US5. F=Foundational(본 도메인)

## Phase 1: Setup (Shared Infrastructure)

**Purpose**: 001 기반 위에 도메인 골격과 의존성 추가

- [ ] T001 `pyproject.toml`에 LangChain·LangGraph·httpx(또는 async HTTP 클라이언트)·안전 압축 추출 의존성 추가 (WBS M2.2~M2.5 공통) — **보류**: langgraph/langchain 의존성은 US3에서 저널 러너로 대체(결정 기록)
- [x] T002 [P] `src/agentcenter/services/`에 `catalog.py`, `fetcher.py`, `extractor.py`, `inventory.py`, `readme_analysis.py`, `scanner.py`, `operations.py`, `rules/` 모듈 골격 생성 (plan.md 구조)
- [x] T003 [P] `src/agentcenter/workers/jobs.py`에 kind 핸들러 레지스트리 추가 — `001`의 `queue.py` claim 결과를 kind별 서비스로 dispatch (WBS M2.1~M2.5)
- [x] T004 [P] `src/agentcenter/llm/provider.py` — LangChain 모델 어댑터(제공자·모델·예산을 config 주입, 모형 provider로 테스트 가능) (WBS M2.2~M2.5)
- [x] T005 [P] `src/agentcenter/llm/budget.py` — 문서 크기·파일 수·시간·모델 호출·비용 상한을 작업 접수 시와 모델 호출 직전 두 지점에서 검사 (WBS M2.5, `04` §5·§6)
- [x] T006 `src/agentcenter/store/schema.sql`에 `07_DB_설계서` §4(sources/assets/asset_versions/artifact_refs/inventory_snapshots/installed_assets)·§5(readme_analyses/scan_reports)·§6(change_operations/operation_targets) 마이그레이션 추가, 복합 FK·인덱스는 §9 준수 (WBS M2.1~M2.4)

---

## Phase 2: Foundational (Blocking Prerequisites)

**Purpose**: 모든 스토리가 의존하는 fetch·추출·큐 연동·분석 골격

**⚠️ CRITICAL**: 이 단계 완료 전 사용자 스토리 작업 불가

- [x] T007 `src/agentcenter/services/fetcher.py` — 허용 출처 allowlist·스킴(HTTPS) 검증, DNS 해석+연결 IP 재검사, 리다이렉트 전 구간 재검증, 사설/loopback/link-local/메타데이터·IPv6 변형 차단, URL 자격증명 거부, 크기·시간 한도 (`17` §6, UT-016, WBS M2.1)
- [x] T008 `src/agentcenter/services/extractor.py` — 안전한 압축 해제: 총 파일 수·해제 크기·압축비·중첩 깊이·시간 한도, 절대 경로·`..`·드라이브/UNC·예약 이름·심볼릭 링크/하드링크/junction·재분석 지점 검사, 승인 루트 제한 (`17` §6, UT-015, WBS M2.1)
- [x] T009 `src/agentcenter/store/repos/` — sources/assets/asset_versions/inventory_snapshots/installed_assets/readme_analyses/scan_reports/change_operations/operation_targets 리포지토리(불변 버전 INSERT 전용, CAS version) (WBS M2.1~M2.4)
- [x] T010 `src/agentcenter/workers/graph.py` — LangGraph 분석 흐름 골격: 비신뢰 입력 노드→단계 저널→미완료/실패 상태 보존. 문서 내 명령을 실행하지 않는 격리 경계 명시 (`02` §3, `01` §8.1)
- [x] T011 [P] `tests/unit/test_fetcher_ssrf.py` — UT-016: allowlist·private/metadata IP·redirect chain·자격증명 URL 차단 (먼저 FAIL)
- [x] T012 [P] `tests/unit/test_extractor_paths.py` — UT-015: `../`·절대·symlink·압축 한도 거부
- [x] T013 `src/agentcenter/api/app.py`에 신규 라우터 등록 골격(assets/inventory/analyses/scans/operations) + `GET /jobs/{job_id}` 001 라우터와 연결 확인

**Checkpoint**: fetch·추출·큐·분석 골격이 준비되어 스토리 병렬 가능.

---

## Phase 3: User Story 1 - 허용 출처 자산 import와 불변 AssetVersion (Priority: P1) 🎯 MVP

**Goal**: `POST /asset-imports`→안전 fetch/추출→불변 AssetVersion→`GET /assets` 조회

**Independent Test**: `IT-004`(자산 검색·고정 import), `UT-015`, `UT-016` 통과. 사설 redirect·경로 탈출 차단 확인.

### Tests for User Story 1

- [x] T014 [P] [US1] `tests/integration/test_asset_import.py` — IT-004: 허용 출처 import→202→job polling→asset_version_id, redirect 공격 차단, 검색 필터
- [x] T015 [P] [US1] `tests/unit/test_asset_version.py` — 동일 이름·다른 출처/해시 별개 버전, 원본 변경 시 새 버전·이전 검사 미재사용, `UNIQUE(asset_id,source_ref,content_hash)`

### Implementation for User Story 1

- [x] T016 [US1] `src/agentcenter/services/catalog.py` — import 오케스트레이션: source_url/ref 정책 검사→fetcher→extractor→artifact 저장(해시 계산)→AssetVersion 생성. ref를 실제 커밋·불변 content hash로 해석 (`04` §4, `07` §4)
- [x] T017 [US1] `src/agentcenter/api/routers/assets.py` — `GET /assets`(query/type/provider/cursor/limit 기본50·최대200, 원문+한국어 설명 필드 자리), `GET /assets/{id}`(출처·버전·권한·호환성·README 참조) (`06` §3)
- [x] T018 [US1] `src/agentcenter/api/routers/assets.py` — `POST /asset-imports`(source_url,ref, Idempotency-Key, 202+job_id+resource_id) + import job kind 핸들러 등록 (`06` §3, `04` §1)
- [x] T019 [US1] sources 관리 — 허용 출처 등록·정책 버전(`sources` 테이블, organization_id nullable=공개 카탈로그)과 import 권한 검사(허용 사용자만) (`07` §4, `04` §4)
- [x] T020 [US1] 라이선스·출처 메타데이터 추출 — manifest·README에서 license 필드 파싱, 미확인 시 명시 표시 (`01` §4.1, `04` §3)
- [x] T021 [US1] US1 검증 — T011~T015 통과 확인 후 커밋

**Checkpoint**: US1 독립 검증 가능. 자산 카탈로그 MVP.

---

## Phase 4: User Story 2 - 인벤토리 스냅샷 수신·검색·추천 (Priority: P2)

**Goal**: 커넥터 스냅샷 수신 + `GET /inventory` + 검색·추천 사유

**Independent Test**: 스냅샷 전송→snapshot_id→inventory 조회→검색 필터·cursor·추천 필드 검증. 출처 장애 시 오류 구분.

### Tests for User Story 2

- [x] T022 [P] [US2] `tests/integration/test_inventory_snapshot.py` — 커넥터 credential로 스냅샷 전송, 위조 machine/org 주장 거부, 동일 configuration_hash 중복 처리
- [x] T023 [P] [US2] `tests/unit/test_asset_search.py` — query/type/provider 필터, cursor 페이지네이션 안정성, 추천 사유·기존 대안 필드, 임의 URL 분석 요청 거부

### Implementation for User Story 2

- [x] T024 [US2] `src/agentcenter/services/inventory.py` — 스냅샷 저장(불변, configuration_hash UNIQUE 검증)·installed_assets 투영·native_id/parent 참조 보존 (`07` §4)
- [x] T025 [US2] `src/agentcenter/api/routers/inventory.py` — `POST /inventory-snapshots`(커넥터 전용, scope 서버 검증, 201/202 snapshot_id) + `GET /inventory`(machine_id/project_id/cursor) (`06` §3)
- [x] T026 [US2] `src/agentcenter/services/catalog.py` 검색·추천 — 원문 이름+한국어 설명 검색, type/provider 필터, 추천 사유(작업 목적·클라이언트·OS·기존 설치·검사 이력 기반)·권한·기존 대안·지원 상태 필드. 인기 지표만으로 안전 판정 금지 (`04` §4)
- [x] T027 [US2] snapshot↔asset_version 매핑 — 설치 항목이 등록 자산과 해시·출처로 연결되도록 native_id+manifest 메타데이터 정규화 (`07` §4)
- [x] T028 [US2] US2 검증 — T022~T023 통과 후 커밋

**Checkpoint**: US1+US2 검증 가능. 인벤토리 기준선 확보.

---

## Phase 5: User Story 3 - 영문·중문 README 한국어 분석 (Priority: P2)

**Goal**: `POST /readme-analyses`→비신뢰 텍스트 분석→한국어 요약·번역+근거·범위

**Independent Test**: `IT-005`, `UT-010`, `UT-011`, `UT-032` 통과. 명령 보존·미확인 표시·한도 소진 미완료.

### Tests for User Story 3

- [x] T029 [P] [US3] `tests/unit/test_readme_preserve.py` — UT-010 명령·경로·환경변수·모델 ID 바이트 보존, UT-011 한국어 원문 재번역 금지·미확인 표시
- [x] T030 [P] [US3] `tests/integration/test_readme_analysis.py` — IT-005: 202→job→analysis 조회, 부분 입력 covered_ranges, 원문 변경 시 기존 결과 재사용 금지, 예산 소진 시 미완료(UT-032)

### Implementation for User Story 3

- [x] T031 [US3] `src/agentcenter/services/readme_analysis.py` — README·라이선스 정규화(비신뢰 데이터), 크기·시간·비용 한도 적용, 목적·기능·전제·설치 범위·설정·코드·권한·제약·라이선스 추출 프롬프트/스키마 (`04` §5)
- [x] T032 [US3] `src/agentcenter/workers/graph.py` 분석 노드 — LangChain/LangGraph로 요약·번역 생성, 원문 해시·분석 설정 버전·model_version 결합 저장, 절별 근거(covered_ranges) 기록 (`01` §4.3, `07` §5) — LangGraph 대신 workers/graph.py 저널 러너로 구현(의존성 보류 결정)
- [x] T033 [US3] 명령 보존 검증 — 코드·환경변수·경로·모델 ID 토큰 추출→번역 결과와 원문 대조, 불일치 시 보정 또는 미확인 표시 (UT-010)
- [x] T034 [US3] `src/agentcenter/api/routers/analyses.py` — `POST /readme-analyses`(asset_version_id,target_language=ko, Idempotency-Key, 202) + `GET /readme-analyses/{id}` (원문 링크·커밋·해시·분석 시각·읽은 범위·미확인) (`06` §3)
- [x] T035 [US3] 외부 모델 전송 정책 — 자산 접근 scope와 외부 전송 허용 정책을 모두 만족해야 분석 job 접수 (`04` §5, `05` §10)
- [x] T036 [US3] US3 검증 — T029~T030 통과 후 커밋

**Checkpoint**: US1~US3 검증 가능. 한국어 설명 MVP.

---

## Phase 6: User Story 4 - 정적 위험 검사와 LLM 보조 분리 (Priority: P2)

**Goal**: `POST /scans`→정적 규칙+LLM 보조→위험·근거·미검사·규칙 버전

**Independent Test**: `IT-006`, `UT-012`, `UT-013`, `UT-014`, `UT-032` 통과. 실패·timeout·예산 차단, 해시/규칙 버전 재사용 금지.

### Tests for User Story 4

- [x] T037 [P] [US4] `tests/unit/test_static_rules.py` — UT-012: 인젝션 문구·실행 스크립트·정보 접근·네트워크 목적지·공급망 규칙 분류, 교육용 인용 오탐 검토 정보, 셸/네트워크 호출 0회
- [x] T038 [P] [US4] `tests/unit/test_scan_policy.py` — UT-013 failed/timed_out/partial/unknown 차단, UT-014 해시·규칙 버전 불일치 재검사, UT-032 예산 소진
- [x] T039 [P] [US4] `tests/integration/test_scans.py` — IT-006: 악성 README·스크립트·원격 내부 미확인 fixture, 스캔 실패·timeout 주입, 스크립트 미실행 확인

### Implementation for User Story 4

- [x] T040 [US4] `src/agentcenter/services/rules/` — 정적 규칙 세트(버전 관리): prompt_injection·code_exec·info_access·network·supply_chain. 규칙 버전·탐지 구간·근거·심각도 반환 (`01` §4.4, `04` §6)
- [x] T041 [US4] `src/agentcenter/services/scanner.py` — 안전 추출 산출물 대상 정적 규칙 실행→finding 수집→선택적 LLM 보조(의심 구간 분류·설명)→risk/completeness 판정. unknown·불완전·failed·timed_out은 안전 판정 금지 (`04` §6)
- [x] T042 [US4] 미검사 항목 명시 — 원격 MCP 내부·동적 다운로드·분석 누락·읽지 못한 파일을 `uninspected`로 기록하고 completeness에 반영 (`04` §6, `17` §7)
- [x] T043 [US4] `src/agentcenter/api/routers/scans.py` — `POST /scans`(asset_version_id, Idempotency-Key, 202) + `GET /scans/{id}`(상태·위험·근거·미검사·규칙 버전) (`06` §3)
- [x] T044 [US4] 스캔 결과 해시 결합 — scan_reports에 content_hash·rule_version 저장, 다른 해시/규칙 재사용 시 재검사 요구 (UT-014, `07` §5)
- [x] T045 [US4] US4 검증 — T037~T039 통과 후 커밋

**Checkpoint**: US1~US4 검증 가능. 비실행 검사 MVP.

---

## Phase 7: User Story 5 - 변경 작업(operations) 접수와 스캔 연계 (Priority: P3)

**Goal**: `POST /operations`→planned+plan_hash→`POST /operations/{id}/scan`→scanning

**Independent Test**: 계획 생성→스캔→상태 조회 전이, 허용되지 않은 action/scope/capability 거부, 멱등 재전송.

### Tests for User Story 5

- [x] T046 [P] [US5] `tests/integration/test_operations_lifecycle.py` — planned 생성→scan→scanning→조회, 201/202 응답, Idempotency-Key 재전송, MCP disconnect 의미 제한 확인
- [x] T047 [P] [US5] `tests/unit/test_operation_policy.py` — action enum·scope 검증, expected_snapshot_id 필수, 미검증 capability 쓰기 차단 원칙

### Implementation for User Story 5

- [x] T048 [US5] `src/agentcenter/services/operations.py` — ChangeOperation 생성: action/asset_version/expected_snapshot/targets 검증→plan_hash 계산(대상·권한·해시·scope 결합)→`planned`+version 발급. `disconnect`를 연결 해제로 한정 (`04` §3, `06` §4.1)
- [x] T049 [US5] `src/agentcenter/api/routers/operations.py` — `POST /operations`(201 planned·plan_hash·version), `GET /operations`(조직·대상·상태 필터+cursor), `GET /operations/{id}` (계획·검사·대상 결과 자리) (`06` §4.1)
- [x] T050 [US5] `POST /operations/{id}/scan` — planned 대상 분석 job 접수(202 scanning), 완료 시 정책 평가 결과를 `awaiting_approval`/`blocked` 방향으로 기록(M3 승인 연계는 후속, `04` §6)
- [x] T051 [US5] operation_targets 생성 — targets의 machine/client/project/scope를 검증하고 expected_configuration_hash를 스냅샷에서 결합 (`07` §6)
- [x] T052 [US5] US5 검증 — T046~T047 통과 후 커밋

**Checkpoint**: US1~US5 모두 독립 검증 가능. G2 게이트 증거 수집 가능.

---

## Phase 8: Polish & Cross-Cutting Concerns

**Purpose**: G2 게이트 검수와 공통 마감

- [x] T053 `tests/contract/` — assets/inventory/analyses/scans/operations API의 경로·enum·오류·202 응답이 `06_API_설계서` §3~§4와 일치하는지 검증
- [x] T054 G2 게이트 체크리스트 — `03_개발로드맵` §2 G2 종료 증거(해시 고정·출처 추적·검사 실패 차단) 대응, `03` §3.3 G2 검수 항목(예시 인용 오탐·읽지 못한 파일·동적 의존성·분석 중 원본 변경) 확인
- [x] T055 [P] 보안 검토 — SSRF·압축 탈출·프롬프트 인젝션·비밀 마스킹이 `17_운영_보안_가이드` §6~§8 체크리스트를 통과하는지 확인
- [x] T056 [P] 분석 한도 운영 설정화 — 크기·파일 수·시간·모델 호출·비용 상한을 config로 분리하고 기본값 문서화(수치는 파일럿 전 확정, `01` §9, `05` §11)
- [x] T057 `uv run pytest`, `uv run ruff check src/agentcenter tests`, `uv run mypy src/agentcenter` 전체 통과 확인
- [x] T058 마이그레이션 적용·개발 fixture(샘플 허용 출처·영문/중문 README·악성 fixture) 스크립트 정리

---

## Dependencies & Execution Order

### Phase Dependencies

- **Setup (Phase 1)**: 001 Foundational 완료 후 즉시 가능
- **Foundational (Phase 2)**: Setup 후 필수 — 모든 스토리 차단
- **US1 (Phase 3)**: Foundational 후. 다른 스토리의 전제(자산 카탈로그)
- **US2 (Phase 4)**: Foundational + US1(assets 조회·매핑) 권장
- **US3 (Phase 5)**: Foundational + US1(asset_version·artifact) 필요
- **US4 (Phase 6)**: Foundational + US1(asset_version·안전 추출) 필요, US3와 규칙/분석 자원 공유 시 순차 권장
- **US5 (Phase 7)**: Foundational + US1~US4(스캔·자산·스냅샷) 통합 필요
- **Polish (Phase 8)**: 원하는 스토리 완료 후

### User Story Dependencies

- US1: Foundational만 의존 — MVP 단독 가능(카탈로그)
- US2: US1 의존(검색 대상·버전 매핑)
- US3: US1 의존(asset_version_id·README artifact)
- US4: US1 의존(asset_version·extractor 출력), LLM은 US3 provider 재사용 가능
- US5: US1~US4 통합(스캔 연계·스냅샷·plan_hash)

### Parallel Opportunities

- T002~T005, T011~T013, T014~T015, T022~T023, T029~T030, T037~T039, T046~T047은 [P] 병렬 가능
- Foundational 완료 후 US1 먼저, US3·US4는 US1 완료 후 병렬 가능(서로 다른 라우터·서비스 파일)
- US2는 US1의 assets 라우터와 inventory 라우터가 분리되어 부분 병렬 가능하나 검색은 catalog.py 공유로 순차 권장

---

## Implementation Strategy

### MVP First (User Story 1 Only)

1. 001 기반 확인 → Phase 1 Setup → Phase 2 Foundational
2. Phase 3 US1 완료 → IT-004·UT-015·UT-016 검증 → 자산 카탈로그 MVP

### Incremental Delivery

1. Setup + Foundational → fetch·추출·큐·분석 골격
2. US1 → 자산 import·카탈로그 (G2 핵심)
3. US2 → 인벤토리·검색·추천
4. US3 → README 한국어 분석
5. US4 → 위험 검사
6. US5 → 변경 계획 접수·스캔 연계
7. Polish → G2 게이트 검수

### G2 Gate Mapping

| G2 종료 증거 (`03` §2) | 대응 태스크/테스트 |
|---|---|
| 해시 고정·출처 추적 | T016~T020, UT-015·UT-016, IT-004 |
| 검사 실패 차단 증거 | T037~T045, UT-012~UT-014·UT-032, IT-006 |
| 예시 인용 오탐·읽지 못한 파일·동적 의존성·원본 변경 | T040~T044, T029~T030 |
| 분석이 설치 승인으로 해석되지 않음 | T050(스캔→awaiting_approval은 M3), US5 테스트 |

---

## Notes

- 모든 테스트는 구현 전 FAIL 상태를 먼저 확인한다.
- 계약 변경 시 `docs/v1.0.0` 정본과 spec/plan/tasks·UT/IT ID를 함께 갱신한다(`03` §7).
- 실제 LLM 호출 없이 모형 provider로 개발·테스트하고, 실제 모델 품질 검증은 별도 파일럿으로 분리한다(`08`·`10` 실행 기록 계약).
- `conflict-checks`·`merge-proposals`(AC-SM-05/06)는 M4 범위 — 라우터 골격만 남기고 구현하지 않는다.
- 승인·apply·커넥터 명령·복구(AC-AUDIT-01, M3)는 본 스펙 범위 외 — `planned`/`scanning`까지만 구현한다.
- 커밋은 태스크 또는 논리 단위로 수행한다.
