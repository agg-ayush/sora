#!/usr/bin/env python3
"""Heal exact safe prompts and reap proven-empty or completed inactive tier sessions.

Designed for a `no_agent` cron: prints only when it acts.
"""
import json
import os
import re
import stat
import subprocess
import time
from pathlib import Path

PREFIXES = ("t2-", "t1-", "alp-", "lea-")
ACTIVE_MARKERS = ("esc to interrupt",)
EMPTY_IDLE_SECONDS = 30 * 60
SHELLS = {"sh", "bash", "dash", "zsh", "fish", "ksh"}
KANBAN_PATH_ENV_VARS = {
    "HERMES_KANBAN_HOME",
    "HERMES_KANBAN_DB",
    "HERMES_KANBAN_WORKSPACES_ROOT",
    "HERMES_KANBAN_ATTACHMENTS_ROOT",
}

COMPACT_PROMPT_RE = re.compile(
    r"\A[ \t]{0,2}Compact this conversation\? \[y/N\]\n"
    r"[ \t]{0,2}❯\Z"
)
RATE_LIMIT_PROMPT_RE = re.compile(
    r"\A[ \t]{0,2}(?:/rate-limit-options|Rate limit options)\n"
    r"[ \t]{0,2}1\. Stop and wait for limit to reset\n"
    r"[ \t]{0,2}❯\Z"
)
REDACTED_RE = re.compile(r"\A[ \t]{0,2}redacted_thinking cannot be modified\Z")
EMPTY_PICKER_RE = re.compile(r"[ \t]{0,2}\(untitled\)[ \t]+0 msgs[ \t]*")
PICKER_LIKE_RE = re.compile(r"\(untitled\)|\b\d+[ \t]+msgs\b")
SHELL_PROMPT_RE = re.compile(r"(?:\S.*)?[$#%]")


def sh(*args, timeout=15, env=None):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env)
    except Exception:
        return subprocess.CompletedProcess(args, 1, "", "timeout")


def unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def tmux_sessions():
    r = sh("tmux", "ls")
    if r.returncode != 0:
        return []
    out = []
    for line in r.stdout.splitlines():
        name = line.split(":", 1)[0].strip()
        if name and any(name.startswith(p) for p in PREFIXES):
            out.append(name)
    return out


def exact_target(name):
    return name if name.startswith(("=", "$")) else f"={name}"


def pane_target(name):
    return f"{exact_target(name)}:"


def pane(name):
    r = sh("tmux", "capture-pane", "-t", pane_target(name), "-p")
    return r.stdout if r.returncode == 0 else ""


def session_identity(name):
    r = sh("tmux", "display-message", "-p", "-t", pane_target(name), "#{session_id}")
    identity = r.stdout.strip()
    if r.returncode != 0 or not re.fullmatch(r"\$\d+", identity):
        return None
    return identity


def send_keys(name, text, enter=True, revalidate=None):
    """Send literal text, then Enter only after exact pending-response validation."""
    target = exact_target(name)
    r = sh("tmux", "send-keys", "-t", target, "-l", text)
    if r.returncode != 0:
        return False
    if enter:
        time.sleep(0.5)
        if revalidate is None or not revalidate():
            return False
        return sh("tmux", "send-keys", "-t", target, "Enter").returncode == 0
    return True


def current_block(p, line_count):
    lines = [line.rstrip(" \t\r") for line in p.splitlines() if line.strip()]
    return "\n".join(lines[-line_count:])


def send_safe_response(name, p, pattern, line_count, text):
    identity = session_identity(name)
    if identity is None:
        return False
    fresh = pane(identity)
    if fresh != p or not pattern.fullmatch(current_block(fresh, line_count)):
        return False

    def pending_response():
        if session_identity(identity) != identity:
            return False
        block = current_block(pane(identity), line_count)
        return block.endswith(f"❯{text}") and pattern.fullmatch(block[:-len(text)]) is not None

    return send_keys(identity, text, revalidate=pending_response)


def heal(name, p):
    """Apply only exact safe actions in the current pane block."""
    if COMPACT_PROMPT_RE.fullmatch(current_block(p, 2)):
        if send_safe_response(name, p, COMPACT_PROMPT_RE, 2, "y"):
            return f"auto-compacted {name} (context compaction prompt)"
        return None

    if REDACTED_RE.fullmatch(current_block(p, 1)):
        r = sh("tmux", "kill-session", "-t", exact_target(name))
        if r.returncode == 0:
            return f"killed {name} (redacted_thinking corruption — supervisor will respawn)"
        return None

    if RATE_LIMIT_PROMPT_RE.fullmatch(current_block(p, 3)):
        if send_safe_response(name, p, RATE_LIMIT_PROMPT_RE, 3, "1"):
            return f"rate-limited {name} (auto-pressed option 1, will resume at reset)"
        return None

    return None


