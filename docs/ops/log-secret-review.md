# 로그·비밀 최종 검수 (T050)

**검수일**: 2026-12-02 | **범위**: spec 006 변경분 + 기존 코드 경로
**근거**: 로그 절대 원칙, 17 §8, UT-030/IT-021/UI-018

## 1. 필수 로그 존재 확인

| 로그 유형 | 위치 | 상태 |
|---|---|---|
| 접근 로그(IP/메서드/경로/상태/크기/시간/UA/request_id) | api 미들웨어(`access ... rid=`) | ✅ 존재 |
| 에러 로그(예외+스택+요청ID) | api 예외 핸들러 | ✅ 존재 |
| 앱 로그(비즈니스·외부 호출) | services/ | ✅ 존재 |
| 인증 로그(로그인 성공/실패) | api 인증 경로 | ✅ 존재 |
| 감사 로그(누가·언제·무엇) | audit_logs 테이블(append-only) | ✅ 존재 |
| 배포·변경 이력 | deploy.sh + audit_logs 배포 기록 계약(T010) | ✅ 경로 존재 |
| 배치·백업 결과(성공/실패·소요시간) | ops/backup.py manifest+감사, ops/migrate.py 로그 | ✅ 존재 |
| 보안 이벤트 | rate limit·차단 감사 | ✅ 존재(기존 경로) |

## 2. 비밀값 부재 확인

| 항목 | 확인 방법 | 결과 |
|---|---|---|
| 토큰·비밀번호·API 키 원문 로그 | grep src/ + secrets.py 경로 검토 | ✅ 미검출 — `_FILE` 참조만, 원문 env 내부 |
| pg_dump stderr 비밀 | `_mask_pg_stderr` 마스킹 | ✅ 존재 |
| SecretFileError 메시지 | 경로만 포함, 값 미포함 | ✅ |
| compose env·argv 비밀 | compose.yml `secrets:` 마운트만 | ✅ |
| canary 비밀 감사 로그 | test_audit_trail.py 검증 | ✅ 테스트 통과 |
| 개인 절대 경로·대화 원문 | 수집 경로 검토 + 요청 금지 양식 | ✅ 정책 문서화 |

## 3. 잔여 위험·후속

- worker daemon 로그 레벨·포맷은 api와 동일 로거 사용 — 별도 검수 여지.
- audit chain hash(연속 무결성)는 jobMate에 있으나 미이식 — jobmate-reference.md 후속 항목.
- backup_runs 전용 테이블 미구현 — manifest 파일+감사 로그로 대체, 후속 과제.

## 판정

**통과** — 필수 로그 경로 존재, 비밀값 원문 로그·커밋 미검출.
잔여 항목은 후속 과제로 문서화됨.
