"""플랫폼 어댑터 — 각 클라이언트의 공식 수집 경로를 정규화 봉투로 변환.

모든 어댑터는 동일한 출력 계약을 지킨다:
  {id, occurred_at, session_id, run_id, type, source_sequence,
   source_epoch, payload}

- source_epoch: 커넥터 프로세스 세대 UUID — 재시작마다 새 값.
- source_sequence: 프로세스 내 단조 증가 정수.
- payload.client_name: 필수 — 서버가 agent 해석 키로 사용한다.
- 조직·머신·connector 식별자는 절대 넣지 않는다(서버가 credential에서
  도출 — FR-OBS-001).
- 확인되지 않은 필드는 null/unknown으로 둔다 — 추측값을 observed로
  꾸미지 않는다(19 §5.1, FR-OBS-021).
"""