def is_active(p):
    """Return whether the pane is working or waiting for input."""
    low = p.lower()
    if any(m in low for m in ACTIVE_MARKERS):
        return True
    lines = [line for line in p.splitlines() if line.strip()]
    return bool(lines and "❯" in lines[-1])


def empty_picker_evidence(p):
    lines = [line.rstrip(" \t\r") for line in p.splitlines() if line.strip()]
    return (
        len(lines) == 2
        and EMPTY_PICKER_RE.fullmatch(lines[0]) is not None
        and SHELL_PROMPT_RE.fullmatch(lines[1]) is not None
    )


def configured_tasks_dir(identity):
    r = sh("tmux", "show-environment", "-t", identity, "HERMES_HOME")
    if r.returncode != 0:
        if "unknown variable" in r.stderr.lower():
            return False, None
        return True, None
    lines = r.stdout.splitlines()
    if len(lines) != 1 or not lines[0].startswith("HERMES_HOME="):
        return True, None
    home = lines[0][len("HERMES_HOME="):].strip()
    if not home or "\x00" in home:
        return True, None
    path = Path(home).expanduser()
    return True, path / "tasks" if path.is_absolute() else None


def tasks_dir(identity):
    return configured_tasks_dir(identity)[1]


def process_path_evidence(identity):
    r = sh("tmux", "display-message", "-p", "-t", pane_target(identity), "#{pane_pid}")
    try:
        if r.returncode != 0 or len(r.stdout.splitlines()) != 1:
            return None
        pid = int(r.stdout.strip())
        if pid <= 0:
            return None
        entries = Path(f"/proc/{pid}/environ").read_bytes().split(b"\x00")
    except (OSError, ValueError):
        return None

    values = {}
    for key in ("HERMES_HOME", "HOME", "HERMES_KANBAN_HOME", "HERMES_KANBAN_DB"):
        prefix = f"{key}=".encode()
        matches = [entry[len(prefix):] for entry in entries if entry.startswith(prefix)]
        if len(matches) > 1:
            return None
        if not matches:
            continue
        try:
            value = matches[0].decode("utf-8")
        except UnicodeDecodeError:
            return None
        if not Path(value).is_absolute():
            return None
        values[key] = value

    if "HERMES_HOME" in values:
        home = Path(values["HERMES_HOME"])
    elif "HOME" in values:
        home = Path(values["HOME"]) / ".hermes"
    else:
        home = None
    pins = {key: values[key] for key in ("HERMES_KANBAN_HOME", "HERMES_KANBAN_DB") if key in values}
    return home, pins


def task_linked(name, identity):
    """Return True/False for known linkage, or None when evidence is unreadable."""
    tasks = tasks_dir(identity)
    if tasks is None:
        return None
    try:
        if not tasks.is_dir():
            return None
        entries = list(tasks.iterdir())
    except OSError:
        return None

    for entry in entries:
        if entry.name == name or entry.name.startswith(f"{name}-"):
            return True
        try:
            if not entry.is_dir():
                continue
            metadata_files = list(entry.glob("*.json"))
        except OSError:
            return None
        for path in metadata_files:
            try:
                text = path.read_text(encoding="utf-8")
                json.loads(text)
            except (OSError, ValueError):
                return None
            if name in text:
                return True
    return False


def inactive(name):
    r = sh("tmux", "display-message", "-p", "-t", pane_target(name), "#{session_activity}")
    if r.returncode != 0:
        return False
    try:
        activity = int(r.stdout.strip())
    except ValueError:
        return False
    return 0 <= activity <= time.time() - EMPTY_IDLE_SECONDS


def shell_only(name):
    r = sh("tmux", "list-panes", "-s", "-t", exact_target(name), "-F", "#{pane_pid}\t#{pane_current_command}")
    if r.returncode != 0:
        return False
    lines = [line for line in r.stdout.splitlines() if line.strip()]
    if len(lines) != 1:
        return False
    fields = lines[0].split("\t")
    if len(fields) != 2:
        return False
    try:
        pid = int(fields[0])
    except ValueError:
        return False
    if fields[1].rsplit("/", 1)[-1] not in SHELLS:
        return False
    processes = sh("ps", "-axo", "pid=,ppid=")
    if processes.returncode != 0 or processes.stderr.strip():
        return False
    seen_pane = False
    for line in processes.stdout.splitlines():
        fields = line.split()
        if len(fields) != 2:
            return False
        try:
            process_pid, ppid = (int(field) for field in fields)
        except ValueError:
            return False
        if process_pid == pid:
            seen_pane = True
        if ppid == pid:
            return False
    return seen_pane


