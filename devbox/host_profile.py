#!/usr/bin/env python3
"""Host-profile helpers for devbox/host-profile.sh (cron jobs + config overrides).

Install missing cron jobs, validate merged completion, and merge watchdog expectations.

  host_profile.py cron <hosts/<profile>/cron-jobs.json> [--mac]
  host_profile.py remove-cron <name>...
  host_profile.py overrides <config.yaml> <config-overrides.yaml> [--mac]
  host_profile.py watchdog <hosts/<profile>/watchdog.json> <dest> <repo dir>
  host_profile.py watchdog-check <installed watchdog.json>
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERMES = os.environ.get("HERMES_BIN") or str(Path.home() / ".local" / "bin" / "hermes")


def log(msg: str) -> None:
    print(f"[host-profile] {msg}", flush=True)


def hermes_bin() -> str:
    from shutil import which

    return HERMES if os.path.exists(HERMES) else (which("hermes") or "hermes")


CRON_ROW_RE = re.compile(r"^\s{2}(\w{8,})\s+\[(\w+)\]\s*$")
CRON_FIELD_RE = re.compile(r"^\s{4}([A-Za-z][A-Za-z ]*):\s*(.*?)\s*$")
EMPTY_CRON_LISTING_RE = re.compile(
    r"No scheduled jobs in profile '[^'\r\n]+'\.\n"
    r"Create one with 'hermes cron create \.\.\.' or the /cron command in chat\."
)
NO_GATEWAY_FOOTER_RE = re.compile(
    r"  ⚠  Scheduler is not ready for profile '[^'\r\n]+': "
    r"no gateway serves it and no fresh ticker heartbeat\.\n"
    r"     If no gateway is running: hermes gateway install\n"
    r"                    sudo hermes gateway install --system  # Linux servers\n"
    r"     Check status:  hermes cron status"
)
CRON_FIELDS = {
    "name", "schedule", "repeat", "next_run", "deliver", "script", "mode",
    "last_run", "dispatch", "execution", "skills", "workdir", "prompt", "paused_reason",
}


def existing_jobs(run=subprocess.run) -> list[dict] | None:
    out = run([hermes_bin(), "cron", "list", "--all"], capture_output=True, text=True, timeout=120)
    listing_output = f"{out.stdout or ''}\n{out.stderr or ''}"
    if out.returncode != 0 or re.search(r"Cron store .* is NOT writable", listing_output):
        return None
    lines = (out.stdout or "").splitlines()
    if EMPTY_CRON_LISTING_RE.fullmatch("\n".join(lines)):
        return []
    footer_start = len(lines) - 4
    if footer_start >= 0 and NO_GATEWAY_FOOTER_RE.fullmatch("\n".join(lines[footer_start:])):
        lines = lines[:footer_start]
    if not any(CRON_ROW_RE.fullmatch(line) for line in lines):
        return None
    jobs = []
    current = None
    for line in lines:
        if not line.strip() or line.lstrip().startswith(("┌", "└", "│")):
            continue
        match = CRON_ROW_RE.fullmatch(line)
        if match:
            if current is not None and not all(current.get(key) for key in ("id", "status", "name", "schedule")):
                return None
            current = {"id": match.group(1), "status": match.group(2)}
            jobs.append(current)
            continue
        match = CRON_FIELD_RE.fullmatch(line)
        if current is None or not match:
            return None
        key = match.group(1).strip().lower().replace(" ", "_")
        value = match.group(2)
        if key not in CRON_FIELDS or key in current or not value:
            return None
        if key == "name" and value == "(unnamed)":
            return None
        current[key] = value
    if current is not None and not all(current.get(key) for key in ("id", "status", "name", "schedule")):
        return None
    return jobs


def remove_cron_jobs(names: set[str], run=subprocess.run) -> int:
    listed = run([hermes_bin(), "cron", "list", "--all"], capture_output=True, text=True, timeout=120)
    listing_output = f"{listed.stdout or ''}\n{listed.stderr or ''}"
    if listed.returncode != 0 or re.search(r"Cron store .* is NOT writable", listing_output):
        log(f"WARNING: could not list legacy cron jobs: {(listed.stderr or listed.stdout or '').strip()[-200:]}")
        return 1
    jobs = []
    current = None
    for line in (listed.stdout or "").splitlines():
        match = re.match(r"^\s{2}(\w{8,})\s+\[\w+\]\s*$", line)
        if match:
            current = {"id": match.group(1)}
            jobs.append(current)
            continue
        match = re.match(r"^\s+Name:\s+(.+?)\s*$", line)
        if current is not None and match:
            current["name"] = match.group(1)
    failed = False
    for job in jobs:
        if job.get("name") not in names:
            continue
        result = run([hermes_bin(), "cron", "remove", job["id"]], capture_output=True, text=True, timeout=120)
        if result.returncode == 0:
            log(f"removed legacy cron {job['name']}")
        else:
            log(f"WARNING: could not remove legacy cron {job['name']}: {(result.stderr or result.stdout or '').strip()[-200:]}")
            failed = True
    return int(failed)


def _expand(text: str) -> str:
    return text.replace("$HOME", str(Path.home()))


def build_create_args(job: dict) -> list[str]:
    """Argument list for `hermes cron create` (everything after the binary)."""
    args = ["cron", "create", job["schedule"]]
    if job.get("prompt"):
        args.append(job["prompt"])
    args += ["--name", job["name"], "--deliver", job.get("deliver", "local")]
    if job.get("script"):
        args += ["--script", job["script"]]
    if job.get("no_agent"):
        args.append("--no-agent")
    for skill in job.get("skills") or []:
        args += ["--skill", skill]
    if job.get("workdir"):
        args += ["--workdir", _expand(job["workdir"])]
    if job.get("model"):
        args += ["--model", job["model"]]
    if job.get("provider"):
        args += ["--provider", job["provider"]]
    if job.get("enabled") is False:
        args += ["--paused", "--paused-reason", "recorded as paused in hosts profile"]
    return args


def install_cron_jobs(jobs_file: Path, is_mac: bool, run=subprocess.run) -> int:
    data = json.loads(jobs_file.read_text())
    existing = existing_jobs(run)
    if existing is None:
        log("ERROR: could not list cron jobs; rerun host setup to retry")
        return 1
    created = present = skipped = failed = 0
    for job in data["jobs"]:
        name = job["name"]
        matches = [current for current in existing if current.get("name") == name]
        if matches and name == "auto-complete-merged":
            if len(matches) != 1:
                log(f"ERROR: cron {name}: expected exactly one existing job, found {len(matches)}")
                failed += 1
                continue
            current = matches[0]
            expected_status = "active" if job.get("enabled", True) else "paused"
            if current.get("schedule") != job["schedule"] or current.get("status") != expected_status:
                log(f"ERROR: cron {name}: expected {expected_status} schedule {job['schedule']}, "
                    f"found {current.get('status')} schedule {current.get('schedule')}; reconcile it and rerun")
                failed += 1
                continue
            expected_mode = "no-agent" if job.get("no_agent") else "agent"
            if (current.get("script") != job.get("script")
                    or current.get("deliver") != job.get("deliver", "local")
                    or current.get("mode", "").partition(" ")[0] != expected_mode
                    or current.get("repeat") not in ("∞", "inf")):
                log(f"ERROR: cron {name}: expected script {job.get('script')}, {expected_mode}, "
                    f"deliver {job.get('deliver', 'local')}, repeating; found script {current.get('script')}, "
                    f"mode {current.get('mode')}, deliver {current.get('deliver')}, repeat {current.get('repeat')}; "
                    "reconcile it and rerun")
                failed += 1
                continue
        elif matches:
            present += 1
            continue
        if matches:
            present += 1
            continue
        if is_mac and "telegram" in str(job.get("deliver", "")):
            log(f"SKIP cron {name}: Mac must not deliver to Telegram (standing rule)")
            skipped += 1
            continue
        script = job.get("script")
        if script and not (Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes")) / "scripts" / script).is_file():
            log(f"WARNING: cron {name}: script {script} missing from scripts/; creating anyway")
        if job.get("enabled_toolsets"):
            log(f"note: cron {name} recorded with enabled_toolsets={job['enabled_toolsets']}; "
                "`hermes cron create` has no flag for it, set it via the agent cronjob tool if needed")
        r = run([hermes_bin(), *build_create_args(job)], capture_output=True, text=True, timeout=120)
        if r.returncode == 0:
            log(f"created cron {name} ({'active' if job.get('enabled', True) else 'paused'})")
            created += 1
        else:
            log(f"ERROR: cron {name} creation failed: {(r.stderr or r.stdout or '').strip()[-200:]}")
            failed += 1
    log(f"cron jobs: {created} created, {present} already present, {skipped} skipped, {failed} failed")
    return int(failed > 0)


def deep_merge(base, over):
    """Dicts merge recursively; lists and scalars from `over` replace."""
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for k, v in over.items():
            out[k] = deep_merge(base[k], v) if k in base else v
        return out
    return over


def apply_overrides(config_path: Path, overrides_path: Path, is_mac: bool) -> int:
    import yaml

    over = yaml.safe_load(overrides_path.read_text()) or {}
    if is_mac and "telegram" in (over.get("platforms") or {}):
        log("REFUSING config override: Mac must not configure the Telegram platform (standing rule)")
        return 1
    cfg = yaml.safe_load(config_path.read_text()) or {}
    merged = deep_merge(cfg, over)
    header = (f"# config.yaml created from config/config.yaml.template + {overrides_path.parent.name}/config-overrides.yaml\n"
              "# (setup-hermes.sh; comments of the template are not preserved).\n")
    config_path.write_text(header + yaml.safe_dump(merged, sort_keys=False, allow_unicode=True))
    log(f"applied {overrides_path.parent.name}/config-overrides.yaml keys: {', '.join(over)}")
    return 0


def atomic_write_text(dest: Path, text: str) -> None:
    temp = None
    try:
        with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=dest.parent,
                prefix=f".{dest.name}.", delete=False) as handle:
            temp = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, dest)
    finally:
        if temp is not None and temp.exists():
            temp.unlink()


def install_watchdog(src: Path, dest: Path, repo_dir: str) -> int:
    """Install a fresh config or merge managed expectations into an existing one."""
    if not dest.exists():
        escaped = json.dumps(repo_dir)[1:-1].encode()
        dest.write_bytes(src.read_bytes().replace(b"__REPO_DIR__", escaped))
        return 0
    try:
        current = json.loads(dest.read_text(encoding="utf-8"))
        managed = json.loads(src.read_text(encoding="utf-8"))
        if not isinstance(current, dict) or not isinstance(current.get("expect", []), list):
            raise ValueError("existing watchdog expect must be a list")
        if not isinstance(managed, dict) or not isinstance(managed.get("expect"), list):
            raise ValueError("profile watchdog expect must be a list")
        if "auto-complete-merged" not in managed["expect"]:
            raise ValueError("profile watchdog expect must include auto-complete-merged")
    except (OSError, ValueError) as e:
        log(f"ERROR: could not merge {dest}: {e}")
        return 1
    expect = list(current.get("expect", []))
    name = "auto-complete-merged"
    if name in expect:
        first = expect.index(name)
        expect = [item for index, item in enumerate(expect) if item != name or index == first]
    else:
        expect.append(name)
    updated = dict(current, expect=expect)
    if managed.get("repo") == "__REPO_DIR__":
        current_repo = current.get("repo")
        if "repo" not in current or current_repo == "":
            updated["repo"] = repo_dir
        elif not isinstance(current_repo, str) or not current_repo.strip():
            log(f"ERROR: invalid watchdog repo in {dest}: expected a non-blank string path")
            return 1
        else:
            legacy_repo = Path.home() / "hermes-setup"
            try:
                expanded = os.path.expanduser(os.path.expandvars(current_repo))
                current_path = Path(os.path.abspath(expanded))
                is_legacy = current_path == Path(os.path.abspath(legacy_repo))
                if not is_legacy:
                    current_path.resolve()
            except (OSError, RuntimeError) as e:
                log(f"WARNING: could not resolve custom watchdog repo {current_repo!r}: {e}; preserving it")
            else:
                if is_legacy:
                    updated["repo"] = repo_dir
    if updated != current:
        try:
            atomic_write_text(dest, json.dumps(updated, indent=2) + "\n")
        except OSError as e:
            log(f"ERROR: could not update {dest}: {e}")
            return 1
    return 0


def watchdog_alert_channel(cfg: dict) -> str | None:
    """The channel scripts/watchdog.py alerts on: `channel`, else the legacy `telegram` boolean (default on)."""
    channel = cfg.get("channel")
    if channel is None:
        channel = "telegram" if cfg.get("telegram", True) else None
    return channel or None


def check_watchdog(path: Path) -> int:
    """Warn when a watchdog.json would alert over Telegram from a host that should stay local."""
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        log(f"WARNING: could not read {path}: {e}")
        return 0
    channel = watchdog_alert_channel(cfg) if isinstance(cfg, dict) else None
    if channel and "telegram" in channel:
        log(f"WARNING: {path} alerts via Telegram (channel {channel}); this host's profile keeps alerts local.")
        log(f'  To stop it, set "telegram": false and remove "channel" in {path},')
        log("  or delete the file and re-run devbox/setup-hermes.sh to install the profile default.")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    is_mac = "--mac" in argv
    pos = [a for a in argv[1:] if not a.startswith("--")]
    if pos[0] == "cron":
        return install_cron_jobs(Path(pos[1]), is_mac)
    if pos[0] == "remove-cron":
        return remove_cron_jobs(set(pos[1:]))
    if pos[0] == "overrides":
        return apply_overrides(Path(pos[1]), Path(pos[2]), is_mac)
    if pos[0] == "watchdog":
        return install_watchdog(Path(pos[1]), Path(pos[2]), pos[3])
    if pos[0] == "watchdog-check":
        return check_watchdog(Path(pos[1]))
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
