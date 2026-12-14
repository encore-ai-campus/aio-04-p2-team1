"""phosphor-hud → agentcenter connector 이식 패키지 (spec 011).

로컬 머신의 AI 코딩 도구 자격증명·로그·CLI를 읽어 쿼터 스냅샷을 만들고
서버에 집계 숫자만 보고한다(토큰·자격증명 원문은 서버로 보내지 않는다).

구성: models/catalog/http/shell/keychain/authrefresh/sources/native/collector
(커넥터 코어) + _core/logscanner/pricing/accounts/devstats/extra_sources/registry
(데이터 수집). 원본: /Users/sec/Documents/python-projects/phosphor-hud
"""