def empty_session(name, p, identity):
    if not empty_picker_evidence(p):
        return False
    if task_linked(name, identity) is not False:
        return False
    return inactive(identity) and shell_only(identity)


def read_kanban_task(board, task_id, env):
    r = sh("hermes", "kanban", "--board", board, "show", task_id, "--json", env=env)
    if r.returncode != 0:
        if r.stderr.strip() == f"no such task: {task_id}":
            return True, None
        return False, None
    try:
        payload = json.loads(r.stdout, object_pairs_hook=unique_json_object)
    except ValueError:
        return False, None
    task = payload.get("task") if isinstance(payload, dict) else None
    if not isinstance(task, dict) or task.get("id") != task_id:
        return False, None
    return True, task


def unique_done_task(task_id, env):
    r = sh("hermes", "kanban", "boards", "list", "--json", env=env)
    if r.returncode != 0:
        return False
    try:
        payload = json.loads(r.stdout, object_pairs_hook=unique_json_object)
    except ValueError:
        return False
    if not isinstance(payload, list):
        return False
    boards = []
    for entry in payload:
        board = entry.get("slug") if isinstance(entry, dict) else None
        if not isinstance(board, str) or not board.strip() or board in boards:
            return False
        boards.append(board)

    matches = []
    for board in boards:
        readable, task = read_kanban_task(board, task_id, env)
        if not readable:
            return False
        if task is not None:
            matches.append(task)
    return len(matches) == 1 and matches[0].get("status") == "done"


def genuinely_missing(path):
    if not path.is_absolute():
        return False
    current = Path(path.anchor)
    parts = path.parts[1:]
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if index < len(parts) - 1:
            try:
                if stat.S_ISLNK(info.st_mode):
                    info = current.stat()
            except OSError:
                return False
            if not stat.S_ISDIR(info.st_mode):
                return False
    return False


def completed_session(name, p, identity):
    match = re.fullmatch(r"t2-(t_[0-9a-f]{8})", name)
    if match is None or PICKER_LIKE_RE.search(p):
        return False
    configured, tasks = configured_tasks_dir(identity)
    path_evidence = process_path_evidence(identity)
    if path_evidence is None:
        return False
    home, target_kanban_pins = path_evidence
    if not configured:
        if home is None:
            return False
        tasks = home / "tasks"
    if tasks is None:
        return False

    task_id = match.group(1)
    env = {key: value for key, value in os.environ.items() if key not in KANBAN_PATH_ENV_VARS}
    env["HERMES_HOME"] = str(tasks.parent)
    env.update(target_kanban_pins)
    if "HERMES_KANBAN_DB" in target_kanban_pins:
        # Explicit board lookups honor the DB pin only in the target worker context.
        env["HERMES_KANBAN_TASK"] = task_id
    metadata_path = tasks / name / "meta.json"
    try:
        metadata_path.lstat()
    except FileNotFoundError:
        if configured or not genuinely_missing(metadata_path) or not unique_done_task(task_id, env):
            return False
        return inactive(identity) and shell_only(identity)
    except OSError:
        return False
    try:
        metadata = json.loads(
            metadata_path.read_text(encoding="utf-8"),
            object_pairs_hook=unique_json_object,
        )
    except (OSError, ValueError):
        return False
    if not isinstance(metadata, dict):
        return False
    board = metadata.get("kanban_board")
    if (
        metadata.get("task_id") != name
        or metadata.get("kanban_task_id") != task_id
        or not isinstance(board, str)
        or not board.strip()
    ):
        return False

    readable, task = read_kanban_task(board, task_id, env)
    if not readable or task is None or task.get("status") != "done":
        return False
    return inactive(identity) and shell_only(identity)


def main():
    actions = []
    for name in tmux_sessions():
        p = pane(name)
        if not p.strip():
            continue

        healed = heal(name, p)
        if healed:
            actions.append(healed)
            continue

        if is_active(p):
            continue

        identity = session_identity(name)
        if identity is None:
            continue
        empty = empty_session(name, p, identity)
        completed = not empty and completed_session(name, p, identity)
        if not empty and not completed:
            continue

        if session_identity(identity) != identity:
            continue
        final_pane = pane(identity)
        if final_pane != p or is_active(final_pane):
            continue
        if empty:
            if not empty_session(name, final_pane, identity):
                continue
        elif not completed_session(name, final_pane, identity):
            continue
        r = sh("tmux", "kill-session", "-t", identity)
        if r.returncode == 0:
            kind = "empty" if empty else "completed"
            actions.append(f"reaped {kind} inactive session {name}")

    if actions:
        print(f"[orphan-reaper {time.strftime('%Y-%m-%d %H:%M')}] {len(actions)} action(s):")
        for action in actions:
            print(f"  - {action}")


if __name__ == "__main__":
    main()
