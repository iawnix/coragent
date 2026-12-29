# Torque integration

Use `executor="torque"` and local `adapter="batch-schedulers.torque"`. For SSH also set remote `handler=["/usr/bin/python3", "/absolute/batch-schedulers-plugin/scripts/batch.py", "torque"]`. Native commands are `qsub`, `qstat` and `qdel`; override their paths with `CORAGENT_QSUB`, `CORAGENT_QSTAT` and `CORAGENT_QDEL`.

CPU requests become `nodes=1:ppn=N` (plus `:gpus=G` when `resources.gpus` is set), memory becomes `mem=Mmb`, `submission.account` becomes `-A`, `submission.gres` becomes `-l gres=...` (mutually exclusive with `resources.gpus`), and site-only `submission.extra_args` are appended with reserved-flag protection. Use `job_logs` to inspect live/finished `stdout`, `stderr`, `scheduler_stdout`, and `scheduler_stderr`. The handler reads `qstat -x` XML, including records retained by that installation, and matches `CORAGENT_REQUEST_ID` for recovery. On Maui/Moab sites, `checkjob JOB_ID` can explain resource feasibility. A disappeared record remains unknown.

See [target configuration and recovery](targets.md) for transport, storage and submission journals, and [native commands](commands.md) for queries, logs and cancellation checks.
