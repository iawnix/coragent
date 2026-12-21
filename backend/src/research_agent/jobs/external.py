"""Durable external tasks observed through an installation-selected JSON command."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
from pathlib import Path
import shlex
import subprocess
import tempfile

from research_agent.foundation.io import file_sha256
from .config_contract import SITE_SUBMISSION_FIELDS, SUBMISSION_FIELDS, validate_submission
from .models import JobOutput, JobReceipt, JobState, JobStatus, RESERVED_JOB_PATHS, TERMINAL_JOB_STATES, check_output_input_overlap
from .process_environment import validate_environment
from .staged import StagedJobPlatform, _now


PROTOCOL = "coragent-external-job/1"
TERMINAL = TERMINAL_JOB_STATES


class ExternalHandlerError(RuntimeError):
    def __init__(self, error):
        self.details = error
        super().__init__(error['code'] + ': ' + error['message'])


class ExternalJobPlatform(StagedJobPlatform):
    """The handler owns native CLI syntax; this platform owns Job lifecycle."""

    def __init__(self, config, *, platform_name="external"):
        from research_agent.foundation.plugin_bindings import bind_adapter
        config = bind_adapter(config)
        handler = config.get("handler")
        if (not isinstance(handler, list) or not handler or
                any(not isinstance(arg, str) or not arg or "\0" in arg for arg in handler)):
            raise ValueError("external target requires a handler argv")
        self.handler = handler
        self.handler_environment = config.get("handler_environment", {})
        if not isinstance(self.handler_environment, dict):
            raise ValueError("handler_environment must be a table")
        validate_environment(self.handler_environment)
        transport = config.get("transport")
        if transport not in {"local", "ssh"}:
            raise ValueError("external transport must be local or ssh")
        root = config.get("work_root")
        if not isinstance(root, str) or not Path(root).is_absolute():
            raise ValueError("external target requires an absolute work_root")
        self.driver = "external"
        self.scope = "local"
        self.cluster_name = None
        self.target_config_digest = None
        super().__init__({**config, "transport": transport}, platform_name=platform_name)

    def _invoke(self, request):
        from research_agent.foundation.plugin_bindings import bind_adapter
        bind_adapter(self.config)  # Verify the pinned revision for every recovery call.
        variables = [f"{key}={value}" for key, value in self.handler_environment.items()]
        argv = ["env", *variables, *self.handler]
        script = "printf '%s' " + shlex.quote(json.dumps(request)) + " | " + shlex.join(argv)
        result = self.run_command(script, check=False)
        if result.returncode:
            raise RuntimeError("external handler failed: " + result.stderr.strip()[:2000])
        value = json.loads(result.stdout)
        if not isinstance(value, dict) or value.get("schema_version") != PROTOCOL:
            raise ValueError("invalid external handler response")
        if isinstance(value.get('error'), dict):
            raise ExternalHandlerError(self._validate_handler_error(value['error']))
        return value

    @staticmethod
    def _validate_handler_error(error):
        if (not isinstance(error, dict)
                or not isinstance(error.get('code'), str) or not isinstance(error.get('message'), str)
                or type(error.get('retryable')) is not bool
                or error.get('action_outcome') not in {'unknown', 'not_submitted'}):
            raise ValueError('invalid external handler error')
        return error

    def probe(self, spec):
        missing = [str(path) for path in spec.inputs if not path.exists()]
        observation = {}
        try:
            result = self.run_command(f"test -d {shlex.quote(self.remote_root)} && test -w {shlex.quote(self.remote_root)}", check=False)
            if self.shared:
                self.shared.probe(spec.cwd)
            observation = self._invoke({"schema_version": PROTOCOL, "action": "probe"})
            available = result.returncode == 0 and observation.get("available") is True
            error = None if available else observation.get("error", "execution root or handler unavailable")
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            available, error = False, str(exc)
        return {"platform": self.name, "available": available, "transport": self.transport.name,
                "work_root": self.remote_root, "file_mode": self.file_mode, "cwd_exists": spec.cwd.is_dir(),
                "inputs_present": not missing, "missing_inputs": missing, "error": error,
                **({'queue': observation['queue']} if isinstance(observation.get('queue'), dict) else {})}

    @staticmethod
    def _identity(value):
        identity = value.get("scheduler_id")
        if not isinstance(identity, str) or not identity or len(identity) > 256 or "\0" in identity:
            raise ValueError("external handler returned no valid scheduler_id; reconcile before retrying")
        return identity

    def start(self, spec):
        from research_agent.foundation.plugin_bindings import require_enabled_adapter
        require_enabled_adapter(self.config)
        # Existing execution evidence never proves that a submission is new.
        if any((spec.cwd / name).exists() or (spec.cwd / name).is_symlink() for name in ("receipt.json", "spec.json", "status.json")):
            raise ValueError("job directory already contains an execution; reconcile instead of resubmitting")
        try:
            request, metadata = self._prepare_submission(spec)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            # No submit action has been invoked. A probe/copy failure cannot
            # hide acceptance by the scheduler, even if its transport failed.
            return self._not_submitted(spec, {
                'code': 'submission_preparation_failed', 'message': str(exc),
                'retryable': False, 'action_outcome': 'not_submitted', 'phase': 'preparation'})
        try:
            value = self._invoke(request)
        except ExternalHandlerError as exc:
            if exc.details['action_outcome'] != 'not_submitted':
                raise
            return self._not_submitted(spec, exc.details)
        return self._receipt(spec.job_id, spec.cwd, self._identity(value), metadata, spec.command, spec.workspace_id)

    def _prepare_submission(self, spec):
        validate_submission({key: value for key, value in spec.metadata.items() if key in SUBMISSION_FIELDS},
                            allowed_queues=(self.allowed_queues,), executor=self.config.get('executor'))
        probe = self.probe(spec)
        if not all(probe[key] for key in ("available", "cwd_exists", "inputs_present")):
            raise ValueError(f"external execution probe failed: {probe}")
        # A recreated workspace may reuse its ID, path and Job counter. Give
        # each new execution its own identity; spec.json persists it before
        # submission, and recovery always uses that recorded request.
        execution_id = secrets.token_hex(16)
        directory = self._remote_dir(spec, execution_id)
        wrapper, scratch, timeout = self._wrapper(spec, directory,
            inherit_environment=(
                "CUDA_VISIBLE_DEVICES", "NVIDIA_VISIBLE_DEVICES", "ROCR_VISIBLE_DEVICES",
                "SLURM_JOB_ID", "SLURM_NTASKS", "SLURM_NODELIST", "PBS_NODEFILE",
            ))
        # In shared mode prepare only private execution controls; the ordinary
        # Job API has already placed immutable inputs in this directory.
        storage = self.stage_inputs(spec, directory) if self.shared else {}
        if self.shared:
            wrapper = '#!/bin/sh\n' + self.shared.guard(directory, storage['shared_token']) + wrapper.removeprefix('#!/bin/sh\n')
        identity = hashlib.sha256(json.dumps([self.name, spec.workspace_id, str(spec.cwd.resolve()),
                                              spec.job_id, execution_id]).encode()).hexdigest()
        request = {"schema_version": PROTOCOL, "action": "submit", "job_id": spec.job_id,
                   "request_id": "coragent-" + identity, "cwd": directory,
                   "script": directory + "/.coragent/run.sh", "resources": spec.metadata.get("resources", {}),
                   "queue": spec.metadata.get("queue"), "timeout_seconds": timeout,
                   **{field: spec.metadata[field] for field in SITE_SUBMISSION_FIELDS if spec.metadata.get(field)}}
        metadata = {**spec.metadata, **storage, "execution_id": execution_id,
                    "file_mode": self.file_mode, "remote_dir": directory, "scratch_path": scratch,
                    "execution_timeout_seconds": timeout, "external_request": request,
                    "transport": self.transport.name, "driver": "external", "target_name": self.name,
                    "scope": self.scope, "cluster_name": self.cluster_name,
                    "target_config_digest": self.target_config_digest}
        cwd_resolved = spec.cwd.resolve()
        staged_input_rels = [
            str(item.resolve().relative_to(cwd_resolved))
            if item.resolve().is_relative_to(cwd_resolved)
            else item.name
            for item in spec.inputs
        ]
        spec_path = spec.cwd / "spec.json"
        self._write(spec_path, {"job_id": spec.job_id, "command": list(spec.command), "cwd": str(spec.cwd),
                    "inputs": staged_input_rels,
                    "outputs": [output.__dict__ for output in spec.outputs], "metadata": metadata,
                    "workspace_id": spec.workspace_id, "remote_dir": directory})
        metadata = {**metadata, "spec_sha256": file_sha256(spec_path)}
        if not self.shared:
            self.stage_inputs(spec, directory)
        with tempfile.NamedTemporaryFile("w", dir=spec.cwd, delete=False) as stream:
            path = Path(stream.name)
            stream.write(wrapper)
        try:
            if self.shared:
                os.replace(path, request['script'])
                os.chmod(request['script'], 0o700)
            else:
                self.transport.copy(path, request["script"])
        finally:
            path.unlink(missing_ok=True)
        if not self.shared:
            self.run_command("chmod 700 " + shlex.quote(request["script"]))
        return request, metadata

    def _not_submitted(self, spec, error):
        path = spec.cwd / 'spec.json'
        saved = json.loads(path.read_text()) if path.exists() else {
            'job_id': spec.job_id, 'command': list(spec.command), 'cwd': str(spec.cwd),
            'outputs': [output.__dict__ for output in spec.outputs],
            'workspace_id': spec.workspace_id, 'metadata': {
                **spec.metadata, 'file_mode': self.file_mode, 'driver': 'external',
                'target_name': self.name, 'transport': self.transport.name,
                'target_config_digest': self.target_config_digest}}
        metadata = {**saved['metadata'], 'submission_error': error}
        # Save evidence before the receipt so an interrupted receipt write can
        # recover locally, without contacting an unavailable submission host.
        self._write(path, {**saved, 'metadata': metadata})
        receipt = self._receipt(spec.job_id, spec.cwd, None, metadata, spec.command, spec.workspace_id)
        self._persist(receipt, self.status(receipt))
        return receipt

    def _receipt(self, job_id, cwd, scheduler_id, metadata, command, workspace_id):
        receipt = JobReceipt(job_id, self.name, _now(), tuple(command), str(cwd), None,
                             {**metadata, "scheduler_id": scheduler_id}, workspace_id)
        self._write(Path(cwd) / "receipt.json", receipt.__dict__)
        return receipt

    def _check_target(self, metadata):
        if metadata.get('file_mode', 'staged') != self.file_mode:
            raise ValueError('external file_mode changed; restore the original target to reconcile')
        recorded = metadata.get("target_config_digest")
        if recorded != self.target_config_digest:
            raise ValueError("external target configuration changed; restore the original target to reconcile")

    def recover_receipt(self, job_id, cwd):
        spec = json.loads((cwd / "spec.json").read_text())
        metadata = spec["metadata"]
        self._check_target(metadata)
        recorded_id = spec.get('job_id') or metadata.get('external_request', {}).get('job_id')
        if recorded_id != job_id:
            raise ValueError("external recovery identity mismatch")
        if metadata.get('submission_error'):
            return self._receipt(job_id, cwd, None, metadata, spec['command'], spec.get('workspace_id'))
        request = metadata["external_request"]
        value = self._invoke({**request, "action": "recover"})
        if value.get("found") is False:
            capabilities = self._invoke({"schema_version": PROTOCOL, "action": "probe"}).get("capabilities", [])
            if "recover_fence" not in capabilities:
                return None
            # Absence alone is not proof: the original submit may still arrive.
            # A capable adapter atomically returns the existing receipt or
            # fences that exact identity without launching a new calculation.
            value = self._invoke({**request, "action": "recover", "fence_if_missing": True})
            if value.get("found") is not True:
                return None
        return self._receipt(job_id, cwd, self._identity(value), {**metadata, "recovered": True},
                             spec["command"], spec.get("workspace_id"))

    def _request(self, receipt, action):
        self._check_target(receipt.metadata)
        return {**receipt.metadata["external_request"], "action": action,
                "scheduler_id": receipt.metadata["scheduler_id"]}

    def _cached_status(self, receipt):
        try:
            self._check_target(receipt.metadata)
        except ValueError as exc:
            return JobStatus(receipt.job_id, JobState.UNKNOWN, self.name, error=str(exc))
        rejected = receipt.metadata.get('submission_error')
        if rejected:
            return JobStatus(receipt.job_id, JobState.FAILED, self.name, finished_at=receipt.submitted_at,
                             error=rejected['message'], diagnostics={'submission_error': rejected})
        path = Path(receipt.cwd) / "status.json"
        if path.exists():
            try:
                saved = json.loads(path.read_text())
                if not isinstance(saved, dict) or not isinstance(saved.get("state"), str):
                    raise ValueError("invalid cached status.json")
                saved_state = JobState(saved["state"])
                if saved.get("job_id") == receipt.job_id and saved_state in TERMINAL:
                    if self.shared and saved_state == JobState.SUCCEEDED:
                        self.shared.check_receipt(receipt, success=True)
                    return JobStatus(**{**saved, "state": saved_state})
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                return JobStatus(receipt.job_id, JobState.UNKNOWN, self.name, error=str(exc))
        return None

    def status(self, receipt):
        cached = self._cached_status(receipt)
        if cached is not None:
            return cached
        return self._status_response(receipt, lambda: self._invoke(self._request(receipt, "status")))

    def statuses(self, receipts):
        """Optional batch capability; never retry a failed batch as individual queries."""
        results = [self._cached_status(receipt) for receipt in receipts]
        pending = [(index, receipt) for index, receipt in enumerate(receipts) if results[index] is None]
        if not pending:
            return results
        try:
            requests = [self._request(receipt, "status") for _, receipt in pending]
            # Keep the JSON shell argument below Linux's per-argument bound.
            # Split read-only batches without imposing a Job count quota.
            if len(pending) > 1 and (len(pending) > 256 or len(json.dumps(requests).encode()) > 64 * 1024):
                middle = len(receipts) // 2
                return self.statuses(receipts[:middle]) + self.statuses(receipts[middle:])
            if len(pending) > 1 and not hasattr(self, "_status_many_supported"):
                probe = self._invoke({"schema_version": PROTOCOL, "action": "probe"})
                self._status_many_supported = "status_many" in probe.get("capabilities", [])
            if len(pending) == 1 or not self._status_many_supported:
                for index, receipt in pending:
                    results[index] = self.status(receipt)
                return results
            # Full requests preserve each Job's identity/fingerprint checks.
            value = self._invoke({"schema_version": PROTOCOL, "action": "status_many",
                                  "requests": requests})
            values = value.get("results")
            if not isinstance(values, list) or len(values) != len(pending):
                raise ValueError("incomplete external batch status response")
            for (index, receipt), item in zip(pending, values):
                results[index] = self._status_response(receipt, lambda item=item: item)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            if (isinstance(exc, ExternalHandlerError) and exc.details.get("code") == "response_too_large"
                    and len(receipts) > 1):
                middle = len(receipts) // 2
                return self.statuses(receipts[:middle]) + self.statuses(receipts[middle:])
            for index, receipt in pending:
                results[index] = JobStatus(receipt.job_id, JobState.UNKNOWN, self.name, error=str(exc))
        return results

    def _status_response(self, receipt, fetch):
        try:
            value = fetch()
            if not isinstance(value, dict):
                raise ValueError("invalid external status response")
            if isinstance(value.get("error"), dict):
                raise ExternalHandlerError(self._validate_handler_error(value["error"]))
            if self._identity(value) != receipt.metadata["scheduler_id"]:
                raise ValueError("external status identity mismatch")
            raw_state = value.get("state")
            if not isinstance(raw_state, str):
                raise ValueError("external status missing state")
            state = JobState(raw_state)
            if state == JobState.COLLECTED:
                raise ValueError("collection is owned by the Job manager")
            if state == JobState.CREATED:
                raise ValueError("external task has not been submitted")
            if not isinstance(value.get("diagnostics", {}), dict):
                raise ValueError("external diagnostics must be an object")
            code = value.get("exit_code")
            if code is not None and type(code) is not int:
                raise ValueError("external exit_code must be an integer")
            if state in TERMINAL and value.get("execution_finished") is not True:
                raise ValueError("external terminal state lacks execution_finished confirmation")
            if state == JobState.SUCCEEDED and code != 0:
                raise ValueError("external success requires exit code zero")
            if self.shared and state == JobState.SUCCEEDED:
                self.shared.check_receipt(receipt, success=True)
            diagnostics = dict(value.get("diagnostics", {}))
            if self._cancellation_acknowledged(receipt):
                diagnostics["cancellation_acknowledged"] = True
            status = JobStatus(receipt.job_id, state, self.name, exit_code=code,
                               started_at=value.get("started_at"), finished_at=value.get("finished_at"),
                               error=value.get("error"), diagnostics=diagnostics)
            if state in TERMINAL:
                self._persist(receipt, status)
            return status
        except ExternalHandlerError as exc:
            return JobStatus(receipt.job_id, JobState.UNKNOWN, self.name, error=str(exc),
                             diagnostics={'handler_error': exc.details})
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            return JobStatus(receipt.job_id, JobState.UNKNOWN, self.name, error=str(exc))

    def cancel(self, receipt):
        current = self.status(receipt)
        if current.state in TERMINAL:
            return current
        if not self._cancellation_acknowledged(receipt):
            try:
                value = self._invoke(self._request(receipt, "cancel"))
                if self._identity(value) != receipt.metadata["scheduler_id"] or value.get("accepted") is not True:
                    raise ValueError("external cancellation was not acknowledged")
                self._write(Path(receipt.cwd) / "cancel.request", {"schema_version": "external-cancellation/1",
                            "scheduler_id": receipt.metadata["scheduler_id"], "acknowledged_at": _now()})
            except ExternalHandlerError as exc:
                return JobStatus(receipt.job_id, JobState.UNKNOWN, self.name, error=str(exc),
                                 diagnostics={'handler_error': exc.details, 'cancellation_acknowledged': False})
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                return JobStatus(receipt.job_id, JobState.UNKNOWN, self.name, error=str(exc),
                                 diagnostics={'cancellation_acknowledged': False})
        status = self.status(receipt)
        return JobStatus(
            status.job_id, status.state, status.platform,
            exit_code=status.exit_code, started_at=status.started_at, finished_at=status.finished_at,
            error=status.error,
            diagnostics={**dict(status.diagnostics), 'cancellation_acknowledged': True},
        )

    def collect(self, receipt):
        # Even a cached terminal status must collect from its original target.
        self._check_target(receipt.metadata)
        if receipt.metadata.get('submission_error'):
            # Nothing executed, so no staged input is a produced output. Do not
            # contact storage/SSH or require a successfully prepared shared token.
            spec_doc = json.loads((Path(receipt.cwd) / 'spec.json').read_text())
            if not isinstance(spec_doc, dict) or not isinstance(spec_doc.get('outputs'), list):
                raise ValueError(f'job {receipt.job_id} has invalid spec.json; cannot verify declared outputs')
            parsed_outputs = []
            for item in spec_doc['outputs']:
                parsed = JobOutput.from_dict(item)
                if Path(parsed.path).parts[0] in RESERVED_JOB_PATHS:
                    raise ValueError('output path overlaps Job control files or escapes job cwd')
                parsed_outputs.append(parsed)
            staged_inputs = []
            manifest_path = Path(receipt.cwd) / 'input_manifest.json'
            if manifest_path.is_symlink():
                raise ValueError('input_manifest.json must not be a symlink')
            if manifest_path.is_file() and not manifest_path.is_symlink():
                manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
                if isinstance(manifest, dict):
                    staged_inputs.extend(str(key) for key in manifest.keys())
            if isinstance(spec_doc.get('inputs'), list):
                staged_inputs.extend(str(item) for item in spec_doc['inputs'] if isinstance(item, str))
            check_output_input_overlap(staged_inputs, parsed_outputs)
            outputs = [{'path': item.path, 'required': item.required, 'exists': False}
                       for item in parsed_outputs]
            errors = [{'path': item['path'], 'error': 'not_submitted'} for item in outputs if item['required']]
            from .outputs import output_identity
            return {'job_id': receipt.job_id, 'status': self.status(receipt).__dict__, 'outputs': outputs,
                    'output_validation': {'complete': not errors, 'errors': errors},
                    **output_identity(outputs),
                    'stdout': str(Path(receipt.cwd) / 'logs/stdout.log'),
                    'stderr': str(Path(receipt.cwd) / 'logs/stderr.log')}
        return super().collect(receipt)

    def logs(self, receipt, *, stream="stdout", offset=None, limit=None, identity=None):
        self._check_target(receipt.metadata)
        kwargs = {"stream": stream, "offset": offset, "identity": identity}
        if limit is not None:
            kwargs["limit"] = limit
        return super().logs(receipt, **kwargs)
