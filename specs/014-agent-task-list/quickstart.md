# Quickstart: 작업 목록 수집·표시 검증 가이드

## 전제

- agentcenter 서버가 로컬에서 기동 가능 (`src/agentcenter`)
- Rust 수집기 빌드 가능 (`v2/collector`)
- 머신에 omp가 설치돼 있고 세션을 하나 이상 실행 가능

## 시나리오 1 — omp end-to-end (P1 핵심)

1. **픽스처 생성**: 임시 디렉터리에서 `omp` 세션을 열고 todo 목록을 만들게 한다
   (예: "3단계 리팩터링 계획을 todo로 잡아줘" 후 일부 작업 완료 처리)
2. 수집기를 해당 머신에서 실행 — 스캔 주기 내 `task_snapshot` 이벤트가 발행되는지 확인
   - 수집기 로그/상태에서 fingerprint 변경 시에만 발행됨을 확인
   - 아무 변화 없이 두 번째 스캔이 지나도 재발행되지 않음을 확인 (SC-005)
3. 서버 확인:
   - `GET /api/v1/runs/{run_id}/tasks` → `collection_state: collected`, phases 내용이
     omp HUD 표시와 제목·상태·phase 구성 100% 일치 (SC-002)
4. 웹 확인: Run 상세에 phase별 체크리스트가 표시되고, 완료/진행/대기가 시각 구분된다
5. omp에서 작업 하나를 완료 처리 → 2 수집 주기 내 화면 반영 (SC-001)

## 시나리오 2 — 부재의 정직한 표시 (constitution III)

1. todo를 전혀 쓰지 않은 omp 세션 실행
2. Run 상세에 빈 체크리스트나 0/0이 아니라 "수집된 작업 목록 없음"이 표시됨 (SC-003)
3. Run 목록에서 해당 Run에 진행 수치가 표시되지 않음

## 시나리오 3 — 비워짐과 종료 보존

1. todo 있는 세션에서 목록을 통째로 비움 → 화면이 "목록 비워짐" 상태로 갱신
   (미수집과 구분되는 표시)
2. todo 있는 세션 종료 → 종료 직전 최종 상태가 보존 표시됨 (종료 전이 시각 이전의
   occurred_at을 가진 스냅샷은 정당하게 반영됨)
3. 종료 후 세션을 resume해 새 작업을 이어가는 경우, 그것은 새 활동이며
   새 스냅샷이 정상 반영됨 — "되돌지 않음"이 아니라 최신 활성 상태를 따름

## 시나리오 4 — 분기 정확성 (SC-004)

1. omp 세션에서 todo 작성 후 rewind/fork로 과거 시점으로 되돌아가 다른 목록 작성
2. 화면에는 버려진 분기가 아니라 새 활성 분기의 목록만 표시

## 시나리오 5 — opencode (P3)

1. opencode 세션에서 todo 작성
2. 동일 Run 상세에 opencode의 목록이 같은 정규 모델로 표시

## 검증 명령 참고

- Rust: `cargo test -p ac-sources` — omp 추출기의 동치 테스트는 실데이터 픽스처
  (검증에 사용된 실제 세션 JSONL의 구조를 따라 만든 합성 픽스처) 기반
- 백엔드: `pytest tests/unit -k task` / `tests/integration -k task`
- 웹: `vitest run` — TaskList 컴포넌트 렌더 테스트
