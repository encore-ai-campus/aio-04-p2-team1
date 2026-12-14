"""원클릭 설치 스크립트 생성·API 테스트 (디바이스 코드 승인).

검증: 플랫폼별 파일명/에셋, 셸/배치 주입 거부, install key 미내장,
`enroll --device` 사용, 멤버(viewer+) 인증 요구, 잘못된 입력 422.
"""

from __future__ import annotations

import os
import secrets
import stat
import subprocess
import sys
import tomllib

import pytest
from fastapi.testclient import TestClient

from agentcenter.api.app import create_app
from agentcenter.config import Settings
from agentcenter.security import SESSION_COOKIE, hash_token
from agentcenter.services.installer import build_installer
from agentcenter.store.db import Store


@pytest.fixture()
def api_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "agentcenter.db")
    app = create_app(
        settings=Settings(
            mode="debug",
            db_path=tmp_path / "agentcenter.db",
            public_base_url="https://agentcenter.test",
        ),
        store=store,
    )
    yield store, app
    store.close()


def _operator_session(store: Store, *, org_name: str = "OrgInst", sub: str = "op-inst"):
    user = store.upsert_oidc_user(
        "https://idp.test", sub, display_name=sub, email=f"{sub}@example.com"
    )
    org = store.create_organization(org_name)
    store.ensure_membership(str(org["id"]), str(user["id"]), role="operator")
    token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(user["id"], hash_token(token), org_id=str(org["id"]))
    return org, user, token


def test_macos_script_uses_device_code_enrollment() -> None:
    name, mime, body = build_installer("macos", "https://agentcenter.example.com/")
    assert name == "install-agentcenter-collector.command"
    assert mime.startswith("text/x-shellscript")
    assert "agentcenter-collector-macos-universal" in body
    assert "BASE='https://agentcenter.example.com'" in body
    assert 'enroll --url "$BASE" --device' in body
    assert "--token" not in body
    assert "acik_" not in body
    assert "KEY=" not in body
    assert "install-service" in body
    assert body.index('"$NEWBIN" enroll --url "$BASE" --device') < body.index(
        "\nwrite_base_url_config\n"
    ) < body.index('"$BIN" install-service')
    assert "backup_enrollment_state" in body
    assert "restore_enrollment_state" in body
    assert "recover_interrupted_install" in body
    assert "CREDENTIAL_BACKUP" in body
    assert 'mv "$NEWBIN" "$BIN"' in body
    mac_sha = "ac985f2f38daa3a6750a4699cc23081a7c65f4c9f8a1ad3f1ea157b405ac18b7"
    assert f"EXPECTED_SHA256='{mac_sha}'" in body
    assert "sha256sum" in body and "shasum -a 256" in body


def test_windows_and_linux_scripts_use_device_code_enrollment() -> None:
    win, _m, win_body = build_installer("windows", "https://x.test")
    assert win.endswith(".cmd")
    assert "agentcenter-collector-windows-x86_64.exe" in win_body
    assert 'set "BASE=https://x.test"' in win_body
    assert 'enroll --url "%BASE%" --device' in win_body
    assert "--token" not in win_body
    assert "acik_" not in win_body
    assert 'set "KEY=' not in win_body
    assert win_body.index('enroll --url "%BASE%" --device') < win_body.index(
        'echo ==^> Writing collector config'
    ) < win_body.index('"%EXE%" install-service')
    assert 'set "CRED=%CFGDIR%\\credential.json"' in win_body
    assert 'set "CREDBAK=%CRED%.installer-backup"' in win_body
    assert "goto restore_enrollment" in win_body
    assert 'copy /Y "%CRED%" "%CREDBAK%"' in win_body
    assert "013cddd5a7164e4572ddc932aa8effdb04b8d7f65ce76c7203eb09f723db8cd1" in win_body
    assert 'set "CFGDIR=%APPDATA%\\agentcenter"' in win_body
    assert "collector.toml" in win_body
    assert "BASE_PS" in win_body
    assert '"%PART%" enroll --url "%BASE%" --device' in win_body
    assert win_body.index('"%PART%" enroll --url "%BASE%" --device') < win_body.index(
        "taskkill.exe"
    ) < win_body.index('move /Y "%PART%" "%EXE%"')
    assert "$tmp=$p+'.tmp'" in win_body
    assert "[IO.File]::Replace($tmp,$p,[NullString]::Value)" in win_body
    assert "[IO.File]::Move($tmp,$p)" in win_body
    assert 'if not errorlevel 1 set "KILLED=1"' in win_body
    assert "SecurityProtocol" in win_body
    assert "chcp 65001" in win_body
    assert '"%SYS%\\curl.exe"' in win_body
    assert '"%SYS%\\certutil.exe" -hashfile' in win_body
    assert 'set "PART=%EXE%.new.exe"' in win_body and "move /Y" in win_body

    arm, _m2, arm_body = build_installer("linux", "https://x.test", arch="arm")
    assert arm.endswith(".sh")
    assert "linux-aarch64" in arm_body
    assert 'enroll --url "$BASE" --device' in arm_body
    assert "acik_" not in arm_body


