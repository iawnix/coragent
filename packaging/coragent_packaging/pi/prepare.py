"""Resolve, patch, and verify the Pi v1 durable runtime used by CoRAgent."""
from __future__ import annotations

import sys
from pathlib import Path

if __name__ == "__main__":
    package_root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(package_root / "packaging"), str(package_root / "backend/src"), str(package_root)]

import argparse, fcntl, hashlib, json, os, re, shutil, subprocess, sys, tarfile, tempfile
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath
ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
PIN_PATH = ROOT / "packaging/coragent_packaging/pi/source.json"
PATCH_ROOT = ROOT / "packaging/coragent_packaging/pi/patches"
PATCH_NAMES = ("001-durable-policy.patch", "003-proxy-cache-affinity.patch", "004-terminal-input.patch")
class PiSourceError(RuntimeError): pass

def pin():
    value=json.loads(PIN_PATH.read_text())
    if not isinstance(value,dict) or not isinstance(value.get("commit"),str): raise PiSourceError("invalid Pi source pin")
    return value

def git(source,*args):
    try: return subprocess.run(["git","-C",str(source),*args],check=True,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE).stdout.strip()
    except (OSError,subprocess.CalledProcessError) as exc: raise PiSourceError(f"cannot inspect Pi source {source}: {exc}") from exc

def verify(source):
    expected=pin()["commit"]
    if git(source,"rev-parse","HEAD") != expected: raise PiSourceError(f"Pi source commit mismatch: expected {expected}")
    required = [
        "packages/durable/src/index.ts", "packages/durable/src/storage/sqlite/node.ts",
        "packages/coding-agent/src/core/model-runtime.ts", "packages/tui/src/index.ts",
    ]
    if any(not (source / path).is_file() for path in required):
        raise PiSourceError("Pi source is missing the public Durable runtime")
    for package in ("ai", "durable", "coding-agent", "tui"):
        version = json.loads((source / "packages" / package / "package.json").read_text())["version"]
        if "v" + version != pin()["tag"]:
            raise PiSourceError("Pi package version does not match the pinned source descriptor")
    if not verify_patches(source):
        raise PiSourceError("Pi patches are missing or incompatible")
    return expected

def patches():
    result = [PATCH_ROOT / name for name in PATCH_NAMES]
    if any(not path.is_file() for path in result):
        raise PiSourceError("missing managed Pi patch files")
    return result

