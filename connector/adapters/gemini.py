"""Gemini/Antigravity CLI·Desktop 관제 어댑터 — 정규화 봉투.

도구 표(``connector/source_registry.py``)의 정의에서 생성한다. 봉투 변환
(kind→type 매핑, 상태 화이트리스트, usage 키 필터, source_sequence/epoch,
project_id)은 ``DevinAdapter``와 같은 계약이며, 도구별 차이는 표의
``client_name``·허용 ``client_name`` 목록뿐이다.

상태: UNVERIFIED — 공식 monitoring 문서와의 필드 대조는 별도 검수 대상이다
(19 §5.1). 확인되지 않은 필드는 null/unknown으로 둔다.
"""

from __future__ import annotations

from connector.source_registry import TOOL_SPECS, adapter_class

GeminiAdapter = adapter_class(TOOL_SPECS["gemini"])
