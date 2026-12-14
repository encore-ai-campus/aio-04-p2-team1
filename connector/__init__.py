"""connector 패키지 — agentcenter 로컬 커넥터(에이전트) 참조 구현.

서버(src/agentcenter)와 별개 배포 단위다 — 이 패키지는 관제 이벤트를
수집해 POST /api/v1/events/batch·/heartbeats로 보내는 커넥터 측 코드의
홈이다. 서버 wheel에는 포함되지 않는다(hatch packages=src/agentcenter).
"""
