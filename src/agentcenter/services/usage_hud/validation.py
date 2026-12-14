"""usage_hud 보고 페이로드 검증 — 섹션별 cleaning과 오류 수집.

POST /connectors/self/usage/report 본문을 저장 가능한 형태로 정규화한다.
"""

from __future__ import annotations

import math
import re
from typing import Any

from . import catalog as cat
from .models import AccountInfo

_SNAPSHOT_STATES = frozenset({"loading", "ok", "idle", "unavailable", "error"})
_MEASURE_KINDS = frozenset({"quota", "balance", "meter"})


def _err(errors: list[str], msg: str) -> None:
    errors.append(msg)


def _v_str(v: Any, *, field: str, errors: list[str], required: bool = False) -> str | None:
    if v is None:
        if required:
            _err(errors, f"{field} is required")
        return None
    if not isinstance(v, str):
        _err(errors, f"{field} must be a string")
        return None
    s = v.strip()
    if required and not s:
        _err(errors, f"{field} must not be empty")
        return None
    return s or None


def _v_num(v: Any, *, field: str, errors: list[str], required: bool = False) -> float | None:
    if v is None:
        if required:
            _err(errors, f"{field} is required")
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        _err(errors, f"{field} must be a number")
        return None
    try:
        n = float(v)
    except (TypeError, ValueError):
        _err(errors, f"{field} must be a number")
        return None
    # NaN/inf는 이후 JSON 직렬화·비교를 깨뜨린다 — 저장 전에 거부.
    if not math.isfinite(n):
        _err(errors, f"{field} must be a finite number")
        return None
    return n


# SQLite INTEGER 상한(2^63-1)보다 충분히 작은 토큰 상한 —
# 초과값은 DB 변환 시 500이 아니라 422로 거부한다.
_INT_MAX = 2**62


def _v_int(v: Any, *, field: str, errors: list[str]) -> int | None:
    """토큰 카운트 — 0..2**62 정수만 허용. None 반환은 호출부가 섹션 오류로 처리."""
    if v is None:
        return 0
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        _err(errors, f"{field} must be an integer")
        return None
    if isinstance(v, float) and not v.is_integer():
        _err(errors, f"{field} must be an integer")
        return None
    n = int(v)
    if n < 0 or n > _INT_MAX:
        _err(errors, f"{field} out of range")
        return None
    return n


def _v_bool(v: Any, *, field: str, errors: list[str], default: bool = True) -> bool:
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    _err(errors, f"{field} must be a boolean")
    return default


