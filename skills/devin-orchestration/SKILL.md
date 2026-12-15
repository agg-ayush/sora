---
name: devin-orchestration
description: Operate Devin sessions through structured ACP.
---

# Devin orchestration

Use the `devin_orchestrate` tool for Devin work. It speaks JSON-RPC/ACP to `devin acp`, persists session identity and structured events, and never infers lifecycle from terminal output.

## Setup

1. Install Devin CLI and put `devin` on `PATH`, or set `DEVIN_BIN` to its absolute path.
2. Check `devin auth status`. If needed, run `devin auth login`; on a remote host without a browser, use `devin auth login --force-manual-token-flow`.
3. Local sessions need an existing `workdir`. Cloud sessions require `cloud=true`, which runs `devin acp --cloud`; do not infer cloud mode from the prompt or repository.
4. Sandbox is optional and off by default. Set `sandbox=true` only when containment is wanted. Run `devin sandbox setup` to check its platform prerequisites.

## Controls

Start local work:

```json
{"action":"start","task_id":"devin-my-task","prompt":"Inspect the repo and reply PONG","workdir":"/absolute/repo"}
```

Start explicit cloud work:

```json
{"action":"start","task_id":"devin-cloud-task","prompt":"Reply PONG","cloud":true}
```

Then use:

- `status` or `poll` with `task_id` for state, session ID, worker health, pending prompts, and structured events. `tail` bounds returned events.
- `wait` with `task_id` and optional `timeout`/`interval` to block until prompts settle, stop, or fail. A timeout is not completion.
- `steer` with `task_id` and `message` to queue a follow-up prompt. The returned `command_id` acknowledges the queue write, not completion; use `wait` next.
- `result` with `task_id` for accumulated agent text and stop reasons. Repeated `status`, `wait`, and `result` calls do not resend prompts.
- `stop` with `task_id` and optional `timeout` to send `session/cancel` and close the ACP connection. A timed-out or failed stop may leave work active. Cloud stop cancels and disconnects; it does not delete or claim termination of the remote session.

## Recovery and artifacts

Task state lives under `~/.hermes/tasks/<task_id>/`: `meta.json`, `state.json`, `commands.jsonl`, `events.jsonl`, `status.md`, and `result.md`. A replacement supervisor uses `session/load` with the persisted session ID. It does not replay incomplete prompts automatically; they are marked interrupted so a crash cannot duplicate work. Steer explicitly to continue, or stop to cancel a session whose previous state is uncertain.

Errors include the failed ACP method and an authentication next step. Inspect `acp-stderr.log` for CLI diagnostics. Do not treat a queued prompt, a live worker, or a nonempty result as proof of completion; check state and prompt completion events.
