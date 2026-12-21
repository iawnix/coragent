"""Shared staging, execution wrappers and output collection."""
from __future__ import annotations

import base64
import hashlib
from research_agent.foundation.io import file_sha256
import os
import stat
from .outputs import collect_outputs, output_identity
import json
import re
import shlex
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import (
    ACTIVE_JOB_STATES,
    JobOutput,
    JobReceipt,
    JobSpec,
    JobState,
    JobStatus,
    RESERVED_JOB_PATHS,
    TERMINAL_JOB_STATES,
    check_output_input_overlap,
)
from .log_reader import DEFAULT_JOB_LOGS_LIMIT, MAX_JOB_LOGS_LIMIT, empty_log_chunk, read_log_chunk, remote_script_source
from .platform import ExecutionPlatform
from .config_contract import execution_timeout
from .process_environment import job_process_environment
from .transport import LocalTransport, SSHTransport
from .shared import SharedDirectory


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def staged_directory(work_root, cwd, job_id, workspace_id, execution_id):
    """Locate a new staged execution without reusing another workspace's files."""
    identity = json.dumps([workspace_id, str(Path(cwd).resolve()), execution_id]).encode()
    scope = hashlib.sha256(identity).hexdigest()[:24]
    return f"{work_root.rstrip('/')}/{job_id}-{scope}"


