#!/usr/bin/env python3
"""Standalone lifecycle CLI for Qrun queues (local, SSH, or decoupled node pools)."""
from __future__ import annotations

import sys
from pathlib import Path

if __name__ == "__main__":
    package_root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(package_root / "packaging"), str(package_root / "backend/src"), str(package_root)]

import argparse
import hashlib
import json
import os
import tempfile
import tomllib

from research_agent.bootstrap.layout import load_execution_dropins, paths as app_paths
from research_agent.jobs.config_contract import configuration_document, validate_job_config
from coragent_packaging.installer import _configuration, _qrun_install

ROOT = Path(__file__).resolve().parents[3]


def _standalone_pool(args: argparse.Namespace) -> dict[str, object]:
    state_dir = args.state_dir
    if not state_dir or not state_dir.startswith("/") or state_dir == "/" or ".." in Path(state_dir).parts:
        raise ValueError("--state-dir must be a dedicated absolute path")
    route: dict[str, object] = {"transport": "ssh" if args.ssh_host else "local"}
    if args.ssh_host:
        route["ssh_host"] = args.ssh_host
    if args.ssh_config:
        route["ssh_config"] = args.ssh_config
    pool: dict[str, object] = {
        "route": route,
        "state_dir": state_dir,
        "targets": ["standalone"],
        "work_roots": sorted(set(args.work_root or [])),
        "cpus": args.cpus,
        "memory_mb": args.memory_mb,
        "gpus": args.gpus,
        "scheduling_policy": args.policy,
        "runtime": args.runtime,
        "python": args.python,
    }
    return pool


def _invoke_standalone(pool: dict[str, object], operation: str, owner_id: str, package: Path, **fields) -> dict[str, object]:
    """Invoke qrun maintenance on a standalone node without binding to a CoRAgent install_root."""
    import base64
    import shlex
    import subprocess

    request = {"operation": operation, "owner": owner_id, **fields}
    route = pool["route"]
    qrun_path = _qrun_install.program(package)
    if route["transport"] == "local":
        python_exe = _qrun_install._local_qrun_python(pool.get("python"))
        command = [python_exe, "-B", str(qrun_path), "--state-dir", str(pool["state_dir"]), "maintenance"]
        payload = request
    else:
        bootstrap = (
            "import sys,json,base64,tempfile,pathlib,subprocess; p=json.load(sys.stdin); "
            "d=tempfile.TemporaryDirectory(prefix='coragent-qrun-'); f=pathlib.Path(d.name)/'qrun.py'; "
            "f.write_bytes(base64.b64decode(p['program'])); "
            "r=subprocess.run([sys.executable,'-B',str(f),'--state-dir',p['state_dir'],'maintenance'],"
            "input=json.dumps(p['request']).encode()); d.cleanup(); sys.exit(r.returncode)"
        )
        command = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
        if route.get("ssh_config"):
            command += ["-F", str(route["ssh_config"])]
        remote_python = shlex.quote(str(pool["python"])) if pool.get("python") else "python3"
        command += [str(route["ssh_host"]), "/bin/sh -c " + shlex.quote(remote_python + " -B -c " + shlex.quote(bootstrap))]
        payload = {
            "program": base64.b64encode(qrun_path.read_bytes()).decode(),
            "state_dir": str(pool["state_dir"]),
            "request": request,
        }
    completed = subprocess.run(command, input=json.dumps(payload), text=True, capture_output=True, timeout=90)
    if completed.returncode != 0:
        raise RuntimeError(f"Qrun {operation} failed: {completed.stderr.strip()[:1000]}")
    return json.loads(completed.stdout)