def _clean_window(raw: Any, *, idx: int, errors: list[str]) -> dict[str, Any] | None:
    """snapshots[].windows[] 1개 검증 → 정규화 dict."""
    f = f"windows[{idx}]"
    if not isinstance(raw, dict):
        _err(errors, f"{f} must be an object")
        return None
    label = _v_str(raw.get("label"), field=f"{f}.label", errors=errors, required=True)
    if label is None:
        return None
    kind = raw.get("kind")
    measure_raw = raw.get("measure")
    if measure_raw is None:
        # 계약상 kind는 measure kind — measure 객체가 없으면 kind만으로 복원.
        measure_raw = {"kind": kind if kind in _MEASURE_KINDS else "quota"}
    if not isinstance(measure_raw, dict):
        _err(errors, f"{f}.measure must be an object")
        return None
    mkind = str(measure_raw.get("kind") or kind or "quota")
    if mkind not in _MEASURE_KINDS:
        _err(errors, f"{f}.measure.kind must be one of {sorted(_MEASURE_KINDS)}")
        return None

    # balance/meter의 수치는 measure 안 또는 윈도우 최상위에 올 수 있다 —
    # measure 우선, 없으면 윈도우 레벨 필드를 병합한다.
    def field(name: str) -> Any:
        v = measure_raw.get(name)
        return raw.get(name) if v is None else v

    measure: dict[str, Any] = {"kind": mkind}
    if mkind == "balance":
        left = _v_num(field("left"), field=f"{f}.measure.left", errors=errors, required=True)
        if left is None:
            return None
        measure["left"] = left
        total = _v_num(field("total"), field=f"{f}.measure.total", errors=errors)
        if total is not None:
            measure["total"] = total
        measure["unit"] = str(field("unit") or "")
    elif mkind == "meter":
        used = _v_num(field("used"), field=f"{f}.measure.used", errors=errors, required=True)
        if used is None:
            return None
        measure["used"] = used
        measure["unit"] = str(field("unit") or "")

    used_percent = _v_num(
        raw.get("used_percent"), field=f"{f}.used_percent", errors=errors, required=True
    )
    if used_percent is None:
        return None
    resets_at = raw.get("resets_at")
    if resets_at is not None and not isinstance(resets_at, str):
        _err(errors, f"{f}.resets_at must be a string or null")
        return None
    window_seconds = _v_num(raw.get("window_seconds"), field=f"{f}.window_seconds", errors=errors)
    tags_raw = raw.get("tags")
    tags: list[str] = []
    if tags_raw is not None:
        if not isinstance(tags_raw, list):
            _err(errors, f"{f}.tags must be an array")
            return None
        tags = [str(t) for t in tags_raw]
    detail = raw.get("detail")
    return {
        "label": label,
        "used_percent": used_percent,
        "resets_at": resets_at,
        "window_seconds": window_seconds,
        "active_session": _v_bool(
            raw.get("active_session"), field=f"{f}.active_session", errors=errors
        ),
        "measure": measure,
        "detail": detail if isinstance(detail, str) else None,
        "tags": tags,
    }


def _clean_snapshot(raw: Any, *, idx: int, errors: list[str]) -> dict[str, Any] | None:
    f = f"snapshots[{idx}]"
    if not isinstance(raw, dict):
        _err(errors, f"{f} must be an object")
        return None
    instance = _v_str(raw.get("instance"), field=f"{f}.instance", errors=errors, required=True)
    if instance is None:
        return None
    provider = _v_str(raw.get("provider"), field=f"{f}.provider", errors=errors)
    state = raw.get("state")
    if not isinstance(state, str) or state not in _SNAPSHOT_STATES:
        _err(errors, f"{f}.state must be one of {sorted(_SNAPSHOT_STATES)}")
        return None
    state_message = raw.get("state_message")
    if state_message is not None and not isinstance(state_message, str):
        _err(errors, f"{f}.state_message must be a string or null")
        return None
    plan = raw.get("plan")
    if plan is not None and not isinstance(plan, str):
        _err(errors, f"{f}.plan must be a string or null")
        return None
    stale_note = raw.get("stale_note")
    if stale_note is not None and not isinstance(stale_note, str):
        _err(errors, f"{f}.stale_note must be a string or null")
        return None
    windows_raw = raw.get("windows")
    windows: list[dict[str, Any]] = []
    if windows_raw is not None:
        if not isinstance(windows_raw, list):
            _err(errors, f"{f}.windows must be an array")
            return None
        if len(windows_raw) > _MAX_WINDOWS_PER_SNAPSHOT:
            _err(errors, f"{f}.windows exceeds {_MAX_WINDOWS_PER_SNAPSHOT}")
            return None
        for wi, w in enumerate(windows_raw):
            cw = _clean_window(w, idx=wi, errors=errors)
            if cw is not None:
                windows.append(cw)
            else:
                return None
    updated_at = raw.get("updated_at")
    if updated_at is not None and not isinstance(updated_at, str):
        _err(errors, f"{f}.updated_at must be a string or null")
        return None
    return {
        "instance": instance,
        "provider": provider or cat.base_id(instance),
        "state": state,
        "state_message": state_message,
        "plan": plan,
        "windows": windows,
        "stale_note": stale_note,
        "updated_at": updated_at if isinstance(updated_at, str) else None,
    }


