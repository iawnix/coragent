"""Tests for reproducible official plugin release builds and verified remote fetch."""
from __future__ import annotations

import functools
import hashlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading

import pytest

from coragent_packaging.build.build_plugins import build_official_plugins
from coragent_packaging.installer import _plugins
from research_agent.foundation.plugins import discover_plugins


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        return


def _serve_directory(directory: Path):
    handler = functools.partial(_QuietHandler, directory=str(directory))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_port}"


def test_build_official_plugins_is_reproducible_and_enforces_version(tmp_path: Path):
    out1 = tmp_path / "dist1"
    out2 = tmp_path / "dist2"
    res1 = build_official_plugins(output_dir=out1)
    res2 = build_official_plugins(output_dir=out2)

    assert set(res1["plugins"]) == {"batch-schedulers", "chemical", "email", "qrun"}
    for pid, entry in res1["plugins"].items():
        assert entry["sha256"] == res2["plugins"][pid]["sha256"]
        assert (out1 / entry["filename"]).read_bytes() == (out2 / entry["filename"]).read_bytes()

    with pytest.raises(ValueError, match="does not match required"):
        build_official_plugins(output_dir=tmp_path / "dist_bad", require_version="99.99.99")


def test_plugin_install_fetches_and_verifies_from_release_url(tmp_path: Path, monkeypatch):
    dist = tmp_path / "release"
    built = build_official_plugins(output_dir=dist)
    email_entry = built["plugins"]["email"]
    server, url = _serve_directory(dist)
    try:
        inst = tmp_path / "inst"
        monkeypatch.delenv("CORAGENT_PLUGIN_DIRS", raising=False)
        monkeypatch.delenv("CORAGENT_PLUGIN_RELEASE_URL", raising=False)

        # 1. Valid release fetch with matching --expected-sha256 succeeds
        rc = _plugins.main([
            "install", "email",
            "--install-root", str(inst),
            "--release-url", url,
            "--expected-sha256", email_entry["sha256"],
            "--json",
        ])
        assert rc == 0
        installed = discover_plugins(install_root=inst)
        assert [p["id"] for p in installed] == ["email"]
        assert installed[0]["digest"] == email_entry["digest"]

        # 2. Mismatched --expected-sha256 fails closed
        with pytest.raises(ValueError, match="--expected-sha256"):
            _plugins.install_plugin(
                inst, "email", release_url=url, expected_sha256="0" * 64,
            )

        # 3. Non-loopback HTTP release URL is rejected
        with pytest.raises(ValueError, match="HTTPS"):
            _plugins.install_plugin(inst, "email", release_url="http://example.invalid/releases")

        # 4. Tampered archive bytes fail SHA-256 verification
        archive_path = dist / email_entry["filename"]
        original_bytes = archive_path.read_bytes()
        archive_path.write_bytes(original_bytes + b"tampered")
        with pytest.raises(ValueError, match="SHA-256 mismatch"):
            _plugins.install_plugin(inst, "email", release_url=url)
        archive_path.write_bytes(original_bytes)

        # 5. Tampered manifest resource digest fails even if archive SHA-256 matches
        manifest_path = dist / "coragent-plugins-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["plugins"]["email"]["digest"] = "sha256:" + "f" * 64
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with pytest.raises(ValueError, match="content digest mismatch"):
            _plugins.install_plugin(inst, "email", release_url=url)

        # 6. Local archive --expected-sha256 verification
        actual_local_sha = hashlib.sha256(original_bytes).hexdigest()
        _plugins.install_plugin(tmp_path / "inst_local", str(archive_path), expected_sha256=actual_local_sha)
        with pytest.raises(ValueError, match="--expected-sha256"):
            _plugins.install_plugin(tmp_path / "inst_local2", str(archive_path), expected_sha256="a" * 64)
    finally:
        server.shutdown()
        server.server_close()
