"""인증 주체(Principal) 모델 — 06_API §1 권한 분리의 단일 표현.

웹 세션 사용자·로컬 커넥터·API 키 세 종류의 호출 주체를 하나의 dataclass로
정규화한다. org_id·machine_id·role 등 권한 관련 필드는 항상 서버 측
검증(멤버십·connectors 행·scope 해석)에서 채우며, 요청 본문의 주장값을
그대로 넣지 않는다(appctx._session_user/_connector_credential 참조).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Principal:
    """요청의 인증 주체 — kind별로 유효 필드가 다르다.

    - kind="session": user_id + org_id + role(멤버십 역할)이 채워진다.
      session_token_hash는 감사·세션 상관관계용 해시(원문 토큰 금지).
    - kind="connector": connector_id + org_id + machine_id가 서버 측
      connectors 행에서 도출된다. role은 비어 있다 — 커넥터는 멤버십
      역할이 아니라 자격증명 결합 범위만 가진다.
    - kind="api_key": env 머신 키 등 조직 소유자가 없는 보조 주체.
      role="operator"로 취급해 단일 테넌트 로컬 개발 경로를 연다.
    """

    kind: str  # "session" | "connector" | "api_key"
    org_id: str = ""
    user_id: str = ""
    role: str = ""  # session: membership role; api_key: "operator"; connector: ""
    connector_id: str = ""
    machine_id: str = ""
    session_token_hash: str = ""
