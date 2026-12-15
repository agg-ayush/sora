# devin-orchestrate

Registers `devin_orchestrate`, a Hermes tool that supervises Devin CLI through JSON-RPC over the Agent Client Protocol (ACP).

## Why ACP

The installed Devin CLI supports `session/new`, `session/load`, `session/prompt`, `session/cancel`, structured `session/update` events, and mid-turn prompts. ACP carries session identity, turn completion, cancellation, and recovery without terminal scraping. A tmux wrapper was rejected because pane text supplies none of those guarantees and would make prompt completion and recovery ambiguous.

## Setup

- Put `devin` on `PATH`, or set `DEVIN_BIN` to the executable.
- Run `devin auth status`. Authenticate with `devin auth login`, or `devin auth login --force-manual-token-flow` on a remote host.
- Local starts require an existing `workdir`. Set `cloud=true` for `devin acp --cloud`; cloud is never selected implicitly.
- Sandbox is optional. `sandbox=true` adds Devin's global `--sandbox` flag; `devin sandbox setup` lists platform prerequisites. It is not required for ordinary or unattended sessions.

## Actions

| Action | Required input | Behavior |
|---|---|---|
| `start` | `task_id`, `prompt`, local `workdir` | Create an ACP session and queue the initial prompt |
| `status` / `poll` | `task_id` | Read state and structured events without resending work |
| `wait` | `task_id` | Wait for queued prompts, stop, error, or timeout |
| `steer` | `task_id`, `message` | Queue a follow-up prompt and return its command ID |
| `result` | `task_id` | Return accumulated text and stop reasons idempotently |
| `stop` | `task_id` | Send `session/cancel`, close ACP, and record stopped only after cancellation settles |

Cloud stop cancels active work and disconnects. It does not delete the cloud session or prove remote termination. A stop timeout is reported as such.

## State and recovery

Artifacts are under `~/.hermes/tasks/<task_id>/`:

- `meta.json`: workdir, local/cloud and sandbox selection, session ID.
- `state.json`, `status.md`, `result.md`: current lifecycle and accumulated text.
- `commands.jsonl`: durable prompt, steer, and stop commands.
- `events.jsonl`: ACP notifications plus prompt/cancel completion records.
- `acp-stderr.log`: Devin CLI diagnostics.

A worker lock prevents two supervisors in the same host from owning one task. If the plugin process restarts, the next `wait`, `steer`, or `stop` can create a replacement supervisor and call `session/load`. Incomplete old prompts are marked interrupted rather than replayed. Load-replay notifications are not appended again, so recovered results do not duplicate earlier text. Explicitly steer to continue interrupted work.

Errors name the failed ACP method and suggest `devin auth status` / `devin auth login` where relevant. A queued steer is not complete until `wait` settles and its completion event is present.