def test_windows_interrupted_restore_moves_backups_and_commits_before_cleanup() -> None:
    """Windows 복원은 백업을 소비하고 커밋 후 stale backup을 무시한다."""
    body = build_installer("windows", "https://x.test")[2].replace("\r\n", "\n")
    assert 'set "STATE=%CFGDIR%\\.installer-in-progress"' in body
    assert 'set "STATECOMMIT=%CFGDIR%\\.installer-committed"' in body
    assert 'set "HADCFG=%CFGDIR%\\.installer-had-config"' in body
    assert 'set "HADCRED=%CFGDIR%\\.installer-had-credential"' in body
    assert "call :restore_enrollment_state" in body
    assert 'copy /Y "%CFGBAK%" "%CFG%"' in body
    assert 'copy /Y "%CREDBAK%" "%CRED%"' in body
    assert 'move /Y "%STATE%" "%STATECOMMIT%"' in body
    assert ':missing_config_backup\nset "RESTORE_FAILED=1"' in body
    assert ':missing_credential_backup\nset "RESTORE_FAILED=1"' in body
    assert 'move /Y "%CFGBAK%" "%CFG%"' not in body
    assert 'move /Y "%CREDBAK%" "%CRED%"' not in body

    binary_index = body.index('move /Y "%PART%" "%EXE%"')
    commit_index = body.index('move /Y "%STATE%" "%STATECOMMIT%"')
    cleanup_index = body.index('if exist "%CFGBAK%" del /f /q "%CFGBAK%"', commit_index)
    assert binary_index < commit_index < cleanup_index

    restore = body[body.index("\n:restore_enrollment_state\n"):body.index("\n:fail\n")]
    cfg_copy = restore.index('copy /Y "%CFGBAK%" "%CFG%"')
    cfg_done = restore.index('echo 1>"%CFGDONE%"', cfg_copy)
    assert cfg_copy < cfg_done < restore.index('del /f /q "%CFGBAK%"', cfg_done)
    cred_copy = restore.index('copy /Y "%CREDBAK%" "%CRED%"')
    cred_done = restore.index('echo 1>"%CREDDONE%"', cred_copy)
    assert cred_copy < cred_done < restore.index('del /f /q "%CREDBAK%"', cred_done)


def test_posix_commits_enrollment_before_backup_cleanup() -> None:
    body = build_installer("macos", "https://x.test")[2]
    write_index = body.index("\nwrite_base_url_config\n")
    commit_index = body.index("ENROLL_STATE_COMMITTED=1", write_index)
    cleanup_index = body.index('rm -f "$CONFIG_BACKUP" "$CREDENTIAL_BACKUP"', write_index)
    assert write_index < commit_index < cleanup_index


def test_rejects_injection_attempts() -> None:
    with pytest.raises(ValueError):
        build_installer("macos", "file:///etc/passwd")
    with pytest.raises(ValueError):
        build_installer("plan9", "https://x.test")
    for bad in (
        "https://x/%PATH%",
        "https://x/a&calc",
        "https://x/a(b)",
        "https://x/?a=1",
        "https://x/a b",
        "http://agentcenter.example.com",
    ):
        with pytest.raises(ValueError):
            build_installer("windows", bad)
    # loopback http는 로컬 개발용으로 허용한다.
    assert "http://127.0.0.1:8000" in build_installer("macos", "http://127.0.0.1:8000")[2]
    assert "http://localhost:8000" in build_installer("macos", "http://localhost:8000")[2]


