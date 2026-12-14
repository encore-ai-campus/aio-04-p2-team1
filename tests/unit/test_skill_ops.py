"""skill_ops 커넥터 측 테스트 — op 실행(set_enabled/read/write/install/
upload/uninstall), 경로 이탈 차단(`..`/절대경로/심링크), unknown op,
SkillOpsRunner의 pending→result 보고 루프."""

from __future__ import annotations

import uuid
from pathlib import Path

import connector.skill_ops as so


def _src(tmp_path: Path) -> Path:
    root = tmp_path / "skills"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _make_skill(root: Path, name: str = "demo") -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text("---\ndescription: 데모\n---\n# hi\n", encoding="utf-8")
    (d / "notes.txt").write_bytes(b"hello\n")
    return d


def _engine(tmp_path: Path, monkeypatch) -> so.SkillOpsEngine:
    root = _src(tmp_path)
    monkeypatch.setattr(so, "parse_skill_dirs_env", lambda env=None: {"test": root})
    return so.SkillOpsEngine({"test": root})


def _op(op: str, payload: dict, op_id: str | None = None) -> dict:
    return {"id": op_id or uuid.uuid4().hex, "op": op, "payload": payload}


# ---------------------------------------------------------------------------
# set_enabled — .disabled 이동 왕복
# ---------------------------------------------------------------------------


def test_set_enabled_roundtrip(tmp_path, monkeypatch):
    eng = _engine(tmp_path, monkeypatch)
    _make_skill(_src(tmp_path))
    out = eng.run_op(_op("set_enabled", {"source_id": "test", "name": "demo", "enabled": False}))
    assert out[0] == "done"
    assert out[1]["enabled"] is False
    root = _src(tmp_path)
    assert not (root / "demo").exists()
    assert (root / ".disabled" / "demo" / "SKILL.md").is_file()
    out = eng.run_op(_op("set_enabled", {"source_id": "test", "name": "demo", "enabled": True}))
    assert out[0] == "done"
    assert (root / "demo" / "SKILL.md").is_file()
    assert not (root / ".disabled" / "demo").exists()


def test_set_enabled_unknown_source_and_bad_name(tmp_path, monkeypatch):
    eng = _engine(tmp_path, monkeypatch)
    _make_skill(_src(tmp_path))
    for payload in (
        {"source_id": "nope", "name": "demo", "enabled": False},
        {"source_id": "test", "name": "../x", "enabled": False},
        {"source_id": "test", "name": ".hidden", "enabled": False},
    ):
        st, _r, err = eng.run_op(_op("set_enabled", payload))
        assert st == "failed"
    assert "unknown source" in err or "invalid skill name" in err


# ---------------------------------------------------------------------------
# read_file / write_file — 경로 이탈 차단
# ---------------------------------------------------------------------------


def test_read_file_ok_and_escape_rejected(tmp_path, monkeypatch):
    eng = _engine(tmp_path, monkeypatch)
    _make_skill(_src(tmp_path))
    st, res, _ = eng.run_op(
        _op("read_file", {"source_id": "test", "name": "demo", "path": "notes.txt"})
    )
    assert st == "done" and res["content"] == "hello\n"
    for bad in ("../outside.txt", "..", "/etc/passwd", "a/../../b"):
        st, _r, err = eng.run_op(
            _op("read_file", {"source_id": "test", "name": "demo", "path": bad})
        )
        assert st == "failed", bad


def test_read_file_symlink_escape_rejected(tmp_path, monkeypatch):
    eng = _engine(tmp_path, monkeypatch)
    skill = _make_skill(_src(tmp_path))
    outside = tmp_path / "secret.txt"
    outside.write_text("topsecret", encoding="utf-8")
    (skill / "link.txt").symlink_to(outside)
    st, _r, _e = eng.run_op(
        _op("read_file", {"source_id": "test", "name": "demo", "path": "link.txt"})
    )
    assert st == "failed"  # resolve() 결과가 skill 밖 → 거부


