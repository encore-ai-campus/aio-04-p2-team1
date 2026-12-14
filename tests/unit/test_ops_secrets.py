"""ops.secrets — _FILE 비밀 참조 로더·계약 이름 매핑 테스트 (T009)."""

from __future__ import annotations

import os

import pytest

from agentcenter.ops.secrets import (
    SecretFileError,
    apply_contract_env,
    mask_secret,
    read_secret_file,
    secret_file_refs,
)


def test_read_secret_file_strips_trailing_newline(tmp_path) -> None:
    f = tmp_path / "sec"
    f.write_text("s3cr3t-value\n")
    assert read_secret_file(f) == "s3cr3t-value"


def test_read_secret_file_missing_raises_without_content(tmp_path) -> None:
    with pytest.raises(SecretFileError) as ei:
        read_secret_file(tmp_path / "nope")
    # 오류 메시지에 파일 "내용"이 아니라 경로만 있어야 한다.
    assert "nope" in str(ei.value)


def test_read_secret_file_empty_rejected(tmp_path) -> None:
    f = tmp_path / "empty"
    f.write_text("   \n")
    with pytest.raises(SecretFileError):
        read_secret_file(f)


def test_apply_contract_env_non_utf8_optional_file_not_silently_skipped(tmp_path) -> None:
    """손상된(비-UTF-8) 선택 비밀 파일은 optional 스킵에 흡수되면 안 된다 —
    디코딩 실패는 그대로 전파돼 기동을 막아야 한다(fail-closed 패리티).
    optional 스킵 계약은 '파일 부재·빈 파일' 두 상태만 전제한다."""
    f = tmp_path / "keys16"
    f.write_bytes('{"k":"v"}'.encode("utf-16"))  # BOM 0xff 0xfe → invalid utf-8
    with pytest.raises(UnicodeDecodeError):
        apply_contract_env(env={"AGENTCENTER_ENCRYPTION_KEYS_FILE": str(f)}, export=False)


def test_secret_file_refs_collects_only_file_vars() -> None:
    env = {
        "DATABASE_URL_FILE": "/run/secrets/db",
        "OTHER_FILE": "/x",  # 계약 외 *_FILE — 무시돼야 한다
        "PLAIN": "v",
        "EMPTY_FILE": "",
    }
    refs = secret_file_refs(env)
    assert refs == {"DATABASE_URL_FILE": "/run/secrets/db"}


def test_apply_contract_env_maps_file_secret(monkeypatch, tmp_path) -> None:
    secret = tmp_path / "oidc_secret"
    secret.write_text("oidc-s3cr3t\n")
    monkeypatch.setenv("OIDC_CLIENT_SECRET_FILE", str(secret))
    monkeypatch.delenv("AGENTCENTER_OIDC_CLIENT_SECRET", raising=False)
    resolved = apply_contract_env(export=True)
    assert resolved["OIDC_CLIENT_SECRET"] == "oidc-s3cr3t"
    assert os.environ["AGENTCENTER_OIDC_CLIENT_SECRET"] == "oidc-s3cr3t"
    # *_FILE 경로 env는 지우지 않는다 — recovery_epoch 등 경로 참조가
    # 파일 "내용"이 아니라 경로를 필요로 하는 소비자가 있다.
    assert os.environ["OIDC_CLIENT_SECRET_FILE"] == str(secret)


def test_apply_contract_env_does_not_override_explicit(monkeypatch, tmp_path) -> None:
    secret = tmp_path / "s"
    secret.write_text("from-file")
    monkeypatch.setenv("MODEL_API_KEY_FILE", str(secret))
    monkeypatch.setenv("AGENTCENTER_LLM_API_KEY", "explicit-value")
    apply_contract_env(export=True)
    assert os.environ["AGENTCENTER_LLM_API_KEY"] == "explicit-value"


def test_apply_contract_env_plain_contract_vars(monkeypatch) -> None:
    monkeypatch.setenv("OIDC_ISSUER_URL", "https://idp.example")
    monkeypatch.delenv("AGENTCENTER_OIDC_ISSUER", raising=False)
    monkeypatch.setenv("ANALYSIS_MAX_FILES", "42")
    monkeypatch.delenv("AGENTCENTER_ANALYSIS_MAX_FILES", raising=False)
    # apply_contract_env(export=True)는 os.environ에 직접 쓰므로 monkeypatch가
    # 되돌리지 못한다 — 새로 생긴 이름을 직접 지워야 다른 테스트로 누수되지
    # 않는다(누수 시 이후 스캔 테스트의 파일 상한이 42로 줄어든다).
    before = set(os.environ)
    try:
        resolved = apply_contract_env(export=True)
        assert resolved["OIDC_ISSUER_URL"] == "https://idp.example"
        assert os.environ["AGENTCENTER_OIDC_ISSUER"] == "https://idp.example"
        assert os.environ["AGENTCENTER_ANALYSIS_MAX_FILES"] == "42"
    finally:
        for name in set(os.environ) - before:
            os.environ.pop(name, None)


