"""OAuth 토큰 갱신 — phosphor AuthRefresh.swift + PhosphorCore/TokenRefresh.swift 포팅.

Codex(`~/.codex/auth.json`)와 Grok CLI(`~/.grok/auth.json`)의 access token을
각 도구의 공식 OAuth 엔드포인트로 갱신하고 auth.json에 원자적으로 쓴다 —
모르는 필드는 보존한다. 쿨다운 상태는 ``~/.agentcenter/auth-refresh.json``에
저장하며 토큰은 절대 포함하지 않는다.

공식 CLI가 동시에 갱신하는 경합은 요청 직전 auth.json 재읽기로 처리한다 —
디스크의 refresh token이 바뀌어 있으면 우리 갱신을 버리고 디스크 값을 쓴다.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import tempfile
import threading
import time
import urllib.parse
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from connector.phosphor import http as ph_http
from connector.phosphor.models import ProviderError, date_value, num, read_json_file

logger = logging.getLogger("agentcenter.phosphor.authrefresh")

# ---- TokenRefresh.swift 상수/헬퍼 ----

CODEX_URL = "https://auth.openai.com/oauth/token"
CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
GROK_URL = "https://auth.x.ai/oauth2/token"

DEFAULT_LEEWAY = 5 * 60
PERMANENT_HOLD = 6 * 3600
_DELAY_TABLE = (0, 60, 300, 900, 3600)

STATE_DIR = Path.home() / ".agentcenter"
COOLDOWN_FILENAME = "auth-refresh.json"


def _iso(dt: datetime, *, fractional: bool = False) -> str:
    if fractional:
        return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def jwt_expiry(jwt: str) -> datetime | None:
    """서명 없는 JWT payload의 exp 클레임 — JWT가 아니면 None."""
    parts = jwt.split(".")
    if len(parts) < 2:
        return None
    mid = parts[1].replace("-", "+").replace("_", "/")
    mid += "=" * ((4 - len(mid) % 4) % 4)
    try:
        obj = json.loads(base64.b64decode(mid).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    exp = num(obj.get("exp"))
    if exp is None:
        return None
    return datetime.fromtimestamp(exp, UTC)


def needs_refresh(expiry: datetime | None, *, now: datetime | None = None,
                  leeway: float = DEFAULT_LEEWAY) -> bool:
    """만료가 leeway 이내면 True — expiry가 없으면(False) 모른 채로 쓴다."""
    if expiry is None:
        return False
    now = now or datetime.now(UTC)
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=UTC)
    return (expiry - now).total_seconds() <= leeway


@dataclass
class Cooldown:
    """재시도 백오프 — revoked 토큰을 tight loop로 두드리지 않게."""

    last_attempt: float | None = None  # epoch
    consecutive_failures: int = 0
    permanent_until: float | None = None  # epoch

    @staticmethod
    def delay(after_failures: int) -> float:
        """0회 실패: 즉시; 이후 1m→5m→15m→1h."""
        return _DELAY_TABLE[min(max(0, after_failures), len(_DELAY_TABLE) - 1)]

    def can_attempt(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        if self.permanent_until is not None and now < self.permanent_until:
            return False
        if self.last_attempt is None:
            return True
        return now >= self.last_attempt + self.delay(self.consecutive_failures)

    def record_success(self, now: float | None = None) -> None:
        self.last_attempt = time.time() if now is None else now
        self.consecutive_failures = 0
        self.permanent_until = None

    def record_transient(self, now: float | None = None) -> None:
        self.last_attempt = time.time() if now is None else now
        self.consecutive_failures += 1

    def record_permanent(self, now: float | None = None,
                         hold: float = PERMANENT_HOLD) -> None:
        t = time.time() if now is None else now
        self.last_attempt = t
        self.consecutive_failures += 1
        self.permanent_until = t + hold

    def to_dict(self) -> dict[str, Any]:
        return {
            "lastAttempt": self.last_attempt,
            "consecutiveFailures": self.consecutive_failures,
            "permanentUntil": self.permanent_until,
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> Cooldown:
        return Cooldown(
            last_attempt=num(d.get("lastAttempt")),
            consecutive_failures=int(num(d.get("consecutiveFailures")) or 0),
            permanent_until=num(d.get("permanentUntil")),
        )


def classify(status: int, body: str = "") -> str:
    """응답 → "success"|"transient"|"permanent" (TokenRefresh.classify)."""
    if 200 <= status < 300:
        return "success"
    lower = body.lower()
    revoked = (
        "invalid_grant" in lower
        or "refresh_token_expired" in lower
        or "refresh_token_reused" in lower
        or "refresh_token_invalidated" in lower
    )
    if status in (401, 403):
        return "permanent"
    if status == 400 and revoked:
        return "permanent"
    if revoked:
        return "permanent"
    return "transient"


def _s(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def applying_codex_refresh(auth: dict[str, Any], response: dict[str, Any],
                           now: datetime | None = None) -> dict[str, Any] | None:
    """Codex /oauth/token 응답을 auth.json에 병합 — 모르는 필드 보존."""
    access = _s(response.get("access_token"))
    if not access:
        return None
    now = now or datetime.now(UTC)
    out = dict(auth)
    tokens = dict(out.get("tokens") or {})
    tokens["access_token"] = access
    id_token = _s(response.get("id_token"))
    if id_token:
        tokens["id_token"] = id_token
    refresh = _s(response.get("refresh_token"))
    if refresh:
        tokens["refresh_token"] = refresh
    out["tokens"] = tokens
    out["last_refresh"] = _iso(now)
    return out


def applying_grok_refresh(auth: dict[str, Any], entry_key: str,
                          response: dict[str, Any],
                          now: datetime | None = None) -> dict[str, Any] | None:
    """Grok OIDC 응답을 auth.json의 지정 엔트리에 병합."""
    entry = auth.get(entry_key)
    if not isinstance(entry, dict):
        return None
    access = _s(response.get("access_token"))
    if not access:
        return None
    now = now or datetime.now(UTC)
    new_entry = dict(entry)
    new_entry["key"] = access
    refresh = _s(response.get("refresh_token"))
    if refresh:
        new_entry["refresh_token"] = refresh
    seconds = num(response.get("expires_in"))
    if seconds is not None and seconds > 0:
        expires = now.timestamp() + seconds
        exp_dt = datetime.fromtimestamp(expires, UTC)
    else:
        exp_dt = jwt_expiry(access) or datetime.fromtimestamp(now.timestamp() + 3600, UTC)
    new_entry["expires_at"] = _iso(exp_dt, fractional=True)
    out = dict(auth)
    out[entry_key] = new_entry
    return out


def grok_entry(auth: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """첫 사용 가능한 Grok OIDC 엔트리(key 비어있지 않은 dict)."""
    for k, v in auth.items():
        if not isinstance(v, dict):
            continue
        token = _s(v.get("key"))
        if token:
            return k, v
    return None


def grok_client_id(entry_key: str, entry: dict[str, Any]) -> str | None:
    """엔트리의 oidc_client_id 또는 "issuer::client_id" 키의 client_id."""
    oidc = _s(entry.get("oidc_client_id"))
    if oidc:
        return oidc
    if "::" in entry_key:
        cid = entry_key.split("::", 1)[1].strip()
        if cid:
            return cid
    return None


def codex_access_expiry(auth: dict[str, Any]) -> datetime | None:
    tokens = auth.get("tokens")
    if not isinstance(tokens, dict):
        return None
    token = _s(tokens.get("access_token"))
    return jwt_expiry(token) if token else None


def grok_expiry(entry: dict[str, Any]) -> datetime | None:
    exp = _s(entry.get("expires_at"))
    if exp:
        dt = date_value(exp)
        if dt is not None:
            return dt
    key = _s(entry.get("key"))
    return jwt_expiry(key) if key else None


# ---- AuthRefresh.swift ----


@dataclass
class Access:
    token: str
    account_id: str | None = None


class _Target:
    """갱신 대상 — codex(home 디렉터리) 또는 grok(auth.json 파일)."""

    def __init__(self, kind: str, path: Path) -> None:
        self.kind = kind  # "codex" | "grok"
        self.path = Path(path)

    @property
    def file(self) -> Path:
        return self.path if self.kind == "grok" else self.path / "auth.json"

    @property
    def cooldown_key(self) -> str:
        return f"{self.kind}:{self.file}"

    @property
    def missing_message(self) -> str:
        if self.kind == "codex":
            return "Codex not logged in with ChatGPT"
        return "Grok CLI not logged in"


class AuthRefresh:
    """codex/grok OAuth 갱신기 — 쿨다운 영속화 + auth.json 원자적 쓰기."""

    def __init__(self, *, state_dir: Path | None = None) -> None:
        self._dir = Path(state_dir) if state_dir is not None else STATE_DIR
        self._cooldown_path = self._dir / COOLDOWN_FILENAME
        self._cooldowns: dict[str, Cooldown] = {}
        self._loaded = False
        self._lock = threading.Lock()

    # -- 공개 API ---------------------------------------------------------

    def codex_access(self, *, home: Path | str, force: bool = False) -> Access:
        return self._token(_Target("codex", Path(home)), force=force)

    def grok_access(self, *, file: Path | str, force: bool = False) -> Access:
        return self._token(_Target("grok", Path(file)), force=force)

    # -- 내부 -------------------------------------------------------------

    def _load_cooldowns(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        obj = read_json_file(self._cooldown_path)
        if not obj:
            return
        for k, v in obj.items():
            if isinstance(v, dict):
                self._cooldowns[k] = Cooldown.from_dict(v)

    def _persist_cooldowns(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        doc = {k: c.to_dict() for k, c in self._cooldowns.items()}
        fd, tmp = tempfile.mkstemp(dir=str(self._dir), prefix=".auth-refresh-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(doc, f)
            os.replace(tmp, self._cooldown_path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _current_access(self, target: _Target, auth: dict[str, Any]) -> Access | None:
        if target.kind == "codex":
            tokens = auth.get("tokens")
            if not isinstance(tokens, dict):
                return None
            token = _s(tokens.get("access_token"))
            if not token:
                return None
            return Access(token=token, account_id=_s(tokens.get("account_id")))
        found = grok_entry(auth)
        if found is None:
            return None
        token = _s(found[1].get("key"))
        if not token:
            return None
        return Access(token=token, account_id=None)

    def _expiry(self, target: _Target, auth: dict[str, Any]) -> datetime | None:
        if target.kind == "codex":
            return codex_access_expiry(auth)
        found = grok_entry(auth)
        return grok_expiry(found[1]) if found else None

    def _refresh_token(self, target: _Target, auth: dict[str, Any]) -> str | None:
        if target.kind == "codex":
            tokens = auth.get("tokens")
            if not isinstance(tokens, dict):
                return None
            return _s(tokens.get("refresh_token"))
        found = grok_entry(auth)
        return _s(found[1].get("refresh_token")) if found else None

    def _apply(self, target: _Target, auth: dict[str, Any],
               response: dict[str, Any]) -> dict[str, Any] | None:
        if target.kind == "codex":
            return applying_codex_refresh(auth, response)
        found = grok_entry(auth)
        if found is None:
            return None
        return applying_grok_refresh(auth, found[0], response)

    def _token(self, target: _Target, *, force: bool) -> Access:
        with self._lock:
            self._load_cooldowns()
            auth = read_json_file(target.file)
            if auth is None:
                raise ProviderError.not_configured(target.missing_message)
            expiry = self._expiry(target, auth)
            if not force:
                access = self._current_access(target, auth)
                if access is not None and not needs_refresh(expiry):
                    return access
            refresh = self._refresh_token(target, auth)
            if not refresh:
                access = self._current_access(target, auth)
                # refresh token이 없어도 아직 만료 전이면 그대로 쓴다(leeway 0)
                if access is not None and not needs_refresh(expiry, leeway=0):
                    return access
                raise ProviderError.expired("login expired")

            cooldown = self._cooldowns.get(target.cooldown_key) or Cooldown()
            now = time.time()
            if not cooldown.can_attempt(now):
                access = self._current_access(target, auth)
                if access is not None and not needs_refresh(expiry, leeway=0):
                    return access
                raise ProviderError.expired("login expired")

            # 요청 직전 재읽기 — 공식 CLI의 동시 갱신이 있으면 디스크가 이긴다.
            fresh = read_json_file(target.file)
            if fresh is None:
                raise ProviderError.not_configured(target.missing_message)
            auth = fresh
            used_refresh = self._refresh_token(target, auth)
            if not used_refresh:
                raise ProviderError.expired("login expired")
            if not force:
                access = self._current_access(target, auth)
                if access is not None and not needs_refresh(self._expiry(target, auth)):
                    return access

            status, body = self._post(target, auth, used_refresh)
            text = body.decode("utf-8", errors="replace")
            kind = classify(status, text)
            if kind == "success":
                try:
                    obj = json.loads(text)
                except json.JSONDecodeError:
                    obj = None
                if not isinstance(obj, dict):
                    cooldown.record_transient(now)
                    self._cooldowns[target.cooldown_key] = cooldown
                    self._persist_cooldowns()
                    raise ProviderError.parse("token refresh: not an object") from None
                # in-flight 중 공식 CLI가 refresh token을 회전시켰으면 디스크 유지.
                disk = read_json_file(target.file)
                if disk is not None and self._refresh_token(target, disk) != used_refresh:
                    cooldown.record_success()
                    self._cooldowns[target.cooldown_key] = cooldown
                    self._persist_cooldowns()
                    access = self._current_access(target, disk)
                    if access is not None:
                        return access
                    raise ProviderError.expired("login expired")
                updated = self._apply(target, auth, obj)
                if updated is None:
                    cooldown.record_transient()
                    self._cooldowns[target.cooldown_key] = cooldown
                    self._persist_cooldowns()
                    raise ProviderError.parse("token refresh: missing access_token")
                self._atomic_write_json(updated, target.file)
                cooldown.record_success()
                self._cooldowns[target.cooldown_key] = cooldown
                self._persist_cooldowns()
                access = self._current_access(target, updated)
                if access is None:
                    raise ProviderError.parse(
                        "token refresh: write succeeded but access token missing"
                    )
                return access
            if kind == "permanent":
                cooldown.record_permanent(now)
                self._cooldowns[target.cooldown_key] = cooldown
                self._persist_cooldowns()
                access = self._current_access(target, auth)
                if access is not None and not needs_refresh(self._expiry(target, auth),
                                                            leeway=0):
                    return access
                raise ProviderError.expired("login expired")
            # transient
            cooldown.record_transient(now)
            self._cooldowns[target.cooldown_key] = cooldown
            self._persist_cooldowns()
            access = self._current_access(target, auth)
            if access is not None and not needs_refresh(self._expiry(target, auth),
                                                        leeway=0):
                return access
            raise ProviderError.http(status if status else 503)

    def _post(self, target: _Target, auth: dict[str, Any],
              refresh: str) -> tuple[int, bytes]:
        # grok client id 검증은 요청 생성 전 — parse 오류는 네트워크 오류로
        # 뭉개지 않게 try 밖에서 던진다(Swift guard ... throw와 동일).
        if target.kind == "grok":
            found = grok_entry(auth)
            if found is None or not grok_client_id(found[0], found[1]):
                raise ProviderError.parse("Grok auth.json has no OIDC client id")
        try:
            return self._post_inner(target, auth, refresh)
        except ProviderError:
            raise
        except Exception as e:  # 네트워크 오류 → status 0 (Swift: return (0, Data()))
            logger.debug("token refresh POST failed: %s", type(e).__name__)
            return 0, b""

    def _post_inner(self, target: _Target, auth: dict[str, Any],
                    refresh: str) -> tuple[int, bytes]:
        if target.kind == "codex":
            status, body = ph_http.request(
                "POST",
                CODEX_URL,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                body=json.dumps({
                    "client_id": CODEX_CLIENT_ID,
                    "grant_type": "refresh_token",
                    "refresh_token": refresh,
                }).encode("utf-8"),
                timeout=15,
            )
            return status, body
        # grok — application/x-www-form-urlencoded
        found = grok_entry(auth)
        if found is None:
            raise ProviderError.parse("Grok auth.json has no OIDC client id")
        client_id = grok_client_id(found[0], found[1])
        if not client_id:
            raise ProviderError.parse("Grok auth.json has no OIDC client id")
        form = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            "client_id": client_id,
        }).encode("utf-8")
        return ph_http.request(
            "POST",
            GROK_URL,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            body=form,
            timeout=15,
        )

    @staticmethod
    def _atomic_write_json(obj: dict[str, Any], path: Path) -> None:
        """tmp+rename 원자적 쓰기 — 기존 파일 모드 보존(기본 0o600)."""
        path.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        fd, tmp = tempfile.mkstemp(dir=str(path.parent),
                                   prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            try:
                mode = path.stat().st_mode & 0o777
            except OSError:
                mode = 0o600
            os.chmod(tmp, mode)
            os.replace(tmp, path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
