# Feature Specification: Rust 대화 턴 수집

**Branch**: `rust-conv-collection` | **Date**: 2026-12-14 | **Status**: 구현 기준 확정

## 문제

v2 Rust 수집기는 관측 이벤트만 보내고 대화 턴을 보내지 않아 운영 DB의 conversation turns가 0이다. Python 레퍼런스(`connector/conversation_extract.py`, `conversation_sync.py`)는 claude/codex/antigravity만 지원한다. Rust 수집기는 서버 `POST /api/v1/conversations/turns` 계약을 지키면서 claude-code, codex, antigravity, devin, opencode, omp를 하나의 정규화 모델로 수집해야 한다.

## 범위

- 로컬 세션 원본에서 사용자 요청, 진행 안내문(commentary), 최종 답변만 추출한다.
- 도구 실행 결과, reasoning/thinking, 시스템 프롬프트·주입은 수집하지 않는다.
- 비밀값과 개인 홈 경로는 서버 전송 전에 로컬에서 마스킹한다.
- 턴 변경분만 업로드하고, 세션별 실패 백오프와 멱등 키를 유지한다.
- 마지막 턴은 종료 신호 또는 정착 시간 전까지 `in_progress`로 먼저 보내고 확정 후 같은 키로 덮어쓴다.
- 알 수 없는 새 도구는 discovery/파서/identity 매핑을 추가하면 붙는 구조로 둔다.

## 비범위

- 요약·임베딩·검색 인덱스 생성(서버 책임).
- 도구 실행 결과 원문 수집.
- 서버 API 변경.
- 대화 본문의 로컬 영속 저장. state에는 해시·오프셋·커서만 둔다.

## 요구사항

| ID | 요구사항 | 수용 기준 |
|---|---|---|
| FR-1 | 서버 envelope/turn 계약 준수 | `client_name/provider_family/surface/session_id/title/turns`와 turn 필드가 서버 검증을 통과한다. unknown 필드는 보내지 않는다. |
| FR-2 | 도구 6종 추출 | claude/codex/antigravity/devin/opencode/omp의 골든 fixture 테스트가 통과한다. |
| FR-3 | 상태 기반 증분 | JSONL은 byte offset과 라인 위치, opencode는 세션 `time_updated` 커서, devin/전체 JSON은 mtime+size 지문을 사용한다. 재시작 후 내용 미저장 원칙 때문에 첫 스캔은 원본을 재구성한다. |
| FR-4 | 업로드 멱등 | 청크 내용 기반 `conv-<sha256>` 키를 재시도까지 동일하게 사용한다. 서버 `internal_error`만 재시도하고 다른 rejection은 같은 내용을 재전송하지 않는다. |
| FR-5 | 정착 모델 | 종료 신호가 없는 마지막 턴은 `in_progress`로 보내고, 90초 정착 또는 종료 신호 후 원래 상태로 갱신한다. 이미 원래 상태로 보낸 턴은 되돌리지 않는다. |
| FR-6 | 상한 | 한 요청 50턴/900KB 이하. user/commentary/final 각각 서버 기본 100,000자를 넘기지 않게 자른다. title은 200자로 자른다. |
| FR-7 | 프라이버시 | secret/token/비밀번호 형태와 홈 경로를 전송 전 마스킹한다. 로그와 state에 본문을 남기지 않는다. |
| FR-8 | 설정 | 대화 업로드는 기본 ON. `AGENTCENTER_CONV_UPLOAD=0|false|no|off`로 끈다. 제외 도구/경로·주기·정착·배치 상한은 Python과 같은 env를 지원한다. |
| FR-9 | 소스 게이트 | observability 소스가 꺼진 도구의 대화는 수집하지 않는다. opencode/omp는 `local_agent` 게이트를 따른다. |

## 사용자 결정

- Python 레퍼런스는 opt-in이지만 Rust는 기본 ON + env opt-out으로 한다. 이유: v2 수집기는 설치 시 대화 수집을 포함한 제품 기본 동작으로 전환해야 운영 DB가 비지 않는다. 본문이 PC를 떠나는 사실은 crate 문서와 최종 보고에 명시한다.
- macOS `/Users/<name>` 경로도 홈 경로로 마스킹한다. Python은 Windows/Linux만 마스킹하지만 Rust는 macOS를 1차 지원하므로 프라이버시상 더 강한 방어를 선택한다.
- devin transcript는 통째 JSON 문서라 byte-offset 증분 읽기가 불가능하다. mtime+size 변경 시에만 읽고, 턴 업로드는 해시 변경분만 한다.

## 위험

| 위험 | 완화 |
|---|---|
| 대화 본문 유출 | 로컬 마스킹, 서버 재마스킹, 로그/state 본문 금지, 전송 필드 최소화 |
| 초기 백필 트래픽 급증 | 50턴/900KB 청크, 변경 없는 턴 제외, 세션별 백오프 |
| 재시작 후 중복 전송 | content hash와 서버 upsert/unchanged 응답으로 흡수. 멱등 키는 재시도 내 동일 |
| 포맷 drift | 파서는 unknown 필드 무시, 역호환 fixture, 추출 실패를 세션 단위로 격리 |
