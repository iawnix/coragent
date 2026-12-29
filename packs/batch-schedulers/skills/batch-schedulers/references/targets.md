# Platforms and scheduler entries

Platform selection, software environments, storage and multi-platform plans are defined in `execution-platforms`.

For managed local plugins, set `adapter = "batch-schedulers.<name>"` to pin the
installed revision. SSH also requires deploying the script on the submission host
and configuring its remote `handler` argv. For standalone programs such as Qrun,
use the `handler` argv returned by the installer.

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
schedulers.main.adapter = "batch-schedulers.tri"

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