def export_qrun(output: str | Path, *, package: Path = ROOT, force: bool = False) -> dict[str, object]:
    """Export standalone stdlib-only qrun executable for decoupled compute nodes."""
    target = Path(output).expanduser()
    if not target.is_absolute():
        raise ValueError("--output must be an absolute path")
    if target.is_symlink():
        raise ValueError(f"export output cannot be a symlink: {target}")
    if target.exists() and not force:
        raise ValueError(f"export output already exists (use --force to overwrite): {target}")
    source = _qrun_install.program(package)
    content = source.read_bytes()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        tmp_path.chmod(0o755)
        os.replace(tmp_path, target)
    finally:
        tmp_path.unlink(missing_ok=True)
    digest = "sha256:" + hashlib.sha256(content).hexdigest()
    return {"ok": True, "output": str(target), "sha256": digest, "bytes": len(content)}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="install.sh qrun",
        description="Deploy, inspect, export, or remove Qrun queues independently of CoRAgent Core.",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    status_cmd = sub.add_parser("status", help="List managed Qrun pools and configured Qrun targets.")
    status_cmd.add_argument("--install-root", default=os.environ.get("CORAGENT_INSTALL_ROOT"))
    status_cmd.add_argument("--config", help="CoRAgent config.toml.")
    status_cmd.add_argument("--json", action="store_true")

    install_cmd = sub.add_parser("install", help="Deploy or upgrade Qrun pools without touching CoRAgent Core.")
    install_cmd.add_argument("--standalone", action="store_true", help="Deploy a decoupled Qrun node pool without a CoRAgent installation.")
    install_cmd.add_argument("--install-root", default=os.environ.get("CORAGENT_INSTALL_ROOT"))
    install_cmd.add_argument("--config", help="CoRAgent config.toml.")
    install_cmd.add_argument("--job-config", help="Execution platform TOML to import/apply.")
    install_cmd.add_argument("--service-scope", choices=("user", "system", "none"), default="user")
    install_cmd.add_argument("--service-user")
    install_cmd.add_argument("--state-dir", help="Standalone mode: dedicated absolute Qrun state directory.")
    install_cmd.add_argument("--cpus", type=int, help="Standalone mode: CPU slot capacity.")
    install_cmd.add_argument("--memory-mb", type=int, help="Standalone mode: memory capacity in MiB.")
    install_cmd.add_argument("--gpus", type=int, default=0, help="Standalone mode: GPU slot capacity.")
    install_cmd.add_argument("--policy", choices=("fifo", "fifo-skip-unfit", "backfill"), default="fifo")
    install_cmd.add_argument("--runtime", choices=("auto", "systemd", "portable"), default="auto")
    install_cmd.add_argument("--work-root", action="append", default=None, help="Standalone mode: allowed job work root (repeatable).")
    install_cmd.add_argument("--ssh-host", help="Standalone mode: remote SSH execution host.")
    install_cmd.add_argument("--ssh-config", help="Standalone mode: OpenSSH config file.")
    install_cmd.add_argument("--python", help="Standalone mode: Python 3.11+ path on execution host.")
    install_cmd.add_argument("--owner", default="standalone", help="Standalone mode: pool ownership label.")
    install_cmd.add_argument("--no-start", action="store_true", help="Standalone mode: install files without starting the service.")
    _qrun_install.options(install_cmd)
    install_cmd.add_argument("--dry-run", action="store_true")
    install_cmd.add_argument("--json", action="store_true")

    remove_cmd = sub.add_parser("remove", help="Stop and remove Qrun pools without uninstalling CoRAgent Core.")
    remove_cmd.add_argument("--standalone", action="store_true", help="Remove a standalone Qrun pool by --state-dir.")
    remove_cmd.add_argument("--install-root", default=os.environ.get("CORAGENT_INSTALL_ROOT"))
    remove_cmd.add_argument("--config", help="CoRAgent config.toml.")
    remove_cmd.add_argument("--state-dir", help="Standalone mode: Qrun state directory to remove.")
    remove_cmd.add_argument("--ssh-host", help="Standalone mode: remote SSH execution host.")
    remove_cmd.add_argument("--ssh-config", help="Standalone mode: OpenSSH config file.")
    remove_cmd.add_argument("--python", help="Standalone mode: Python 3.11+ path on execution host.")
    remove_cmd.add_argument("--owner", default="standalone", help="Standalone mode: pool ownership label.")
    remove_cmd.add_argument("--cancel-qrun-jobs", action="store_true")
    remove_cmd.add_argument("--purge-qrun-state", action="store_true")
    remove_cmd.add_argument("--dry-run", action="store_true")
    remove_cmd.add_argument("--json", action="store_true")

    export_cmd = sub.add_parser("export", help="Export standalone stdlib-only qrun executable for independent deployment.")
    export_cmd.add_argument("--output", required=True, help="Absolute destination path for standalone qrun script.")
    export_cmd.add_argument("--force", action="store_true", help="Overwrite existing output path.")
    export_cmd.add_argument("--json", action="store_true")

    return parser.parse_args(argv)