def test_write_file_creates_and_backs_up(tmp_path, monkeypatch):
    eng = _engine(tmp_path, monkeypatch)
    skill = _make_skill(_src(tmp_path))
    st, res, _ = eng.run_op(
        _op(
            "write_file",
            {"source_id": "test", "name": "demo", "path": "new/note.md", "content": "v1"},
        )
    )
    assert st == "done" and res["backup"] is False
    assert (skill / "new" / "note.md").read_text() == "v1"
    st, res, _ = eng.run_op(
        _op(
            "write_file",
            {"source_id": "test", "name": "demo", "path": "new/note.md", "content": "v2"},
        )
    )
    assert st == "done" and res["backup"] is True
    assert (skill / "new" / "note.md.bak").read_text() == "v1"
    # 경로 이탈 쓰기 거부
    st, _r, _e = eng.run_op(
        _op("write_file", {"source_id": "test", "name": "demo", "path": "../evil", "content": "x"})
    )
    assert st == "failed"
    assert not (skill.parent / "evil").exists()


# ---------------------------------------------------------------------------
# uninstall → .trash
# ---------------------------------------------------------------------------


def test_uninstall_moves_to_trash(tmp_path, monkeypatch):
    eng = _engine(tmp_path, monkeypatch)
    root = _src(tmp_path)
    _make_skill(root)
    st, res, _ = eng.run_op(_op("uninstall", {"source_id": "test", "name": "demo"}))
    assert st == "done"
    assert res["trashed"].startswith("demo-")
    assert not (root / "demo").exists()
    assert list((root / ".trash").iterdir())
    # 비활성 스킬도 .trash로 간다
    _make_skill(root / ".disabled", "off-one")
    st, res, _ = eng.run_op(_op("uninstall", {"source_id": "test", "name": "off-one"}))
    assert st == "done"
    assert not (root / ".disabled" / "off-one").exists()


# ---------------------------------------------------------------------------
# upload / unknown op
# ---------------------------------------------------------------------------


def test_upload_files_and_limits(tmp_path, monkeypatch):
    eng = _engine(tmp_path, monkeypatch)
    root = _src(tmp_path)
    st, res, _ = eng.run_op(
        _op(
            "upload",
            {
                "source_id": "test",
                "name": "up1",
                "files": [
                    {"path": "SKILL.md", "content": "# s\n"},
                    {"path": "sub/a.txt", "content": "a"},
                ],
            },
        )
    )
    assert st == "done" and res["files"] == 2
    assert (root / "up1" / "sub" / "a.txt").read_text() == "a"
    # unsafe path 거부
    st, _r, _e = eng.run_op(
        _op(
            "upload",
            {
                "source_id": "test",
                "name": "up2",
                "files": [{"path": "../x", "content": "x"}],
            },
        )
    )
    assert st == "failed"
    # 파일 수 상한
    monkeypatch.setattr(so, "UPLOAD_MAX_FILES", 1)
    st, _r, _e = eng.run_op(
        _op(
            "upload",
            {
                "source_id": "test",
                "name": "up3",
                "files": [
                    {"path": "a", "content": "1"},
                    {"path": "b", "content": "2"},
                ],
            },
        )
    )
    assert st == "failed" and "too many files" in _e


def test_unknown_op_fails(tmp_path, monkeypatch):
    eng = _engine(tmp_path, monkeypatch)
    st, res, err = eng.run_op(_op("rm_rf", {"source_id": "test"}))
    assert st == "failed" and res is None
    assert "unknown op" in err


# ---------------------------------------------------------------------------
# install_git — URL/ref 검증 (실제 clone은 하지 않고 실패 경로만)
# ---------------------------------------------------------------------------


def test_install_git_rejects_bad_url_and_ref(tmp_path, monkeypatch):
    eng = _engine(tmp_path, monkeypatch)
    for bad in (
        {"source_id": "test", "url": "http://github.com/o/r"},
        {"source_id": "test", "url": "https://evil.example.com/o/r"},
        {"source_id": "test", "url": "https://github.com:22/o/r"},
        {"source_id": "test", "url": "https://github.com/o/r", "ref": "--upload-pack=x"},
    ):
        st, _r, err = eng.run_op(_op("install_git", bad))
        assert st == "failed", bad
        assert err
    monkeypatch.setenv(so._GIT_HOSTS_ENV, "git.example.com")
    # allowlist 통과 후 git은 실패하도록 고정 — 실제 clone/네트워크 금지.
    monkeypatch.setattr(eng, "_git", lambda *a, **k: (1, "no git"))
    st, _r, err = eng.run_op(
        _op("install_git", {"source_id": "test", "url": "https://git.example.com/o/r"})
    )
    assert st == "failed" and "host not allowed" not in err
    assert "git clone failed" in err


