# 복원 리허설 실측 기록 (T027)

**작성일**: 2026-12-02 | **상태**: 부분 실측 — 전용 PostgreSQL·격리 네트워크 리허설은 미실행

## 실측 결과

| 항목 | 값 | 비고 |
|---|---|---|
| 리허설 환경 | SQLite 파일 복제 + tmp_path 격리 | `tests/integration/test_it023_restore.py` |
| backup A 생성 소요 | ~수십 ms (테스트 DB, artifact 1건) | 프로덕션 규모 아님 |
| 복원+검증+epoch+무효화 소요 | ~수백 ms (동일 테스트 내) | 프로덕션 규모 아님 |
| 외부 쓰기 재생 차단 | ✅ 409 recovery_epoch_mismatch ×3 (authorize-write·results·claim) | IT-023 로직 검증 |
| 삭제표식 재적용 | ✅ artifact_refs.deleted_at 설정 확인 | 최신 마커(백업 이후) 적용 |
| 승인 무효화 | ✅ pending→invalidated, approved→voided 감사 | 원본 기록 보존 |

## RTO/RPO 실측 판정

- **RTO 4시간·RPO 24시간은 초기 가정** — 위 실측은 테스트 규모이며
  달성 실적이 아니다(15 §2). 프로덕션 규모·전용 PostgreSQL 환경에서의
  리허설은 별도 승인 후 수행하고 실측을 이 문서에 추가한다.
- 전용 테스트 PostgreSQL + 격리 artifact + 네트워크 차단 환경이
  준비되지 않아 **미실행**으로 기록한다 — 성공으로 집계하지 않는다.

## 리허설 데이터 폐기

- 테스트는 tmp_path에 생성되며 pytest 종료 후 폐기된다.
- 운영 리허설 시에는 15 §6-9에 따라 리허설 DB·artifact·키를 폐기하고
  폐기 기록을 감사 로그에 남긴다.
