"""Agent runtime — spec 012.

에이전트 정의·tool registry·tool-calling loop·run 생명주기를 담당한다.
LLM 경계는 llm/provider.py의 AgentProvider 프로토콜, 관측은
store/observability의 runs/events 파이프라인을 재사용한다."""
