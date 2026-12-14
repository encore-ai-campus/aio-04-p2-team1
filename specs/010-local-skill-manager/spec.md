# Spec 010 — 로컬 스킬 매니저 (workmateboard 이식)

## 배경

jobMate(workmateboard)의 skill manager를 agentcenter로 이식한다.
agentcenter에는 현재 ① SkillRadar(GitHub repo 레이더 + install/delete/scan 액션 큐)와
② skills 카탈로그(assets API 기반 SkillManager 페이지, 로컬 설치 스킬과 무관)가 있다.
이 스펙은 **로컬 PC에 실제 설치된 스킬의 인벤토리 수집 + 관리 UI**를 추가한다.

## 목표

개인 PC의 스킬 디렉터리(`~/.agents/skills`, `~/.claude/skills`, `~/.codex/skills`,
`~/.config/devin/skills`, `<cwd>/.devin/skills`, `AGENTCENTER_SKILL_DIRS` env)를
수집기가 스캔해 서버에 동기화하고, 관제센터에서 목록/주제별 차트/3D 그래프로
조회·관리할 수 있게 한다.

## 유저 스토리

### US1 (P1) 로컬 스킬 인벤토리 동기화
- 수집기가 스킬 디렉터리를 스캔(SKILL.md frontmatter 파싱, enabled=`.disabled/` 규약)해
  `POST /connectors/self/skills/sync`로 인벤토리를 push한다.
- 변경 없으면 sync POST를 건너뛴다(스캔 해시 스로틀).
- 서버는 머신×소스별 최신 인벤토리를 저장하고 stale 행을 정리한다.

### US2 (P1) 스킬 목록 + 주제 분류 화면
- `GET /api/v1/skills` — 조직 전체 로컬 스킬 목록(q/source/enabled/user_id/email 필터,
  소스별 요약, ops_pending). user_id/email은 현재 조직 active 사용자로 해석해
  `machines.owner_user_id`가 일치하는 머신의 스킬·소스·op만 반환한다(소유자 없는 머신 제외).
- web SkillManager 페이지를 "로컬 스킬" 중심으로 재구성: 목록 테이블 +
  주제별 막대 차트 + **3D 그래프**(three.js — 주제 클러스터×소스 색×활성 밝기,
  드래그 회전/휠 줌/클릭 상세).

### US3 (P2) 스킬 관리 ops (토글/읽기/쓰기/설치/삭제)
- jobMate ops 모델 이식: 서버가 op를 큐잉 → 수집기가 폴링해 호스트 FS에 실행 →
  result 보고. op 종류: `set_enabled`(`.disabled/` 이동), `read_file`,
  `write_file`, `install_git`, `upload`, `uninstall`(`.trash/` 이동).
- 쓰기 op는 경로 검증(`_safe_join` — `..`/절대경로/심링크 이탈 차단) 필수.
- UI: 토글 버튼, 파일 뷰어/에디터, 설치/업로드 다이얼로그.

## 기존 기능과의 관계

- SkillRadar install/delete/scan(repo 단위)과 **공존** — 이 스펙은 "로컬에
  설치된 스킬 디렉터리" 관리다. install_git op는 radar 액션과 결과적으로
  같은 디렉터리에 쓰지만 경로 규약이 같으므로 충돌 없음.
- pc_collector(US4)가 생겼으므로 skill sync/ops는 **pc_collector의
  local_agent 소스 또는 전용 스레드**로 탑재 가능 — 1차는
  local_agent_collector에 탑재(기존 SkillActionRunner와 동일 패턴).

## 비기능 요구사항

- 수집기: stdlib only, 토큰 로깅 금지, 스캔 상한(SKILL.md 200KB,
  파일 수/크기 상한), ops payload 크기 상한.
- 서버: connector Bearer 전용 sync/ops 엔드포인트, op payload 검증,
  조직 격리, 감사 로그.
- web: three.js 의존성 추가(기존 번들에 없는 신규 dep — 버전 고정).

## 결정 사항 (사용자 확인 완료)

- workmateboard skill manager 기능 전체 이식 (목록+차트+3D+ops)
- 스캔 디렉터리 규약: `.disabled/`=비활성, `.trash/`=삭제 보관 (jobMate 동일)
- 분류: 클라이언트 사이드 주제 키워드 분류(topics.ts 이식) — 서버는 원본만 저장