def test_apply_contract_env_missing_file_fails_closed(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("DATABASE_URL_FILE", str(tmp_path / "missing"))
    with pytest.raises(SecretFileError):
        apply_contract_env(export=True)


def test_mask_secret_never_returns_value() -> None:
    assert mask_secret("super-secret") == "***"
    assert mask_secret("") == ""


def test_optional_secret_file_missing_is_skipped(monkeypatch, tmp_path) -> None:
    """선택 비밀(MODEL_API_KEY 등)의 *_FILE이 없으면 fail-closed가 아니라
    미설정으로 건너뛴다 — 모델 키 없이 분석만 끄는 구성이 유효하기 때문."""
    monkeypatch.setenv("MODEL_API_KEY_FILE", str(tmp_path / "missing-model-key"))
    monkeypatch.delenv("AGENTCENTER_LLM_API_KEY", raising=False)
    monkeypatch.delenv("AGENTCENTER_MODEL_API_KEY", raising=False)
    resolved = apply_contract_env(export=True)
    assert "MODEL_API_KEY" not in resolved
    assert "AGENTCENTER_LLM_API_KEY" not in os.environ


def test_optional_secret_file_empty_is_skipped(monkeypatch, tmp_path) -> None:
    f = tmp_path / "empty-optional"
    f.write_text("  \n")
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY_FILE", str(f))
    monkeypatch.delenv("AGENTCENTER_BACKUP_ENCRYPTION_KEY", raising=False)
    resolved = apply_contract_env(export=True)
    assert "BACKUP_ENCRYPTION_KEY" not in resolved
    assert "AGENTCENTER_BACKUP_ENCRYPTION_KEY" not in os.environ


def test_optional_secret_file_present_still_loads(monkeypatch, tmp_path) -> None:
    f = tmp_path / "model-key"
    f.write_text("model-key-value\n")
    monkeypatch.setenv("MODEL_API_KEY_FILE", str(f))
    monkeypatch.delenv("AGENTCENTER_LLM_API_KEY", raising=False)
    monkeypatch.delenv("AGENTCENTER_MODEL_API_KEY", raising=False)
    resolved = apply_contract_env(export=True)
    assert resolved["MODEL_API_KEY"] == "model-key-value"
    assert os.environ["AGENTCENTER_LLM_API_KEY"] == "model-key-value"


def test_encryption_key_aliases(monkeypatch, tmp_path) -> None:
    """ENCRYPTION_KEY 계열 *_FILE이 AGENTCENTER_ENCRYPTION_KEY(S)로 매핑된다."""
    f = tmp_path / "enc-key"
    f.write_text("fernet-key-material\n")
    monkeypatch.setenv("ENCRYPTION_KEY_FILE", str(f))
    monkeypatch.delenv("AGENTCENTER_ENCRYPTION_KEY", raising=False)
    resolved = apply_contract_env(export=True)
    assert resolved["ENCRYPTION_KEY"] == "fernet-key-material"
    assert os.environ["AGENTCENTER_ENCRYPTION_KEY"] == "fernet-key-material"


def test_agentcenter_prefixed_file_contract(monkeypatch, tmp_path) -> None:
    """AGENTCENTER_ENCRYPTION_KEYS_FILE 형태의 주입도 같은 논리 이름으로 해석."""
    f = tmp_path / "enc-keys"
    f.write_text("key-ring-json\n")
    monkeypatch.setenv("AGENTCENTER_ENCRYPTION_KEYS_FILE", str(f))
    monkeypatch.delenv("AGENTCENTER_ENCRYPTION_KEYS", raising=False)
    resolved = apply_contract_env(export=True)
    assert resolved["AGENTCENTER_ENCRYPTION_KEYS"] == "key-ring-json"
    assert os.environ["AGENTCENTER_ENCRYPTION_KEYS"] == "key-ring-json"


def test_backup_encryption_key_alias(monkeypatch, tmp_path) -> None:
    f = tmp_path / "backup-key"
    f.write_text("backup-passphrase\n")
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY_FILE", str(f))
    monkeypatch.delenv("AGENTCENTER_BACKUP_ENCRYPTION_KEY", raising=False)
    resolved = apply_contract_env(export=True)
    assert resolved["BACKUP_ENCRYPTION_KEY"] == "backup-passphrase"
    assert os.environ["AGENTCENTER_BACKUP_ENCRYPTION_KEY"] == "backup-passphrase"


def test_machine_api_key_and_cron_secret_aliases(monkeypatch, tmp_path) -> None:
    f1 = tmp_path / "machine-key"
    f1.write_text("machine-api-key\n")
    f2 = tmp_path / "cron-secret"
    f2.write_text("cron-secret-value\n")
    monkeypatch.setenv("AGENTCENTER_API_KEY_FILE", str(f1))
    monkeypatch.setenv("CRON_SECRET_FILE", str(f2))
    monkeypatch.delenv("AGENTCENTER_API_KEY", raising=False)
    monkeypatch.delenv("CRON_SECRET", raising=False)
    monkeypatch.delenv("AGENTCENTER_CRON_SECRET", raising=False)
    apply_contract_env(export=True)
    assert os.environ["AGENTCENTER_API_KEY"] == "machine-api-key"
    assert os.environ["CRON_SECRET"] == "cron-secret-value"
