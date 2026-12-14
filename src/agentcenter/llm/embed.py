"""임베딩 클라이언트 — OpenAI 호환 /embeddings 엔드포인트.

계약:
- 실패는 None 반환 — 호출부(conflict-check 의미 유사도)는 임베딩
  없이도 규칙 점수로 동작해야 하므로 예외를 전파하지 않는다.
- api_key는 Authorization 헤더에만 쓰고 로그·예외 메시지에 넣지 않는다.
"""

from __future__ import annotations

import logging
import re
import unicodedata

import httpx

logger = logging.getLogger("agentcenter.llm.embed")

_EMBED_TIMEOUT = 30.0
_MAX_BATCH = 256  # 제공자별 입력 수 상한 대비 보수적 값

# Opt-in only: callers must record this version separately from the source hash.
SEARCH_TEXT_VERSION = "format-v1"


def conversation_text_version(settings: object, *, search: bool = False) -> str:
    """Validate non-Pydantic callers too; never silently mix preprocessing versions."""
    field = (
        "conversation_search_preprocess_version"
        if search
        else "conversation_embedding_preprocess_version"
    )
    version = getattr(settings, field, "legacy")
    if not isinstance(version, str) or version not in {"legacy", SEARCH_TEXT_VERSION}:
        raise ValueError("unsupported search-text preprocessing version")
    return str(version)


_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_STRUCTURAL = re.compile(r"^(?: {4}|\t| {0,3}(?:>|[-+*]\s|\d+[.)]\s|\[[^]]+\]:))")
_LOG_OR_COMMAND = re.compile(
    r"^\s*(?:\d{4}[-/]\d{2}[-/]\d{2}|\[?(?:DEBUG|INFO|WARN(?:ING)?|ERROR|TRACE)\b"
    r"|Traceback\b|(?:PS\s+[^>]*>|\$\s)|[A-Za-z]:[\\/])"
)
_HTML_ENTITY = re.compile(r"&(?:#[0-9]+|#x[0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]+);")
_CODE_LIKE = re.compile(
    r"^\s*(?:(?:async\s+)?(?:def|class|if|for|while|with|try|except|return|raise)\b"
    r"|import\s|from\s.+\simport\s|[A-Za-z_][\w.]*\s*(?:=|\())"
)
_ALIGNED_COLUMNS = re.compile(r"\S[ \t]{3,}\S.*[ \t]{3,}\S")


def normalize_search_text(text: str) -> str:
    """Build search-only text; never use this output to replace citation originals.

    Normalize LF and ordinary prose; preserve fenced/indented code, inline-code
    lines, lists, quotes, tables, logs, JSON and HTML blocks conservatively.
    Unclosed fences/spans/structured blocks protect the remaining input. This is
    a conservative scanner, not a full Markdown parser or a content sanitizer.
    """
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    result: list[tuple[str, bool]] = []
    fence_char, fence_size, inline_size = "", 0, 0
    html_end = ""
    json_stack: list[str] = []
    json_string, json_escape, json_broken = False, False, False
    indented = False
    blank_run = 0
    for line in lines:
        fence = _FENCE.match(line)
        protected = False
        if fence_char:
            protected = True
            if (
                fence
                and fence[1][0] == fence_char
                and len(fence[1]) >= fence_size
                and not fence[2].strip()
            ):
                fence_char, fence_size = "", 0
        elif html_end:
            protected = True
            if html_end in line.lower():
                html_end = ""
        elif json_stack or json_broken:
            protected = True
        elif inline_size:
            protected = True
            for run in re.findall(r"`+", line):
                if not inline_size:
                    inline_size = len(run)
                elif len(run) == inline_size:
                    inline_size = 0
        elif fence:
            protected = True
            fence_char, fence_size = fence[1][0], len(fence[1])
        elif re.match(r"^\s*[\[{]", line):
            # Ambiguous bracket-led content is kept too; no guessed repair.
            protected = True
        elif "`" in line:
            protected = True
            for run in re.findall(r"`+", line):
                if not inline_size:
                    inline_size = len(run)
                elif len(run) == inline_size:
                    inline_size = 0
        elif (
            "|" in line
            or _STRUCTURAL.match(line)
            or _LOG_OR_COMMAND.match(line)
            or _HTML_ENTITY.search(line)
            or _CODE_LIKE.match(line)
            or _ALIGNED_COLUMNS.search(line)
        ):
            protected = True
        elif "<" in line and ">" in line:
            protected = True
            tag = re.match(r"^\s*<([A-Za-z][\w:-]*)\b", line)
            if tag and not line.rstrip().endswith("/>"):
                closing = f"</{tag[1].lower()}>"
                if closing not in line.lower() and tag[1].lower() not in {
                    "br",
                    "hr",
                    "img",
                    "input",
                    "meta",
                    "link",
                    "wbr",
                }:
                    html_end = closing

        # Empty lines within an indented block also carry its structure.
        if line.startswith(("    ", "\t")):
            indented = True
        elif line.strip(" \t"):
            indented = False
        elif indented:
            protected = True

        if (
            not fence_char
            and not html_end
            and not inline_size
            and (json_stack or json_broken or re.match(r"^\s*[\[{]", line))
        ):
            for char in line:
                if json_string:
                    if json_escape:
                        json_escape = False
                    elif char == "\\":
                        json_escape = True
                    elif char == '"':
                        json_string = False
                elif char == '"':
                    json_string = True
                elif char in "[{":
                    json_stack.append(char)
                elif char in "]}":
                    expected = "[" if char == "]" else "{"
                    if not json_stack or json_stack.pop() != expected:
                        json_broken = True

        if protected:
            result.append((line, True))
            blank_run = 0
            continue
        clean = _CONTROL.sub("", _ANSI.sub("", line))
        clean = unicodedata.normalize("NFC", clean)
        clean = clean.replace("\u00a0", " ").replace("\u202f", " ")
        clean = clean.replace("\u200b", "").replace("\ufeff", "")
        if not clean.strip(" \t"):
            blank_run += 1
            if blank_run == 1:
                result.append(("", False))
            continue
        blank_run = 0
        # Preserve up to three leading spaces: indentation can carry structure.
        leading = clean[: len(clean) - len(clean.lstrip(" "))]
        hard_break = clean.endswith("  ")
        body = re.sub(r"[ \t]+", " ", clean[len(leading) :].rstrip(" \t"))
        result.append((leading + body + ("  " if hard_break else ""), False))
    while result and not result[0][1] and not result[0][0]:
        result.pop(0)
    while result and not result[-1][1] and not result[-1][0]:
        result.pop()
    return "\n".join(line for line, _ in result)