def test_scripts_exit_codes_and_installer_persistence() -> None:
    """device code는 비밀이 아니며 승인 실패 후 재실행이 필요하므로 스크립트를 남긴다."""
    _n, _m, mac = build_installer("macos", "https://x.test")
    assert 'rm -f -- "$0"' not in mac
    win = build_installer("windows", "https://x.test")[2]
    assert "exit /b 0" in win and "exit /b 1" in win
    assert 'del /f /q "%~f0"' not in win


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX installer execution test")
def test_posix_script_writes_and_updates_base_url_config(tmp_path) -> None:
    """실행 산출물 기준: 새 설치와 재설치 모두 collector.toml의 base_url을 맞춘다."""
    base = "http://127.0.0.1:8765"
    _name, _mime, body = build_installer("macos", base)
    script = tmp_path / "install-agentcenter-collector.command"
    script.write_text(body)

    home = tmp_path / "home"
    stubbin = tmp_path / "stubbin"
    home.mkdir()
    stubbin.mkdir()
    fake_collector = tmp_path / "fake-collector"
    fake_collector.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = enroll ] && [ \"$FAIL_ENROLL\" = 1 ]; then exit 1; fi\n"
        "exit 0\n"
    )
    fake_collector.chmod(0o755)
    (stubbin / "curl").write_text(
        "#!/bin/sh\n"
        "out=\"\"\n"
        "while [ $# -gt 0 ]; do\n"
        "  if [ \"$1\" = \"-o\" ]; then shift; out=\"$1\"; fi\n"
        "  shift\n"
        "done\n"
        "cp \"$FAKE_COLLECTOR\" \"$out\"\n"
    )
    (stubbin / "shasum").write_text(
        "#!/bin/sh\necho ac985f2f38daa3a6750a4699cc23081a7c65f4c9f8a1ad3f1ea157b405ac18b7\n"
    )
    (stubbin / "sha256sum").write_text(
        "#!/bin/sh\necho ac985f2f38daa3a6750a4699cc23081a7c65f4c9f8a1ad3f1ea157b405ac18b7\n"
    )
    (stubbin / "xattr").write_text("#!/bin/sh\nexit 0\n")
    for name in ("curl", "shasum", "sha256sum", "xattr"):
        (stubbin / name).chmod(0o755)

    env = dict(os.environ)
    env.update(
        {
            "HOME": str(home),
            "PATH": f"{stubbin}:/usr/bin:/bin:/usr/sbin:/sbin",
            "FAKE_COLLECTOR": str(fake_collector),
        }
    )
    result = subprocess.run(  # noqa: S603 - 테스트 전용 고정 argv
        ["/bin/sh", str(script)],
        env=env,
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    if sys.platform == "darwin":
        config = home / "Library/Application Support/agentcenter/collector.toml"
    else:
        config = home / ".config/agentcenter/collector.toml"
    assert config.read_text() == f"base_url = '{base}'\n"
    assert stat.S_IMODE(config.stat().st_mode) == 0o600

    config.write_text("base_url = 'https://old.example.com'\nlog_level = 'debug'\n")
    result = subprocess.run(  # noqa: S603 - 테스트 전용 고정 argv
        ["/bin/sh", str(script)],
        env=env,
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert config.read_text() == f"base_url = '{base}'\nlog_level = 'debug'\n"

    original = "base_url = 'https://existing.example.com'\nlog_level = 'debug'\n"
    config.write_text(original)
    env["FAIL_ENROLL"] = "1"
    result = subprocess.run(  # noqa: S603 - 테스트 전용 고정 argv
        ["/bin/sh", str(script)],
        env=env,
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert result.returncode != 0
    assert config.read_text() == original
    env.pop("FAIL_ENROLL")

    config.write_text("[sources]\nclaude = false\n")
    result = subprocess.run(  # noqa: S603 - 테스트 전용 고정 argv
        ["/bin/sh", str(script)],
        env=env,
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    parsed = tomllib.loads(config.read_text())
    assert parsed["base_url"] == base
    assert parsed["sources"]["claude"] is False

    for quoted in ('"base_url"', "'base_url'"):
        config.write_text(f"{quoted} = 'https://old.example.com'\n[sources]\nclaude = false\n")
        result = subprocess.run(  # noqa: S603 - 테스트 전용 고정 argv
            ["/bin/sh", str(script)],
            env=env,
            text=True,
            capture_output=True,
            timeout=20,
            check=False,
        )
        assert result.returncode == 0, result.stderr + result.stdout
        parsed = tomllib.loads(config.read_text())
        assert parsed["base_url"] == base
        assert parsed["sources"]["claude"] is False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX installer execution test")
def test_posix_config_write_failure_restores_credential(tmp_path) -> None:
    """등록 성공 후 base_url 쓰기가 실패하면 기존 config/credential로 돌아간다."""
    base = "http://127.0.0.1:8765"
    script = tmp_path / "install-agentcenter-collector.command"
    script.write_text(build_installer("macos", base)[2])
    home = tmp_path / "home"
    stubbin = tmp_path / "stubbin"
    config_dir = (
        home / "Library/Application Support/agentcenter"
        if sys.platform == "darwin"
        else home / ".config/agentcenter"
    )
    config_dir.mkdir(parents=True)
    stubbin.mkdir()
    config = config_dir / "collector.toml"
    credential = config_dir / "credential.json"
    original_config = "base_url = 'https://old.example.com'\nlog_level = 'debug'\n"
    original_credential = '{"token":"old-credential"}\n'
    config.write_text(original_config)
    credential.write_text(original_credential)
    credential.chmod(0o600)

    fake_collector = tmp_path / "fake-collector"
    fake_collector.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = enroll ]; then\n"
        "  if [ \"$(uname -s)\" = Darwin ]; then "
        "d=\"$HOME/Library/Application Support/agentcenter\"; "
        "else d=\"${XDG_CONFIG_HOME:-$HOME/.config}/agentcenter\"; fi\n"
        "  mkdir -p \"$d\"\n"
        "  printf '%s\\n' '{\"token\":\"new-credential\"}' > \"$d/credential.json\"\n"
        "fi\n"
        "exit 0\n"
    )
    fake_collector.chmod(0o755)
    (stubbin / "curl").write_text(
        "#!/bin/sh\n"
        "out=\"\"\n"
        "while [ $# -gt 0 ]; do\n"
        "  if [ \"$1\" = \"-o\" ]; then shift; out=\"$1\"; fi\n"
        "  shift\n"
        "done\n"
        "cp \"$FAKE_COLLECTOR\" \"$out\"\n"
    )
    (stubbin / "shasum").write_text(
        "#!/bin/sh\necho ac985f2f38daa3a6750a4699cc23081a7c65f4c9f8a1ad3f1ea157b405ac18b7\n"
    )
    (stubbin / "sha256sum").write_text(
        "#!/bin/sh\necho ac985f2f38daa3a6750a4699cc23081a7c65f4c9f8a1ad3f1ea157b405ac18b7\n"
    )
    (stubbin / "awk").write_text(
        "#!/bin/sh\n"
        "case \" $* \" in\n"
        "  *collector.toml*) exit 1 ;;\n"
        "esac\n"
        "exec /usr/bin/awk \"$@\"\n"
    )
    (stubbin / "xattr").write_text("#!/bin/sh\nexit 0\n")
    for name in ("curl", "shasum", "sha256sum", "awk", "xattr"):
        (stubbin / name).chmod(0o755)
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(home),
            "PATH": f"{stubbin}:/usr/bin:/bin:/usr/sbin:/sbin",
            "FAKE_COLLECTOR": str(fake_collector),
        }
    )

    result = subprocess.run(  # noqa: S603 - 테스트 전용 고정 argv
        ["/bin/sh", str(script)],
        env=env,
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )

    assert result.returncode != 0
    assert config.read_text() == original_config
    assert credential.read_text() == original_credential
    assert not (config_dir / "collector.toml.installer-backup").exists()
    assert not (config_dir / "credential.json.installer-backup").exists()