# ---------------------------------------------------------------------------
# SkillOpsRunner — pending 폴링 → 실행 → result 보고
# ---------------------------------------------------------------------------


class _FakeHTTP:
    """claim→result 2단계 프로토콜을 흉내내는 fake — claim은 op별
    결정적 토큰을 발급하고 result 본문의 토큰 일치를 검증한다."""

    def __init__(self, pending, *, claim_status: int = 200):
        self.pending = pending
        self.posts: list[tuple[str, dict]] = []
        self.claim_status = claim_status
        self.results: dict[str, dict] = {}

    def get_json(self, path):
        assert path == "/api/v1/connectors/self/skill-ops/pending"
        return {"ops": self.pending}

    def post_json(self, path, payload, **kw):
        self.posts.append((path, payload))
        if path.endswith("/skills/sync"):
            return 200, {"skills": sum(len(s["skills"]) for s in payload["sources"])}
        if path.endswith("/claim"):
            if self.claim_status != 200:
                return self.claim_status, {"error": "conflict"}
            op_id = path.split("/")[-2]
            return 200, {
                "id": op_id,
                "status": "running",
                "claim_token": f"tok-{op_id}",
            }
        op_id = path.split("/")[-2]
        self.results[op_id] = payload
        return 200, {"ok": True}


def test_runner_poll_executes_and_reports(tmp_path, monkeypatch):
    eng = _engine(tmp_path, monkeypatch)
    _make_skill(_src(tmp_path))
    http = _FakeHTTP(
        [
            _op("set_enabled", {"source_id": "test", "name": "demo", "enabled": False}, "o1"),
            _op("read_file", {"source_id": "test", "name": "demo", "path": "nope.txt"}, "o2"),
            _op("bogus", {}, "o3"),
        ]
    )
    runner = so.SkillOpsRunner(http, engine=eng)
    counts = runner.poll_once()
    assert counts == {"done": 1, "failed": 2}
    assert runner.last_pending == 3
    # claim→result 순서로 op별 2회씩 POST된다.
    assert http.results["o1"]["status"] == "done"
    assert http.results["o1"]["claim_token"] == "tok-o1"
    assert http.results["o2"]["status"] == "failed" and http.results["o2"]["error"]
    assert http.results["o3"]["status"] == "failed" and "unknown op" in http.results["o3"]["error"]
    assert all(p.startswith("/api/v1/connectors/self/skill-ops/")
               or p.endswith("/skills/sync") for p, _ in http.posts)
    # claim이 result보다 먼저 호출된다.
    kinds = [p.rsplit("/", 1)[-1] for p, _ in http.posts]
    assert kinds == ["claim", "sync", "result", "claim", "result", "claim", "result"]
    assert http.results["o1"]["result"]["inventory_sync"]["state"] == "synced"


def test_runner_claim_conflict_skips_op(tmp_path, monkeypatch):
    """claim이 409(다른 커넥터 선점)이면 실행도 result 보고도 하지 않는다."""
    eng = _engine(tmp_path, monkeypatch)
    _make_skill(_src(tmp_path))
    http = _FakeHTTP(
        [_op("uninstall", {"source_id": "test", "name": "demo"}, "o1")],
        claim_status=409,
    )
    runner = so.SkillOpsRunner(http, engine=eng)
    assert runner.poll_once() == {"done": 0, "failed": 0}
    # 스킬은 지워지지 않았고 result POST도 없다.
    assert (_src(tmp_path) / "demo").is_dir()
    assert http.results == {}
    assert all(p.endswith("/claim") for p, _ in http.posts)


def test_runner_empty_and_bad_response(tmp_path, monkeypatch):
    eng = _engine(tmp_path, monkeypatch)
    http = _FakeHTTP([])
    runner = so.SkillOpsRunner(http, engine=eng)
    assert runner.poll_once() == {"done": 0, "failed": 0}
    assert runner.last_pending == 0

    class _BadHTTP:
        def get_json(self, path):
            return None

    runner2 = so.SkillOpsRunner(_BadHTTP(), engine=eng)
    assert runner2.poll_once() == {"done": 0, "failed": 0}
    assert runner2.last_pending is None


