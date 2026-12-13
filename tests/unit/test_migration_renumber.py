"""legacy 장부 renumber 회귀 — 프로덕션에서 관측된 그대로 재현한다.

skill_inspection이 version 22로 기록된 옛 장부에서는 corpus_vectors(현재 22)의
기록이 매 기동 UNIQUE 충돌로 실패해 경고가 반복됐다."""

import logging

from agentcenter.store.db import Store


def test_legacy_v22_skill_inspection_is_renumbered(tmp_path, caplog):
    db = tmp_path / "legacy.db"
    s1 = Store(db)
    with s1.tx() as c:
        # 프로덕션 장부 그대로 — skill_inspection이 22를 점유, corpus_vectors 없음
        c.execute(
            "DELETE FROM schema_migrations WHERE name IN ('skill_inspection','corpus_vectors')"
        )
        c.execute(
            "INSERT OR REPLACE INTO schema_migrations(version,name,applied_at)"
            " VALUES(22,'skill_inspection','2026-12-11T00:08:52')"
        )
    s1.close()

    with caplog.at_level(logging.WARNING, logger="agentcenter.store.migrations"):
        s2 = Store(db)  # 재기동 — renumber + corpus_vectors 기록이 일어난다
        rows = {r["name"]: r["version"] for r in s2.schema_migrations()}
        assert rows["skill_inspection"] == 26
        assert rows["corpus_vectors"] == 22
        # 적용 시각이 보존됐는지
        applied = {r["name"]: r["applied_at"] for r in s2.schema_migrations()}
        assert applied["skill_inspection"] == "2026-12-11T00:08:52"
        s2.close()
    warnings = [
        r.getMessage() for r in caplog.records if "migration record failed" in r.getMessage()
    ]
    assert not warnings, f"UNIQUE 경고가 남아 있다: {warnings}"