class StagedJobPlatform(ExecutionPlatform):
    """Shared staging, wrappers and collection for command-backed targets."""

    name = "external"

    def __init__(self, config: dict[str, Any], *, platform_name: str = "external") -> None:
        self.config = dict(config)
        self.name = platform_name
        self.transport = LocalTransport(config) if config["transport"] == "local" else SSHTransport(config)
        self.host = config.get("ssh_host")
        self.remote_root = config["work_root"].rstrip("/")
        self.file_mode = config.get('file_mode', 'staged')
        if self.file_mode not in ('staged', 'shared'):
            raise ValueError('external file_mode must be staged or shared')
        self.shared = SharedDirectory(self.remote_root, self.run_command) if self.file_mode == 'shared' else None
        self.allowed_queues = tuple(config.get("allowed_queues", ()))

    def run_command(self, script: str, *, check: bool = True):
        return self.transport.run(script, check=check)

    def _pull_path(self, remote_path: str, local_path: Path, *, recursive: bool = False, root_dir: str | None = None):
        return self.transport.pull(remote_path, local_path, recursive=recursive, root_dir=root_dir)

    @staticmethod
    def _assert_no_symlink_components(root: Path, local_path: Path) -> None:
        raw_root = Path(os.path.abspath(root))
        raw_candidate = Path(os.path.abspath(local_path))
        try:
            relative = raw_candidate.relative_to(raw_root)
        except ValueError as exc:
            raise ValueError("collected output escapes job cwd") from exc
        current = root.resolve()
        for part in relative.parts:
            current = current / part
            try:
                mode = current.lstat().st_mode
            except FileNotFoundError:
                return
            if stat.S_ISLNK(mode):
                raise ValueError("collected output contains a symlink")

    @staticmethod
    def _sync_pulled_file(root: Path, source: Path, relative: Path) -> None:
        StagedJobPlatform._assert_no_symlink_components(root, root / relative)
        destination = root / relative
        try:
            st = destination.lstat()
        except FileNotFoundError:
            st = None
        if st is not None:
            if stat.S_ISLNK(st.st_mode):
                raise ValueError("collected output contains a symlink")
            if stat.S_ISDIR(st.st_mode):
                shutil.rmtree(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination, follow_symlinks=False)

    @staticmethod
    def _sync_pulled_directory(root: Path, source: Path, relative: Path) -> None:
        StagedJobPlatform._assert_no_symlink_components(root, root / relative)
        destination = root / relative
        try:
            st = destination.lstat()
        except FileNotFoundError:
            st = None
        if st is not None:
            if stat.S_ISLNK(st.st_mode):
                raise ValueError("collected output contains a symlink")
            if not stat.S_ISDIR(st.st_mode):
                destination.unlink()
        destination.mkdir(parents=True, exist_ok=True)
        for current, dirs, files in os.walk(destination, topdown=False, followlinks=False):
            cur_path = Path(current)
            rel_dir = cur_path.relative_to(destination)
            src_dir = source / rel_dir
            for name in files:
                dst_file = cur_path / name
                if dst_file.is_symlink():
                    raise ValueError("collected output directory contains a symlink")
                if not (src_dir / name).is_file():
                    dst_file.unlink()
            for name in dirs:
                dst_sub = cur_path / name
                if dst_sub.is_symlink():
                    raise ValueError("collected output directory contains a symlink")
                if not (src_dir / name).is_dir():
                    shutil.rmtree(dst_sub)
        for current, _dirs, files in os.walk(source, followlinks=False):
            cur_path = Path(current)
            rel_dir = cur_path.relative_to(source)
            dst_dir = destination / rel_dir
            dst_dir.mkdir(parents=True, exist_ok=True)
            for name in files:
                dst_file = dst_dir / name
                if dst_file.is_symlink():
                    raise ValueError("collected output directory contains a symlink")
                if dst_file.exists() and dst_file.is_dir():
                    shutil.rmtree(dst_file)
                shutil.copy2(cur_path / name, dst_file, follow_symlinks=False)

    @staticmethod
    def _remove_missing_output(root: Path, relative: Path) -> None:
        StagedJobPlatform._assert_no_symlink_components(root, root / relative)
        target = root / relative
        try:
            st = target.lstat()
        except FileNotFoundError:
            return
        if stat.S_ISLNK(st.st_mode):
            raise ValueError("collected output contains a symlink")
        if stat.S_ISDIR(st.st_mode):
            shutil.rmtree(target)
        else:
            target.unlink()

    @staticmethod
    def _verify_pulled_path(root: Path, local_path: Path, *, recursive: bool = False) -> None:
        raw_root = Path(os.path.abspath(root))
        raw_candidate = Path(os.path.abspath(local_path))
        try:
            relative = raw_candidate.relative_to(raw_root)
        except ValueError as exc:
            raise ValueError("collected output escapes job cwd") from exc
        base = root.resolve()
        candidate = base / relative
        current = base
        for part in relative.parts:
            current = current / part
            try:
                mode = current.lstat().st_mode
            except FileNotFoundError:
                return
            if stat.S_ISLNK(mode):
                raise ValueError("collected output contains a symlink")
        st = candidate.lstat()
        if recursive:
            if not stat.S_ISDIR(st.st_mode):
                raise ValueError("collected recursive output is not a directory")
            for dirpath, dirs, filenames in os.walk(candidate, followlinks=False):
                dp = Path(dirpath)
                for name in (*dirs, *filenames):
                    entry = dp / name
                    entry_st = entry.lstat()
                    if stat.S_ISLNK(entry_st.st_mode):
                        raise ValueError("collected output directory contains a symlink")
                    if name in filenames and not stat.S_ISREG(entry_st.st_mode):
                        raise ValueError("collected output directory contains a non-regular file")
        elif not stat.S_ISREG(st.st_mode):
            raise ValueError("collected output is not a regular file")

    def _remote_dir(self, spec: JobSpec, execution_id: str) -> str:
        job_id = spec.job_id
        if not isinstance(job_id, str) or not re.fullmatch(r"job_[1-9][0-9]*", job_id):
            raise ValueError("remote job id has an invalid format")
        if self.shared:
            return str(self.shared.directory(spec.cwd, job=True))
        return staged_directory(self.remote_root, spec.cwd, job_id, spec.workspace_id, execution_id)

    def stage_inputs(self, spec: JobSpec, remote_dir: str) -> dict[str, Any]:
        if self.shared:
            return {'remote_dir': remote_dir, 'shared_token': self.shared.prepare(spec)}
        self.run_command(f"umask 077; mkdir -- {shlex.quote(remote_dir)} && "
                         f"mkdir -- {shlex.quote(remote_dir)}/logs {shlex.quote(remote_dir)}/.coragent")
        self.transport.copy(spec.cwd, remote_dir)
        staged_names = {entry.name for entry in spec.cwd.iterdir()} if spec.cwd.is_dir() else set()
        for path in spec.inputs:
            if not path.resolve().is_relative_to(spec.cwd.resolve()):
                if path.name in staged_names:
                    raise ValueError(f"staged input basename collision: {path.name}")
                staged_names.add(path.name)
                self.transport.copy(path, f"{remote_dir}/{path.name}")
        return {"remote_dir": remote_dir}

    @staticmethod
    def _input_guard(spec):
        """Pin staged input bytes in the wrapper before the queue can delay execution."""
        cwd = spec.cwd.resolve()
        files = {}
        directories = {}
        for path in (*spec.inputs, *((spec.stdin,) if spec.stdin else ())):
            source = path.resolve()
            relative = source.relative_to(cwd) if source.is_relative_to(cwd) else Path(path.name)
            directory = source.is_dir()
            members = []
            for item in sorted(source.rglob('*')) if directory else (source,):
                if directory and item.is_symlink():
                    raise ValueError('staged input directory contains a symlink')
                if item.is_file():
                    member = item.relative_to(source) if directory else None
                    if directory and ('__pycache__' in member.parts or member.suffix == '.pyc'):
                        continue
                    destination = relative / member if directory else relative
                    files[str(destination)] = file_sha256(item)
                    if directory:
                        members.append(os.fsencode(member))
            if directory:
                names = b''.join(name + b'\0' for name in sorted(members))
                directories[str(relative)] = hashlib.sha256(names).hexdigest()
        reject = "{ printf '%s\\n' CORAGENT_INPUT_ERROR=staged_input_changed >&2; exit 125; }"
        # pipefail preserves find/sort failures, including a missing or unreadable
        # directory. C sorting and NUL separators match the byte manifest above.
        listing = ('cd -- "$1" && find . -type d -name __pycache__ -prune -o '
                   '-type f ! -name "*.pyc" -printf "%P\\0" | LC_ALL=C sort -z | sha256sum')
        directory_guards = ''.join(
            'coragent_input_hash=$(' + shlex.join(['/bin/bash', '-o', 'pipefail', '-c', listing,
                                                 'coragent-input-directory', path]) + ') || ' + reject + '\n'
            + 'test "${coragent_input_hash%% *}" = ' + shlex.quote(digest) + ' || ' + reject + '\n'
            for path, digest in sorted(directories.items()))
        return directory_guards + ''.join(
            'coragent_input_hash=$(sha256sum < ' + shlex.quote(path) + ') || ' + reject + '\n'
            + 'test "${coragent_input_hash%% *}" = ' + shlex.quote(digest) + ' || ' + reject + '\n'
            for path, digest in sorted(files.items()))

    def _wrapper(self, spec, remote_dir, *, inherit_environment=()):
        variables, scratch = job_process_environment(remote_dir, spec.metadata, spec.env)
        timeout = execution_timeout(spec.timeout_seconds, spec.metadata.get('resources', {}))
        argv = list(spec.command)
        if timeout is not None:
            record_exit = ('"$@"; code=$?; printf "%s\\n" "$code" > .coragent/command.exit; exit "$code"')
            argv = ['timeout', '--signal=TERM', '--kill-after=5', str(timeout),
                    '/bin/sh', '-c', record_exit, 'coragent-command', *argv]
        stdin = '/dev/null'
        if spec.stdin:
            path = spec.stdin.resolve()
            if path.is_relative_to(spec.cwd.resolve()):
                stdin = remote_dir + '/' + str(path.relative_to(spec.cwd.resolve()))
            elif path in [item.resolve() for item in spec.inputs]:
                stdin = remote_dir + '/' + path.name
            else:
                raise ValueError('remote stdin must be a staged Job input')
        script = ('set +e\numask 077\n'
                  + 'mkdir -p -- ' + shlex.quote(scratch) + ' || exit 125\n'
                  + 'cd ' + shlex.quote(remote_dir) + ' || exit 125\n'
                  + self._input_guard(spec)
                  + 'rm -f .coragent/command.exit\n'
                  + shlex.join(argv) + ' < ' + shlex.quote(stdin) + ' > logs/stdout.log 2> logs/stderr.log\n'
                  + 'code=$?\n')
        # A program may itself exit 124/137. Its own exit receipt distinguishes
        # that failure from termination of the timeout process group.
        if timeout is not None:
            script += ('if { [ "$code" = 124 ] || [ "$code" = 137 ]; } && [ ! -f .coragent/command.exit ]; then '
                       'printf "timed_out\\n" > status.state.tmp; mv status.state.tmp status.state; fi\n')
        script += 'printf "%s\\n" "$code" > status.exit.tmp; mv status.exit.tmp status.exit\nexit "$code"\n'
        # Scheduler/login variables are not inherited by the scientific process.
        # HOME is supplied by the remote account, never by the submitting Host.
        wrapper_lines = ['#!/bin/sh', 'set -- /usr/bin/env -i HOME="$HOME"']
        for key in inherit_environment:
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key):
                raise ValueError("invalid inherited process variable")
            wrapper_lines.append(f'if [ "${{{key}+set}}" = set ]; then set -- "$@" "{key}=${key}"; fi')
        env_args = shlex.join([f'{key}={value}' for key, value in variables.items()])
        if env_args:
            wrapper_lines.append(f'set -- "$@" {env_args}')
        wrapper_lines.append('exec "$@" /bin/sh -c ' + shlex.quote(script))
        wrapper = '\n'.join(wrapper_lines) + '\n'
        return wrapper, scratch, timeout

    @staticmethod
    def _load_and_validate_spec(root: Path, receipt: JobReceipt) -> list[JobOutput]:
        spec_path = root / "spec.json"
        if not spec_path.is_file() or spec_path.is_symlink():
            raise ValueError(f"job {receipt.job_id} is missing spec.json; cannot verify declared outputs")
        expected_spec_sha = receipt.metadata.get("spec_sha256")
        if expected_spec_sha is not None and file_sha256(spec_path) != expected_spec_sha:
            raise ValueError(f"spec_integrity_mismatch: spec.json for {receipt.job_id} was modified after submission")
        spec_doc = json.loads(spec_path.read_text(encoding="utf-8"))
        if not isinstance(spec_doc, dict) or not isinstance(spec_doc.get("outputs"), list):
            raise ValueError(f"job {receipt.job_id} has invalid spec.json; cannot verify declared outputs")
        if spec_doc.get("job_id") is not None and spec_doc.get("job_id") != receipt.job_id:
            raise ValueError(f"spec_integrity_mismatch: spec.json job_id does not match {receipt.job_id}")
        parsed_outputs: list[JobOutput] = []
        root_resolved = root.resolve()
        for output in spec_doc["outputs"]:
            parsed = JobOutput.from_dict(output)
            output_path = Path(parsed.path)
            if output_path.parts[0] in RESERVED_JOB_PATHS:
                raise ValueError("output path overlaps Job control files or escapes job cwd")
            if not (root / output_path).resolve().is_relative_to(root_resolved):
                raise ValueError("output destination escapes job cwd")
            parsed_outputs.append(parsed)
        staged_inputs: list[str] = []
        manifest_path = root / "input_manifest.json"
        if manifest_path.is_symlink():
            raise ValueError("input_manifest.json must not be a symlink")
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(manifest, dict):
                staged_inputs.extend(str(key) for key in manifest.keys())
        if isinstance(spec_doc.get("inputs"), list):
            staged_inputs.extend(str(item) for item in spec_doc["inputs"] if isinstance(item, str))
        check_output_input_overlap(staged_inputs, parsed_outputs)
        return parsed_outputs

    def collect(self, receipt: JobReceipt) -> dict[str, Any]:
        status = self.status(receipt)
        if status.state in ACTIVE_JOB_STATES - {JobState.CREATED}:
            raise RuntimeError(f"job {receipt.job_id} is not complete: {status.state}")
        root = Path(receipt.cwd)
        if self.shared:
            self.shared.check_receipt(receipt, success=status.state == JobState.SUCCEEDED)
            root = root.resolve()
        remote_dir = str(receipt.metadata["remote_dir"])
        # Pull only the declared result surface and bounded diagnostics. The
        # remote work directory may contain large scratch files or untrusted
        # calculation intermediates that do not belong in the local receipt.
        diagnostic_paths = (
            "logs/stdout.log", "logs/stderr.log",
            "logs/scheduler.stdout", "logs/scheduler.stderr", "scheduler.json",
        )
        parsed_outputs = self._load_and_validate_spec(root, receipt)
        validated_outputs: list[tuple[str, Path, bool]] = [
            (parsed.path, Path(parsed.path), parsed.recursive) for parsed in parsed_outputs
        ]
        normalized_declared = [item.__dict__ for item in parsed_outputs]
        if self.shared:
            for relative in diagnostic_paths:
                if not (root / relative).resolve().is_relative_to(root.resolve()):
                    raise ValueError("log destination escapes job cwd")
                self.shared.check_path(root, root / relative)
            for _declared_path, output_path, recursive in validated_outputs:
                self.shared.check_path(root, root / output_path, recursive=recursive)
            outputs, validation = collect_outputs(root, normalized_declared)
        else:
            staging_dir = Path(tempfile.mkdtemp(prefix=".collect-staging-", dir=root))
            try:
                pulled_logs: list[Path] = []
                for relative in diagnostic_paths:
                    rel_path = Path(relative)
                    if not (root / rel_path).resolve().is_relative_to(root.resolve()):
                        raise ValueError("log destination escapes job cwd")
                    self._assert_no_symlink_components(root, root / rel_path)
                    if self._pull_path(remote_dir + "/" + relative, staging_dir / rel_path, root_dir=remote_dir):
                        self._verify_pulled_path(staging_dir, staging_dir / rel_path, recursive=False)
                        pulled_logs.append(rel_path)
                pulled_outputs: list[tuple[Path, bool, bool, dict[str, str] | None]] = []
                for declared_path, output_path, recursive in validated_outputs:
                    self._assert_no_symlink_components(root, root / output_path)
                    diagnostic = None
                    try:
                        pulled = bool(self._pull_path(
                            remote_dir + "/" + output_path.as_posix(),
                            staging_dir / output_path,
                            recursive=recursive,
                            root_dir=remote_dir,
                        ))
                    except PermissionError as exc:
                        pulled = False
                        diagnostic = {"path": declared_path, "error": "permission", "detail": str(exc)}
                    except (OSError, subprocess.SubprocessError) as exc:
                        pulled = False
                        diagnostic = {"path": declared_path, "error": "transport", "detail": str(exc)}
                    except ValueError as exc:
                        message = str(exc)
                        if message.startswith("output_is_directory:"):
                            pulled = False
                            diagnostic = {"path": declared_path, "error": "output_is_directory", "detail": message}
                        else:
                            raise
                    if pulled:
                        self._verify_pulled_path(staging_dir, staging_dir / output_path, recursive=recursive)
                    pulled_outputs.append((output_path, recursive, pulled, diagnostic))
                # Evaluate declared outputs strictly against what was actually
                # pulled from the execution host, never against pre-existing
                # controller inputs or stale files from earlier collections.
                outputs, validation = collect_outputs(staging_dir, normalized_declared)
                for rel_path in pulled_logs:
                    self._sync_pulled_file(root, staging_dir / rel_path, rel_path)
                for output_path, recursive, pulled, _diagnostic in pulled_outputs:
                    if recursive and pulled:
                        self._sync_pulled_directory(root, staging_dir / output_path, output_path)
                for output_path, recursive, pulled, _diagnostic in pulled_outputs:
                    if not recursive and pulled:
                        self._sync_pulled_file(root, staging_dir / output_path, output_path)
                for output_path, _recursive, pulled, diagnostic in pulled_outputs:
                    if diagnostic:
                        validation["complete"] = False
                        validation["errors"] = [
                            error for error in validation["errors"] if error.get("path") != diagnostic["path"]
                        ]
                        validation["errors"].append(diagnostic)
                    if not pulled and diagnostic is None and not (staging_dir / output_path).exists():
                        self._remove_missing_output(root, output_path)
            finally:
                shutil.rmtree(staging_dir, ignore_errors=True)
        return {
            "job_id": receipt.job_id, "status": status.__dict__, "outputs": outputs, "output_validation": validation,
            **output_identity(outputs),
            "stdout": str(root / "logs" / "stdout.log"), "stderr": str(root / "logs" / "stderr.log"),
        }

    LOG_STREAMS = {
        "stdout": ("logs", "stdout.log"),
        "stderr": ("logs", "stderr.log"),
        "scheduler_stdout": ("logs", "scheduler.stdout"),
        "scheduler_stderr": ("logs", "scheduler.stderr"),
    }
    _TERMINAL_LOG_STATES = TERMINAL_JOB_STATES

    @staticmethod
    def _read_local_log(base_dir: Path, parts: tuple[str, str], *, offset: int | None, limit: int, identity: str | None) -> dict[str, Any]:
        return read_log_chunk(base_dir, parts[0], parts[1], offset=offset, limit=limit, identity=identity)

    def _read_remote_log(self, remote_dir: str, parts: tuple[str, str], *, offset: int | None, limit: int, identity: str | None) -> dict[str, Any]:
        argv = [
            "python3", "-B", "-c", remote_script_source(),
            remote_dir, parts[0], parts[1],
            "" if offset is None else str(offset),
            str(limit),
            "" if identity is None else identity,
        ]
        result = self.run_command(shlex.join(argv), check=False)
        if result.returncode:
            raise RuntimeError("remote job log read failed: " + result.stderr.strip()[:2000])
        payload = json.loads(result.stdout)
        if not payload.get("available"):
            return empty_log_chunk()
        raw = base64.b64decode(payload["data_b64"])
        return {
            "available": True,
            "text": raw.decode("utf-8", errors="replace"),
            "offset": int(payload["offset"]),
            "size_bytes": int(payload["size_bytes"]),
            "identity": payload["identity"],
            "reset": bool(payload["reset"]),
            "truncated": bool(payload["truncated"]),
            "eof": bool(payload["eof"]),
        }

    def logs(
        self,
        receipt: JobReceipt,
        *,
        stream: str = "stdout",
        offset: int | None = None,
        limit: int = DEFAULT_JOB_LOGS_LIMIT,
        identity: str | None = None,
    ) -> dict[str, Any]:
        if stream not in self.LOG_STREAMS:
            raise ValueError("job_logs_stream_invalid: use stdout, stderr, scheduler_stdout or scheduler_stderr")
        if type(limit) is not int or not 1 <= limit <= MAX_JOB_LOGS_LIMIT:
            raise ValueError(f"job_logs_limit_invalid: limit must be 1..{MAX_JOB_LOGS_LIMIT} bytes")
        if offset is not None and (type(offset) is not int or offset < 0):
            raise ValueError("job_logs_offset_invalid: offset must be a non-negative integer")
        if identity is not None and (not isinstance(identity, str) or len(identity) > 256):
            raise ValueError("job_logs_identity_invalid")
        if receipt.metadata.get("submission_error"):
            return {
                "job_id": receipt.job_id, "platform": self.name, "stream": stream, "source": "local",
                **empty_log_chunk(), "state": JobState.FAILED.value, "finished": True,
            }
        current = self.status(receipt)
        finished = current.state in self._TERMINAL_LOG_STATES
        parts = self.LOG_STREAMS[stream]
        root = Path(receipt.cwd)
        local_logs_dir = root / parts[0]
        local_candidate = local_logs_dir / parts[1]
        if self.shared:
            source = "shared"
            chunk = self._read_local_log(root.resolve(), parts, offset=offset, limit=limit, identity=identity)
        elif finished and (local_logs_dir.is_symlink() or local_candidate.is_symlink() or local_candidate.is_file()):
            source = "local"
            chunk = self._read_local_log(root.resolve(), parts, offset=offset, limit=limit, identity=identity)
        else:
            remote_dir = str(receipt.metadata["remote_dir"])
            source = "staged"
            if self.transport.name == "local":
                raw_boundary = Path(os.path.abspath(remote_dir))
                if raw_boundary.is_symlink() or not raw_boundary.resolve().is_relative_to(self.transport.root):
                    raise ValueError("staged job log directory escapes execution storage or is a symlink")
                chunk = self._read_local_log(raw_boundary.resolve(), parts, offset=offset, limit=limit, identity=identity)
            else:
                chunk = self._read_remote_log(remote_dir, parts, offset=offset, limit=limit, identity=identity)
        return {
            "job_id": receipt.job_id,
            "platform": self.name,
            "stream": stream,
            "source": source,
            **chunk,
            "state": current.state.value,
            "finished": finished,
        }

    @staticmethod
    def _cancellation_acknowledged(receipt):
        path = Path(receipt.cwd) / 'cancel.request'
        try:
            value = json.loads(path.read_text())
        except FileNotFoundError:
            return False
        if not isinstance(value, dict):
            raise ValueError(f'corrupt cancellation receipt: {path}')
        return (value.get('schema_version') == 'external-cancellation/1' and
                value.get('scheduler_id') == receipt.metadata.get('scheduler_id'))

    @staticmethod
    def _persist(receipt: JobReceipt, status: JobStatus) -> None:
        StagedJobPlatform._write(Path(receipt.cwd) / 'status.json', {
            'job_id': status.job_id, 'state': status.state.value,
            'platform': status.platform, 'exit_code': status.exit_code,
            'started_at': status.started_at, 'finished_at': status.finished_at,
            'error': status.error, 'diagnostics': dict(status.diagnostics),
        })

    @staticmethod
    def _write(path: Path, value: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile('w', dir=path.parent, prefix='.' + path.name, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                json.dump(value, stream, indent=2, default=str)
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)

    @staticmethod
    def receipt_from_disk(path: str | Path) -> JobReceipt:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        return JobReceipt(
            job_id=str(value["job_id"]), platform=str(value["platform"]),
            submitted_at=str(value["submitted_at"]), command=tuple(value["command"]),
            cwd=str(value["cwd"]), pid=value.get("pid"), metadata=value.get("metadata", {}),
            workspace_id=value.get("workspace_id"),
        )
