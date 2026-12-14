"""의미 유사(semantic_similar) 권고 레이어 — advisory 전용 (UT-007, SC-003).

계약:
- 유사도 점수는 **권고**다 — 이 모듈은 삭제·적용·승인 어떤 부수효과도
  호출하지 않는다(순수 판정 dict 반환). 호출부는 결과를 conflicts 행에
  kind='semantic_similar', review_status='advisory'로만 기록한다.
- 규칙 1차 점수(결정적) + 선택적 LLM 보조 힌트. LLM 출력은 점수를
  대체하지 않고 reasons에 참고 메모로만 병기한다 — 분석 모델 응답은
  결정적 정책 검증의 대체 증거가 아니다(12_test_guide §3).
- provider가 없으면(기본) 규칙 점수만 반환한다 — LLM 의존 없이도
  동일 fixture에 동일 점수를 보장한다.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from .conflict_rules import asset_display_name, manifest_of

logger = logging.getLogger("agentcenter.services.similarity")

# 이 점수 이상이면 semantic_similar 권고를 생성한다 — 임계값은 규칙
# 버전(CONFLICT_RULE_VERSION)과 함께 추적한다(spec NEEDS CLARIFICATION:
# 판정 기준 미정 → rule_version으로 고정, 구현 결정 기록).
SIMILARITY_THRESHOLD = 0.6


def _tokens(text: str) -> set[str]:
    """이름·설명 토큰화 — 소문자 알파뉴메릭 토큰 집합(Jaccard용)."""
    out: set[str] = set()
    for part in text.replace("/", " ").replace("-", " ").replace("_", " ").split():
        token = "".join(ch for ch in part.lower() if ch.isalnum())
        if len(token) >= 2:
            out.add(token)
    return out


def embedding_text(version: dict[str, Any], asset: dict[str, Any] | None) -> str:
    """임베딩 입력 텍스트 — 이름 + manifest의 summary/description/purpose.

    similarity_profile의 토큰 입력과 동일한 필드로 맞춰 임베딩·Jaccard가
    같은 의미 범위를 커버하게 한다."""
    lm = manifest_of(version or {})
    la = asset or {}
    lname = str(la.get("name") or "").strip()
    ltext = " ".join(str(lm.get(key) or "") for key in ("summary", "description", "purpose"))
    return " ".join(part for part in (lname, ltext) if part).strip()


def _embedding_payload(raw: Any) -> tuple[str, Any]:
    """embedding 컬럼 원문 → (model, vector_data).

    저장 형식은 {"model": str, "vector": [...]} — model이 없는 구형
    평문 배열도 허용해 vector_data에 그대로 둔다(모델 식별 불가)."""
    if not raw:
        return "", None
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return "", None
    if isinstance(data, dict):
        return str(data.get("model") or ""), data.get("vector")
    return "", data


def parse_embedding(raw: Any) -> list[float] | None:
    """asset_versions.embedding(JSON 문자열) → float 벡터. 무효면 None."""
    _model, data = _embedding_payload(raw)
    if not isinstance(data, list) or not data:
        return None
    try:
        vec = [float(x) for x in data]
    except (TypeError, ValueError):
        return None
    return vec or None


def embedding_model_of(raw: Any) -> str:
    """저장된 임베딩의 모델 식별자 — 없거나 파싱 불가면 ''.

    임베딩 모델이 바뀌면 벡터 공간이 달라지므로 호출부는 모델 불일치
    캐시를 재생성해야 한다(서로 다른 공간의 코사인은 무의미한 값)."""
    model, _data = _embedding_payload(raw)
    return model


def cosine_similarity(a: list[float], b: list[float]) -> float | None:
    """코사인 유사도 [-1,1] — 차원 불일치·영벡터는 None."""
    if not a or not b or len(a) != len(b):
        return None
    dot = na = nb = 0.0
    for x, y in zip(a, b, strict=True):
        dot += x * y
        na += x * x
        nb += y * y
    if na == 0.0 or nb == 0.0:
        return None
    return dot / ((na**0.5) * (nb**0.5))


def similarity_profile(
    version: dict[str, Any], asset: dict[str, Any] | None
) -> dict[str, Any]:
    """유사도 입력의 사전 계산 프로파일 — 쌍 반복 비교 시 버전당 1회.

    conflict-check가 후보 버전 수만큼만 프로파일을 만들고 쌍별 점수는
    score_profiles가 조합한다 — manifest JSON 재파싱·토큰화가 쌍마다
    반복되지 않는다. 반환 키는 score_profiles의 입력 계약이다."""
    lv = version or {}
    la = asset or {}
    lm = manifest_of(lv)
    lname = str(la.get("name") or "").strip().lower()
    ltext = " ".join(str(lm.get(key) or "") for key in ("summary", "description", "purpose"))
    return {
        "name": lname,
        "asset_type": str(la.get("asset_type") or "").strip().lower(),
        "provider": str(la.get("provider") or "").strip().lower(),
        "license": str(la.get("license") or "").strip(),
        "upstream_id": str(la.get("upstream_id") or "").strip().lower(),
        "tokens": _tokens(lname + " " + ltext),
        "embedding": parse_embedding(lv.get("embedding")),
        "embedding_model": embedding_model_of(lv.get("embedding")),
        "display_name": asset_display_name(lv, la),
    }


def score_profiles(
    left: dict[str, Any], right: dict[str, Any]
) -> tuple[float, list[str]]:
    """사전 계산 프로파일 쌍의 규칙 점수 — rule_similarity_score와 동일.

    left/right는 similarity_profile() 반환값이다. 점수 구성·근거 문자열은
    rule_similarity_score의 계약을 그대로 유지한다."""
    reasons: list[str] = []
    score = 0.0

    if left["name"] and left["name"] == right["name"]:
        score += 0.40
        reasons.append("same_name")

    if left["asset_type"] and left["asset_type"] == right["asset_type"]:
        score += 0.15
        reasons.append("same_asset_type")

    if left["provider"] and left["provider"] == right["provider"]:
        score += 0.10
        reasons.append("same_provider")

    if left["license"] and left["license"] == right["license"]:
        score += 0.05
        reasons.append("same_license")

    lup = left["upstream_id"]
    rup = right["upstream_id"]
    if lup and rup and (lup == rup or lup.startswith(rup) or rup.startswith(lup)):
        score += 0.10
        reasons.append("same_upstream")

    # 의미 유사도 — 양쪽 임베딩이 있으면 코사인(0~1로 클램프), 없으면
    # 기존 토큰 Jaccard 폴백. 같은 0.20 가중치를 공유해 임계값 계약을
    # 유지한다 — 임베딩은 더 정확한 같은 신호의 교체다.
    le, re_ = left.get("embedding"), right.get("embedding")
    # 모델이 기록된 임베딩끼리만 코사인 — 한쪽이라도 모델이 다르면(또는
    # 기록이 없으면) 벡터 공간이 다를 수 있어 Jaccard로 내린다.
    if (
        le
        and re_
        and left.get("embedding_model") == right.get("embedding_model")
        and left.get("embedding_model") != ""
    ):
        cos = cosine_similarity(le, re_)
        if cos is not None:
            score += 0.20 * max(0.0, cos)
            if cos >= 0.75:
                reasons.append("semantic_embedding")
            return min(score, 1.0), reasons
    lt, rt = left["tokens"], right["tokens"]
    if lt and rt:
        jaccard = len(lt & rt) / len(lt | rt)
        score += 0.20 * jaccard
        if jaccard >= 0.5:
            reasons.append("token_overlap")

    return min(score, 1.0), reasons


def rule_similarity_score(left: dict[str, Any], right: dict[str, Any]) -> tuple[float, list[str]]:
    """결정적 규칙 유사도 — [0,1] 점수 + 근거 목록.

    left/right는 {"version": asset_versions 행, "asset": assets 행|None}
    형태의 뷰 dict다(서비스가 조립). 점수는 similarity_profile +
    score_profiles의 합성 — 프로파일을 미리 만든 호출부는 두 함수를
    직접 조합해 같은 결과를 얻는다(점수 계약 단일 출처)."""
    return score_profiles(
        similarity_profile(left.get("version") or {}, left.get("asset")),
        similarity_profile(right.get("version") or {}, right.get("asset")),
    )


def assess_similarity(
    left: dict[str, Any],
    right: dict[str, Any],
    *,
    provider: Any = None,
) -> dict[str, Any]:
    """두 자산의 의미 유사 권고 — {score, threshold, advisory, reasons}.

    advisory는 score>=SIMILARITY_THRESHOLD일 때만 True — 호출부는
    advisory=True여도 kind='semantic_similar'·review_status='advisory'로만
    기록하고 삭제·적용 경로를 만들지 않는다(UT-007, SC-003).

    provider(선택): complete(system,user) → str|dict 형태의 LLM 보조.
    제공되면 규칙 점수를 바꾸지 않고 llm_hint를 reasons에 추가한다 —
    LLM 실패·이상 출력은 점수에 영향 없이 무시한다(보조 레이어)."""
    score, reasons = rule_similarity_score(left, right)
    if provider is not None:
        try:
            lname = asset_display_name(left.get("version") or {}, left.get("asset"))
            rname = asset_display_name(right.get("version") or {}, right.get("asset"))
            output = provider.complete(
                system=(
                    "You are an advisory similarity hint for asset dedup review. "
                    'Reply with a short JSON object {"similar": bool, "note": str}. '
                    "This is advisory only — it never triggers deletion or merge."
                ),
                user=(
                    f"Asset A: {lname}\nAsset B: {rname}\n"
                    "Are these two assets likely duplicates or variants of the same tool?"
                ),
            )
            text = output if isinstance(output, str) else str(output)
            reasons.append(f"llm_hint:{text[:200]}")
        except Exception:
            logger.debug("similarity llm hint failed", exc_info=True)
    return advisory_result(score, reasons)


def advisory_result(score: float, reasons: list[str]) -> dict[str, Any]:
    """규칙 점수 → assess_similarity와 동일한 반환 형태.

    advisory 판정은 반올림 전 점수로 한다 — score 표기(round 4)와
    advisory 경계가 어긋나지 않게 assess_similarity와 같은 규칙을
    단일 함수로 공유한다."""
    return {
        "score": round(score, 4),
        "threshold": SIMILARITY_THRESHOLD,
        "advisory": score >= SIMILARITY_THRESHOLD,
        "reasons": reasons,
    }
