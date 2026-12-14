"""UT-010/UT-011 — README 분석 보호 토큰·한국어 판별·입력 정규화 단위 테스트.

- UT-010: 명령·경로·환경변수·모델 ID 토큰이 번역 결과와 원문 대조에서
  바이트 단위로 검사된다 — 누락은 미확인 표시 대상이지 자동 보정 대상이
  아니다.
- UT-011: 한국어 원문은 재번역하지 않고, 원문에 없는 라이선스·기능은
  미확인으로 표시된다(서비스 레벨 검증은 test_readme_analysis.py).
"""

from __future__ import annotations

import pytest

from agentcenter.services import readme_analysis as ra

# ---------- 보호 토큰 추출·보존 (UT-010) ----------


def test_extract_protected_tokens_covers_contract_kinds() -> None:
    """환경변수·경로·모델 ID·명령이 모두 보호 토큰으로 추출된다."""
    text = (
        "# Demo\n"
        "Set `OPENAI_API_KEY` and `HF_HOME` before running.\n"
        "Install with `npm run build` then `pip install -e .`.\n"
        "Config lives at /etc/app/conf.d/demo.yaml and ~/.config/demo.\n"
        "Requires gpt-4o or claude-sonnet for summarization.\n"
        "```bash\n"
        "$ docker run --rm demo:latest\n"
        "python -m demo.cli --serve\n"
        "```\n"
    )
    tokens = ra.extract_protected_tokens(text)
    for expected in (
        "OPENAI_API_KEY",
        "HF_HOME",
        "npm run build",
        "/etc/app/conf.d/demo.yaml",
        "gpt-4o",
        "claude-sonnet",
        "docker run --rm demo:latest",
        "python -m demo.cli --serve",
    ):
        assert expected in tokens, f"missing protected token: {expected}"


def test_preserve_violations_clean_when_tokens_kept() -> None:
    source = "Run `npm run build` with OPENAI_API_KEY at /etc/demo.yaml using gpt-4o."
    translated = "`npm run build`을 OPENAI_API_KEY로 /etc/demo.yaml에서 gpt-4o와 함께 실행하세요."
    assert ra.preserve_violations(source, translated) == []


def test_preserve_violations_reports_missing_tokens() -> None:
    source = "Run `npm run build` with OPENAI_API_KEY at /etc/demo.yaml using gpt-4o."
    translated = "빌드하고 설정하세요."  # 모든 보호 토큰 누락
    missing = ra.preserve_violations(source, translated)
    assert "npm run build" in missing
    assert "OPENAI_API_KEY" in missing
    assert "/etc/demo.yaml" in missing
    assert "gpt-4o" in missing


def test_preserve_violations_empty_translation_is_noop() -> None:
    """한국어 원문(재번역 생략)은 translation이 비어 있어도 위반이 아니다."""
    assert ra.preserve_violations("source `cmd`", "") == []


def test_preserve_violations_short_token_requires_boundary() -> None:
    """C8 — 짧은 토큰(id 등)은 라틴 경계 문자가 없으면 보존으로 인정하지 않는다."""
    source = "```\nid\n```"  # 코드펜스 라인 → 보호 토큰 "id"
    assert "id" in ra.extract_protected_tokens(source)
    # 'identifier' 안의 'id'는 뒤에 영문자가 붙어 경계가 없다 → 누락.
    assert "id" in ra.preserve_violations(source, "identifier만 번역됨")
    # 한글 조사는 경계 문자가 아니므로 'id를'의 'id'는 보존으로 인정된다.
    assert ra.preserve_violations(source, "id를 유지한 번역") == []


# ---------- 한국어 판별·정규화 (UT-011 입력측) ----------


def test_is_korean_text_detects_hangul() -> None:
    ko = "이 도구는 소프트웨어 자산을 관리하기 위한 유틸리티입니다."
    en = "This tool manages software assets for teams of any size."
    assert ra.is_korean_text(ko) is True
    assert ra.is_korean_text(en) is False
    assert ra.is_korean_text("") is False
    assert ra.is_korean_text("short") is False


def test_normalize_readme_strips_bom_and_unifies_newlines() -> None:
    raw = "﻿# Title\r\nline2\rline3\n".encode()
    text = ra.normalize_readme(raw)
    assert text == "# Title\nline2\nline3\n"


def test_normalize_readme_rejects_non_utf8() -> None:
    with pytest.raises(ra.AnalysisInputError) as ei:
        ra.normalize_readme(b"\xff\xfe\x00binary")
    assert ei.value.reason == "decode_error"


# ---------- 크기·범위 한도 ----------


def test_truncate_to_budget_prefers_line_boundary() -> None:
    text = "aaa\nbbb\nccc\nddd\n"
    out, truncated = ra.truncate_to_budget(text, 8)
    assert truncated is True
    assert out == "aaa\nbbb"  # 마지막 줄 경계에서 절단


def test_truncate_to_budget_noop_under_limit() -> None:
    out, truncated = ra.truncate_to_budget("short", 100)
    assert (out, truncated) == ("short", False)


def test_prompt_windows_single_when_small() -> None:
    assert ra.prompt_windows("hello", 100) == [(0, 5)]
    assert ra.prompt_windows("", 100) == []


def test_prompt_windows_splits_head_tail_with_gap() -> None:
    text = "a" * 100 + "MIDDLE" + "b" * 100
    windows = ra.prompt_windows(text, 100)
    # head 60% + tail 40% — 중간 46자는 모델에 보내지 않는다.
    assert windows == [(0, 60), (166, 206)]
    joined = ra.window_text(text, windows)
    assert "a" * 60 in joined and "b" * 40 in joined
    assert "MIDDLE" not in joined  # 중간 구간은 모델에 보내지 않는다
    assert "omitted" in joined
