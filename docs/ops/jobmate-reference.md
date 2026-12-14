# jobMate(workmateboard) 참조 분석 — spec 006 이식 포인트 (T005)

**목적**: 형제 저장소 `workmateboard/src/jobmate`의 백업/복원·audit chain·
migration·비밀 주입 패턴을 조사해 agentcenter에 이식할 설계 포인트를 정리한다.
코드 복사가 아니라 설계 참조다(작업 지시).

## 조사 대상과 발견

| jobMate 자산 | 위치 | agentcenter 이식 여부 |
|---|---|---|
| 백업 서비스 | `services/backup.py` (`run_backup`, `prune_backups`) | ✅ 부분 이식 — `ops/backup.py`가 백업 집합·manifest·해시 검증을 구현. jobMate의 "보존 정리(prune)"와 "backup_runs 상태 행"은 agentcenter에 아직 없음 → 후속 과제 |
| 백엔드별 덤프 | SQLite `Connection.backup()` / PG `pg_dump -Fc` | ✅ 동일 패턴 이식 (`ops/backup.py:_dump_sqlite/_dump_pg`) |
| 산출물 파일명 규칙 | `<backend>-<UTC>-<hex>.<ext>` + `_BACKUP_NAME_RE` | ⚠️ 미이식 — agentcenter는 `bak-<hex>` 디렉터리+manifest 방식. prune 도입 시 동일한 "생성 패턴과 정확히 일치하는 이름만 삭제" 원칙을 적용할 것 |
| pg_dump 비밀 마스킹 | `_PG_KV_SECRET_RE`, `_PG_URL_CRED_RE` — stderr에서 password 마스킹 | ✅ 이식 — `ops/backup.py:_mask_pg_stderr`가 pg_dump 실패 stderr의 DSN 자격증명을 마스킹 |
| 감사 해시 체인 | `store/audit_chain.py` — `sha256-audit-chain-v1`, prev_hash 연결, GENESIS_HASH | ❌ 미이식 — agentcenter `audit_logs`는 append-only지만 체인 해시 없음. 감사 변조 탐지 요구(17 §8)가 강화되면 이식 검토 |
| migration bookkeeping | `store/migrations.py` — `schema_migrations` 테이블 + 멱등 ALTER | ✅ 이미 동등 구현 존재 (`store/migrations.py` + `schema_migrations`) |
| 비밀 주입 | `config.py` pydantic-settings + `security.py` env 직접 읽기, `repr=False` 필드 | ✅ 패턴 동일 — agentcenter는 여기에 `_FILE` 참조 로더(`ops/secrets.py`)를 추가 |
| 암호화 키 순환 | `security.py` MultiFernet + `AGENTCENTER_ENCRYPTION_KEYS` 다중 키 | ✅ 이미 이식됨 (`security.py:_key_materials`) |
| 복원 검증 | `services/backup.py` 복원 검증 경로 | ✅ `ops/restore.py` + `scripts/verify_backup.py`로 이식(해시·참조 대조) |

## 이식하지 않은 것과 이유

- **audit chain 해시**: jobMate는 단일 사용자 로컬 도구라 위협 모델이 다르다.
  agentcenter는 다중 테넌트 SaaS — 체인 도입은 감사 스키마 변경이 필요해
  별도 spec/작업으로 분리한다(현재 append-only + 접근 제한이 baseline).
- **backup_runs 상태 테이블**: agentcenter는 manifest JSON 파일이 상태
  원천이다. DB 테이블화는 운영 가시성 요구가 확인되면 검토.
- **pg stderr 마스킹 정규식**: 이식 완료(`_mask_pg_stderr`).

## 결론

백업/복원·migration·비밀 주입의 핵심 패턴은 이미 agentcenter에 동등
구현이 있거나 이번 spec에서 이식했다. 남은 gap은 ①audit chain 해시
②backup_runs 상태 행 — 모두 후속 과제로 기록하고 이번 범위에서는
구현하지 않는다.
