# Platforms and scheduler entries

Platform selection, software environments, storage and multi-platform plans are defined in `execution-platforms`.

Set `executor`, `handler` and `handler_environment` under the selected platform's
`schedulers.<entry>` configuration. Handler argv uses the submission host's actual Python
and script paths. Replace `/absolute/batch-schedulers-plugin` in the examples with
the installed plugin's immutable `path` returned by `install.sh plugin list --json`.
Handlers live under `batch-schedulers/scripts/` within that plugin root.
For a local platform, resolve the script from the installed Skill path. For SSH, install
the standalone handler on the remote submission host and configure its remote absolute
path and Python; the controller's `CORAGENT_PACKAGE_ROOT` does not identify a remote path.

For example, merge this TRI platform into the installation's configuration:

```toml
[execution]
schema_version = 2
default_platform = "compute"

[execution.platforms.compute]
transport = "local"
default_scheduler = "main"
storage.work_root = "/absolute/shared/coragent-jobs"
schedulers.main.executor = "tri"
schedulers.main.handler = ["/usr/bin/python3", "/absolute/batch-schedulers-plugin/batch-schedulers/scripts/tri.py"]

[execution.platforms.compute.schedulers.main.handler_environment]
TRI_SOCKET = "/absolute/runtime/tri/server.sock"

[execution.platforms.compute.schedulers.main.submission.resources]
cpus = 4
memory_mb = 4096
```

Create the work root on storage visible to the compute nodes. For a remote
submission host, use `transport = "ssh"` and set `ssh_host`; handler, socket and
work-root paths then belong to that host. Configure scientific software bindings
separately under `execution.platforms.compute.bindings`. The default `staged`
file mode copies inputs and collects outputs; `storage.file_mode = "shared"`
requires the workspace to be visible at the same path on all participating hosts.