def test_api_installer_requires_auth(api_env) -> None:
    """무인증 요청은 401 — 수집기 설치 진입점은 조직 멤버만 연다."""
    _store, app = api_env
    with TestClient(app) as c:
        r = c.post("/api/v1/collector/installer", json={"os": "macos"})
        assert r.status_code == 401


def test_api_installer_uses_device_flow_without_install_key(api_env) -> None:
    """operator 세션 → 스크립트는 device enrollment를 쓰고 install key를 만들지 않는다."""
    store, app = api_env
    org, _user, sess = _operator_session(store)
    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, sess)
        r = c.post("/api/v1/collector/installer", json={"os": "macos"})
        assert r.status_code == 200, r.text
        assert r.headers["content-disposition"].endswith(
            'filename="install-agentcenter-collector.command"'
        )
        assert 'enroll --url "$BASE" --device' in r.text
        assert "acik_" not in r.text
        assert "--token" not in r.text
        assert store.list_install_keys(str(org["id"])) == []

        r = c.post("/api/v1/collector/installer", json={"os": "linux", "arch": "sparc"})
        assert r.status_code == 422
        assert store.list_install_keys(str(org["id"])) == []


def test_api_bad_public_base_url_rejected(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("AGENTCENTER_API_KEY", "test-machine-key")
    store = Store(tmp_path / "bad.db")
    app = create_app(
        settings=Settings(
            mode="debug", db_path=tmp_path / "bad.db", public_base_url="https://bad host"
        ),
        store=store,
    )
    try:
        org = store.create_organization("BadOrg")
        user = store.upsert_oidc_user(
            "https://idp.test",
            "op-bad",
            display_name="op-bad",
            email="op-bad@example.com",
        )
        store.ensure_membership(str(org["id"]), str(user["id"]), role="operator")
        token = "sess_" + secrets.token_urlsafe(24)
        store.create_session(user["id"], hash_token(token), org_id=str(org["id"]))
        with TestClient(app) as c:
            c.cookies.set(SESSION_COOKIE, token)
            r = c.post("/api/v1/collector/installer", json={"os": "macos"})
            assert r.status_code == 422
    finally:
        store.close()


def test_api_installer_allows_member_viewer(api_env) -> None:
    """viewer도 멤버십만 있으면 발급 가능 — 스크립트에는 credential이 없고
    등록은 device verify 승인(멤버 개방)으로 완결된다(skill-ops-authz-v2 정합).
    install key는 여전히 발급하지 않는다."""
    store, app = api_env
    user = store.upsert_oidc_user(
        "https://idp.test", "view-inst", display_name="v", email="v@example.com"
    )
    org = store.create_organization("OrgViewer")
    store.ensure_membership(str(org["id"]), str(user["id"]), role="viewer")
    token = "sess_" + secrets.token_urlsafe(24)
    store.create_session(user["id"], hash_token(token), org_id=str(org["id"]))
    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, token)
        r = c.post("/api/v1/collector/installer", json={"os": "macos"})
        assert r.status_code == 200, r.text
        assert store.list_install_keys(str(org["id"])) == []


