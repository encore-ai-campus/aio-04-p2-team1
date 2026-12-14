"""The trash feature (skill-trash-v1) was withdrawn on 2026-12-11 by user decision.

The server must refuse list_trash/purge_trash as unknown ops, and the Python collector
must not dispatch them. Existing uninstall/backup/recovery ops are unaffected.
"""

from __future__ import annotations

import pytest
from connector import skill_backup
from connector.skill_ops import SkillOpsEngine

from agentcenter.services import local_skills
from agentcenter.services.local_skills import SkillValidationError, validate_op_payload

PAYLOADS = {
    "list_trash": {"source_id": "claude"},
    "purge_trash": {"source_id": "claude", "backup_id": "a" * 32, "name": "demo",
                    "confirmed": True},
}


@pytest.mark.parametrize("op", sorted(PAYLOADS))
def test_server_refuses_withdrawn_trash_ops(op):
    with pytest.raises(SkillValidationError, match="unknown op"):
        validate_op_payload(op, PAYLOADS[op])
    assert op not in local_skills.READ_OPS and op not in local_skills.WRITE_OPS


def test_existing_skill_ops_remain():
    for op in ("uninstall", "set_enabled", "recovery_status", "restore"):
        assert op in local_skills.READ_OPS | local_skills.WRITE_OPS


@pytest.mark.parametrize("op", sorted(PAYLOADS))
def test_collector_does_not_dispatch_withdrawn_trash_ops(tmp_path, op):
    root = tmp_path / "skills"
    root.mkdir()
    engine = SkillOpsEngine({"claude": root})
    status, result, error = engine.run_op({"id": "op1", "op": op, "payload": PAYLOADS[op]})
    assert status == "failed" and result is None and "unknown op" in error


def test_trash_helpers_are_gone():
    for name in ("trash_items", "purge_trash", "purge_expired_trash", "TRASH_RETENTION"):
        assert not hasattr(skill_backup, name)