def embedding_settings(settings: object) -> tuple[str, str, str] | None:
    """(base_url, api_key, model) — 임베딩 전용 설정(D24). 채팅 LLM_* 설정은 쓰지 않는다.

    모델이 없으면 기능 꺼짐(None). 모델은 있는데 주소가 없으면 설정 오류이므로
    조용히 채팅 설정으로 대체하지 않고 경고만 남기고 None."""
    model = str(getattr(settings, "llm_embedding_model", "") or "")
    if not model:
        return None
    base_url = str(getattr(settings, "embedding_base_url", "") or "")
    if not base_url:
        logger.warning(
            "embedding model set but AGENTCENTER_EMBEDDING_BASE_URL is empty — embedding disabled"
        )
        return None
    return base_url, str(getattr(settings, "embedding_api_key", "") or ""), model


def embed_texts(
    *,
    base_url: str,
    api_key: str,
    model: str,
    texts: list[str],
) -> list[list[float]] | None:
    """texts를 임베딩 벡터 목록으로 변환 — 실패 시 None.

    반환 벡터는 입력 순서와 동일하다(제공자가 data[].index를 주면
    그 순서로 재정렬한다)."""
    if not texts or not model or not base_url:
        return None
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    url = f"{base_url.rstrip('/')}/embeddings"
    vectors: list[list[float]] = []
    for i in range(0, len(texts), _MAX_BATCH):
        batch = texts[i : i + _MAX_BATCH]
        try:
            with httpx.Client(timeout=_EMBED_TIMEOUT) as client:
                resp = client.post(
                    url,
                    headers=headers,
                    json={"model": model, "input": batch},
                )
            if resp.status_code >= 400:
                logger.warning("embed http %s (batch %d)", resp.status_code, i)
                return None
            data = resp.json().get("data") or []
        except Exception:
            logger.warning("embed request failed", exc_info=True)
            return None
        # index가 있으면 순서 보정, 없으면 응답 순서 그대로.
        # 제공자가 200으로 잘못된 index/비숫자 벡터를 보내도 예외를
        # 밖으로 새지 않게 파싱 전체를 가드한다 — 호출부는 None 폴백.
        try:
            indexed = sorted(
                (int(d.get("index", j)), d.get("embedding"))
                for j, d in enumerate(data)
                if isinstance(d, dict)
            )
            for _idx, emb in indexed:
                if not isinstance(emb, list) or not emb:
                    return None
                vectors.append([float(x) for x in emb])
        except (TypeError, ValueError):
            logger.warning("embed malformed response data", exc_info=True)
            return None
        if len(vectors) != i + len(batch):
            logger.warning("embed count mismatch: got %d want %d", len(vectors), len(texts))
            return None
    return vectors
