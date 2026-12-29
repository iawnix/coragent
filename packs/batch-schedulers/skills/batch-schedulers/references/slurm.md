# Slurm integration

Use `executor="slurm"` and local `adapter="batch-schedulers.slurm"`. For SSH also set remote `handler=["/usr/bin/python3", "/absolute/batch-schedulers-plugin/scripts/batch.py", "slurm"]`. Configure `CORAGENT_SBATCH`, `CORAGENT_SQUEUE`, `CORAGENT_SACCT` and `CORAGENT_SCANCEL` for native command paths.

`submission.queue` selects the partition. CPU, memory and GPU requests become `--cpus-per-task`, `--mem` and `--gpus`; optional site parameters `account`, `qos`, `constraint`, `gres` (mutually exclusive with `resources.gpus`), and installation-only `extra_args` map to `--account`, `--qos`, `--constraint`, `--gres` and guarded extra flags. Use `job_logs` to read `stdout`, `stderr`, `scheduler_stdout`, and `scheduler_stderr`. Inspect `squeue` for live state and waiting reasons and `sacct` for terminal accounting. Preserve submission comments with `AccountingStoreFlags=job_comment`; recovery matches the full request identity in that comment. `COMPLETING` still represents cleanup, and exit signals contribute to the normalized exit code.

See [target configuration and recovery](targets.md) for transport, storage and submission journals, and [native commands](commands.md) for queries, logs and cancellation checks.
