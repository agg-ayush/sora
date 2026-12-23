#!/usr/bin/env python3
"""Heal exact safe tier prompts and reap proven-empty or completed inactive sessions.

Empty-session deletion applies to every tmux session and the Hermes session
store; prompt healing and completed-session cleanup remain restricted to
tier-prefixed tmux sessions.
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
    r = sh("tmux", "list-sessions", "-F", "#{session_id} #{session_name}")
    if r.returncode != 0:
        return []
    out = []
    for line in r.stdout.splitlines():
        fields = line.split(" ", 1)
        if len(fields) != 2:
            continue
        identity, name = fields
        if name and re.fullmatch(r"\$\d+", identity):
            out.append((name, identity))
    return out


def exact_target(name):
    return f"={name}"


def pane_target(name, is_identity=False):
    return f"{name if is_identity else exact_target(name)}:"


def pane(name, is_identity=False):
    r = sh("tmux", "capture-pane", "-t", pane_target(name, is_identity), "-p")
    return r.stdout if r.returncode == 0 else ""


def session_identity(name, is_identity=False):
    r = sh("tmux", "display-message", "-p", "-t", pane_target(name, is_identity), "#{session_id}")
    identity = r.stdout.strip()
    if r.returncode != 0 or not re.fullmatch(r"\$\d+", identity):
        return None
    return identity


def send_keys(name, text, enter=True, revalidate=None, is_identity=False):
    """Send literal text, then Enter only after exact pending-response validation."""
    target = name if is_identity else exact_target(name)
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


def send_safe_response(name, p, pattern, line_count, text, identity=None):
    if identity is None:
        identity = session_identity(name)
    elif session_identity(identity, is_identity=True) != identity:
        return False
    if identity is None:
        return False
    fresh = pane(identity, is_identity=True)
    if fresh != p or not pattern.fullmatch(current_block(fresh, line_count)):
        return False

    def pending_response():
        if session_identity(identity, is_identity=True) != identity:
            return False
        block = current_block(pane(identity, is_identity=True), line_count)
        return block.endswith(f"❯{text}") and pattern.fullmatch(block[:-len(text)]) is not None

    return send_keys(identity, text, revalidate=pending_response, is_identity=True)


def heal(name, p, identity=None):
    """Apply only exact safe actions in the current pane block."""
    if COMPACT_PROMPT_RE.fullmatch(current_block(p, 2)):
        if send_safe_response(name, p, COMPACT_PROMPT_RE, 2, "y", identity=identity):
            return f"auto-compacted {name} (context compaction prompt)"
        return None

    if REDACTED_RE.fullmatch(current_block(p, 1)):
        target = identity if identity is not None else exact_target(name)
        r = sh("tmux", "kill-session", "-t", target)
        if r.returncode == 0:
            return f"killed {name} (redacted_thinking corruption — supervisor will respawn)"
        return None

    if RATE_LIMIT_PROMPT_RE.fullmatch(current_block(p, 3)):
        if send_safe_response(name, p, RATE_LIMIT_PROMPT_RE, 3, "1", identity=identity):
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
    r = sh("tmux", "display-message", "-p", "-t", pane_target(identity, is_identity=True), "#{pane_pid}")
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


def json_mentions(value, name):
    if isinstance(value, str):
        return name in value
    if isinstance(value, dict):
        return any(json_mentions(key, name) or json_mentions(item, name) for key, item in value.items())
    if isinstance(value, list):
        return any(json_mentions(item, name) for item in value)
    return False


def task_linked_at(tasks, name):
    """Return True/False for known linkage in *tasks*, or None when unreadable."""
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
                payload = json.loads(text, object_pairs_hook=unique_json_object)
            except (OSError, ValueError):
                return None
            if json_mentions(payload, name):
                return True
    return False


def task_linked(name, identity):
    """Return True/False for known linkage, or None when evidence is unreadable."""
    return task_linked_at(tasks_dir(identity), name)


def inactive(name):
    r = sh("tmux", "display-message", "-p", "-t", pane_target(name, is_identity=True), "#{session_activity}")
    if r.returncode != 0:
        return False
    try:
        activity = int(r.stdout.strip())
    except ValueError:
        return False
    return 0 <= activity <= time.time() - EMPTY_IDLE_SECONDS


def attached(name):
    r = sh("tmux", "display-message", "-p", "-t", name, "#{session_attached}")
    try:
        if r.returncode != 0:
            return True
        return int(r.stdout.strip()) != 0
    except ValueError:
        return True


def current_tmux_session():
    pane_id = os.environ.get("TMUX_PANE")
    if not pane_id:
        return None
    r = sh("tmux", "display-message", "-p", "-t", pane_id, "#{session_id}")
    identity = r.stdout.strip()
    if r.returncode != 0 or not re.fullmatch(r"\$\d+", identity):
        return None
    return identity


def shell_only(name):
    r = sh("tmux", "list-panes", "-s", "-t", name, "-F", "#{pane_pid} #{pane_current_command}")
    if r.returncode != 0:
        return False
    lines = [line for line in r.stdout.splitlines() if line.strip()]
    if len(lines) != 1:
        return False
    fields = lines[0].split(" ", 1)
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


def stored_session_candidate(record, last_active, home, current_ids, now):
    """Return whether a store row is provably empty, inactive and unowned."""
    session_id = str(record.session_id or "")
    if not session_id or session_id in current_ids:
        return False
    if record.title is not None or record.message_count != 0:
        return False
    if any(
        getattr(record, field, None) != 0
        for field in ("tool_call_count", "api_call_count", "input_tokens", "output_tokens")
    ):
        return False
    if record.pinned or record.archived or record.hidden or record.parent_session_id:
        return False
    if record.ended_at is None:
        return False
    sources = {str(value or "").lower() for value in (record.source, record.created_source)}
    if sources & {"cron", "kanban", "subagent"}:
        return False
    session_key = record.session_key
    if session_key is not None:
        if sources - {"cli", "tui"} or not isinstance(session_key, str):
            return False
        local_key = re.fullmatch(r"agent:main:local:dm:([^:\s]+)", session_key)
        if local_key is None or local_key.group(1) != session_id:
            return False

    timestamps = (
        record.started_at,
        record.last_activity_at,
        record.ended_at,
        record.last_read_at,
        last_active,
    )
    try:
        activity = [float(value) for value in timestamps if value is not None]
    except (TypeError, ValueError):
        return False
    if not activity or max(activity) <= 0 or max(activity) > now - EMPTY_IDLE_SECONDS:
        return False
    return task_linked_at(home / "tasks", session_id) is False


def stale_local_routing_entry(entry):
    """Whether a parsed route is an inactive, unsuspended local-session leftover."""
    return (
        isinstance(entry, dict)
        and entry.get("platform") == "local"
        and entry.get("active_turn_token") is None
        and entry.get("active_turn_started_at") is None
        and entry.get("suspended") is False
    )


def delete_stale_local_session_if_empty(store, session_id, *, media_root):
    """Atomically delete an empty session only while every route naming it is stale-local."""
    # Compatibility boundary: the public delete_if_empty cannot accept a route predicate.
    # Keep the private holder, SQL, and internal-helper imports in this one function; the
    # eligibility and retirement sequence mirrors delete_session_if_empty in the installed store.
    from persistence.sqlite.conversation._store.local import owned_lineage_ids
    from persistence.sqlite.conversation._store.retirement import retire_sessions
    from persistence.sqlite.conversation._store.sessions import (
        _delete_unreferenced_system_prompts,
        _guarded_ids,
    )

    holder = store.sessions._store.holder()

    def _do(conn):
        if _guarded_ids(holder, conn, [session_id]) or owned_lineage_ids(conn, session_id) != [session_id]:
            return False
        eligible = conn.execute(
            """
                SELECT 1 FROM sessions
                WHERE id = ?
                  AND title IS NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM messages WHERE messages.session_id = sessions.id
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM sessions child
                      WHERE child.parent_session_id = sessions.id
                  )
                """,
            (session_id,),
        ).fetchone()
        if eligible is None:
            return False
        for row in conn.execute("SELECT entry_json FROM gateway_routing"):
            try:
                entry = json.loads(row["entry_json"] or "{}")
            except (ValueError, TypeError, RecursionError):
                continue
            if (
                isinstance(entry, dict)
                and entry.get("session_id") == session_id
                and not stale_local_routing_entry(entry)
            ):
                return False
        # BEGIN IMMEDIATE is already held: no route can change between the checks above and
        # retire_sessions deleting every route that names this session.
        retire_sessions(conn, [session_id], expiring=[session_id], media_root=media_root)
        conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        _delete_unreferenced_system_prompts(conn)
        return True

    return (session_id,) if holder._execute_write(_do) else ()


def process_session_ids():
    """Return session ids present in process environments, or None on uncertainty."""
    result = sh("ps", "-eww", "-axo", "pid=,ppid=,command=")
    if result.returncode != 0 or result.stderr.strip():
        return None
    session_ids = set()
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        fields = line.split(None, 2)
        if len(fields) < 2 or not fields[0].isdigit() or not fields[1].isdigit():
            return None
        if len(fields) == 3:
            session_ids.update(re.findall(r"(?:^|\s)HERMES_SESSION_ID=([^\s]+)", fields[2]))
    return session_ids


def stored_session_rows(store):
    from persistence.conversation.sessions import SessionQuery, SessionWindow

    return store.sessions.list_sessions(
        SessionQuery(
            include_children=True,
            include_archived=True,
            include_hidden=True,
            include_subagents=True,
        ),
        SessionWindow(limit=None),
    )


def reap_stored_sessions(home=None, store=None, rows=None, holders_guard=None, after_remove=None):
    """Delete only store rows that remain empty and unowned at the write fence."""
    actions = []
    home = Path(home or os.environ.get("HERMES_HOME") or (Path.home() / ".hermes")).expanduser().resolve()
    owns_store = store is None
    if owns_store:
        if not (home / "state.db").is_file():
            return actions
        try:
            from persistence_assembly import open_persistence, profile_scope

            store = open_persistence(profile_scope(home=home), eager=True)
            store.ready()
        except Exception:
            if store is not None:
                store.close()
            return actions

    try:
        if rows is None:
            rows = stored_session_rows(store)
        if holders_guard is None:
            from hermes_cli.active_sessions import active_session_holders_guard

            holders_guard = active_session_holders_guard
        if after_remove is None:
            from gateway.session_ingress_media import native_inputs_root
            from session_retention import after_sessions_removed

            after_remove = after_sessions_removed
            media_root = str(native_inputs_root())
        else:
            media_root = str(home / "media")
        current_ids = {
            os.environ[key]
            for key in ("HERMES_SESSION_ID", "HERMES_SESSION_CHAT_ID", "HERMES_CURRENT_SESSION_ID")
            if os.environ.get(key)
        }
        now = time.time()
        for entry in rows:
            record = entry.session
            session_id = str(record.session_id or "")
            routing_entry = store.routing.routing_entry_for_session(session_id)
            if routing_entry is not None and not stale_local_routing_entry(routing_entry):
                continue
            if not stored_session_candidate(record, entry.last_active, home, current_ids, now):
                continue
            try:
                with holders_guard(session_id, registry_home=home) as holders:
                    if holders:
                        continue
                    running = process_session_ids()
                    if running is None or session_id in running:
                        continue
                    routing_entry = store.routing.routing_entry_for_session(session_id)
                    if routing_entry is not None and not stale_local_routing_entry(routing_entry):
                        continue
                    fresh = store.sessions.get(session_id)
                    if fresh is None or not stored_session_candidate(
                        fresh, None, home, current_ids, now
                    ):
                        continue
                    removed = delete_stale_local_session_if_empty(
                        store, session_id, media_root=media_root
                    )
                if not removed:
                    continue
                actions.append(f"reaped empty inactive stored session {session_id}")
                after_remove(
                    store,
                    store.scope.profile_dir,
                    removed,
                    reason="delete",
                    primary=session_id,
                    sessions_dir=home / "sessions",
                )
                store.routing.sweep_routing_entries_for_sessions(removed)
            except Exception:
                continue
    except Exception:
        pass
    finally:
        if owns_store:
            store.close()
    return actions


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
    current_identity = current_tmux_session()
    current_unknown = bool(os.environ.get("TMUX_PANE")) and current_identity is None
    for name, identity in tmux_sessions():
        tier_session = name.startswith(PREFIXES)
        p = pane(identity, is_identity=True)
        if not p.strip():
            continue

        if current_unknown or identity == current_identity:
            continue
        healed = heal(name, p, identity=identity) if tier_session else None
        if healed:
            actions.append(healed)
            continue

        if is_active(p) or attached(identity):
            continue

        empty = empty_session(name, p, identity)
        completed = tier_session and not empty and completed_session(name, p, identity)
        if not empty and not completed:
            continue

        if session_identity(identity, is_identity=True) != identity:
            continue
        final_pane = pane(identity, is_identity=True)
        if final_pane != p or is_active(final_pane) or attached(identity):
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

    actions.extend(reap_stored_sessions())
    if actions:
        print(f"[orphan-reaper {time.strftime('%Y-%m-%d %H:%M')}] {len(actions)} action(s):")
        for action in actions:
            print(f"  - {action}")


if __name__ == "__main__":
    main()
