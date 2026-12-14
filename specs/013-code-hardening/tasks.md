# Tasks: Code Hardening & Refactoring

**Input**: Design documents from `/specs/013-code-hardening/`

**Prerequisites**: plan.md, spec.md

**Tests**: 버그 수정 태스크는 회귀 테스트를 함께 작성한다(프로젝트 규칙).

## Phase 1: Foundational

- [x] T001 [P] WS-A: `runtime/service.py` run+job 생성을 단일 store 트랜잭션으로 원자화 (spec US1-1)
- [x] T002 [P] WS-A: `store/db.py` SAVEPOINT 이름에 thread ident 포함 (spec US1-3)
- [x] T003 [P] WS-A: `api/idempotency.py` claim을 DB 레벨 CAS/UNIQUE로 원자화 (spec US1-2)
- [x] T004 [P] WS-A: `services/dispatch.py` `store._conn` 직접 접근 → store 메서드 추상화 + N+1 batch (spec US1-4)
- [x] T005 [P] WS-A: `llm/client.py` 동기 httpx → AsyncClient 또는 `asyncio.to_thread` (spec US1-5)
- [x] T006 [P] WS-A: `runtime/engine.py` persist 실패 시 run 상태 반영 + `memory_policy="none"`일 때 히스토리 로드 스킵 (spec US1-6)
- [x] T007 [P] WS-A: `runtime/rag.py` 전체 청크 로드 → DB 레벨 유사도/제한 쿼리 (또는 스캔 상한 축소+문서화) (spec US1 관련 메모리)
- [x] T008 [P] WS-A: `api/appctx.py` 레이트리밋 dict LRU/전체 정리 (메모리)
- [x] T009 [P] WS-A: `store/pg_dialect.py` `%` 이스케이프 이중 변환 수정 (토크나이저 또는 %% 선처리) — High

## Phase 2: WS-B — v2/collector Rust

- [x] T010 [P] `ac-skills/ops.rs` `check_tree`, `ac-skills/inventory.rs` `dir_stats` 재귀에 깊이 상한 추가 (spec US2-1)
- [x] T011 [P] `ac-sources` `read_tail`(claude.rs, codex.rs) 중복 → 공용 헬퍼 추출 + 실제 파일 크기 기반 할당; `omp.rs read_capped` 소형 파일 fast-path (spec US2-2)
- [x] T012 [P] `ac-state`/`spool` 해당 파일: enqueue 락 범위를 seq 계산으로 축소 (파일 IO·fsync·rename은 락 외) (spec US2-3) — v2/collector 내 spool 위치 확인 후 적용
- [x] T013 [P] regex 재컴파일 제거: `redact_secrets`(claude.rs), `gemini.rs:197`, `devin/titles.rs:50` → OnceLock 캐싱 (spec US2-4)
- [x] T014 [P] `ac-daemon` 소스별 `Arc<Mutex<Option<String>>>` 5개 → `RwLock<BTreeMap>` 통합; config clone 최소화 (spec US2-5)
- [x] T015 [P] `ac-sources/longrun.rs` save 실패 시 dirty 재시도 폭주 → 실패 로깅+백오프; `ac-state` backup 실패 로깅; `ac-platform` Windows replace 에러 반환
- [x] T016 [P] `ac-sources/procscan.rs` 스레드 스폰 오버헤드 — 작은 출력 직접 읽기; `gemini.rs pb_fields` with_capacity; `claude.rs texts_of` 역순 탐색

## Phase 3: WS-C — web React

- [x] T017 [P] `SkillRadar.tsx` exhaustive-deps disable 전수 검토 → 실제 위험 훅 deps 수정, 안전한 것만 사유 주석 (spec US3-1)
- [x] T018 [P] 폴링 AbortSignal: `pollSkillOp`(SkillDetail.tsx), `JobStatus`(SkillRadar.tsx), `useEventStream` resync 페이지별 점진 병합 (spec US3-2)
- [x] T019 [P] `i18n/index.ts` 언어별 동적 import + 현재 언어 프리로드 (spec US3-3)
- [x] T020 [P] 목록 가상화/상한: SkillManager `visibleCount` 상한 강화, SessionsPage/RunsPage/OperationsPage 페이지네이션 또는 상한 + "더 보기" — 의존성 추가 없이 가능하면 자체 구현, 불가 시 보고 (spec US3-4)
- [x] T021 [P] `App.tsx` MutationObserver 범위 축소(body subtree → 특정 컨테이너), `Header.tsx` revokeObjectURL cleanup, `EventStream.tsx` memoization, `WorkTable` filter useCallback

## Phase 4: WS-D — 공통 정리 (비중복 파일만)

- [x] T022 [P] 날짜 알고리즘 중복(`civil_from_days`/`days_from_civil`) 단일 구현 통합 — Rust `ac-core` 공용 모듈
- [x] T023 [P] `runtime/_chunk_text` O(n²) → 단일 패스 경계 계산 (services 또는 runtime 내 해당 파일)
- [x] T024 [P] 매직 상수 그룹화: `ac-sources/omp.rs` MAX_SCAN_* 구조체화, Python `_SCAN_LIMIT` 등 도메인 상수 모듈 (기존 값 유지)

## Phase 5: 검증 (순차)

- [x] T025 WS-A 검증: `uv run pytest tests/` 통과 확인
- [x] T026 WS-B 검증: `cd v2/collector && cargo build --workspace && cargo test --workspace && cargo clippy --workspace --all-targets -- -D warnings && cargo fmt --all -- --check`
- [x] T027 WS-C 검증: `cd web && npx tsc --noEmit`(또는 build script) + `npm test`
- [x] T028 통합 리뷰: 변경 diff 요약 보고 + spec FR-001~015 대조 체크리스트

## Dependencies

- T001~T009 (WS-A), T010~T016 (WS-B), T017~T021 (WS-C), T022~T024 (WS-D)는 서로 다른 파일 집합 → 전부 병렬 가능.
- T025~T027은 각 WS 완료 후, T028은 전부 완료 후.
- WS-D의 T022(Rust 날짜 유틸)는 WS-B와 같은 crate를 건드릴 수 있으므로 ac-core에만 두고 충돌 주의 — 충돌 시 WS-B에 흡수.