def _clean_token_daily(raw: Any, *, idx: int, errors: list[str]) -> dict[str, Any] | None:
    f = f"token_daily[{idx}]"
    if not isinstance(raw, dict):
        _err(errors, f"{f} must be an object")
        return None
    day = _v_str(raw.get("day"), field=f"{f}.day", errors=errors, required=True)
    if day is None:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        _err(errors, f"{f}.day must be yyyy-MM-dd")
        return None
    source = _v_str(raw.get("source"), field=f"{f}.source", errors=errors, required=True)
    model = _v_str(raw.get("model"), field=f"{f}.model", errors=errors, required=True)
    if source is None or model is None:
        return None
    logged = raw.get("logged_cost")
    if logged is not None and not isinstance(logged, str):
        _err(errors, f"{f}.logged_cost must be a string or null")
        return None
    ints: dict[str, int] = {}
    for key in ("input", "output", "cache_read", "cache_write"):
        n = _v_int(raw.get(key), field=f"{f}.{key}", errors=errors)
        if n is None:
            return None
        ints[key] = n
    return {
        "day": day,
        "source": source,
        "model": model,
        "input_tokens": ints["input"],
        "output_tokens": ints["output"],
        "cache_read_tokens": ints["cache_read"],
        "cache_write_tokens": ints["cache_write"],
        "logged_cost": logged,
    }


# 계약(accounts[].account)은 snake_case, AccountInfo.from_dict는
# camelCase(alerts.json 정본)를 읽는다 — ingest 경계에서 정규화한다.
_ACCOUNT_SNAKE_TO_CAMEL = {
    "monthly_price": "monthlyPrice",
    "plan_note": "planNote",
    "price_note": "priceNote",
    "next_bill": "nextBill",
    "bill_note": "billNote",
    "credits_note": "creditsNote",
    "from_screen": "fromScreen",
    "plan_overridden": "planOverridden",
    "screen_source": "screenSource",
    "screen_checked_at": "screenCheckedAt",
    "stale_reasons": "staleReasons",
}


