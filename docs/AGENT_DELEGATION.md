# Agent delegation

English | [简体中文](AGENT_DELEGATION.zh-CN.md)

Other agents can delegate work using `coragent agent`. This JSON CLI uses the
installation Host and Pi durable without opening a terminal, importing local Pi
UI dependencies, or creating another task database. It is not a standard A2A
endpoint or an MCP server.

## Submit and track

Complete normal installation and model configuration first. Persist a unique
request key in the calling agent before submitting:

```bash
coragent agent submit --workspace reaction-a --request-id study-001 \
  --text 'Study the reaction paths in this workspace; save a report with evidence and limitations.'
coragent agent status --workspace reaction-a --request-id study-001
coragent agent result --workspace reaction-a --request-id study-001

# Read the fleet in one Host RPC (optionally filter task state and usage)
coragent agent list --states waiting --include-usage
```

Submit returns after input admission, without waiting for research completion.
Use `--stdin` instead of `--text` for long prompts. Call through subprocess
argument arrays; do not interpolate generated prompts into shell command strings.

Normal commands write exactly one JSON object on stdout, with schema version
`coragent-delegation/1`. `ok: true` means the operation succeeded, not that the
research succeeded. Exit codes are 0 for operation success, 1 for runtime failure,
and 2 for invalid arguments. `--help` prints ordinary help. Failures include
`error.code`, `message`, and `retryable`; errors after connecting also include the
delegation handle where possible. Installation startup failures may omit it.

The handle contains `workspace_id`, the caller's `request_id`, and a deterministic
`session_id`. Each workspace/key pair gets its own durable session instead of
attaching to a recent human session. Files and Research Memory remain shared
within a workspace; use separate workspaces for file isolation. Retain the
workspace and session while recovery is needed.

Repeating submit reuses the same session and Pi input receipt. Reusing a key with
different text fails. After disconnection or a lost response, repeat the original
parameters or query status; do not automatically choose a new key.
`--timeout-ms` defaults to 30000 (range 1–2147483647) and applies to each Host RPC,
not to the research lifetime. Client exit/timeouts do not cancel background work.
On `request_uncertain`, inspect status and startup health instead of retrying
blindly. The CLI never automatically retries writes.

## State and results

Status returns the original `input` receipt (or a reply receipt selected with
`--message-id`), `overview` with current task/Job/continuation state, and a `tasks`
page containing IDs, revisions, and states. Use `--limit 1..100` and pass the
returned `next_cursor` as `--cursor` for subsequent task pages.

**Input completion does not imply research completion.** Research can still be
active, waiting, paused, blocked, or completing. Inspect the overview task's
`block_kind`, `reason`, and `resume_when` when more information is needed. Ordinary
questions may not register a research task at all.

Read the full task using an ID from status:

```bash
coragent agent result --workspace reaction-a --request-id study-001 --task-id TASK_ID
```

Result returns `input`, published assistant `messages`, and optionally full
`task`, `research`, and `session_job_ids`. Reasoning and tool output are excluded.
Messages belong to the session, not necessarily the selected task, and are not a
completion signal. Task progress, completion evidence, and research snapshots
provide report/material references. Remote references remain remote; retrieve
files using the existing [Files API](../contracts/files/README.md).

With a selected task, `task_finished` is true for completed, partial, or cancelled
tasks; `task_succeeded` is true only for completed tasks. Both are null without a
task selection. Missing tasks/query failures are errors, never successful
completion. The sequential observations are not an atomic snapshot.

Messages default to 50 chunks per page (`--limit` 1–100 overrides). Paging runs
inside the Worker before IPC; each message page is bounded to 512 KiB. Pass
`next_cursor` as `--cursor` until it is null. A message can span pages: concatenate
chunks with the same `entry_id` in `offset` order (UTF-16 code units); `complete`
marks its final chunk. Save `last_entry` to poll for subsequent messages using
`--after-entry`. `next_after_entry` tracks fully emitted entries only; it cannot
replace the cursor while a message is incomplete. Task and message cursors differ.
A changed/compacted message returns `message_page_changed`; restart from your last
fully assembled entry. Only published assistant text is returned. Selected task
and research records are separate queries and retain their existing transport limits.

