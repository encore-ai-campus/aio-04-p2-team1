"""LLM-as-judge 오프라인 평가 — RAGAS식 골드셋 + 채점 러너.

운영 경로(radar verify_summary)가 아닌 평가 전용 계층 — 프로덕션
분류를 바꾸지 않고 모델/프롬프트 변경의 품질 회귀를 측정한다.

계약:
- judge 호출은 AnalysisProvider.complete(system,user,schema) 경계만
  사용 — 실제 provider든 FakeProvider든 동일 계약.
- 점수는 [0,1] 연속값 — 임계 판정은 호출부가 한다(평가 리포트는
  mean·분포를 보여주고 pass/fail을 강제하지 않는다).
- judge 실패는 해당 케이스를 error로 기록하고 집계에서 제외한다 —
  조용한 0점 처리로 품질을 과소평가하지 않는다.
"""
