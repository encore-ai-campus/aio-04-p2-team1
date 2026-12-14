"""구조화된 최종 답(1213-LG19)·관제센터 규칙표(1213-LG20)·검증 LLM 조건(1213-LG21).

모델은 `final_answer` 도구로 본문(자연어)과 주장 목록을 낸다. 코드가 하는 일:
- 본문의 `{r1.totals.total_tokens}` 자리를 도구 결과의 정확한 값으로 채운다(R1).
- 주장을 규칙표(주장 종류 → 허용 필드·조건)로 대조한다.
- 근거 목록(대화: 세션 제목·시각·유사도·인용 / 관제: 조회 범위·기간·도구, 일부 확인 문구)을
  답 끝에 붙인다(R2·R3·R5·R6). 사용자에게는 JSON이 보이지 않는다.
- 검증 LLM이 필요한 답(요약·해석, 여러 부분 질문, 앞 대화 지칭)인지 판정한다.

스킬레이더 규칙표는 담당 팀원이 같은 형식(`RULES`에 항목 추가)으로 채운다.
"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

FINAL_ANSWER_TOOL = "final_answer"
KST = timezone(timedelta(hours=9))

TOPICS = (
    "session_name", "session_count", "run_count", "model", "usage", "change", "time",
    "person", "client", "skill_count", "skill", "partial", "none",
)  # fmt: skip

FINAL_ANSWER_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": FINAL_ANSWER_TOOL,
        "description": (
            "사용자에게 줄 최종 답을 냅니다. 조회가 끝났을 때 한 번만, 다른 도구와 함께 부르지 "
            "않습니다. answer는 사용자에게 보일 자연어 본문이고, 도구 결과의 수치·이름·시각은 "
            "본문에 직접 쓰지 않고 {결과id.항목} 자리로 둡니다(예: {r1.totals.total_tokens}, "
            "{r2.sessions[0].title}). claims에는 본문의 사실마다 종류와 출처를 적습니다. "
            "근거 줄은 쓰지 않습니다 — 서버가 붙입니다."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "answer": {"type": "string", "description": "자연어 본문(자리 표시 포함)"},
                "claims": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "kind": {
                                "type": "string",
                                "enum": ["value", "quote", "summary", "not_found"],
                                "description": (
                                    "value=도구 결과 값, quote=대화 원문 인용, "
                                    "summary=원인·평가·요약, not_found=찾지 못함"
                                ),
                            },
                            "topic": {"type": "string", "enum": list(TOPICS)},
                            "ref": {
                                "type": "string",
                                "description": "value·not_found: 결과id.항목 (예: r1.total)",
                            },
                            "conditions": {
                                "type": "object",
                                "description": (
                                    '이 값이 전제하는 조회 조건(예: {"client": "codex"}). '
                                    "그 조건으로 조회한 결과여야 합니다"
                                ),
                            },
                            "session_id": {"type": "string"},
                            "turn_no": {"type": "integer"},
                            "quote": {"type": "string", "description": "원문 그대로"},
                            "quote_ref": {"type": "string", "description": (
                                "읽기 결과 quote_refs의 서버 인용 참조. session_id·turn_no·quote는 "
                                "서버가 원문에서 채우므로 다시 쓰지 않아도 됩니다."
                            )},
                        },
                        "required": ["kind"],
                    },
                },
            },
            "required": ["answer", "claims"],
        },
    },
}

def final_answer_schema(
    quote_refs: list[str], *, conversation_only: bool = False,
) -> dict[str, Any]:
    """Expose a read-source reference selector instead of raw quotation fields."""
    if not quote_refs:
        return FINAL_ANSWER_SCHEMA
    schema = deepcopy(FINAL_ANSWER_SCHEMA)
    claims = schema["function"]["parameters"]["properties"]["claims"]
    other = claims["items"]
    other["properties"]["kind"]["enum"] = (
        ["value", "summary"] if conversation_only else ["value", "summary", "not_found"]
    )
    for name in ("quote_ref", "session_id", "turn_no", "quote"):
        other["properties"].pop(name, None)
    quote = {
        "type": "object", "additionalProperties": False,
        "properties": {
            "kind": {"type": "string", "enum": ["quote"]},
            "quote_ref": {"type": "string", "enum": quote_refs},
            "evidence_use": {
                "type": "string", "enum": ["mention", "plan", "completion"],
                "description": "원문이 뒷받침하는 것: 언급/계획/실제 완료",
            },
        },
        "required": ["kind", "quote_ref", "evidence_use"],
    }
    claims["items"] = {"oneOf": [quote, other]}
    schema["function"]["description"] += (
        " 대화 내용은 quote_ref 선택으로 인용합니다. 원문 문장·세션·턴은 다시 쓰지 않습니다. "
        "시험 질문 예시는 mention만 뒷받침하며 실제 실행/해결 완료의 증거가 아닙니다."
    )
    if conversation_only:
        schema["function"]["description"] += (
            " 읽은 자료가 있으므로 not_found는 쓰지 않습니다. 예시/계획만 확인됐다면 "
            "quote(mention/plan)와 summary로 그 범위만 설명합니다. 실제 완료가 확인된 항목과 "
            "제안 단계는 분리하고, 완료했다고 쓴 원문이 없는 제안을 진행했다고 바꾸지 않습니다."
        )
    return schema


# ---- 관제센터 규칙표: 주장 종류 → 허용 필드(경로의 [n]은 []로 본다) ----
_TITLE = r"(sessions\[\]\.title|by_session\[\]\.name|session\.title|results\[\]\.session_title|candidate_pool\[\]\.session_title|turns\[\]\.session_title|runs\[\]\.session_title|recent_runs\[\]\.session_title)"  # noqa: E501
RULES: dict[str, str] = {
    "session_name": _TITLE,
    "session_count": r"(total|shown|today\.sessions)",
    "run_count": r"(total|shown|state_counts\.\w+|status_counts\.\w+|stale_count|runs\.\w+|runs_now\.\w+(\.\w+)?)",  # noqa: E501
    "model": r"(runs\[\]\.(model|reasoning_effort)|models\[\]\.\w+|by_model\[\]\.name|usage\.by_model\[\]\.name)",  # noqa: E501
    "usage": r"((totals|today\.usage|usage|previous_totals)\.[\w.]+|by_\w+\[\]\.[\w.]+|records_without_cost|usage\.by_model\[\]\.[\w.]+)",  # noqa: E501
    "change": r"(change\.[\w.]+|previous_totals\.[\w.]+|previous_period\.[\w.]+)",
    "time": r"(period\.\w+|.*(started_at|ended_at|occurred_at|observed_at|created_at|last_activity_at|last_seen_at|first_at))",  # noqa: E501
    "person": r"(.*owner\.\w+|filtered_owner\.\w+|members\[\]\.\w+)",
    "client": r"(.*\.(client|agent|machine)|client|collectors\.\w+)",
    # 스킬레이더·Skill 도구(skill_tools.py) 결과 — 없으면 모델이 Skill 수를 `none`으로 분류해
    # "값이 6라 '없음'이라고 할 수 없습니다"로 매번 거절됐다(2026-12-13 격리 실제 모델 확인).
    "skill_count": r"(total|shown|candidate_count|(radar|catalog)\.items)",
    "skill": (
        r"(name|machine_\w+|source_id|enabled|version|description(_ko)?(_basis)?|relpath"
        r"|license|file_count|size_bytes|found|status|repo|commit_sha|query"
        r"|candidate_classification|inspection\.\w+"
        r"|(items|candidates|blockers)(\[\](\.[\w.\[\]]+)?)?"
        r"|(radar|catalog)\.items(\[\](\.[\w.]+)?)?"
        # 레이더 출처·범위·방식은 assistant_spec이 답변에 밝히도록 요구하는 값이다 —
        # 규칙 재적용 때 빠뜨리면 정상 답이 교정 예산을 태운다(리뷰 M-1).
        # total·shown은 모델이 skill_count 대신 skill로 오분류하는 관측 패턴(리뷰 L-1).
        r"|(radar|catalog)\.(source|search_scope|method|status)"
        r"|semantic_search|scope|basis|note|total|shown"
        r"|(handoff|checks|install)\.[\w.]+)"
    ),
    "partial": r"(total|shown|has_more|candidate_count)",
    "none": r"(total|shown|candidate_count|.*\.total|results|candidate_pool|turns|sessions|runs)",
}
# 원문 문장은 값으로 채우지 않는다 — 대화 내용은 quote 주장으로만(턴 문장으로 세션 이름 답 방지).
_TEXT_FIELD = re.compile(
    r"(user_text|final_answer_text|commentary_text|snippet_\w+|evidence_quote)$"
)

_PLACEHOLDER = re.compile(r"\{(r\d+)\.([A-Za-z0-9_.\[\]-]+)\}")
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")
_SUMMARY_CUES = re.compile(r"그\s|그거|그것|아까|방금|앞에서|위에서|이전|전에 말한|왜 ")
_MULTI_CUES = re.compile(r"(랑|하고|이랑|그리고|및|,|과 |와 ).{2,}")
_TOOL_LABELS = {
    "monitor_sessions": "세션", "monitor_runs": "실행", "monitor_usage": "사용량",
    "monitor_session_detail": "세션 상세", "monitor_overview": "조직 현황",
    "org_members": "구성원", "conversation_list_turns": "대화 목록",
}  # fmt: skip


def parse_final(arguments: Any) -> dict[str, Any] | None:
    """final_answer 인자 정리. 본문이 없으면 None."""
    if not isinstance(arguments, dict):
        return None
    answer = arguments.get("answer")
    if not isinstance(answer, str) or not answer.strip():
        return None
    claims = [c for c in arguments.get("claims") or [] if isinstance(c, dict)]
    return {"answer": answer, "claims": claims}


_KINDS = {"value", "quote", "summary", "not_found"}


def normalize_claims(claims: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """종류(kind)가 비거나 틀린 주장의 종류를 추정한다(1213-LG26).

    재시작 확인에서 종류 없는 주장 4개가 인용 대조·근거 목록·검증 LLM을 모두 피했다. 인용 칸이
    있으면 quote, 출처(ref)가 있으면 value로 보고, 그래도 모르면 그대로 두어 검증 LLM에 맡긴다
    (needs_llm의 unknown_kind)."""
    out = []
    for c in claims:
        if c.get("kind") not in _KINDS:
            c = dict(c)
            if c.get("quote_ref") or (c.get("quote") and c.get("session_id")):
                c["kind"] = "quote"
            elif c.get("ref"):
                c["kind"] = "value"
        out.append(c)
    return out


def claim_paths(claims: list[dict[str, Any]]) -> dict[str, list[str]]:
    """value·not_found 주장의 출처(ref) → 결과 id별 항목 경로(근거 목록용, 1213-LG26)."""
    out: dict[str, list[str]] = {}
    for c in claims:
        if c.get("kind") in {"value", "not_found"} and c.get("ref"):
            rid, _, path = str(c["ref"]).partition(".")
            out.setdefault(rid, []).append(path)
    return out


def result_record(result_id: str, tool: str, args: dict[str, Any], content: str) -> dict[str, Any]:
    try:
        data = json.loads(content)
    except (TypeError, ValueError):
        data = None
    return {"id": result_id, "tool": tool, "args": args, "data": data}


def _resolve(data: Any, path: str) -> tuple[bool, Any]:
    cur = data
    for part in path.split("."):
        m = re.fullmatch(r"([^\[\]]*)((?:\[\d+\])*)", part)
        if not m:
            return False, None
        key, idx = m.group(1), re.findall(r"\[(\d+)\]", m.group(2))
        if key:
            if not isinstance(cur, dict) or key not in cur:
                return False, None
            cur = cur[key]
        for i in idx:
            if not isinstance(cur, list) or int(i) >= len(cur):
                return False, None
            cur = cur[int(i)]
    return True, cur


def _norm_path(path: str) -> str:
    return re.sub(r"\[\d+\]", "[]", path)


def format_value(path: str, value: Any) -> str | None:
    """값 → 사용자 표기. 묶음(목록·사전)은 None."""
    if isinstance(value, bool):
        return "예" if value else "아니오"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        return f"{value:,.2f}"
    if value is None:
        return "없음"
    if isinstance(value, str):
        last = path.rsplit(".", 1)[-1]
        if last.isupper() and len(last) == 3:  # estimated_cost.USD 같은 통화 키
            try:
                amount = float(value)
            except ValueError:
                return value
            return ("$" if last == "USD" else f"{last} ") + f"{amount:,.2f}"
        if _ISO.match(value):
            try:
                dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return value
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.astimezone(KST).strftime("%Y-%m-%d %H:%M")
        return value
    return None


def fill_placeholders(body: str, results: list[dict[str, Any]]) -> tuple[str, list[str], list[str]]:
    """자리 표시를 값으로 채운다. 반환: (채운 본문, 문제 목록, 쓰인 결과 id)."""
    by_id = {r["id"]: r for r in results}
    problems: list[str] = []
    used: list[str] = []

    def repl(m: re.Match[str]) -> str:
        rid, path = m.group(1), m.group(2)
        rec = by_id.get(rid)
        if rec is None or rec.get("data") is None:
            problems.append(f"{{{rid}.{path}}}: 그런 도구 결과가 없습니다")
            return m.group(0)
        if _TEXT_FIELD.search(path):
            problems.append(f"{{{rid}.{path}}}: 원문 문장은 값으로 쓰지 않습니다(quote 주장 사용)")
            return m.group(0)
        ok, value = _resolve(rec["data"], path)
        text = format_value(path, value) if ok else None
        if text is None:
            problems.append(f"{{{rid}.{path}}}: 결과에 없는 항목이거나 값이 아닌 묶음입니다")
            return m.group(0)
        if rid not in used:
            used.append(rid)
        return text

    return _PLACEHOLDER.sub(repl, body), problems, used


def has_placeholders(text: str) -> bool:
    return bool(_PLACEHOLDER.search(text or ""))


def used_paths(body: str) -> dict[str, list[str]]:
    """본문 자리 표시의 결과 id → 쓴 항목 경로들."""
    out: dict[str, list[str]] = {}
    for m in _PLACEHOLDER.finditer(body or ""):
        out.setdefault(m.group(1), []).append(m.group(2))
    return out


def _numbers_in(results: list[dict[str, Any]]) -> set[str]:
    blob = json.dumps([r.get("data") for r in results], ensure_ascii=False, default=str)
    return {n.replace(",", "") for n in re.findall(r"\d[\d,]*(?:\.\d+)?", blob)}


# 1~10은 "한 개·두 건·세 가지"처럼 한글 수사로 쓰는 게 자연스럽다 — 숫자만 받으면 실제 모델이
# "설치된 스킬은 한 개입니다"를 두 번 내고 검증을 포기했다(2026-12-14 로컬 확인, r1.total 1).
# "한국어"의 "한"처럼 우연히 겹치지 않게 단위 명사가 바로 뒤따를 때만 인정한다.
_KOREAN_COUNTS = {
    1: ("하나", "한"), 2: ("둘", "두"), 3: ("셋", "세"), 4: ("넷", "네"), 5: ("다섯",),
    6: ("여섯",), 7: ("일곱",), 8: ("여덟",), 9: ("아홉",), 10: ("열",),
}  # fmt: skip
_COUNT_UNITS = r"(?:개|건|가지|명|번|대|종|종류|곳|회|세션|요청)"


def _korean_count_in(value: int, body: str) -> bool:
    words = _KOREAN_COUNTS.get(value)
    if not words:
        return False
    alone = words[0]  # "하나·둘·셋·넷"은 단위 없이도 쓰인다(다섯 이상은 단위가 필요)
    # "두 번째"처럼 순서를 뜻하는 "째"가 붙으면 개수가 아니다.
    pattern = "|".join(rf"(?<![가-힣]){re.escape(w)}\s?{_COUNT_UNITS}(?!째)" for w in words)
    if value <= 4:
        pattern += rf"|(?<![가-힣]){alone}(?=$|[^가-힣]|[이가도뿐만]|입니|이에|예요)"
    return re.search(pattern, body) is not None


# 본문에 단독으로 쓴 수(이름·버전·날짜 안의 숫자 제외).
_NONE_WORD = re.compile(r"없(?:습니|었|어|음|다|는)|하나도|아무것도")
_STANDALONE_NUMBER = re.compile(r"(?<![A-Za-z0-9_.\-])\d[\d,]*(?![A-Za-z0-9_\-])")


def _states_a_count(body: str) -> bool:
    """본문이 개수를 말하는가 — 단독 숫자나 1~10 한글 수사. 목록만 보여 주고 개수를 말하지 않은
    답에 붙은 total 주장은 쓰이지 않은 근거라 막지 않는다(2026-12-14 로컬: find-skills 목록 답이
    r1.total 1로 두 번 거절돼 포기). 개수를 썼는데 값이 다르면 그대로 거절한다(1213-LG26)."""
    # "없습니다"는 0개라고 말한 것이다 — 값이 76인데 "없다"고 한 답은 계속 거절해야 한다.
    if _STANDALONE_NUMBER.search(body) or _NONE_WORD.search(body):
        return True
    return any(_korean_count_in(n, body) for n in _KOREAN_COUNTS)


def _filtered_empty(data: Any) -> bool:
    return (
        isinstance(data, dict) and data.get("shown") == 0
        and any(data.get(k) not in (None, "") for k in data if str(k).startswith("filtered_"))
    )  # fmt: skip


def check_claims(
    body: str, claims: list[dict[str, Any]], results: list[dict[str, Any]]
) -> list[str]:
    """규칙표 대조 — 문제 문장 목록(비면 통과)."""
    by_id = {r["id"]: r for r in results}
    problems: list[str] = []
    for c in claims:
        kind = c.get("kind")
        if kind not in {"value", "not_found"}:
            continue
        ref = str(c.get("ref") or "")
        if not ref:
            if kind == "value":
                problems.append("value 주장에 ref(결과id.항목)가 없습니다")
            continue
        rid, _, path = ref.partition(".")
        rec = by_id.get(rid)
        if rec is None:
            problems.append(f"{ref}: 그런 도구 결과가 없습니다")
            continue
        ok, value = _resolve(rec.get("data"), path)
        if not ok:
            problems.append(f"{ref}: 결과에 없는 항목입니다")
            continue
        # "찾지 못함"이 검색 결과 전체(r2)를 가리키면 그 안의 결과 목록으로 판단한다 — 결과 dict는
        # 항상 비어 있지 않아 섞인 질문이 2회 모두 거절됐다(1213-LG28 S2, 실행 48951773).
        if kind == "not_found" and isinstance(value, dict) and "results" in value:
            value = value["results"]
        # 조건으로 거른 조회는 total이 기간 전체 건수라 0이 아니어도, 걸러 보여 준 건수(shown)가
        # 0이면 "없음"이 맞다 — "어제 실패한 실행 있었어?"가 total 85로 2회 거절돼 포기했다
        # (2026-12-14 스모크 16번, 실행 결과 filtered_status=failed·shown 0).
        data = rec.get("data")
        if kind == "not_found" and isinstance(data, dict) and data.get("shown") == 0:
            value = 0
        topic = str(c.get("topic") or "")
        # 1213-LG28 S3 당시 규칙표에 스킬 주제가 없어 맞는 값도 거절돼 면제했으나,
        # 69f80cb에서 skill_count·skill 규칙이 들어오며 면제 사유가 사라졌다 —
        # 이제 스킬·레이더 결과도 같은 규칙표로 검증한다(test_skill_topics_keep_rule_table_strict).
        rule = RULES.get(topic)
        # "찾지 못함" 주장의 주제는 "무엇을 못 찾았나"일 뿐 값의 출처가 아니다 — 주제 규칙 대신
        # 값이 비었는지만 본다(1213-LG28 P3, 실행 64bafe2a 오판).
        if kind != "not_found" and rule and not re.fullmatch(rule, _norm_path(path)):
            problems.append(f"{ref}: '{topic}' 주장에 쓸 수 없는 항목입니다")
        if kind == "not_found" or topic == "none":
            empty = value in (0, None, "", [], {}) or value == "0"
            if not empty:
                problems.append(f"{ref}: 값이 {value}라 '없음'이라고 할 수 없습니다")
        # 자리 표시 없이 본문에 직접 쓴 정수 값은 출처 값과 같아야 한다(1213-LG26). 날짜·금액은
        # 표기가 여러 가지라 정수만 본다(R1의 큰 수 검사는 작은 수를 보지 않는다).
        # 0은 "없습니다"로 쓰는 게 자연스럽다 — 숫자 0을 요구하면 실제 모델이 같은 답을 반복해
        # 검증을 포기했다(2026-12-13 격리: "어제 내가 쓴 모델" → r3.total 0).
        if (
            kind == "value" and isinstance(value, int) and not isinstance(value, bool)
            and value != 0
            and f"{{{ref}}}" not in body
            and not re.search(rf"(?<![\d,.]){value:,}(?![\d,])|(?<![\d,.]){value}(?![\d,])",
                              _PLACEHOLDER.sub("", body))
            # 조건으로 거른 조회가 0건(shown 0)이면 total은 기간 전체 건수라 "없다" 답의 배경일
            # 뿐이다 — 이것을 "본문에 없다"고 2회 거절해 "실패 0건" 답이 포기됐다
            # (2026-12-14 스모크 16번 2회, r1.total 84·filtered_status failed).
            and not (_norm_path(path) == "total" and _filtered_empty(rec.get("data")))
            and not _korean_count_in(value, _PLACEHOLDER.sub("", body))
            and _states_a_count(_PLACEHOLDER.sub("", body))
        ):  # fmt: skip
            problems.append(f"{ref}: 값 {value:,}이(가) 본문에 없습니다 — 자리 표시로 쓰세요")
        conditions = c.get("conditions")
        if isinstance(conditions, dict):
            args = rec.get("args") or {}
            for key, want in conditions.items():
                # 빈 조건은 "필터 없음"이라 볼 것이 없다. 본인/조직 범위는 인자가 아니라 도구
                # 이름(_own/_admin)으로 정해진다(1213-LG26 — 재시작 확인 오판 2종).
                # "all·전체"도 필터 없음이다(1213-LG28 F3 — client=all 오판으로 교정 1회).
                if want in (None, "", [], {}) or str(want).strip().lower() in _NO_FILTER:
                    continue
                if key == "scope":
                    admin = str(rec.get("tool") or "").endswith("_admin")
                    if (str(want).lower() in {"admin", "org", "organization", "조직"}) != admin:
                        problems.append(f"{ref}: scope={want} 범위의 도구 결과가 아닙니다")
                    continue
                got = args.get(key)
                if got is None or str(want).lower() not in str(got).lower():
                    problems.append(
                        f"{ref}: {key}={want} 조건으로 조회한 결과가 아닙니다"
                        f"(조회 조건: {json.dumps(args, ensure_ascii=False)})"
                    )
    # R1 — 본문에 직접 쓴 큰 수가 어느 도구 결과에도 없으면 옮겨 적기 오류로 본다.
    raw = _PLACEHOLDER.sub("", body)
    known = _numbers_in(results)
    decimals = [k for k in known if "." in k]
    for n in re.findall(r"(?<![\d.])\d[\d,]*(?:\.\d+)?", raw):
        plain = n.replace(",", "")
        digits = plain.split(".")[0]
        if (len(digits) >= 3 or "," in n or "." in n) and plain not in known:
            # 결과 값을 같은 자릿수로 반올림한 수는 옮겨 적기 오류가 아니다(1213-LG28 R3 — 비용
            # 96.6612를 96.66으로 써서 교정 1회, +4초).
            places = len(plain.split(".")[1]) if "." in plain else 0
            if any(f"{float(k):.{places}f}" == plain for k in decimals):
                continue
            if re.fullmatch(r"(19|20)\d\d", digits):  # 연도
                continue
            problems.append(f"본문의 수 {n}이(가) 도구 결과에 없습니다 — 자리 표시로 쓰세요")
    return problems


def needs_llm(question: str, claims: list[dict[str, Any]], prior: list[str]) -> list[str]:
    """검증 LLM이 필요한 이유(비면 규칙표만으로 충분)."""
    reasons: list[str] = []
    kinds = {c.get("kind") for c in claims}
    if "summary" in kinds:
        reasons.append("summary")
    if kinds - _KINDS:
        reasons.append("unknown_kind")
    if not claims:
        reasons.append("no_claims")
    if prior and _SUMMARY_CUES.search(question):
        reasons.append("refers_prior")
    if _MULTI_CUES.search(question) or question.count("?") > 1:
        reasons.append("multi_part")
    return reasons


def _scope_label(data: dict[str, Any]) -> str:
    owner = data.get("filtered_owner") or data.get("owner")
    if isinstance(owner, dict) and owner.get("name"):
        return f"{owner['name']} 기록"
    scope = data.get("scope")
    if scope == "own":
        return "본인 기록"
    if scope in {"organization", "admin"}:
        return "조직 전체"
    return ""


def source_lines(
    used: list[str],
    results: list[dict[str, Any]],
    paths: dict[str, list[str]] | None = None,
) -> list[str]:
    """R5·R6 — 본문에 값을 쓴 관제 결과마다 조회 범위·기간·도구, 일부만 확인한 경우 그 문구.

    일부 확인 문구는 목록 항목 값(`sessions[0].title` 등)을 쓴 경우에만 붙인다 — 전체 수(total)로
    답한 개수 질문에 "14건 중 10건 확인"이 붙어 일부만 센 것처럼 읽혔다(2026-12-13 재시작 확인)."""
    by_id = {r["id"]: r for r in results}
    out: list[str] = []
    for rid in used:
        rec = by_id.get(rid) or {}
        data = rec.get("data")
        tool = str(rec.get("tool") or "")
        # 대화 검색·원문 결과는 인용 근거 줄(세션 제목·시각·인용)이 따로 붙는다.
        if not isinstance(data, dict) or tool.startswith(
            ("conversation_search", "conversation_read")
        ):
            continue
        base = re.sub(r"_(own|admin)$", "", tool)
        parts = [p for p in (
            _scope_label(data),
            str((data.get("period") or {}).get("label") or "") if isinstance(
                data.get("period"), dict) else "",
            _TOOL_LABELS.get(base, base),
        ) if p]  # fmt: skip
        listed = paths is None or any("[" in p for p in paths.get(rid, []))
        total, shown = data.get("total"), data.get("shown")
        if not listed:
            pass
        elif isinstance(total, int) and isinstance(shown, int) and shown < total:
            parts.append(f"전체 {total:,}건 중 {shown:,}건 확인")
        elif data.get("has_more") is True:
            parts.append("일부만 확인")
        line = "조회: " + " · ".join(parts)
        if line not in out:
            out.append(line)
    return out


def _find_turn(conversation: dict[str, Any], session_id: str, turn_no: str) -> dict[str, Any]:
    info: dict[str, Any] = {}
    for c in (conversation.get("candidates") or {}).values():
        if c.get("session_id") == session_id and str(c.get("turn_no")) == turn_no:
            info.update({k: v for k, v in c.items() if v not in (None, "")})
    for s in conversation.get("sources") or []:
        if s.get("session_id") == session_id and str(s.get("turn_no")) == turn_no:
            for k in ("occurred_at", "session_title"):
                if s.get(k) and k not in info:
                    info[k] = s[k]
    return info


# 인용 안에 줄바꿈이 있을 수 있다 — 줄 단위가 아니라 다음 근거 줄·끝까지로 자른다(1213-LG24,
# 실행 b22b7486에서 여러 줄 인용 때문에 근거 목록이 통째로 빠짐).
_CANONICAL = re.compile(r'근거: 세션 (\S+) · 턴 (\d+) · "(.*?)"(?=\s*(?:근거: 세션 |\Z))', re.S)


def citation_lines(grounded: str, conversation: dict[str, Any]) -> list[str]:
    """R3·R4 — 원문 검사를 통과한 근거 줄을 「세션 제목」 · 시각 · 유사도 · "인용"으로 바꾼다."""
    out: list[str] = []
    for m in _CANONICAL.finditer(grounded):
        info = _find_turn(conversation, m.group(1), m.group(2))
        title = str(info.get("session_title") or "").strip()
        parts = [f"「{title}」" if title else "제목 없는 세션"]
        when = format_value("occurred_at", info.get("occurred_at")) if info.get(
            "occurred_at") else None  # fmt: skip
        if when:
            parts.append(when)
        if isinstance(info.get("score"), (int, float)):
            parts.append(f"유사도 {float(info['score']):.2f}")
        parts.append('"' + " ".join(m.group(3).split()) + '"')
        out.append(" · ".join(parts))
    return out


def quote_payload(body: str, claims: list[dict[str, Any]]) -> str | None:
    """quote 주장 → 원문 검사 입력(JSON 답 형식). 인용이 없으면 None."""
    citations = [
        {"session_id": str(c.get("session_id") or ""), "turn_no": c.get("turn_no"),
         "quote": str(c.get("quote") or "")}
        for c in claims if c.get("kind") == "quote"
    ]  # fmt: skip
    if not citations:
        return None
    return json.dumps({"answer": body, "citations": citations}, ensure_ascii=False)


_NO_FILTER = frozenset({"all", "any", "*", "전체", "모두"})

INCOMPLETE_SEARCH_NOTE = (
    "대화 검색 일부가 지금 동작하지 않아 빠진 결과가 있을 수 있습니다. 잠시 뒤 다시 물어 주세요."
)


def _incomplete(data: Any) -> bool:
    return isinstance(data, dict) and bool(
        data.get("error") or str(data.get("retrieval_status", "")).startswith("partial")
    )


def incomplete_search_note(claims: list[dict[str, Any]], results: list[dict[str, Any]]) -> str:
    """'찾지 못함'이 불완전한 검색 결과에 기대면 답 끝에 붙일 안내, 아니면 빈 문자열.

    예전에는 이 경우 주장을 막아 낼 수 있는 답이 없어 실패로 끝났다(1213-LG28 F2, 실행
    55b755e2). 단정하지 않는다는 원칙은 이 안내 문장으로 지킨다."""
    # 주장의 ref가 실패한 검색이 아닌 다른 결과를 가리켜도(재검색·목록) 대화 검색이 한 번이라도
    # 불완전했으면 붙인다(1213-LG28 B).
    if not any(c.get("kind") == "not_found" for c in claims):
        return ""
    searched = [r for r in results if str(r.get("tool") or "").startswith("conversation_search_")]
    return INCOMPLETE_SEARCH_NOTE if any(_incomplete(r.get("data")) for r in searched) else ""


def render(body: str, cites: list[str], sources: list[str]) -> str:
    """R2 — 본문 + 답 끝 '근거' 목록."""
    lines = [*cites, *sources]
    if not lines:
        return body.strip()
    return body.strip() + "\n\n근거\n" + "\n".join(f"- {line}" for line in lines)