See [runtime policies](RUNTIME_POLICIES.md) for retention, observation capacity,
recovery, and the distinction between wait timeout and execution cancellation.

## Reply and cancel

```bash
coragent agent reply --workspace reaction-a --request-id study-001 \
  --message-id reply-001 --text 'Use method A and include error analysis.'
coragent agent cancel --workspace reaction-a --request-id study-001 \
  --task-id TASK_ID --message-id cancel-001 --expected-revision 7 --jobs keep
```

Each new reply needs a new message ID; retries preserve that ID and text. Replies
enter the main session's follow-up queue; they are not independent BTW questions
and do not promise to resume an explicitly paused task. Existing Monitor APIs
provide pause/resume controls.

Cancellation requires a task ID, the current revision from status/result, and
`--jobs keep` or `--jobs cancel`. It also needs a stable control message ID.
On a revision conflict, reread the task, review its changed state, and use a new
control message ID. Conflicts are never silently overridden. Cancellation does
not prove external processes stopped; inspect the returned Job observations.
Before task registration there is no task ID to cancel; use the existing session
pause API to stop the current input.

## Operate on an existing session

Use the workspace and session IDs from `agent list`, including for conversations opened in the TUI.
The following example uses `jq` to print the pairs. Set `ws` and `sid` to the pair you intend to operate on.

```bash
coragent agent list --workspace reaction-a |
  jq -r '.workspaces[] | .workspace_id as $w | .sessions[] | [$w, .session_id] | @tsv'
ws=reaction-a
sid=SESSION_ID
coragent session send --workspace "$ws" --session-id "$sid" --message-id note-001 --text 'Use method A.'
coragent session receipt --workspace "$ws" --session-id "$sid" --message-id note-001
coragent session status --workspace "$ws" --session-id "$sid"
# To interrupt the turn you inspected, copy its non-null turn_id from status.
coragent session interrupt --workspace "$ws" --session-id "$sid" --turn-id TURN_ID --request-id stop-001
```

`status` reads session metadata and keeps idle Workers hibernated. It reports `online`,
`hibernated`, `is_streaming` and `turn_id` (`null` when idle). `send` accepts
`--text` or `--stdin` and queues a follow-up when busy. Reuse the same message ID
and content to retry. An accepted receipt confirms input admission. `interrupt`
requests an abort and pauses the current user task, if present. Reuse its request ID
to retry the same operation. If the observed turn has ended, a new interrupt request
returns `turn_not_active` and leaves the next turn running.

Session commands emit one `coragent-session-cli/1` JSON object with `ok` and
`operation`. Successful writes include the Host `receipt`. Exit codes are 0 for
success, 1 for a runtime or Host rejection, and 2 for invalid arguments.

Use `receipt` after a lost response. An `ok` read with `receipt.state == "not_found"` means no admission is visible yet. Retry the original send with the same message ID and text.

## Remote and embedded use

All operations accept the existing SSH connection options:

```bash
coragent agent status --workspace reaction-a --request-id study-001 \
  --remote-host compute --remote-host-socket /ABS/host.sock \
  --remote-proxy-path /ABS/apps/agent/transport/ssh.mjs
```

This uses one Host RPC connection and creates no local research workspace.
Authorization is inherited from installation/SSH access; no new agent identity
or privilege boundary is introduced. Remote connection flags (`--remote-host`,
`--remote-host-socket`, `--remote-proxy-path`, `--ssh-config`, `--ssh-option`)
are privileged operator parameters and must never be populated from untrusted or
model-generated input. Queries do not call the model; submit/reply
use the normal model execution path.

Node callers can import `createDelegationClient` from
`apps/agent/delegation/client.mjs`, pass
`(method, params) => peer.request(method, params)`, and call
`execute(operation, params)`. Parameters use underscore names; CLI `--workspace`
maps to `workspace_id`. Create the peer with `connectHost` or `connectHostSsh`
and close it afterward. The module throws errors with a `code`; the CLI wraps
them in JSON. Future MCP or standard A2A adapters can reuse this module while
Host/Pi continue to own execution, recovery, and Job management.