def _load_execution_settings(layout, job_config: str | None):
    if job_config:
        raw = Path(job_config).expanduser().read_text(encoding="utf-8")
        return validate_job_config(tomllib.loads(raw))
    effective = layout.effective_execution(resolve_credentials=True)
    if effective is None:
        return None
    return validate_job_config({"execution": effective})


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.action == "export":
        result = export_qrun(args.output, package=ROOT, force=args.force)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"Exported standalone qrun -> {result['output']} ({result['sha256']})")
        return 0

    if args.action == "status":
        layout = app_paths(args.install_root, config_file=args.config)
        reg = _qrun_install.registry(layout.root)
        settings = _load_execution_settings(layout, None)
        qrun_targets = [
            name for name, target in (settings["targets"].items() if settings else ())
            if target.get("executor") == "qrun"
        ]
        payload = {
            "install_root": str(layout.root),
            "owner": reg["owner"],
            "pools": reg["pools"],
            "configured_qrun_targets": sorted(qrun_targets),
        }
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"Install root: {payload['install_root']}")
            print(f"Managed Qrun pools: {len(payload['pools'])}")
            for pool in payload["pools"]:
                print(f"  - targets={pool.get('targets')} state_dir={pool.get('state_dir')} runtime={pool.get('runtime')}")
        return 0

    if args.action == "install":
        if args.standalone:
            if not args.state_dir or not args.cpus or not args.memory_mb:
                raise ValueError("--standalone install requires --state-dir, --cpus, and --memory-mb")
            if not args.work_root:
                raise ValueError("--standalone install requires at least one --work-root")
            pool = _standalone_pool(args)
            if args.dry_run:
                print(json.dumps({"dry_run": True, "mode": "standalone", "action": "install", "owner": args.owner, "pool": pool}, indent=2))
                return 0
            installed = _invoke_standalone(
                pool,
                "install",
                args.owner,
                ROOT,
                cpus=pool["cpus"],
                memory_mb=pool["memory_mb"],
                gpus=pool["gpus"],
                scheduling_policy=pool["scheduling_policy"],
                work_roots=pool["work_roots"],
                runtime=pool["runtime"],
                capacity_overrides=["cpus", "memory_mb", "gpus", "scheduling_policy"],
                start=not args.no_start,
            )
            _invoke_standalone(pool, "commit", args.owner, ROOT)
            result = {"ok": True, "mode": "standalone", **installed}
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                print(f"Installed standalone Qrun pool at {pool['state_dir']} (handler: {installed.get('handler')})")
            return 0

        layout = app_paths(args.install_root, config_file=args.config)
        args.install_root = str(layout.root)
        settings = _load_execution_settings(layout, args.job_config)
        if settings is None:
            raise ValueError("execution configuration required: configure [execution] in config.toml or pass --job-config")
        pools = _qrun_install.plan(args, settings)
        if args.dry_run:
            print(json.dumps({
                "dry_run": True,
                "mode": "installation",
                "action": "install",
                "install_root": str(layout.root),
                "qrun_pools": pools,
            }, indent=2))
            return 0
        if not pools:
            payload = {"ok": True, "install_root": str(layout.root), "qrun_pools": [], "message": "no managed Qrun pools selected"}
            print(json.dumps(payload, indent=2) if args.json else payload["message"])
            return 0
        dropin_platforms = {
            name for _, frag in load_execution_dropins(layout.execution_dir) for name in frag["platforms"]
        }
        managed_dropin_targets = [
            target for pool in pools for target in pool.get("targets", [])
            if target.split("/", 1)[0] in dropin_platforms
        ]
        if managed_dropin_targets:
            raise ValueError(
                "cannot rewrite handler paths for platforms owned by execution.d/ drop-ins "
                f"({', '.join(sorted(managed_dropin_targets))}); deploy them with 'install.sh qrun install --standalone' "
                "or move their [execution.platforms.*] definition into config.toml"
            )
        plan_value = {"install_root": str(layout.root), "settings": settings, "qrun": pools}
        with _configuration.locked_publication(layout.root):
            transaction = _qrun_install.prepare(plan_value, args, ROOT)
            try:
                document = configuration_document(plan_value["settings"])
                execution_for_config = dict(document["execution"])
                execution_for_config["platforms"] = {
                    name: body for name, body in execution_for_config["platforms"].items()
                    if name not in dropin_platforms
                }
                # commit_sections restores credential references and redacts secrets;
                # materialize projects config.toml plus execution.d into job.toml.
                if execution_for_config["platforms"]:
                    _configuration.commit_sections(layout.root, execution=execution_for_config)
                layout.materialize(strict=True)
                _qrun_install.commit(transaction)
            except BaseException:
                _qrun_install.rollback(transaction)
                raise
        result = {"ok": True, "install_root": str(layout.root), "qrun_pools": pools, "job_config": str(layout.job_config)}
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"Deployed {len(pools)} Qrun pool(s) and updated {layout.job_config}")
        return 0

    if args.action == "remove":
        if args.standalone:
            if not args.state_dir:
                raise ValueError("--standalone remove requires --state-dir")
            pool = {
                "route": {"transport": "ssh" if args.ssh_host else "local",
                          **({"ssh_host": args.ssh_host} if args.ssh_host else {}),
                          **({"ssh_config": args.ssh_config} if args.ssh_config else {})},
                "state_dir": args.state_dir,
                "python": args.python,
            }
            if args.dry_run:
                print(json.dumps({"dry_run": True, "mode": "standalone", "action": "remove", "owner": args.owner, "pool": pool}, indent=2))
                return 0
            removed = _invoke_standalone(
                pool,
                "remove",
                args.owner,
                ROOT,
                cancel_jobs=bool(args.cancel_qrun_jobs),
                purge=bool(args.purge_qrun_state),
            )
            result = {"ok": True, "mode": "standalone", **removed}
            print(json.dumps(result, indent=2) if args.json else f"Removed standalone Qrun pool at {args.state_dir}")
            return 0

        layout = app_paths(args.install_root, config_file=args.config)
        if args.dry_run:
            reg = _qrun_install.registry(layout.root)
            print(json.dumps({"dry_run": True, "mode": "installation", "action": "remove", "install_root": str(layout.root), "pools": reg["pools"]}, indent=2))
            return 0
        removed = _qrun_install.remove(layout.root, args, ROOT)
        result = {"ok": True, "install_root": str(layout.root), "removed": removed}
        print(json.dumps(result, indent=2) if args.json else f"Removed {len(removed)} managed Qrun pool(s)")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
