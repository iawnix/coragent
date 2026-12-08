"""Optional service settings have one contract and do not gate research startup."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from research_agent.configuration.configuration import Configuration, toml_text
from notify_lib.configuration import parse_email_config, validate_password_file


def email_settings(**changes):
    return {"enabled": True, "provider": "smtp", "preset": "custom", "host": "smtp.example.invalid",
            "recipient": "recipient@example.invalid", "username": "sender@example.invalid",
            "password_env": "TEST_SMTP_PASSWORD", **changes}


def notification_file(tmp_path, email):
    path = tmp_path / "email.toml"
    path.write_text(toml_text(email))
    path.chmod(0o600)
    return path


def test_email_configuration_does_not_read_secret_or_connect(tmp_path, monkeypatch):
    from notify_lib import delivery

    missing = tmp_path / "missing-secret"
    raw = email_settings()
    raw.pop("password_env")
    raw["password_file"] = str(missing)
    config = parse_email_config(raw)
    assert config["password_file"] == str(missing)
    assert config["from_address"] == raw["username"]
    assert (config["port"], config["security"]) == (465, "ssl")
    path = notification_file(tmp_path, raw)
    monkeypatch.setenv("CORAGENT_PLUGIN_EMAIL_CONFIG", str(path))
    monkeypatch.setattr(delivery, "_run_transport", lambda *a, **k: pytest.fail("startup must not send"))
    with pytest.raises(ValueError, match="regular file"):
        delivery.load_notification_config(path)


def test_disabled_email_needs_no_recipient_or_credentials(tmp_path, monkeypatch):
    from notify_lib import delivery

    path = notification_file(tmp_path, {"enabled": False})
    monkeypatch.setenv("CORAGENT_PLUGIN_EMAIL_CONFIG", str(path))
    assert delivery.load_notification_config(path).enabled is False


@pytest.mark.parametrize("change", [{"binding": "smtp"}, {"port": True}, {"recipient": "invalid"},
                                     {"security": "plaintext"}, {"password_file": "/unused"}])
def test_same_invalid_settings_are_rejected_by_install_and_delivery(tmp_path, monkeypatch, capsys, change):
    from notify_lib import delivery

    raw = email_settings(**change)
    with pytest.raises(ValueError) as parsed:
        parse_email_config(raw)
    path = notification_file(tmp_path, raw)
    with pytest.raises(ValueError) as runtime:
        delivery.load_notification_config(path)
    assert str(runtime.value) == str(parsed.value)
    monkeypatch.setenv("CORAGENT_PLUGIN_EMAIL_CONFIG", str(path))


def test_main_configuration_reads_without_interpreting_optional_smtp(tmp_path):
    configuration = Configuration(tmp_path / "config.toml")
    configuration.write({"schema_version": 1, "plugins": {"email": {"smtp": {"enabled": "invalid"}}}})
    with pytest.raises(ValueError, match="boolean"):
        parse_email_config(configuration.read()["plugins"]["email"]["smtp"])


def test_old_email_configuration_section_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="unsupported"):
        Configuration(tmp_path / "config.toml").write({"schema_version": 1, "notifications": {}})


def test_relative_password_path_uses_configuration_directory(tmp_path):
    raw = email_settings()
    raw.pop("password_env")
    raw["password_file"] = "smtp-password"
    assert parse_email_config(raw, base_dir=tmp_path)["password_file"] == str(tmp_path / "smtp-password")
    with pytest.raises(ValueError, match="absolute"):
        parse_email_config(raw)
    secret = tmp_path / "smtp-password"
    secret.write_text("test-only-password")
    secret.chmod(0o600)
    assert validate_password_file(secret) == secret
    secret.chmod(0o644)
    with pytest.raises(ValueError, match="0600"):
        validate_password_file(secret)


def test_inline_email_credential_is_not_exposed_by_runtime_repr(tmp_path):
    from notify_lib import delivery
    raw = email_settings()
    raw.pop("password_env")
    raw["password"] = "fixture-secret"
    config = delivery.load_notification_config(notification_file(tmp_path, raw))
    assert config.smtp_password == "fixture-secret"
    assert "fixture-secret" not in repr(config)


def test_name_resolver_contract_loads_without_scientific_runtime():
    root = Path(__file__).resolve().parents[2]
    path = root / "packs/chemical/scripts/material-preparation/materials/name_resolver_config.py"
    spec = importlib.util.spec_from_file_location("standalone_name_resolver_config", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    settings = module.parse_name_resolver_config({"backends": {"pubchem": {"cache": False}}})
    assert settings["backends"]["pubchem"]["endpoint"] == "https://pubchem.ncbi.nlm.nih.gov/rest/pug"
    assert settings["backends"]["pubchem"]["cache"] is False
    with pytest.raises(ValueError, match="unsupported"):
        module.parse_name_resolver_config({"backends": {"pubchem": {"unknown": True}}})