def _account_camel(account: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in account.items():
        out[_ACCOUNT_SNAKE_TO_CAMEL.get(str(k), str(k))] = v
    return out


def _clean_account(raw: Any, *, idx: int, errors: list[str]) -> dict[str, Any] | None:
    f = f"accounts[{idx}]"
    if not isinstance(raw, dict):
        _err(errors, f"{f} must be an object")
        return None
    instance = _v_str(raw.get("instance"), field=f"{f}.instance", errors=errors, required=True)
    if instance is None:
        return None
    account = raw.get("account")
    if not isinstance(account, dict):
        _err(errors, f"{f}.account must be an object")
        return None
    info = AccountInfo.from_dict(_account_camel(account))
    if info is None:
        _err(errors, f"{f}.account is not a valid AccountInfo")
        return None
    return {"instance": instance, "account": info.to_dict()}


# 섹션별 항목 상한 — 256KB 본문 안에서도 DB 행·쿼리 수가 폭증하지 않게.
_MAX_SNAPSHOTS = 256
_MAX_WINDOWS_PER_SNAPSHOT = 64
_MAX_TOKEN_DAILY = 5000
_MAX_ACCOUNTS = 256
_MAX_SCREEN_PROVIDERS = 256
_MAX_CREDITS = 100
_MAX_MAP_KEYS = 256

# billing_screens[].* — screen_merge가 읽는 키만 저장한다.
# 그 외 키(api_key 등)는 저장하지 않고 버린다(비밀값 비보관 원칙).
_SCREEN_READING_KEYS = frozenset(
    {
        "checkedAt",
        "checked_at",
        "override",
        "plan",
        "monthlyPrice",
        "monthly_price",
        "currency",
        "nextBill",
        "next_bill",
        "credits",
        "source",
    }
)
_SCREEN_CREDIT_KEYS = frozenset({"title", "amount", "expires"})

# devstats — DevCounts 필드 + fx/problem(호출부에서 분리)만 저장.
_DEVSTATS_KEYS = frozenset(
    {
        "login",
        "mergedToday",
        "merged7",
        "merged30",
        "openedToday",
        "opened7",
        "opened30",
        "commitsToday",
        "commits7",
        "commits30",
        "mergedWeeks",
        "commitWeeks",
        "localCommits7",
        "localCommits30",
        "localRepos",
        "merged_today",
        "merged_7",
        "merged_30",
        "opened_today",
        "opened_7",
        "opened_30",
        "commits_today",
        "commits_7",
        "commits_30",
        "merged_weeks",
        "commit_weeks",
        "local_commits_7",
        "local_commits_30",
        "local_repos",
    }
)


def _clean_screen_reading(raw: Any) -> dict[str, Any] | None:
    """billing_screens provider 항목 — screen_merge 입력 키만 추출."""
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for k, v in raw.items():
        key = str(k)
        if key not in _SCREEN_READING_KEYS:
            continue
        if key == "credits":
            if not isinstance(v, list):
                continue
            credits = []
            for c in v[:_MAX_CREDITS]:
                if isinstance(c, dict):
                    credits.append(
                        {
                            ck: c[ck]
                            for ck in _SCREEN_CREDIT_KEYS
                            if ck in c and isinstance(c[ck], (str, int, float))
                        }
                    )
            out["credits"] = credits
            continue
        if isinstance(v, str):
            out[key] = v[:512]
        elif isinstance(v, list) and key == "override":
            out[key] = [str(x)[:128] for x in v[:32] if isinstance(x, str)]
        elif v is None or isinstance(v, (int, float, bool)):
            out[key] = v
    return out


def validate_report(payload: dict[str, Any]) -> tuple[dict[str, Any], dict[str, list[str]]]:
    """보고 페이로드 검증 — (cleaned, section_errors).

    섹션별 독립 검증: 오류가 하나라도 있으면 호출부가 422를 반환하고
    아무것도 저장하지 않는다(strict — 부분 적용 없음)."""
    errors: dict[str, list[str]] = {}
    out: dict[str, Any] = {}

    av = payload.get("agent_version")
    if av is not None and not isinstance(av, str):
        errors.setdefault("agent_version", []).append("must be a string")
    elif isinstance(av, str):
        out["agent_version"] = av[:128]

    detected = payload.get("detected")
    if detected is not None:
        if not isinstance(detected, dict):
            errors.setdefault("detected", []).append("must be an object")
        elif len(detected) > _MAX_MAP_KEYS:
            errors.setdefault("detected", []).append("too many keys")
        else:
            out["detected"] = {
                str(k)[:128]: str(v)[:256]
                for k, v in list(detected.items())[:_MAX_MAP_KEYS]
                if isinstance(v, str)
            }

    overrides = payload.get("provider_overrides_seen")
    if overrides is not None:
        if not isinstance(overrides, dict):
            errors.setdefault("provider_overrides_seen", []).append("must be an object")
        elif len(overrides) > _MAX_MAP_KEYS:
            errors.setdefault("provider_overrides_seen", []).append("too many keys")
        else:
            out["provider_overrides_seen"] = {
                str(k)[:128]: bool(v) for k, v in list(overrides.items())[:_MAX_MAP_KEYS]
            }

    snaps_raw = payload.get("snapshots")
    if snaps_raw is not None:
        if not isinstance(snaps_raw, list):
            errors.setdefault("snapshots", []).append("must be an array")
        elif len(snaps_raw) > _MAX_SNAPSHOTS:
            errors.setdefault("snapshots", []).append(
                f"at most {_MAX_SNAPSHOTS} snapshots per report"
            )
        else:
            cleaned: list[dict[str, Any]] = []
            sec_errors: list[str] = []
            for i, s in enumerate(snaps_raw):
                c = _clean_snapshot(s, idx=i, errors=sec_errors)
                if c is not None:
                    cleaned.append(c)
            if sec_errors:
                errors["snapshots"] = sec_errors
            else:
                out["snapshots"] = cleaned

    td_raw = payload.get("token_daily")
    if td_raw is not None:
        if not isinstance(td_raw, list):
            errors.setdefault("token_daily", []).append("must be an array")
        elif len(td_raw) > _MAX_TOKEN_DAILY:
            errors.setdefault("token_daily", []).append(
                f"at most {_MAX_TOKEN_DAILY} rows per report"
            )
        else:
            cleaned_td: list[dict[str, Any]] = []
            sec_errors = []
            for i, t in enumerate(td_raw):
                c = _clean_token_daily(t, idx=i, errors=sec_errors)
                if c is not None:
                    cleaned_td.append(c)
            if sec_errors:
                errors["token_daily"] = sec_errors
            else:
                out["token_daily"] = cleaned_td

    acc_raw = payload.get("accounts")
    if acc_raw is not None:
        if not isinstance(acc_raw, list):
            errors.setdefault("accounts", []).append("must be an array")
        elif len(acc_raw) > _MAX_ACCOUNTS:
            errors.setdefault("accounts", []).append(f"at most {_MAX_ACCOUNTS} accounts per report")
        else:
            cleaned_acc: list[dict[str, Any]] = []
            sec_errors = []
            for i, a in enumerate(acc_raw):
                c = _clean_account(a, idx=i, errors=sec_errors)
                if c is not None:
                    cleaned_acc.append(c)
            if sec_errors:
                errors["accounts"] = sec_errors
            else:
                out["accounts"] = cleaned_acc

    screens = payload.get("billing_screens")
    if screens is not None:
        if not isinstance(screens, dict):
            errors.setdefault("billing_screens", []).append("must be an object")
        elif len(screens) > _MAX_SCREEN_PROVIDERS:
            errors.setdefault("billing_screens", []).append("too many providers")
        else:
            cleaned_screens: dict[str, Any] = {}
            sec_errors = []
            for k, v in screens.items():
                screen = _clean_screen_reading(v)
                if screen is None:
                    sec_errors.append(f"billing_screens.{k} must be an object")
                    continue
                cleaned_screens[str(k)[:128]] = screen
            if sec_errors:
                errors["billing_screens"] = sec_errors
            else:
                out["billing_screens"] = cleaned_screens

    dev = payload.get("devstats")
    if dev is not None:
        if not isinstance(dev, dict):
            errors.setdefault("devstats", []).append("must be an object")
        elif len(dev) > _MAX_MAP_KEYS * 2:
            errors.setdefault("devstats", []).append("too many keys")
        else:
            # fx/problem은 ingest에서 분리 — 나머지는 DevCounts 키만 통과.
            out["devstats"] = {
                str(k): v
                for k, v in dev.items()
                if str(k) in _DEVSTATS_KEYS and k not in ("fx", "problem")
            }
            fx = dev.get("fx")
            if isinstance(fx, dict):
                rates = fx.get("rates")
                fx_out: dict[str, Any] = {
                    "date": fx.get("date") if isinstance(fx.get("date"), str) else None
                }
                if isinstance(rates, dict):
                    fx_out["rates"] = {
                        str(rk)[:16]: rv
                        for rk, rv in list(rates.items())[:_MAX_MAP_KEYS]
                        if isinstance(rv, (int, float)) and not isinstance(rv, bool)
                    }
                out["devstats"]["fx"] = fx_out
            prob = dev.get("problem")
            if prob is not None:
                out["devstats"]["problem"] = prob if isinstance(prob, str) else ""

    sss = payload.get("service_status_seen")
    if sss is not None and not isinstance(sss, bool):
        errors.setdefault("service_status_seen", []).append("must be a boolean")

    return out, errors