def test_api_installer_api_key_principal(api_env) -> None:
    """env API 키 principal은 operator로 취급 — 200, install key는 발급하지 않는다."""
    store, app = api_env
    org = store.create_organization("OrgKey")
    with TestClient(app) as c:
        r = c.post(
            "/api/v1/collector/installer",
            json={"os": "linux"},
            headers={"Authorization": "Bearer test-machine-key"},
        )
        assert r.status_code == 200, r.text
        assert 'enroll --url "$BASE" --device' in r.text
        assert store.list_install_keys(str(org["id"])) == []


def test_unpinned_release_is_rejected(api_env, monkeypatch) -> None:
    """해시 맵에 없는 릴리스 태그는 설치 스크립트를 발급하지 않는다."""
    from agentcenter.services import installer

    monkeypatch.setattr(installer, "_RELEASE", "collector-v9.9.9")
    with pytest.raises(ValueError):
        installer.build_installer("macos", "https://x.test")

    store, app = api_env
    _org, _user, sess = _operator_session(store)
    with TestClient(app) as c:
        c.cookies.set(SESSION_COOKIE, sess)
        r = c.post("/api/v1/collector/installer", json={"os": "macos"})
        assert r.status_code == 422


def test_asset_url_map_and_sha_map_keys_stay_in_sync() -> None:
    """에셋은 있는데 sha가 낡거나 없는 조합(반대도)을 금지한다 —
    누락은 404 설치 실패, sha 불일치는 체크섬 중단으로 이어진다."""
    from agentcenter.services import installer

    url_names = {url.rsplit("/", 1)[-1] for url in installer._ASSETS.values()}
    assert url_names == set(installer._ASSET_SHA256)
