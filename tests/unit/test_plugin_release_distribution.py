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


@pytest.mark.parametrize('entries,limit,value,pattern', [
    ([('plugin.json', b'a'), ('plugin.json', b'b')], None, None, 'duplicate'),
    ([('a', b'file'), ('a/b', b'nested')], None, None, 'conflicting'),
    ([('a/b', b'nested'), ('a', b'file')], None, None, 'conflicting'),
    ([('plugin.json', b'abcd')], 'MAX_PLUGIN_MEMBER_BYTES', 3, 'budget'),
    ([('plugin.json', b'ab'), ('data', b'cd')], 'MAX_PLUGIN_TOTAL_BYTES', 3, 'budget'),
    ([('plugin.json', b'a'), ('data', b'b')], 'MAX_PLUGIN_MEMBERS', 1, 'budget'),
    ([('x' * 20, b'a')], 'MAX_PLUGIN_PATH_BYTES', 10, 'unsafe'),
])
def test_plugin_archive_rejects_duplicate_or_over_budget_inventory_before_writing(tmp_path, monkeypatch, entries, limit, value, pattern):
    import io
    import tarfile
    archive = tmp_path / 'bad.tar.gz'
    with tarfile.open(archive, 'w:gz') as tar:
        for name, data in entries:
            member = tarfile.TarInfo(name); member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    destination = tmp_path / 'extracted'; destination.mkdir()
    if limit: monkeypatch.setattr(_plugins, limit, value)
    with pytest.raises(ValueError, match=pattern):
        _plugins._safe_extract_archive(archive, destination)
    assert not list(destination.iterdir())


def test_plugin_archive_accepts_dot_root_and_rejects_chained_extensions_and_longlink(tmp_path):
    import io
    import tarfile
    # Standard `tar -C dir .` tarball with leading './' directory entry succeeds.
    good = tmp_path / 'dotroot.tar.gz'
    with tarfile.open(good, 'w:gz') as tar:
        root_dir = tarfile.TarInfo('./'); root_dir.type = tarfile.DIRTYPE
        tar.addfile(root_dir)
        manifest = tarfile.TarInfo('./plugin.json'); payload = b'{"id":"demo"}'
        manifest.size = len(payload)
        tar.addfile(manifest, io.BytesIO(payload))
    dest = tmp_path / 'ok'; dest.mkdir()
    assert _plugins._safe_extract_archive(good, dest) == dest
    assert (dest / 'plugin.json').read_bytes() == payload

    # Chained PAX headers exceeding MAX_PLUGIN_EXT_CHAIN_DEPTH are rejected cleanly.
    chained = tmp_path / 'chained.tar'
    with chained.open('wb') as raw:
        pax_body = b'13 comment=a\n'
        for _ in range(_plugins.MAX_PLUGIN_EXT_CHAIN_DEPTH + 1):
            hdr = tarfile.TarInfo('PaxHeaders.0/x')
            hdr.type = tarfile.XHDTYPE
            hdr.size = len(pax_body)
            raw.write(hdr.tobuf(tarfile.PAX_FORMAT))
            raw.write(pax_body.ljust(512, b'\x00'))
        f = tarfile.TarInfo('plugin.json'); f.size = 1
        raw.write(f.tobuf(tarfile.PAX_FORMAT))
        raw.write(b'x'.ljust(512, b'\x00'))
        raw.write(b'\x00' * 1024)
    bad_dest = tmp_path / 'chained_out'; bad_dest.mkdir()
    with pytest.raises(ValueError, match='extension header depth'):
        _plugins._safe_extract_archive(chained, bad_dest)
    assert not list(bad_dest.iterdir())

    # GNUTYPE_LONGLINK is forbidden because links are disallowed.
    longlink = tmp_path / 'longlink.tar'
    with longlink.open('wb') as raw:
        hdr = tarfile.TarInfo('././@LongLink')
        hdr.type = tarfile.GNUTYPE_LONGLINK
        hdr.size = 4
        raw.write(hdr.tobuf(tarfile.GNU_FORMAT))
        raw.write(b'abc\x00'.ljust(512, b'\x00'))
        raw.write(b'\x00' * 1024)
    ll_dest = tmp_path / 'll_out'; ll_dest.mkdir()
    with pytest.raises(ValueError, match='unsafe entry'):
        _plugins._safe_extract_archive(longlink, ll_dest)
    assert not list(ll_dest.iterdir())


def test_release_acceptance_requires_all_exact_plugin_archives(tmp_path):
    from tools.test.release_inputs import plugin_archives
    built = build_official_plugins(output_dir=tmp_path)
    manifest = tmp_path / 'coragent-plugins-manifest.json'
    entries = plugin_archives(manifest, built['version'])
    assert set(entries) == {'batch-schedulers', 'chemical', 'email', 'qrun'}
    archive = Path(entries['chemical']['path'])
    archive.write_bytes(archive.read_bytes() + b'changed')
    with pytest.raises(ValueError, match='bytes'):
        plugin_archives(manifest, built['version'])
    value = json.loads(manifest.read_text()); del value['plugins']['qrun']
    manifest.write_text(json.dumps(value))
    with pytest.raises(ValueError, match='all official'):
        plugin_archives(manifest, built['version'])


def test_plugin_archive_bounds_extension_headers_before_tarfile_expands_them(tmp_path, monkeypatch):
    import io
    import tarfile
    archive = tmp_path / 'pax.tar.gz'
    with tarfile.open(archive, 'w:gz', format=tarfile.PAX_FORMAT) as tar:
        member = tarfile.TarInfo('plugin.json')
        member.pax_headers = {'comment': 'x' * 1024}
        member.size = 1
        tar.addfile(member, io.BytesIO(b'x'))
    destination = tmp_path / 'extracted'; destination.mkdir()
    monkeypatch.setattr(_plugins, 'MAX_PLUGIN_MEMBER_BYTES', 128)
    with pytest.raises(ValueError, match='extraction budget'):
        _plugins._safe_extract_archive(archive, destination)
    assert not list(destination.iterdir())


def test_plugin_archive_rejects_sparse_extension_before_parsing_its_map(tmp_path):
    import io
    import tarfile
    archive = tmp_path / 'sparse.tar.gz'
    with tarfile.open(archive, 'w:gz', format=tarfile.PAX_FORMAT) as tar:
        member = tarfile.TarInfo('plugin.json')
        member.pax_headers = {'GNU.sparse.major': '1', 'GNU.sparse.minor': '0'}
        member.size = 1
        tar.addfile(member, io.BytesIO(b'x'))
    destination = tmp_path / 'extracted'; destination.mkdir()
    with pytest.raises(ValueError, match='unsafe sparse extension'):
        _plugins._safe_extract_archive(archive, destination)
    assert not list(destination.iterdir())
