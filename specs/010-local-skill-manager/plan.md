# Plan — spec 010 로컬 스킬 매니저

## 아키텍처

```
개인PC 수집기 (local_agent_collector 또는 pc_collector)
  ├─ SkillInventoryScanner  — 디렉터리 스캔→sync payload (해시 스로틀)
  └─ SkillOpsRunner         — ops/pending 폴링→FS 실행→result 보고
        │ POST /connectors/self/skills/sync
        │ GET  /connectors/self/skill-ops/pending
        │ POST /connectors/self/skill-ops/{id}/result
        ▼
agentcenter server
  ├─ store/skill_inventory.py — skill_sources/skills/skill_ops 테이블
  ├─ api/routers/local_skills.py — sync + ops 큐 + GET /api/v1/skills + op 생성
  └─ services/local_skills.py — 스캔 검증·정규화·stale 정리
        ▼
web SkillManager 페이지 — 목록/차트/3D 그래프/ops UI
```

## 데이터 모델

- `skill_sources` (org_id, machine_id, connector_id, source_id, path, reachable, synced_at)
- `skills` (id, org_id, machine_id, source_id, name, relpath, enabled, description,
  version, allowed_tools_json, frontmatter_json, file_count, size_bytes, mtime,
  has_skill_md, parse_error, synced_at) — UNIQUE(org,machine,source,name)
- `skill_ops` (id, org_id, machine_id, op, payload_json, status queued/running/done/failed,
  result_json, error, created_by, created_at, claimed_at, finished_at)

sync는 (machine,source_id) 단위 — payload의 skills 목록으로 해당 소스 행을
교체하고 목록에 없는 기존 행은 삭제(stale 정리). skill_md 원문은 저장하지
않는다(200KB×수백 스킬 = DB 비대 — description/frontmatter만).

## 이식 소스 (workmateboard → agentcenter)

| jobMate | agentcenter |
|---|---|
| `skill_bridge.py` 스캔부 | `connector/skill_inventory.py` (stdlib only) |
| `skill_bridge.py` ops부 | `connector/skill_ops.py` — `_safe_join`/`_child_dir`/`_valid_skill_name` 그대로 |
| `routers/skills.py` sync/ops | `api/routers/local_skills.py` — connector Bearer 인증 재사용 |
| store skills/ops | `store/skill_inventory.py` mixin + schema 양방언 + migration |
| `v2/features/skills/*` | `web/src/features/skills/` 확장 — topics.ts/graph3d.tsx/barchart 이식, three.js dep 추가 |

## 계약 (contracts/local-skills.md)

- sync body: `{sources:[{id,path,reachable,skills:[{name,relpath,enabled,description,
  version,allowed_tools,frontmatter,file_count,size_bytes,mtime,has_skill_md,parse_error}]}]}`
  ≤1MB, source ≤16, skills/source ≤2000.
- ops pending: `{ops:[{id,op,payload}]}` — connector_id로 필터.
- GET /api/v1/skills: `{sources:[...], items:[...], ops_pending:n}` — 세션 인증,
  org 스코프, q/source/enabled 필터.
- op 생성: POST /api/v1/skills/ops {op,payload{source_id,name,...}} → op id.
  operator+ (write) — set_enabled/read_file은 viewer도 가능하게 read/write 분리.

## 검증

- pytest: sync 왕복·stale 정리·ops CAS·경로 검증·인증 경계
- vitest: topics 분류·model 헬퍼
- 수동: 로컬 수집기로 sync 1회 → UI 목록/3D 확인
