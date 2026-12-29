"""One standard-library SMTP configuration contract for installation and use."""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import re
import stat


SMTP_PRESETS = {
    "163": {"host": "smtp.163.com", "port": 465, "security": "ssl"},
    "qq": {"host": "smtp.qq.com", "port": 465, "security": "ssl"},
    "custom": {"host": None, "port": 465, "security": "ssl"},
}
SMTP_SECURITY = frozenset({"ssl", "starttls"})
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_FORBIDDEN_ENV_EXACT = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "SSH_AUTH_SOCK", "SSH_AGENT_PID",
    "PLUGIN_ROOT", "PLUGIN_DATA", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "AZURE_OPENAI_API_KEY",
    "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "GH_TOKEN", "GITHUB_TOKEN",
    "CORAGENT_CONFIG", "CORAGENT_CREDENTIALS_FILE", "CORAGENT_INSTALL_ROOT",
    "CORAGENT_PACKAGE_ROOT", "CORAGENT_SESSION_PLUGIN_LOCK",
})
_FORBIDDEN_ENV_PREFIXES = (
    "LD_", "DYLD_", "PYTHON", "NODE_", "PI_", "SSH_", "AWS_", "OPENAI_",
    "ANTHROPIC_", "GEMINI_", "GITHUB_", "GH_",
    "CORAGENT_PLUGIN_", "CORAGENT_INTERNAL_", "CORAGENT_INPUT_PRODUCER_", "CORAGENT_WEB_",
)
_FIELDS = {"enabled", "provider", "preset", "host", "port", "security", "recipient",
           "username", "from_address", "password", "password_env", "password_file"}


def _is_restricted_env_name(name: str) -> bool:
    upper = name.upper()
    return upper in _FORBIDDEN_ENV_EXACT or upper.startswith(_FORBIDDEN_ENV_PREFIXES)


def _text(value, label, maximum):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    result = value.strip()
    if len(result) > maximum or any(ord(character) < 32 for character in result):
        raise ValueError(f"{label} exceeds its safe limit")
    return result


def validate_email_address(value, label="email address") -> str:
    address = _text(value, label, 320)
    if address.count("@") != 1 or any(character.isspace() for character in address):
        raise ValueError(f"{label} must be one email address")
    local, domain = address.split("@")
    if not local or "." not in domain or domain.startswith(".") or domain.endswith("."):
        raise ValueError(f"{label} must be one email address")
    return address


def _password_path(value, *, base_dir=None) -> Path:
    path = Path(_text(str(value) if isinstance(value, Path) else value,
                      "plugins.email.smtp.password_file", 4096)).expanduser()
    if not path.is_absolute():
        if base_dir is None or not Path(base_dir).is_absolute():
            raise ValueError("plugins.email.smtp.password_file must be an absolute path")
        path = Path(base_dir) / path
    return path


def validate_password_file(value: str | Path, *, base_dir: Path | None = None) -> Path:
    """Check the selected secret only when installing or using email."""
    path = _password_path(value, base_dir=base_dir)
    if path.is_symlink() or not path.is_file():
        raise ValueError("plugins.email.smtp.password_file must be a regular file")
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise ValueError("plugins.email.smtp.password_file must have mode 0600")
    return path.resolve(strict=True)


def parse_email_config(raw: Mapping, *, base_dir: Path | None = None) -> dict:
    """Normalize one email table without reading secrets, files or the network."""
    if not isinstance(raw, Mapping) or set(raw) - _FIELDS:
        raise ValueError("plugins.email.smtp requires supported SMTP settings")
    enabled = raw.get("enabled", True)
    if type(enabled) is not bool:
        raise ValueError("plugins.email.smtp.enabled must be a boolean")
    if not enabled:
        return {"enabled": False}
    if raw.get("provider") != "smtp":
        raise ValueError("plugins.email.smtp.provider must be smtp")
    preset = _text(raw.get("preset"), "plugins.email.smtp.preset", 32).lower()
    if preset not in SMTP_PRESETS:
        raise ValueError("plugins.email.smtp.preset must be 163, qq, or custom")
    defaults = SMTP_PRESETS[preset]
    host = _text(raw.get("host", defaults["host"]), "plugins.email.smtp.host", 255)
    if any(character.isspace() for character in host) or "/" in host or "@" in host:
        raise ValueError("plugins.email.smtp.host must be a hostname")
    if preset != "custom" and host != defaults["host"]:
        raise ValueError("plugins.email.smtp.host must match the selected SMTP preset")
    port = raw.get("port", defaults["port"])
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("plugins.email.smtp.port must be an integer from 1 to 65535")
    security = _text(raw.get("security", defaults["security"]),
                     "plugins.email.smtp.security", 16).lower()
    if security not in SMTP_SECURITY:
        raise ValueError("plugins.email.smtp.security must be ssl or starttls")
    username = validate_email_address(raw.get("username"), "plugins.email.smtp.username")
    result = {"enabled": True, "provider": "smtp", "preset": preset, "host": host,
              "port": port, "security": security, "username": username,
              "recipient": validate_email_address(raw.get("recipient"), "plugins.email.smtp.recipient"),
              "from_address": validate_email_address(raw.get("from_address", username),
                                                     "plugins.email.smtp.from_address")}
    selected = [name for name in ("password", "password_env", "password_file") if name in raw]
    if len(selected) != 1:
        raise ValueError("plugins.email.smtp requires exactly one password source")
    name = selected[0]
    value = raw[name]
    if name == "password_file":
        value = str(_password_path(value, base_dir=base_dir))
    elif name == "password_env":
        value = _text(value, "plugins.email.smtp.password_env", 64)
        if not _ENV_NAME.fullmatch(value):
            raise ValueError("plugins.email.smtp.password_env must be an environment variable name")
        if _is_restricted_env_name(value):
            raise ValueError("plugins.email.smtp.password_env cannot reference a restricted host environment variable")
    elif not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError("plugins.email.smtp.password must be a non-empty credential value or reference")
    result[name] = value
    return result
