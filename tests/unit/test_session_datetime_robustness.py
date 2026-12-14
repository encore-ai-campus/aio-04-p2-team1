"""malformed(naive) 타임스탬프 세션 행이 요청 처리를 크래시시키지 않아야 한다.

프로덕션 수동 개입으로 타임존 없는 ISO 문자열이 들어간 세션 행이
get_session_user 비교에서 TypeError를 일으켜 해당 쿠키의 모든 요청이
500이 된 사건의 회귀 테스트. 서버 타임스탬프는 전부 UTC이므로 naive는
UTC로 해석하는 게 유일하게 정당하다."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

from agentcenter.store import Store


def _seed_session(store: Store) -> str:
    store.upsert_oidc_user("iss", "sub", "tester", "t@example.com")
    user = store.get_user_by_oidc("iss", "sub")
    assert user is not None
    token_hash = hashlib.sha256(b"tok").hexdigest()
    store.create_session(user["id"], token_hash, ttl_days=1)
    return token_hash


def test_naive_session_timestamps_do_not_crash(tmp_path):
    store = Store(tmp_path / "t.db")
    token_hash = _seed_session(store)
    # 수동 삽입 사고 재현: tz 마커를 제거한 naive 형식으로 오염
    with store.tx() as c:
        for col in ("created_at", "expires_at", "last_seen_at"):
            # 컬럼은 고정 튜플뿐 — 값은 전부 바인딩한다.
            row = c.execute(
                f"SELECT {col} FROM auth_sessions WHERE id=?",  # noqa: S608
                (token_hash,),
            ).fetchone()
            c.execute(
                f"UPDATE auth_sessions SET {col}=? WHERE id=?",  # noqa: S608
                (str(row[col]).replace("+00:00", ""), token_hash),
            )
    # 크래시 없이 세션을 해석한다 — 유효 세션은 유효하게
    user = store.get_session_user(token_hash, idle_days=1)
    assert user is not None
    assert user["email"] == "t@example.com"


def test_naive_expired_session_is_rejected(tmp_path):
    store = Store(tmp_path / "t.db")
    token_hash = _seed_session(store)
    past = (datetime.now(UTC) - timedelta(days=2)).replace(tzinfo=None).isoformat()
    with store.tx() as c:
        c.execute("UPDATE auth_sessions SET expires_at=? WHERE id=?", (past, token_hash))
    assert store.get_session_user(token_hash) is None
