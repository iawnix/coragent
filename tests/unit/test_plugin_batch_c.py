"""Regression tests for Batch C: contract decoupling, chemical.report ownership, secret detection, unified JobState."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from research_agent.application import job_state
from research_agent.configuration.configuration import _contains_plaintext_secret
from research_agent.jobs import (
    ACTIVE_JOB_STATES,
    COMPLETED_JOB_STATES,
    JobState,
    TERMINAL_JOB_STATES,
)
from research_agent.jobs import external as jobs_external, staged as jobs_staged
from coragent_packaging.installer import _job_acceptance, _plugins

ROOT = Path(__file__).resolve().parents[2]


def test_jobs_contract_allows_custom_plugin_executor_names():
    jobs_contract = json.loads((ROOT / "contracts/commands/jobs.json").read_text(encoding="utf-8"))
    resolve_cmd = next(cmd for cmd in jobs_contract["commands"] if cmd["id"] == "job_resolve_target")
    executor_schema = resolve_cmd["result"]["properties"]["executor"]
    assert "enum" not in executor_schema
    assert executor_schema["type"] == "string"


def test_chemical_report_email_orchestration_lives_in_chemical_pack_and_resolves_installed_email_plugin(tmp_path: Path, monkeypatch):
    assert not (ROOT / "packs/email/email/scripts/email_delivery.py").exists()
    script = ROOT / "packs/chemical/chemical-report/scripts/email_delivery.py"
    assert script.is_file()

    # packs/email must contain no chemical.report domain coupling
    for py_file in (ROOT / "packs/email").rglob("*.py"):
        assert "chemical.report" not in py_file.read_text(encoding="utf-8")

    # Install packs/email into an isolated installation root and verify the declared public command resolves it
    inst = tmp_path / "inst"
    installed = _plugins.install_plugin(inst, str(ROOT / "packs/email"))
    monkeypatch.setenv("CORAGENT_INSTALL_ROOT", str(inst))
    monkeypatch.delenv("CORAGENT_PLUGIN_DIRS", raising=False)
    monkeypatch.delenv("CORAGENT_EMAIL_SCRIPTS", raising=False)

    spec = importlib.util.spec_from_file_location("batch_c_chem_email", script)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    from research_agent.public.plugins import resolve_command
    plugin, command = resolve_command('email', 'email_v1')
    assert plugin['root'] == Path(installed['path'])
    assert command['command'][-1] == '{plugin}/email/scripts/public_command.py'
    assert 'notify_lib' not in script.read_text()
    assert 'research_agent.application' not in script.read_text()


def test_configuration_generic_secret_detection():
    # Detects arbitrary plugin/provider plaintext secrets
    assert _contains_plaintext_secret({"models": {"p": {"apiKey": "sk-123"}}}) is True
    assert _contains_plaintext_secret({"plugins": {"custom": {"auth": {"MY_CUSTOM_TOKEN": "tok-1"}}}}) is True
    assert _contains_plaintext_secret({"plugins": {"mcp": {"headers": {"Authorization": "Bearer abc"}}}}) is True
    assert _contains_plaintext_secret({"execution": {"handler_environment": {"TRI_AUTH_TOKEN": "raw"}}}) is True

    # Does NOT flag credential references or non-secret metadata fields
    assert _contains_plaintext_secret({"models": {"p": {"apiKey": "credential:openai_key"}}}) is False
    assert _contains_plaintext_secret({"plugins": {"email": {"smtp": {"password_env": "SMTP_PASS", "password_file": "/etc/pw"}}}}) is False
    assert _contains_plaintext_secret({"models": {"p": {"maxTokens": "8192", "context_tokens": "128000"}}}) is False


def test_unified_job_state_sets_across_layers():
    assert jobs_external.TERMINAL is TERMINAL_JOB_STATES
    assert jobs_staged.StagedJobPlatform._TERMINAL_LOG_STATES is TERMINAL_JOB_STATES
    assert job_state.TERMINAL is TERMINAL_JOB_STATES
    assert _job_acceptance.TERMINAL is COMPLETED_JOB_STATES
    assert JobState.COLLECTED in COMPLETED_JOB_STATES
    assert JobState.COLLECTED not in TERMINAL_JOB_STATES
    assert JobState.RUNNING in ACTIVE_JOB_STATES
    assert TERMINAL_JOB_STATES.isdisjoint(ACTIVE_JOB_STATES)
