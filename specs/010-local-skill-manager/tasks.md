# Tasks — spec 010 로컬 스킬 매니저

## Phase 2 Foundational
- [ ] T001 store: `skill_sources`/`skills`/`skill_ops` 테이블 — schema_sqlite+schema_pg, migrations `_migrate_skill_inventory`
- [ ] T002 store mixin `store/skill_inventory.py`: sync upsert/replace-source, list_skills(filters), skill_source_counts, op CRUD(claim/finish CAS), register in db.py
- [ ] T003 services `services/local_skills.py`: sync 검증(크기/필드 화이트리스트)·정규화·skill_md 제외, op payload 검증(`_safe_join` 규칙 서버측 사전검증)

## Phase 3 US1 Sync
- [ ] T004 [US1] `connector/skill_inventory.py`: port scan_source/scan_skill_dir/frontmatter 파싱(hash throttle) — skill_md 원문 제외
- [ ] T005 [US1] `connector/skill_ops.py` 골격: pending 폴링→result 보고 루프(실행기는 US3)
- [ ] T006 [US1] local_agent_collector에 sync+ops 루프 탑재(기존 _maybe_poll_skill_actions 패턴), env `AGENTCENTER_SKILL_DIRS`
- [ ] T007 [US1] router `api/routers/local_skills.py`: POST self/skills/sync + GET self/skill-ops/pending + POST result + register app.py
- [ ] T008 [P] [US1] tests: sync 계약·stale 정리·ops claim/result·인증

## Phase 4 US2 UI
- [ ] T009 [P] [US2] web `features/skills/`: topics.ts 이식(주제 키워드 분류), model.ts(필터/분류 헬퍼)
- [ ] T010 [US2] skillsApi 확장: GET /api/v1/skills + ops 생성 호출
- [ ] T011 [US2] SkillManager 페이지 재구성: 목록 테이블(소스/주제 뱃지/enabled) + 검색/필터
- [ ] T012 [US2] barchart.tsx 이식: 주제별 스킬 수 차트
- [ ] T013 [US2] graph3d.tsx 이식: three.js dep 추가(`npm i three@^0.187 @types/three`), 주제 클러스터 3D
- [ ] T014 [US2] i18n ko/en 키 추가 + vitest

## Phase 5 US3 Ops
- [ ] T015 [US3] `connector/skill_ops.py` 실행기: set_enabled/read_file/write_file/install_git/upload/uninstall — `_safe_join`/`_child_dir`/`_valid_skill_name` 그대로
- [ ] T016 [US3] 서버 op 생성 엔드포인트: POST /api/v1/skills/ops(권한 분리: read계열 viewer, write계열 operator+), op 상태 조회
- [ ] T017 [US3] UI ops: 토글 버튼, SKILL.md 뷰어, 파일 에디터, 설치/업로드 다이얼로그, ops_pending 폴링
- [ ] T018 [P] [US3] tests: op 실행·경로탈출 차단·result 보고

## Phase 6 Polish
- [ ] T019 docs v1.0.2 API/기능/배포 반영
- [ ] T020 전체 검증(pytest/ruff/mypy/tsc/vitest) + 적대적 리뷰 + 커밋·푸시