def verify_patches(source):
    """Check the ordered patch stack without mutating the managed checkout.

    Patches can touch the same files.  Each reverse
    check therefore has to run after the later patch has been removed; doing
    independent checks against the final tree rejects a valid stack.
    """
    touched = set()
    for patch in patches():
        for line in patch.read_text().splitlines():
            if line.startswith(("--- a/", "+++ b/")):
                path = line[6:]
                if path != "/dev/null":
                    touched.add(path)
    # A removed patch may modify a file no longer named by the current stack.
    # Reverse-applying only current patches must not accept that stale change.
    changed = set(filter(None, git(source, "diff", "--name-only", "-z", "HEAD", "--").split("\0")))
    if changed - touched:
        return False
    with tempfile.TemporaryDirectory(prefix=".pi-verify-") as temporary:
        checkout = Path(temporary)
        # The repository root is nested in the product checkout, so create a
        # private Git boundary before applying paths from Pi's patch root.
        subprocess.run(["git", "-C", str(checkout), "init", "--quiet"], check=True)
        for relative in touched:
            origin = source / relative
            if origin.is_file():
                target = checkout / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(origin, target)
        for patch in reversed(patches()):
            if not patch_check(checkout, patch, reverse=True):
                return False
            subprocess.run(["git", "-C", str(checkout), "apply", "--reverse", str(patch)], check=True, text=True)
        # Also detect stale hunks in files that are still patched. Reversing the
        # managed stack must recover the pinned source bytes exactly.
        for relative in touched:
            original = subprocess.run(["git", "-C", str(source), "show", f"HEAD:{relative}"],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            restored = checkout / relative
            if original.returncode == 0:
                if not restored.is_file() or restored.read_bytes() != original.stdout:
                    return False
            elif restored.exists():
                return False
    return True

def patch_check(source, patch, *, reverse=False):
    result = subprocess.run(
        ["git", "-C", str(source), "apply", "--check", *(["--reverse"] if reverse else []), str(patch)],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    return result.returncode == 0

def apply_patch(source):
    if git(source, "rev-parse", "HEAD") != pin()["commit"]:
        raise PiSourceError("refusing to patch a different Pi source commit")
    # Later patches can replace an earlier patch's reverse-check context. A
    # verified complete stack is already applied even when that earlier group
    # no longer reverses independently against the final tree.
    if verify_patches(source):
        return False
    # Apply patches in order. Later patches can build
    # on earlier managed patches, so checking every patch against the pristine
    # checkout would reject a valid ordered patch group.
    applied = False
    for patch in patches():
        if patch_check(source, patch, reverse=True):
            continue
        if not patch_check(source, patch):
            raise PiSourceError(f"Pi patch is partially applied or incompatible: {patch.name}")
        try:
            subprocess.run(["git", "-C", str(source), "apply", str(patch)], check=True, text=True)
            applied = True
        except subprocess.CalledProcessError as exc:
            raise PiSourceError(f"failed to apply {patch.name}: {exc}") from exc
    if not verify_patches(source):
        raise PiSourceError("Pi checkout differs from the managed patch stack")
    return applied

def _offline_mode():
    return os.environ.get("CORAGENT_OFFLINE", "").lower() in {"1", "true", "yes"}


def _model_catalog_path():
    override = (os.environ.get("CORAGENT_PI_MODEL_CATALOG") or "").strip()
    if override:
        path = Path(override).expanduser().resolve()
        if not path.is_file():
            raise PiSourceError(f"CORAGENT_PI_MODEL_CATALOG does not exist: {path}")
        return path
    bundled = HERE / "models.all.json"
    return bundled if bundled.is_file() else None


def _pinned_model_catalog(source):
    """Cache the content-addressed catalog selected by the pinned Pi checkout."""
    try:
        revision = json.loads((source / "nix/model-catalog.json").read_text())["revision"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise PiSourceError("Pi source is missing its model catalog pin") from error
    if not isinstance(revision, str) or not re.fullmatch(r"sha256-[0-9a-f]{64}", revision):
        raise PiSourceError("invalid Pi model catalog pin")
    expected = revision.removeprefix("sha256-")
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "coragent/pi-model-catalog"
    target = cache / (revision + ".json")
    if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == expected:
        return target
    if _offline_mode():
        raise PiSourceError("offline mode requires a verified cached Pi model catalog or CORAGENT_PI_MODEL_CATALOG")
    url = f"https://pi.dev/api/models/revisions/{revision}?types=chat,image,classifier"
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            content = response.read(16 * 1024 * 1024 + 1)
    except (OSError, urllib.error.URLError) as error:
        raise PiSourceError("cannot download pinned Pi model catalog; provide CORAGENT_PI_MODEL_CATALOG for offline preparation") from error
    if len(content) > 16 * 1024 * 1024 or hashlib.sha256(content).hexdigest() != expected:
        raise PiSourceError("Pi model catalog digest mismatch")
    cache.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=cache, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return target


def is_prebuilt_runtime(source):
    """Return True if a directory is a complete pre-built Pi 1.4 runtime (even without .git)."""
    source = Path(source)
    p = pin()
    if not source.is_dir():
        return False
    marker = source / ".coragent-pi-runtime.json"
    if not marker.is_file():
        return False
    try:
        meta = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if meta.get("commit") != p["commit"] or meta.get("version") != p.get("tag"):
        return False
    required = (
        source / "packages/durable/src/index.ts",
        source / "packages/durable/dist/index.js",
        source / "packages/tui/dist/index.js",
        source / "packages/coding-agent/dist/bundle/cli.js",
        source / "packages/ai/src/providers/data/manifest.json",
        source / "node_modules",
    )
    return all(item.exists() for item in required)


def _write_prebuilt_marker(source):
    p = pin()
    marker = Path(source) / ".coragent-pi-runtime.json"
    marker.write_text(json.dumps({
        "schema_version": "coragent-pi-runtime/1",
        "commit": p["commit"],
        "version": p.get("tag", "unknown"),
        "patches": list(PATCH_NAMES),
    }, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def clone(destination):
    p=pin(); destination.parent.mkdir(parents=True,exist_ok=True)
    repo = (os.environ.get("CORAGENT_PI_SOURCE") or "").strip() or p["repository"]
    shallow = subprocess.run(["git","clone","--depth","1","--no-checkout",repo,str(destination)],check=False)
    if shallow.returncode != 0:
        if destination.exists():
            shutil.rmtree(destination)
        subprocess.run(["git","clone","--no-checkout",repo,str(destination)],check=True)
    git(destination,"fetch","--depth","1","origin",p["commit"]); git(destination,"checkout","--detach",p["commit"])
    apply_patch(destination); verify(destination); return destination


def pack_runtime_archive(source, destination):
    """Pack a verified, built Pi 1.4 runtime tree (including node_modules & hydrated data) into a .tgz archive."""
    source = Path(source).expanduser().resolve()
    if (source / ".git").exists():
        verify(source)
        hydrate_model_data(source)
        prepare_build(source)
        _write_prebuilt_marker(source)
    elif not is_prebuilt_runtime(source):
        raise PiSourceError(f"Pi runtime source is neither a verified checkout nor a pre-built runtime: {source}")
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with tarfile.open(tmp_path, "w:gz") as archive:
            for root_dir, dirs, files in os.walk(source, followlinks=False):
                dirs[:] = sorted(d for d in dirs if d != ".git")
                rel_dir = Path(root_dir).relative_to(source)
                arc_dir = (PurePosixPath("pi-runtime") / rel_dir.as_posix()).as_posix() if rel_dir.parts else "pi-runtime"
                info = tarfile.TarInfo(arc_dir + "/")
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                info.mtime = 0
                archive.addfile(info)
                for name in sorted(files):
                    full = Path(root_dir) / name
                    rel_file = (PurePosixPath("pi-runtime") / (rel_dir / name).as_posix()).as_posix()
                    st = os.lstat(full)
                    finfo = tarfile.TarInfo(rel_file)
                    finfo.mtime = 0
                    if os.path.islink(full):
                        finfo.type = tarfile.SYMTYPE
                        finfo.linkname = os.readlink(full)
                        finfo.mode = 0o777
                        archive.addfile(finfo)
                    elif os.path.isfile(full):
                        finfo.size = st.st_size
                        finfo.mode = st.st_mode & 0o777
                        with full.open("rb") as handle:
                            archive.addfile(finfo, handle)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, destination)
    finally:
        tmp_path.unlink(missing_ok=True)
    digest = hashlib.sha256(destination.read_bytes()).hexdigest()
    p = pin()
    return {
        "commit": p["commit"],
        "version": p.get("tag", "unknown"),
        "archive": str(destination),
        "sha256": digest,
        "size_bytes": destination.stat().st_size,
    }


def install_from_archive(archive_path, root, *, expected_sha256=None):
    """Install a pre-built Pi 1.4 runtime archive offline without git, npm, or TS compilation."""
    archive_path = Path(archive_path).expanduser().resolve()
    if expected_sha256 is not None:
        actual = hashlib.sha256(archive_path.read_bytes()).hexdigest()
        if actual != expected_sha256:
            raise PiSourceError("bundled Pi runtime archive SHA-256 mismatch")
    commit = pin()["commit"]
    from research_agent.bootstrap.layout import paths
    destination = paths(Path(root).resolve()).pi_runtime / commit
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (destination.parent / (commit + ".install.lock")).open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        if destination.exists() and is_prebuilt_runtime(destination):
            return destination
        with tempfile.TemporaryDirectory(prefix=".pi-archive-", dir=destination.parent) as temp:
            staged = Path(temp) / commit
            staged.mkdir(mode=0o700)
            with tarfile.open(archive_path, "r:gz") as archive:
                for member in archive.getmembers():
                    rel = PurePosixPath(member.name)
                    if rel.is_absolute() or not rel.parts or rel.parts[0] != "pi-runtime" or ".." in rel.parts:
                        raise PiSourceError(f"Pi runtime archive member escapes root: {member.name}")
                    sub = PurePosixPath(*rel.parts[1:])
                    if not sub.parts:
                        continue
                    target = staged.joinpath(*sub.parts)
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                    elif member.issym():
                        if Path(member.linkname).is_absolute():
                            raise PiSourceError(f"Pi runtime archive contains absolute symlink: {member.name}")
                        resolved_link = (target.parent / member.linkname).resolve()
                        if not resolved_link.is_relative_to(staged.resolve()):
                            raise PiSourceError(f"Pi runtime archive symlink escapes root: {member.name}")
                        target.parent.mkdir(parents=True, exist_ok=True)
                        os.symlink(member.linkname, target)
                    elif member.isreg():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        stream = archive.extractfile(member)
                        if stream is None:
                            raise PiSourceError(f"could not read Pi runtime member: {member.name}")
                        with stream, target.open("xb") as out:
                            shutil.copyfileobj(stream, out)
                        target.chmod(member.mode & 0o777)
                    else:
                        raise PiSourceError(f"unsupported Pi runtime archive member type: {member.name}")
            if not is_prebuilt_runtime(staged):
                raise PiSourceError("extracted Pi runtime archive failed verification")
            if destination.exists():
                shutil.rmtree(destination)
            os.replace(staged, destination)
        return destination


def install(root):
    commit=pin()["commit"]
    from research_agent.bootstrap.layout import paths
    destination=paths(Path(root).resolve()).pi_runtime/commit
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (destination.parent / (commit + ".install.lock")).open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        return _install_locked(destination, commit)


def _install_locked(destination, commit):
    patches_changed = False
    if destination.exists():
        if is_prebuilt_runtime(destination) and not (destination / ".git").exists():
            return destination
        if not (destination/"packages/durable/src/index.ts").is_file(): raise PiSourceError(f"invalid managed Pi source: {destination}")
        try:
            patches_changed = bool(apply_patch(destination))
        except PiSourceError:
            # A prior interrupted or older managed installation may contain a
            # patch stack from a different patch revision. The checkout is
            # installer-owned, so restore the pinned commit before retrying the
            # complete ordered stack.
            subprocess.run(["git", "-C", str(destination), "reset", "--hard", commit], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["git", "-C", str(destination), "clean", "-fd"], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            apply_patch(destination)
            patches_changed = True
        verify(destination)
    else:
        with tempfile.TemporaryDirectory(prefix=".pi-source-",dir=destination.parent) as temp:
            staged=Path(temp)/commit; clone(staged); install_deps(staged); hydrate_model_data(staged); prepare_build(staged); _write_prebuilt_marker(staged); os.replace(staged,destination)
    if not (destination/"node_modules").is_dir(): install_deps(destination)
    hydrate_model_data(destination)
    prepare_build(destination, force=patches_changed)
    _write_prebuilt_marker(destination)
    verify(destination); return destination

def install_deps(source):
    npm=shutil.which("npm")
    if not npm: raise PiSourceError("npm is required")
    cmd = [npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund", "--prefer-offline"]
    if _offline_mode():
        cmd.append("--offline")
    subprocess.run(cmd,cwd=source,check=True,stdout=sys.stderr)

def hydrate_model_data(source):
    """Generate Pi provider model metadata before the offline build.

    Use an explicit/bundled catalog or Pi's pinned, checksum-verified snapshot.
    Preparation never queries live provider APIs to discover model metadata.
    """
    data = source / "packages/ai/src/providers/data"
    if (data / "manifest.json").is_file() and (data / "amazon-bedrock.json").is_file():
        return
    catalog = _model_catalog_path() or _pinned_model_catalog(source)
    node = shutil.which("node")
    if not node:
        raise PiSourceError("node is required to hydrate offline Pi model catalog")
    hydrator = source / "packages/ai/scripts/hydrate-model-catalog.ts"
    if not hydrator.is_file():
        raise PiSourceError(f"Pi offline catalog hydrator is missing: {hydrator}")
    subprocess.run([node, str(hydrator), str(catalog)], cwd=source, check=True, stdout=sys.stderr)


def prepare_build(source, *, force=False):
    npm=shutil.which("npm")
    if not npm: raise PiSourceError("npm is required")
    required = (
        source / "packages/chord/dist/index.js",
        source / "packages/durable/dist/index.js",
        source / "packages/tui/dist/index.js",
        source / "packages/coding-agent/dist/bundle/cli.js",
    )
    if force or not all(item.is_file() for item in required):
        subprocess.run([npm,"run","build:offline"],cwd=source,check=True,stdout=sys.stderr)

def main():
    parser=argparse.ArgumentParser(); group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--verify",type=Path); group.add_argument("--clone",type=Path); group.add_argument("--install",type=Path)
    args=parser.parse_args()
    try:
        result=verify(args.verify) if args.verify else clone(args.clone) if args.clone else install(args.install)
    except PiSourceError as exc: print(str(exc),file=sys.stderr); return 1
    print(result); return 0
if __name__=="__main__": raise SystemExit(main())
