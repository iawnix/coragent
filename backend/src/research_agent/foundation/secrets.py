"""Canonical secret-key classification and URL credential detection."""
from __future__ import annotations

import re

SECRET_KEY_EXACT = frozenset({
    "apikey",
    "api_key",
    "password",
    "passwd",
    "secret",
    "token",
    "private_key",
    "authorization",
    "cookie",
    "client_secret",
    "access_token",
    "refresh_token",
    "x_api_key",
    "x_auth_token",
})
SECRET_KEY_SUFFIXES = (
    "_api_key",
    "_apikey",
    "_secret",
    "_token",
    "_password",
    "_passwd",
    "_private_key",
    "_credential",
)
SAFE_SECRET_REF_SUFFIXES = (
    "_env",
    "_file",
    "_path",
    "_dir",
    "_mode",
    "_header",
    "_name",
    "tokens",
)
_URL_USERINFO_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://[^/\s@]+:[^/\s@]+@")


def is_secret_key(key: str) -> bool:
    normalized = key.lower().replace("-", "_")
    if normalized.endswith(SAFE_SECRET_REF_SUFFIXES):
        return False
    return normalized in SECRET_KEY_EXACT or normalized.endswith(SECRET_KEY_SUFFIXES)


def contains_url_credentials(value: str) -> bool:
    return bool(_URL_USERINFO_RE.match(value.strip()))
