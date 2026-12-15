# ruff: noqa: N999
"""Drive local or explicit Devin Cloud sessions through ACP."""

from __future__ import annotations

import fcntl
import json
import os
import re
import select
import shutil
import subprocess
import threading
import time
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home

_WORKERS: dict[str, _Worker] = {}
_WORKERS_LOCK = threading.RLock()
_TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


def _now() -> float:
    return time.time()


def _artifact_dir(task_id: str) -> Path:
    return get_hermes_home() / "tasks" / task_id


def _read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return default


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _append_jsonl(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.write(json.dumps(data) + "\n")
            fh.flush()
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _read_jsonl(path: Path) -> list[dict]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (FileNotFoundError, OSError):
        return []
    rows = []
    for line in lines:
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            rows.append(value)
    return rows


def _devin_bin() -> str | None:
    configured = os.environ.get("DEVIN_BIN", "").strip()
    return configured or shutil.which("devin")


def _check_available() -> bool:
    return bool(_devin_bin())


def _meta(task_id: str) -> dict:
    return _read_json(_artifact_dir(task_id) / "meta.json", {})


def _state(task_id: str) -> dict:
    return _read_json(_artifact_dir(task_id) / "state.json", {"state": "unknown"})


def _events(task_id: str) -> list[dict]:
    return _read_jsonl(_artifact_dir(task_id) / "events.jsonl")


def _commands(task_id: str) -> list[dict]:
    return _read_jsonl(_artifact_dir(task_id) / "commands.jsonl")


def _completed_commands(task_id: str) -> set[str]:
    return {
        str(event.get("params", {}).get("command_id"))
        for event in _events(task_id)
        if event.get("method") == "orchestration/prompt_complete"
    }


def _outstanding_prompts(task_id: str) -> int:
    completed = _completed_commands(task_id)
    return sum(
        1 for command in _commands(task_id)
        if command.get("type") in {"prompt", "steer"} and command.get("command_id") not in completed
    )


def _result_text(task_id: str) -> str:
    chunks = []
    for event in _events(task_id):
        if event.get("method") != "session/update":
            continue
        update = event.get("params", {}).get("update", {})
        if update.get("sessionUpdate") != "agent_message_chunk":
            continue
        content = update.get("content", {})
        if content.get("type") == "text":
            chunks.append(str(content.get("text") or ""))
    return "".join(chunks)


def _snapshot(task_id: str, tail: int = 50) -> dict:
    meta = _meta(task_id)
    state = _state(task_id)
    events = _events(task_id)
    with _WORKERS_LOCK:
        worker = _WORKERS.get(task_id)
        alive = bool(worker and worker.thread.is_alive())
    return {
        "ok": state.get("state") != "error",
        "task_id": task_id,
        "session_id": meta.get("session_id"),
        "state": state.get("state", "unknown"),
        "cloud": bool(meta.get("cloud")),
        "sandbox": bool(meta.get("sandbox")),
        "worker_alive": alive,
        "recoverable": bool(meta.get("session_id") and not alive),
        "recovery_allowed": bool(state.get("recovery_allowed")),
        "pending_prompts": _outstanding_prompts(task_id),
        "error": state.get("error"),
        "events": events[-max(0, tail):],
        "updated_at": state.get("updated_at"),
    }


def _worker_alive(task_id: str) -> bool:
    with _WORKERS_LOCK:
        worker = _WORKERS.get(task_id)
        return bool(worker and worker.thread.is_alive())


def _ensure_worker(task_id: str) -> tuple[bool, str | None]:
    if _worker_alive(task_id):
        return True, None
    meta = _meta(task_id)
    if not meta:
        return False, f"unknown Devin task '{task_id}'"
    with _WORKERS_LOCK:
        existing = _WORKERS.get(task_id)
        if existing and existing.thread.is_alive():
            return True, None
        worker = _Worker(task_id, meta, recovered=bool(meta.get("session_id")))
        if not worker.acquire_lock():
            return True, None
        _WORKERS[task_id] = worker
        worker.thread.start()
    return True, None


class _ACPError(RuntimeError):
    pass


class _ACPOperationError(_ACPError):
    pass


class _Worker:
    def __init__(self, task_id: str, meta: dict, recovered: bool):
        self.task_id = task_id
        self.meta = dict(meta)
        self.artifact = _artifact_dir(task_id)
        self.recovered = recovered
        self.recovery_cutoff = len(_commands(task_id)) if recovered else 0
        self.cursor = self.recovery_cutoff if recovered else 0
        self.process: subprocess.Popen | None = None
        self.stdout_buffer = b""
        self.stderr = None
        self.lock_file = None
        self.thread = threading.Thread(target=self._run_safe, name=f"devin-acp-{task_id}", daemon=True)
        self.next_request_id = 1
        self.pending: dict[int, dict] = {}
        self.stop_requested = False
        self.stop_deadline = 0.0
        self.failed = False
        self.loading = False

    def acquire_lock(self) -> bool:
        self.artifact.mkdir(parents=True, exist_ok=True)
        self.lock_file = (self.artifact / ".worker.lock").open("a+b")
        try:
            fcntl.flock(self.lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            self.lock_file.close()
            self.lock_file = None
            return False

    def _set_state(self, state: str, error: str | None = None, recovery_allowed: bool = False) -> None:
        current = _state(self.task_id)
        current.update({
            "state": state,
            "session_id": self.meta.get("session_id"),
            "active_prompts": [command["command_id"] for command in self.pending.values()],
            "worker_pid": os.getpid(),
            "updated_at": _now(),
            "error": error,
            "recovery_allowed": recovery_allowed,
        })
        _write_json(self.artifact / "state.json", current)
        (self.artifact / "status.md").write_text(state + "\n", encoding="utf-8")
        (self.artifact / "result.md").write_text(_result_text(self.task_id), encoding="utf-8")

    def _record_event(self, message: dict) -> None:
        if self.loading and message.get("method") == "session/update":
            return
        state = _state(self.task_id)
        seq = int(state.get("last_event_seq", 0)) + 1
        event = dict(message)
        event["_seq"] = seq
        event["_recorded_at"] = _now()
        _append_jsonl(self.artifact / "events.jsonl", event)
        state["last_event_seq"] = seq
        state["updated_at"] = _now()
        _write_json(self.artifact / "state.json", state)

    def _spawn(self) -> None:
        binary = _devin_bin()
        if not binary:
            raise _ACPError("Devin CLI not found on PATH; install it or set DEVIN_BIN")
        cmd = [binary]
        if self.meta.get("sandbox"):
            cmd.append("--sandbox")
        cmd.extend(["acp", "--process-model", "in-process"])
        if self.meta.get("cloud"):
            cmd.append("--cloud")
        self.stderr = (self.artifact / "acp-stderr.log").open("a", encoding="utf-8")
        self.process = subprocess.Popen(
            cmd,
            cwd=self.meta["workdir"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.stderr,
            bufsize=0,
            start_new_session=True,
        )

    def _send(self, message: dict) -> None:
        if not self.process or not self.process.stdin:
            raise _ACPError("Devin ACP process is not running")
        try:
            self.process.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
            self.process.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise _ACPError(f"could not write to Devin ACP: {exc}") from exc

    def _request(self, method: str, params: dict) -> int:
        request_id = self.next_request_id
        self.next_request_id += 1
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        return request_id

    def _read_message(self, timeout: float) -> dict | None:
        if not self.process or not self.process.stdout:
            raise _ACPError("Devin ACP process is not running")
        while b"\n" not in self.stdout_buffer:
            ready, _, _ = select.select([self.process.stdout], [], [], timeout)
            if not ready:
                if self.process.poll() is not None:
                    raise _ACPError(f"Devin ACP exited with status {self.process.returncode}")
                return None
            chunk = os.read(self.process.stdout.fileno(), 65536)
            if not chunk:
                raise _ACPError("Devin ACP closed its event stream")
            self.stdout_buffer += chunk
        line, self.stdout_buffer = self.stdout_buffer.split(b"\n", 1)
        try:
            message = json.loads(line)
        except ValueError as exc:
            raise _ACPError(f"invalid JSON from Devin ACP: {exc}") from exc
        if not isinstance(message, dict):
            raise _ACPError("invalid non-object message from Devin ACP")
        return message

    def _await(self, request_id: int, method: str, timeout: float = 30) -> Any:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            message = self._read_message(min(0.25, max(0, deadline - time.monotonic())))
            if message is None:
                continue
            if message.get("id") == request_id:
                if "error" in message:
                    error = message["error"]
                    raise _ACPOperationError(f"{method} failed ({error.get('code')}): {error.get('message')}")
                return message.get("result")
            self._handle_message(message)
        raise _ACPError(f"{method} timed out after {int(timeout)}s")

    def _handle_message(self, message: dict) -> None:
        request_id = message.get("id")
        if request_id in self.pending:
            command = self.pending.pop(request_id)
            if "error" in message:
                error = message["error"]
                self._record_event({
                    "jsonrpc": "2.0",
                    "method": "orchestration/prompt_complete",
                    "params": {"command_id": command["command_id"], "status": "error", "error": error},
                })
                self._fail(f"session/prompt failed ({error.get('code')}): {error.get('message')}")
                return
            result = message.get("result") or {}
            stop_reason = result.get("stopReason")
            self._record_event({
                "jsonrpc": "2.0",
                "method": "orchestration/prompt_complete",
                "params": {"command_id": command["command_id"], "status": "done", "stop_reason": stop_reason},
            })
            if not self.failed:
                self._set_state("working" if self.pending else "idle")
            return
        self._record_event(message)

    def _mark_interrupted(self) -> None:
        completed = _completed_commands(self.task_id)
        for command in _commands(self.task_id)[:self.recovery_cutoff]:
            command_id = command.get("command_id")
            if command.get("type") not in {"prompt", "steer"} or command_id in completed:
                continue
            self._record_event({
                "jsonrpc": "2.0",
                "method": "orchestration/prompt_complete",
                "params": {"command_id": command_id, "status": "interrupted", "stop_reason": "supervisor_restarted"},
            })
            completed.add(command_id)

    def _prompt(self, command: dict) -> None:
        request_id = self._request("session/prompt", {
            "sessionId": self.meta["session_id"],
            "prompt": [{"type": "text", "text": command["prompt"]}],
        })
        self.pending[request_id] = command
        self._record_event({
            "jsonrpc": "2.0",
            "method": "orchestration/prompt_sent",
            "params": {"command_id": command["command_id"], "request_id": request_id},
        })
        self._set_state("working")

    def _process_commands(self) -> None:
        commands = _commands(self.task_id)
        while self.cursor < len(commands):
            command = commands[self.cursor]
            self.cursor += 1
            if command.get("type") in {"prompt", "steer"} and not self.stop_requested:
                self._prompt(command)
            elif command.get("type") == "stop" and not self.stop_requested:
                self.stop_requested = True
                self.stop_deadline = time.monotonic() + 10
                self._send({
                    "jsonrpc": "2.0",
                    "method": "session/cancel",
                    "params": {"sessionId": self.meta["session_id"]},
                })
                self._record_event({
                    "jsonrpc": "2.0",
                    "method": "orchestration/cancel_sent",
                    "params": {"command_id": command.get("command_id")},
                })
                self._set_state("stopping")

    def _run(self) -> None:
        self._set_state("starting")
        self._spawn()
        self._await(self._request("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {
                "fs": {"readTextFile": False, "writeTextFile": False},
                "terminal": False,
            },
            "clientInfo": {"name": "sora-devin-orchestrate", "version": "1.0.0"},
        }), "initialize")
        session_params = {"cwd": self.meta["workdir"], "mcpServers": []}
        if self.meta.get("session_id"):
            session_params["sessionId"] = self.meta["session_id"]
            self.loading = True
            try:
                self._await(self._request("session/load", session_params), "session/load")
            finally:
                self.loading = False
            self._mark_interrupted()
        else:
            result = self._await(self._request("session/new", session_params), "session/new")
            session_id = (result or {}).get("sessionId")
            if not session_id:
                raise _ACPError("session/new returned no sessionId")
            self.meta["session_id"] = session_id
            _write_json(self.artifact / "meta.json", self.meta)
        self._set_state("idle")
        while not self.failed:
            self._process_commands()
            if self.stop_requested:
                if not self.pending:
                    break
                if time.monotonic() >= self.stop_deadline:
                    raise _ACPError("session/cancel did not settle active prompts within 10s")
            message = self._read_message(0.2)
            if message is not None:
                self._handle_message(message)
        if not self.failed:
            self._set_state("stopped")

    def _fail(self, message: str, recovery_allowed: bool = False) -> None:
        self.failed = True
        self._set_state(
            "error",
            f"{message}. Check `devin auth status`; run `devin auth login` if authentication is required",
            recovery_allowed=recovery_allowed,
        )

    def _run_safe(self) -> None:
        try:
            self._run()
        except _ACPOperationError as exc:
            self._fail(str(exc))
        except Exception as exc:  # noqa: BLE001
            self._fail(str(exc), recovery_allowed=True)
        finally:
            try:
                self._close()
            finally:
                if self.lock_file:
                    self.lock_file.close()
                    self.lock_file = None

    def _close(self) -> None:
        if self.process and self.process.poll() is None and self.meta.get("session_id"):
            try:
                self._await(self._request("session/close", {"sessionId": self.meta["session_id"]}), "session/close", timeout=2)
            except (OSError, _ACPError, subprocess.TimeoutExpired):
                with suppress(OSError):
                    self.process.terminate()
        if self.process:
            try:
                if self.process.stdin:
                    self.process.stdin.close()
                self.process.terminate()
                self.process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                with suppress(OSError):
                    self.process.kill()
                    self.process.wait(timeout=2)
            if self.process.stdout:
                with suppress(OSError):
                    self.process.stdout.close()
        if self.stderr:
            with suppress(OSError):
                self.stderr.close()
            self.stderr = None


def _start(args: dict) -> dict:
    task_id = str(args.get("task_id") or "").strip()
    prompt = str(args.get("prompt") or "").strip()
    cloud = bool(args.get("cloud", False))
    workdir = str(args.get("workdir") or ("" if not cloud else os.getcwd())).strip()
    if not _TASK_ID.fullmatch(task_id):
        return {"ok": False, "error": "task_id must be 1-128 safe filename characters"}
    if not prompt:
        return {"ok": False, "error": "prompt is required"}
    if not workdir:
        return {"ok": False, "error": "workdir is required for local sessions"}
    path = Path(workdir).expanduser().resolve()
    if not path.is_dir():
        return {"ok": False, "error": f"workdir is not a directory: {path}"}
    artifact = _artifact_dir(task_id)
    if (artifact / "meta.json").exists():
        return {"ok": False, "error": f"Devin task '{task_id}' already exists; use status, steer, or stop"}
    if not _devin_bin():
        return {"ok": False, "error": "Devin CLI not found on PATH; install it or set DEVIN_BIN"}
    meta = {
        "task_id": task_id,
        "workdir": str(path),
        "cloud": cloud,
        "sandbox": bool(args.get("sandbox", False)),
        "session_id": None,
        "created_at": _now(),
    }
    _write_json(artifact / "meta.json", meta)
    _append_jsonl(artifact / "commands.jsonl", {
        "command_id": uuid.uuid4().hex,
        "type": "prompt",
        "prompt": prompt,
        "created_at": _now(),
    })
    _write_json(artifact / "state.json", {"state": "starting", "updated_at": _now(), "last_event_seq": 0})
    ok, error = _ensure_worker(task_id)
    if not ok:
        return {"ok": False, "error": error}
    return {"ok": True, "task_id": task_id, "state": "starting", "artifact_dir": str(artifact)}


def _status(args: dict) -> dict:
    task_id = str(args.get("task_id") or "").strip()
    if not _meta(task_id):
        return {"ok": False, "error": f"unknown Devin task '{task_id}'"}
    try:
        tail = max(0, int(args.get("tail", 50)))
    except (TypeError, ValueError):
        tail = 50
    return _snapshot(task_id, tail)


def _wait(args: dict) -> dict:
    task_id = str(args.get("task_id") or "").strip()
    if not _meta(task_id):
        return {"ok": False, "error": f"unknown Devin task '{task_id}'"}
    try:
        timeout = max(0.0, float(args.get("timeout", 600)))
        interval = max(0.02, float(args.get("interval", 0.2)))
    except (TypeError, ValueError):
        return {"ok": False, "error": "timeout and interval must be numbers"}
    deadline = time.monotonic() + timeout
    recovery_attempted = False
    while True:
        snapshot = _snapshot(task_id)
        state = snapshot["state"]
        if (state == "error" and snapshot["recovery_allowed"] and not snapshot["worker_alive"]
                and _meta(task_id).get("session_id") and not recovery_attempted):
            recovery_attempted = True
            _ensure_worker(task_id)
            continue
        if state == "stopped" or (state == "error" and not snapshot["worker_alive"]) or (state == "idle" and snapshot["pending_prompts"] == 0):
            snapshot["done"] = True
            return snapshot
        if not _worker_alive(task_id) and _meta(task_id).get("session_id"):
            _ensure_worker(task_id)
        if time.monotonic() >= deadline:
            snapshot["done"] = False
            snapshot["timed_out"] = True
            return snapshot
        time.sleep(min(interval, max(0, deadline - time.monotonic())))


def _steer(args: dict) -> dict:
    task_id = str(args.get("task_id") or "").strip()
    message = str(args.get("message") or args.get("prompt") or "").strip()
    if not _meta(task_id):
        return {"ok": False, "error": f"unknown Devin task '{task_id}'"}
    if not message:
        return {"ok": False, "error": "message is required"}
    state = _state(task_id).get("state")
    if state == "stopped":
        return {"ok": False, "error": f"Devin task '{task_id}' is stopped"}
    if state == "stopping" or any(command.get("type") == "stop" for command in _commands(task_id)):
        return {"ok": False, "error": f"Devin task '{task_id}' is stopping; steer is not accepted"}
    ok, error = _ensure_worker(task_id)
    if not ok:
        return {"ok": False, "error": error}
    command_id = uuid.uuid4().hex
    _append_jsonl(_artifact_dir(task_id) / "commands.jsonl", {
        "command_id": command_id,
        "type": "steer",
        "prompt": message,
        "created_at": _now(),
    })
    return {"ok": True, "task_id": task_id, "command_id": command_id, "state": "queued"}


def _result(args: dict) -> dict:
    task_id = str(args.get("task_id") or "").strip()
    if not _meta(task_id):
        return {"ok": False, "error": f"unknown Devin task '{task_id}'"}
    snapshot = _snapshot(task_id, tail=0)
    snapshot.update({
        "text": _result_text(task_id),
        "stop_reasons": [
            event.get("params", {}).get("stop_reason")
            for event in _events(task_id)
            if event.get("method") == "orchestration/prompt_complete"
        ],
    })
    return snapshot


def _stop(args: dict) -> dict:
    task_id = str(args.get("task_id") or "").strip()
    if not _meta(task_id):
        return {"ok": False, "error": f"unknown Devin task '{task_id}'"}
    if _state(task_id).get("state") == "stopped":
        return _snapshot(task_id, tail=0)
    try:
        timeout = max(0.0, float(args.get("timeout", 15)))
    except (TypeError, ValueError):
        return {"ok": False, "error": "timeout must be a number"}
    if _worker_alive(task_id) or _meta(task_id).get("session_id"):
        ok, error = _ensure_worker(task_id)
        if not ok:
            return {"ok": False, "error": error}
        _append_jsonl(_artifact_dir(task_id) / "commands.jsonl", {
            "command_id": uuid.uuid4().hex,
            "type": "stop",
            "created_at": _now(),
        })
    else:
        current = _state(task_id)
        current.update({"state": "stopped", "updated_at": _now(), "error": None})
        _write_json(_artifact_dir(task_id) / "state.json", current)
        return _snapshot(task_id, tail=0)
    deadline = time.monotonic() + timeout
    while time.monotonic() <= deadline:
        snapshot = _snapshot(task_id, tail=0)
        if snapshot["state"] == "stopped":
            return snapshot
        if snapshot["state"] == "error" and not snapshot["worker_alive"]:
            return snapshot
        time.sleep(0.05)
    snapshot = _snapshot(task_id, tail=0)
    snapshot.update({"ok": False, "timed_out": True, "error": "stop timed out; session may still be active"})
    return snapshot


_ACTIONS = {"start": _start, "status": _status, "poll": _status, "wait": _wait, "steer": _steer, "result": _result, "stop": _stop}


def _handle(args: dict, **kw) -> str:
    try:
        action = str(args.get("action") or "").strip().lower()
        fn = _ACTIONS.get(action)
        if fn is None:
            return json.dumps({"ok": False, "error": f"unknown action: {action}"})
        return json.dumps(fn(args))
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"})


DEVIN_ORCHESTRATE_SCHEMA = {
    "name": "devin_orchestrate",
    "description": (
        "Drive Devin through structured ACP sessions: start local or explicit cloud work, poll structured events, "
        "wait, steer, fetch idempotent results, recover with session/load, and cancel/stop. Sandbox is optional."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(_ACTIONS)},
            "task_id": {"type": "string", "description": "Persistent orchestration task id"},
            "prompt": {"type": "string", "description": "Initial task prompt (start)"},
            "message": {"type": "string", "description": "Follow-up prompt (steer)"},
            "workdir": {"type": "string", "description": "Existing local working directory; required for local sessions"},
            "cloud": {"type": "boolean", "description": "Use devin acp --cloud (default false)"},
            "sandbox": {"type": "boolean", "description": "Opt into Devin's exec sandbox (default false)"},
            "timeout": {"type": "number", "description": "Maximum wait/stop seconds"},
            "interval": {"type": "number", "description": "Wait poll interval seconds (default 0.2)"},
            "tail": {"type": "integer", "description": "Maximum structured events returned by status/poll"},
        },
        "required": ["action"],
    },
}


def register(ctx) -> None:
    ctx.register_tool(
        name="devin_orchestrate",
        toolset="devin_orchestrate",
        schema=DEVIN_ORCHESTRATE_SCHEMA,
        handler=_handle,
        check_fn=_check_available,
        emoji="🧭",
    )