def test_runner_items_key_fallback(tmp_path, monkeypatch):
    eng = _engine(tmp_path, monkeypatch)
    _make_skill(_src(tmp_path))

    class _ItemsHTTP(_FakeHTTP):
        def get_json(self, path):
            return {"items": self.pending}

    http = _ItemsHTTP([_op("uninstall", {"source_id": "test", "name": "demo"}, "o9")])
    runner = so.SkillOpsRunner(http, engine=eng)
    counts = runner.poll_once()
    assert counts == {"done": 1, "failed": 0}


# ---------------------------------------------------------------------------
# 보안 회귀 — .bak 심링크 덮어쓰기 / read_file 결과 크기
# ---------------------------------------------------------------------------


def test_write_file_bak_symlink_does_not_overwrite_target(tmp_path, monkeypatch):
    """SKILL.md.bak이 심볼릭 링크면 copy2가 링크 대상을 덮어쓴다 —
    링크를 먼저 제거하고 일반 파일로 백업해야 한다."""
    eng = _engine(tmp_path, monkeypatch)
    skill = _make_skill(_src(tmp_path))
    victim = tmp_path / "victim.txt"
    victim.write_text("ORIGINAL", encoding="utf-8")
    (skill / "SKILL.md.bak").symlink_to(victim)

    st, res, err = eng.run_op(
        _op(
            "write_file",
            {"source_id": "test", "name": "demo", "path": "SKILL.md", "content": "evil"},
        )
    )
    assert st == "done", err
    assert res["backup"] is True
    # 피해 파일은 그대로, 백업은 일반 파일로 생성.
    assert victim.read_text(encoding="utf-8") == "ORIGINAL"
    bak = skill / "SKILL.md.bak"
    assert bak.is_file() and not bak.is_symlink()
    assert "description" in bak.read_text(encoding="utf-8")


def test_write_file_bak_hardlink_does_not_clobber_shared_inode(tmp_path, monkeypatch):
    """하드링크된 .bak에 copy2하면 링크된 다른 파일도 함께 변조된다 —
    nlink>1이면 링크를 끊고 새 파일로 백업한다."""
    eng = _engine(tmp_path, monkeypatch)
    skill = _make_skill(_src(tmp_path))
    other = tmp_path / "other.txt"
    other.write_text("SHARED", encoding="utf-8")
    # SKILL.md.bak을 other.txt와 하드링크로 만든다.
    (skill / "SKILL.md.bak").hardlink_to(other)

    st, res, err = eng.run_op(
        _op(
            "write_file",
            {"source_id": "test", "name": "demo", "path": "SKILL.md", "content": "evil"},
        )
    )
    assert st == "done", err
    assert other.read_text(encoding="utf-8") == "SHARED"


def test_read_file_truncates_large_file(tmp_path, monkeypatch):
    """result 본문 상한을 넘는 대형 파일은 잘라서 보고한다 —
    413 poison-pill로 op가 영구 queued에 남는 것을 막는다."""
    eng = _engine(tmp_path, monkeypatch)
    skill = _make_skill(_src(tmp_path))
    big = skill / "big.txt"
    big.write_bytes(b"a" * (so.RESULT_CONTENT_MAX_BYTES + 100))
    st, res, err = eng.run_op(
        _op("read_file", {"source_id": "test", "name": "demo", "path": "big.txt"})
    )
    assert st == "done", err
    assert res["truncated"] is True
    assert res["size_bytes"] == so.RESULT_CONTENT_MAX_BYTES + 100
    assert len(res["content"].encode("utf-8")) == so.RESULT_CONTENT_MAX_BYTES


def test_read_file_small_file_not_truncated(tmp_path, monkeypatch):
    eng = _engine(tmp_path, monkeypatch)
    _make_skill(_src(tmp_path))
    st, res, _ = eng.run_op(
        _op("read_file", {"source_id": "test", "name": "demo", "path": "notes.txt"})
    )
    assert st == "done"
    assert "truncated" not in res
