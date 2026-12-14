"""assistant-skill-cards-v1 API — 스트림 done·GET 재조회·본인 설치 상태 갱신 (2026-12-13)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from agentcenter.runtime import skill_cards as sc

from ._helpers import _cookie, _seed
from .test_stream import _event, _frames, _run, _user

A_HASH = "a" * 64


def _own_card(machine_id: str) -> dict:
    item = {"name": "doc-helper", "machine_id": machine_id, "source_id": "codex",
            "package_sha256": A_HASH, "description": "<b>x</b>", "inspection": {}}  # fmt: skip
    return sc.collect("skill_list_own", {"items": [item], "total": 1})[0][0]


def _envelope(run_id: str, cards: list[dict]) -> dict:
    col = sc.CardCollector()
    col.used = True
    for card in cards:
        col.cards[card["key"]] = card
    return col.envelope(run_id, attach=True)


def _world(store):
    oid, op_token, _vw = _seed(store)
    owner, token = _user(store, oid, "cards-a")
    other, other_token = _user(store, oid, "cards-b")
    machine = store.create_machine(oid, "a-pc", owner_user_id=owner[5:])
    store.replace_source_skills(
        oid, machine_id=str(machine["id"]), connector_id="", source_id="codex", path="/s",
        reachable=True,
        skills_rows=[{"name": "doc-helper", "enabled": True, "package_sha256": A_HASH}],
        synced_at="2026-12-13T00:00:00+00:00",
    )  # fmt: skip
    return oid, op_token, owner, token, other, other_token, str(machine["id"])


def test_stream_done_carries_revalidated_cards_and_stays_compatible(api_env) -> None:
    store, app, _svc = api_env
    oid, op_token, owner, token, _other, _ot, machine_id = _world(store)
    run_id = _run(store, oid, owner, status="completed")
    _event(store, oid, run_id, sc.EVENT_TYPE, _envelope(run_id, [_own_card(machine_id)]), 1)
    with TestClient(app) as c:
        mine = _frames(c.get(f"/api/v1/runtime/runs/{run_id}/stream", headers=_cookie(token)).text)
        operator = _frames(
            c.get(f"/api/v1/runtime/runs/{run_id}/stream", headers=_cookie(op_token)).text
        )
    done = [f[1] for f in mine if f[0] == "done"][0]
    # 기존 필드는 그대로 — 새 필드를 모르는 클라이언트도 answer로 동작한다.
    assert {"run_id", "status", "answer", "error_code", "citations"} <= set(done)
    assert done["structured_contracts"] == [sc.CONTRACT]
    assert done["skill_cards"]["status"] == "attached"
    assert done["skill_cards"]["cards"][0]["identity"]["machine_id"] == machine_id
    assert done["skill_cards"]["cards"][0]["description"]["text"] == "<b>x</b>"
    # skill_cards 이벤트는 진행 안내 프레임으로 새지 않는다.
    assert all(f[0] in {"progress", "done"} for f in mine)
    assert not any("cards" in json.dumps(f[1]) for f in mine if f[0] == "progress")
    # operator는 실행을 볼 수 있어도 다른 사람의 본인 기기 카드는 받지 않는다.
    op_done = [f[1] for f in operator if f[0] == "done"][0]
    assert op_done["skill_cards"]["cards"] == [] and op_done["skill_cards"]["redacted_count"] == 1


def test_done_without_card_event_is_null(api_env) -> None:
    store, app, _svc = api_env
    oid, _op, owner, token, *_rest = _world(store)
    run_id = _run(store, oid, owner, status="completed")
    with TestClient(app) as c:
        frames = _frames(
            c.get(f"/api/v1/runtime/runs/{run_id}/stream", headers=_cookie(token)).text
        )
    done = [f[1] for f in frames if f[0] == "done"][0]
    assert done["skill_cards"] is None and done["structured_contracts"] == [sc.CONTRACT]


def test_get_skill_cards_access_and_replay(api_env) -> None:
    store, app, _svc = api_env
    oid, _op, owner, token, _other, other_token, machine_id = _world(store)
    run_id = _run(store, oid, owner, status="completed")
    _event(store, oid, run_id, sc.EVENT_TYPE, _envelope(run_id, [_own_card(machine_id)]), 1)
    url = f"/api/v1/runtime/runs/{run_id}/skill-cards"
    with TestClient(app) as c:
        mine = c.get(url, headers=_cookie(token))
        again = c.get(url, headers=_cookie(token))
        foreign = c.get(url, headers=_cookie(other_token))
    assert mine.status_code == 200 and mine.json()["skill_cards"]["snapshot"] is True
    assert mine.json()["skill_cards"]["cards"] == again.json()["skill_cards"]["cards"]
    assert foreign.status_code == 404


def test_running_run_has_no_cards_yet(api_env) -> None:
    store, app, _svc = api_env
    oid, _op, owner, token, _o, _ot, machine_id = _world(store)
    run_id = _run(store, oid, owner, status="running")
    _event(store, oid, run_id, sc.EVENT_TYPE, _envelope(run_id, [_own_card(machine_id)]), 1)
    with TestClient(app) as c:
        body = c.get(f"/api/v1/runtime/runs/{run_id}/skill-cards", headers=_cookie(token)).json()
    assert body["skill_cards"] is None


def test_install_status_refresh_is_own_only_and_read_only(api_env) -> None:
    store, app, _svc = api_env
    oid, op_token, owner, token, _other, other_token, machine_id = _world(store)
    now = datetime.now(UTC)
    row = store.create_personal_install_consent(
        organization_id=oid, user_id=owner[5:], machine_id=machine_id, skill_source_id="codex",
        planned_folder_name="doc-helper", asset_version_id="v1", package_sha256=A_HASH,
        scan_report_id="r1", risk="low", completeness="complete", license_state="MIT",
        acknowledged_at=now.isoformat(), expires_at=(now + timedelta(hours=1)).isoformat(),
    )  # fmt: skip
    url = f"/api/v1/runtime/skill-cards/install-status/{row['id']}"
    with TestClient(app) as c:
        mine = c.get(url, headers=_cookie(token))
        same_org = c.get(url, headers=_cookie(other_token))
        operator = c.get(url, headers=_cookie(op_token))
        api_key = c.get(url, headers={"X-API-Key": "test-machine-key"})
        missing = c.get("/api/v1/runtime/skill-cards/install-status/nope", headers=_cookie(token))
        after = store.get_personal_install_consent(row["id"])
    assert mine.status_code == 200
    card = mine.json()["card"]
    assert mine.json()["snapshot"] is False
    assert card["display"] == "not_started" and card["consent_id"] == row["id"]
    assert card["machine_name"] == "a-pc"
    assert (
        same_org.status_code == 404 and operator.status_code == 404 and missing.status_code == 404
    )
    assert api_key.status_code in (401, 403)
    assert not after.get("operation_id")


def test_session_history_attaches_cards_to_the_final_answer_only(api_env) -> None:
    from ._helpers import SESSIONS_URL, _create_agent, _idem

    store, app, svc = api_env
    oid, op, _vw = _seed(store)
    op_id = str(store.upsert_oidc_user("https://idp.test", "rt-op")["id"])
    machine = store.create_machine(oid, "op-pc", owner_user_id=op_id)
    env = _envelope("run-h", [_own_card(str(machine["id"]))])
    _event(store, oid, "run-h", sc.EVENT_TYPE, env, 1)
    with TestClient(app) as c:
        agent = _create_agent(c, op)
        sid = c.post(
            SESSIONS_URL, json={"agent_id": agent["id"]}, headers={**_cookie(op), **_idem()}
        ).json()["id"]
        svc.messages[sid] = [
            {"id": "m0", "seq": 0, "role": "user", "run_id": "run-h", "content": "내 스킬"},
            {"id": "m1", "seq": 1, "role": "assistant", "run_id": "run-h", "content": "",
             "tool_calls": '[{"name": "skill_list_own"}]'},
            {"id": "m2", "seq": 2, "role": "assistant", "run_id": "run-h", "content": "doc-helper"},
            {"id": "m3", "seq": 3, "role": "assistant", "run_id": "run-other", "content": "답"},
        ]  # fmt: skip
        items = c.get(f"{SESSIONS_URL}/{sid}/messages", headers=_cookie(op)).json()["items"]
    by_id = {i["id"]: i for i in items}
    assert by_id["m2"]["skill_cards"]["cards"][0]["identity"]["name"] == "doc-helper"
    assert all("skill_cards" not in by_id[k] for k in ("m0", "m1", "m3"))
