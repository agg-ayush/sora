#!/usr/bin/env bash
# Idempotent setup & sync script for the Hermes + Claude Code tier orchestration stack.
# Works on macOS, Ubuntu EC2 (sora) and Ubuntu under WSL2 — safe to re-run at any time.
set -euo pipefail

log() { echo "[setup-hermes] $*"; }

REQUIRED_SOURCES_MISSING=false
missing_required_source() {
  log "ERROR: required canonical skill source missing: $1"
  REQUIRED_SOURCES_MISSING=true
}

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
CLAUDE_HOME="$HOME/.claude"
FIREWORKS_DIR="$HERMES_HOME/claude-code-fireworks"
IS_MAC=false
[ "$(uname -s)" = "Darwin" ] && IS_MAC=true
if [ -z "${CLAUDE_MANAGED_DIR:-}" ]; then
  if [ "$IS_MAC" = true ]; then
    CLAUDE_MANAGED_DIR="/Library/Application Support/ClaudeCode"
  else
    CLAUDE_MANAGED_DIR="/etc/claude-code"
  fi
fi
# shellcheck source=devbox/platform.sh
. "$REPO_DIR/devbox/platform.sh"
# shellcheck source=scripts/claude-fireworks-config.sh
. "$REPO_DIR/scripts/claude-fireworks-config.sh"
migrate_claude_fireworks_config "$HERMES_HOME"

export PATH="$HOME/.local/bin:$PATH"

# Claude-only mode reconciles skills without touching Hermes skills, plugins,
# settings, scripts or any running service.
link_claude_skill() {
  local src="$1" dest="$2" name
  name="$(basename "$dest")"
  if [ -L "$dest" ] && [ "$(readlink "$dest")" = "$src" ]; then
    return 0
  fi
  if [ -e "$dest" ] && [ ! -L "$dest" ]; then
    local backup
    backup="$(mktemp -d "$HERMES_HOME/cache/$name-$(date +%Y%m%d-%H%M%S)-XXXXXX")"
    mv "$dest" "$backup/$name"
    log "backed up Claude Code $name to $backup/$name"
  elif [ -L "$dest" ]; then
    rm "$dest"
  fi
  ln -s "$src" "$dest"
}

link_claude_skills() {
  local src name public_skills
  mkdir -p "$CLAUDE_HOME/skills" "$HERMES_HOME/cache" "$FIREWORKS_DIR"
  for src in "$REPO_DIR"/skills/claude/*; do
    if [ ! -d "$src" ] || [ ! -f "$src/SKILL.md" ]; then
      continue
    fi
    name="$(basename "$src")"
    link_claude_skill "$src" "$CLAUDE_HOME/skills/$name"
  done
  public_skills="${PUBLIC_SKILLS:-$HOME/repos/public_skills}"
  if [ ! -f "$public_skills/brainlift/SKILL.md" ]; then
    git clone -q https://github.com/<stakeholder>/public_skills.git "$public_skills" || log "public_skills clone failed; Claude Code brainlift unavailable"
  fi
  if [ -f "$public_skills/brainlift/SKILL.md" ]; then
    link_claude_skill "$public_skills/brainlift" "$CLAUDE_HOME/skills/brainlift"
  else
    log "Claude Code brainlift source missing: $public_skills/brainlift"
  fi
  # Shared skills that Claude Code also loads (single source under skills/shared; Hermes links them below).
  for rel in research/research creative/launch-video; do
    name="$(basename "$rel")"
    src="$REPO_DIR/skills/shared/$rel"
    if [ -f "$src/SKILL.md" ]; then
      link_claude_skill "$src" "$CLAUDE_HOME/skills/$name"
    else
      missing_required_source "$src"
    fi
  done
  if [ ! -L "$FIREWORKS_DIR/skills" ] || [ "$(readlink "$FIREWORKS_DIR/skills")" != "$CLAUDE_HOME/skills" ]; then
    link_claude_skill "$CLAUDE_HOME/skills" "$FIREWORKS_DIR/skills"
  fi
}

if [ "${CLAUDE_SKILLS_ONLY:-false}" = true ]; then
  link_claude_skills
  if [ "$REQUIRED_SOURCES_MISSING" = true ]; then
    log "ERROR: Claude Code skill cutover incomplete"
    exit 1
  fi
  log "Claude Code skills linked (Claude-only mode)"
  exit 0
fi

# Shared local skills: link only the generic catalog on every host.
# Skills-only mode avoids unrelated Claude Code skill changes during reconciliation.
LEGACY_MANAGED_SKILLS=(
  trilogy-operations
  ti-hiring-operations
  ticoons
  ticoons-revenue
  devops/devfactory-operations
  devops/aws-devfactory-operations
)
for rel in "${LEGACY_MANAGED_SKILLS[@]}"; do
  if [ -e "$HERMES_HOME/skills/$rel" ] || [ -L "$HERMES_HOME/skills/$rel" ]; then
    rm -rf -- "$HERMES_HOME/skills/$rel"
    log "removed legacy managed skill: $rel"
  fi
done
GENERIC_SHARED_SKILLS=(
  _root/cloudwatch-session-rca
  _root/local-state-monitoring
  _root/plain-language-validator
  _root/security-audit
  autonomous-ai-agents/agent-orchestration-patterns
  autonomous-ai-agents/claude-code
  autonomous-ai-agents/computer-use
  autonomous-ai-agents/hermes-agent
  autonomous-ai-agents/hermes-administration
  autonomous-ai-agents/merge-reconciler
  communication/executive-summary-writing
  creative/architecture-diagramming
  creative/launch-video
  creative/mockup-review-iteration
  creative/product-ui-review
  devops/kanban-run-forensics
  devops/linux-box-setup
  devops/terminal-emulator-keybindings
  github/github-auth
  github/github-code-review
  github/github-issue-to-pr
  github/github-issues
  github/github-pr-workflow
  github/github-repo-management
  mlops/mlops-toolkit
  productivity/document-to-action-items
  productivity/gog-cli
  productivity/meeting-action-items
  productivity/ocr-and-documents
  productivity/pdf
  productivity/session-librarian
  research/research
  research/sherlock
  software-development/acrobat-sign-api
  software-development/adobe-sign-v6-prefill
  software-development/dependency-advisory-remediation
  software-development/design
  software-development/hermes-agent-skill-authoring
  software-development/learning-app-components
  software-development/plan
  software-development/pr-verification-audits
  software-development/python-testing-pitfalls
  software-development/requesting-code-review
  software-development/spike
  web/web-design-guidelines
)
if [ -d "$REPO_DIR/skills/shared" ]; then
  mkdir -p "$HERMES_HOME/cache"
  for rel in "${GENERIC_SHARED_SKILLS[@]}"; do
    src="$REPO_DIR/skills/shared/$rel"
    if [ ! -f "$src/SKILL.md" ]; then
      missing_required_source "$src"
      continue
    fi
    case "$rel" in _root/*) rel="${rel#_root/}" ;; esac
    dest="$HERMES_HOME/skills/$rel"
    mkdir -p "$(dirname "$dest")"
    if [ -L "$dest" ] && [ "$(readlink "$dest")" = "$src" ]; then
      continue
    fi
    if [ -e "$dest" ] && [ ! -L "$dest" ]; then
      mv "$dest" "$HERMES_HOME/cache/$(basename "$dest")-$(date +%Y%m%d-%H%M%S)-$$"
    elif [ -L "$dest" ]; then
      rm "$dest"
    fi
    ln -s "$src" "$dest"
  done
  src="$REPO_DIR/skills/brainlift-writer"
  dest="$HERMES_HOME/skills/brainlift-writer"
  if [ -f "$src/SKILL.md" ]; then
    if [ -L "$dest" ] && [ "$(readlink "$dest")" = "$src" ]; then
      :
    else
      if [ -e "$dest" ] && [ ! -L "$dest" ]; then
        mv "$dest" "$HERMES_HOME/cache/$(basename "$dest")-$(date +%Y%m%d-%H%M%S)-$$"
      elif [ -L "$dest" ]; then
        rm "$dest"
      fi
      ln -s "$src" "$dest"
    fi
  else
    missing_required_source "$src"
  fi
  if [ ! -f "$HERMES_HOME/skills/software-development/design/SKILL.md" ]; then
    log "WARNING: $HERMES_HOME/skills/software-development/design does not resolve; /design-review falls back to the repo path"
  fi
else
  missing_required_source "$REPO_DIR/skills/shared"
fi
if [ "$REQUIRED_SOURCES_MISSING" = true ]; then
  log "ERROR: Hermes skill cutover incomplete"
  exit 1
fi
if [ "${HERMES_SKILLS_ONLY:-false}" = true ]; then
  log "shared skills linked (skills-only mode)"
  exit 0
fi

if hermes_is_wsl && [ "${HERMES_WSL_PREFLIGHT_DONE:-false}" != true ]; then
  hermes_wsl_preflight "$REPO_DIR" persist
fi

# 1. Core directory structure
mkdir -p "$HERMES_HOME/plugins" \
         "$HERMES_HOME/skills/autonomous-ai-agents" \
         "$HERMES_HOME/skills/devops" \
         "$HERMES_HOME/scripts" \
         "$HERMES_HOME/agent-hooks" \
         "$CLAUDE_HOME/plugins" \
         "$CLAUDE_HOME/skills" \
         "$FIREWORKS_DIR"

LEGACY_MANAGED_FILES=(
  scripts/trilogy-aws-key.py
  scripts/aws-creds-refresh.sh
  scripts/aws-creds-refresh-linux.sh
  scripts/aws-keep-hot.sh
  scripts/aws-keep-hot-linux.sh
  scripts/aws-token-refresh-hook.sh
  scripts/excitel-location-watcher.sh
  scripts/ti-concern-watcher-loop.sh
  scripts/ti-concern-watcher.py
  agent-hooks/aws-token-refresh.sh
)
for rel in "${LEGACY_MANAGED_FILES[@]}"; do
  if [ -e "$HERMES_HOME/$rel" ] || [ -L "$HERMES_HOME/$rel" ]; then
    rm -f -- "$HERMES_HOME/$rel"
    log "removed legacy managed file: $rel"
  fi
done
if [ -e "$HOME/.local/bin/ti-hiring-admin.sh" ] || [ -L "$HOME/.local/bin/ti-hiring-admin.sh" ]; then
  rm -f -- "$HOME/.local/bin/ti-hiring-admin.sh"
  log "removed legacy managed bin: ti-hiring-admin.sh"
fi

remove_legacy_managed_hook() {
  local elevate=()
  if [ ! -w "$CLAUDE_MANAGED_DIR" ] && [ "$(id -u)" -ne 0 ]; then
    local probe_rc=0
    python3 - "$CLAUDE_MANAGED_DIR" <<'PY' || probe_rc=$?
import json
from pathlib import Path
import sys

root = Path(sys.argv[1])
hook = root / "hooks" / "block-truefoundry.sh"
settings_path = root / "managed-settings.json"
owned_commands = {str(hook), f'"{hook}"'}


def contains_owned(value):
    if isinstance(value, dict):
        if "command" in value:
            command = value["command"]
            if not isinstance(command, str):
                raise ValueError("managed hook command must be a string")
            if command.strip() in owned_commands:
                return True
        return any(contains_owned(item) for item in value.values())
    if isinstance(value, list):
        return any(contains_owned(item) for item in value)
    return False


def path_exists(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


try:
    artifacts = path_exists(hook)
    settings = {}
    if path_exists(settings_path):
        settings = json.loads(settings_path.read_text())
        if not isinstance(settings, dict):
            raise ValueError("managed settings must be a JSON object")
        artifacts = contains_owned(settings.get("hooks", {})) or artifacts
except (OSError, ValueError, TypeError) as exc:
    print(f"managed hook inspection failed: {exc}", file=sys.stderr)
    raise SystemExit(2)
raise SystemExit(10 if artifacts else 0)
PY
    case "$probe_rc" in
      0) return 0 ;;
      10) ;;
      *)
        log "ERROR: could not inspect legacy managed hook state in $CLAUDE_MANAGED_DIR"
        return 1
        ;;
    esac
    if command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
      elevate=(sudo -n)
    else
      log "ERROR: $CLAUDE_MANAGED_DIR is not writable; legacy managed hook not removed"
      return 1
    fi
  fi
  "${elevate[@]}" python3 - "$CLAUDE_MANAGED_DIR" <<'PY'
import json
import os
from pathlib import Path
import sys
import tempfile

root = Path(sys.argv[1])
hook = root / "hooks" / "block-truefoundry.sh"
settings_path = root / "managed-settings.json"
owned_commands = {str(hook), f'"{hook}"'}
settings = None
changed = False


def is_owned(value):
    if not isinstance(value, dict) or "command" not in value:
        return False
    command = value["command"]
    if not isinstance(command, str):
        raise ValueError("managed hook command must be a string")
    return command.strip() in owned_commands


def contains_owned(value):
    if is_owned(value):
        return True
    if isinstance(value, dict):
        return any(contains_owned(item) for item in value.values())
    if isinstance(value, list):
        return any(contains_owned(item) for item in value)
    return False


def path_exists(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


settings_exists = path_exists(settings_path)
hook_exists = path_exists(hook)
if settings_exists:
    settings = json.loads(settings_path.read_text())
    hooks = settings.get("hooks", {})
    if isinstance(hooks, dict):
        for event, entries in list(hooks.items()):
            if not isinstance(entries, list):
                continue
            kept = []
            event_changed = False
            for entry in entries:
                if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
                    kept.append(entry)
                    continue
                kept_commands = [command for command in entry["hooks"] if not is_owned(command)]
                if len(kept_commands) == len(entry["hooks"]):
                    kept.append(entry)
                    continue
                changed = True
                event_changed = True
                if kept_commands:
                    entry = dict(entry)
                    entry["hooks"] = kept_commands
                    kept.append(entry)
            if not event_changed:
                continue
            if kept:
                hooks[event] = kept
            else:
                del hooks[event]
        if not hooks:
            settings.pop("hooks", None)
    if contains_owned(settings.get("hooks", {})):
        raise SystemExit("legacy managed hook entry has an unsupported shape")
tmp = None
rollback = None
settings_replaced = False
try:
    if changed:
        mode = settings_path.stat().st_mode & 0o777
        fd, tmp = tempfile.mkstemp(dir=root, prefix=".managed-settings.", text=True)
        with os.fdopen(fd, "w") as stream:
            json.dump(settings, stream, indent=2)
            stream.write("\n")
        os.chmod(tmp, mode)
        fd, rollback = tempfile.mkstemp(dir=root, prefix=".managed-settings.rollback.")
        with os.fdopen(fd, "wb") as stream:
            stream.write(settings_path.read_bytes())
        os.chmod(rollback, mode)
        os.replace(tmp, settings_path)
        settings_replaced = True
    if hook_exists:
        hook.unlink()
        changed = True
except BaseException:
    if settings_replaced:
        try:
            os.replace(rollback, settings_path)
        except BaseException as restore_error:
            recovery = rollback
            rollback = None
            print(
                f"ERROR: could not restore {settings_path}; "
                f"original settings recovery copy preserved at {recovery}: {restore_error}",
                file=sys.stderr,
            )
        else:
            rollback = None
    raise
finally:
    for path in (tmp, rollback):
        if path is not None and os.path.exists(path):
            os.unlink(path)
if path_exists(hook) or contains_owned(settings.get("hooks", {}) if settings else {}):
    raise SystemExit("legacy managed hook cleanup is incomplete")
if changed:
    print("[setup-hermes] removed legacy managed provider hook")
PY
}
remove_legacy_managed_hook

# 2. Sidelined CLI tools: ruff, oxlint, smem
if ! command -v ruff >/dev/null 2>&1; then
  log "installing ruff (fast Python syntax linter for T3 Stop hook)"
  if command -v uv >/dev/null 2>&1; then
    uv tool install ruff
  elif [ -x "$HERMES_HOME/tools/"*/uv ]; then
    "$HERMES_HOME/tools/"*/uv tool install ruff
  fi
fi

if ! command -v oxlint >/dev/null 2>&1; then
  log "installing oxlint (fast JS/TS syntax linter for T3 Stop hook)"
  command -v npm >/dev/null 2>&1 && npm install -g oxlint
fi

if ! command -v smem >/dev/null 2>&1; then
  if [ -f "$HOME/repos/synapse-mem/integrations/install/install-smem.sh" ]; then
    log "installing smem from ~/repos/synapse-mem"
    "$HOME/repos/synapse-mem/integrations/install/install-smem.sh"
  else
    log "note: smem not on PATH (clone agg-ayush/synapse-mem to ~/repos/synapse-mem to install)"
  fi
fi

if command -v hermes >/dev/null 2>&1 && ! ls "$HERMES_HOME"/tools/agent-browser-* >/dev/null 2>&1; then
  log "installing agent-browser via hermes pm"
  hermes pm install agent-browser
fi

# 3. Hermes plugin + skills
log "wiring claude-orchestrate plugin and tier skills"
rm -rf "$HERMES_HOME/plugins/claude-orchestrate" "$HERMES_HOME/plugins/devin-orchestrate"
ln -sfn "$REPO_DIR/plugin" "$HERMES_HOME/plugins/claude-orchestrate"
ln -sfn "$REPO_DIR/plugins/devin-orchestrate" "$HERMES_HOME/plugins/devin-orchestrate"
rm -rf "$HERMES_HOME/skills/devin-orchestration"
ln -sfn "$REPO_DIR/skills/devin-orchestration" "$HERMES_HOME/skills/devin-orchestration"
for s in tier1-suborchestration tier2-orchestration; do
  rm -rf "$HERMES_HOME/skills/autonomous-ai-agents/$s" "$HERMES_HOME/skills/$s"
  ln -sfn "$REPO_DIR/skills/$s" "$HERMES_HOME/skills/autonomous-ai-agents/$s"
  ln -sfn "$REPO_DIR/skills/$s" "$HERMES_HOME/skills/$s"
done
mkdir -p "$HERMES_HOME/skills/software-development"
PRT_LINK="$HERMES_HOME/skills/software-development/pr-review-toolkit"
if [ -e "$PRT_LINK" ] && [ ! -L "$PRT_LINK" ]; then
  mv "$PRT_LINK" "$HERMES_HOME/cache/pr-review-toolkit-$(date +%Y%m%d-%H%M%S)"
fi
ln -sfn "$REPO_DIR/skills/pr-review-toolkit" "$PRT_LINK"

link_skill() {
  local src="$1" dest="$2"
  if [ -e "$dest" ] && [ ! -L "$dest" ]; then
    mv "$dest" "$HERMES_HOME/cache/$(basename "$dest")-$(date +%Y%m%d-%H%M%S)"
  fi
  ln -sfn "$src" "$dest"
}
PUBLIC_SKILLS="${PUBLIC_SKILLS:-$HOME/repos/public_skills}"
if [ ! -d "$PUBLIC_SKILLS/.git" ]; then
  git clone -q https://github.com/<stakeholder>/public_skills.git "$PUBLIC_SKILLS" || log "public_skills clone failed; brainlift review/render unavailable"
fi
if [ -f "$PUBLIC_SKILLS/brainlift/SKILL.md" ]; then
  link_skill "$PUBLIC_SKILLS/brainlift" "$HERMES_HOME/skills/brainlift"
fi

# 3b. Local Hermes source patches (patches/*.patch; see docs/local-upstream-mods.md).
# Per file: already applied (reverse check passes) -> skip; applies cleanly -> apply; else warn loudly
# and continue. Never forces, 3-way merges or overwrites. Re-run after `hermes update`.
# HERMES_SKIP_PATCHES=true skips; HERMES_AGENT_DIR points at another checkout (testing).
HERMES_AGENT_DIR="${HERMES_AGENT_DIR:-$HERMES_HOME/hermes-agent}"
PROVIDER_PATCH_MIGRATION="$HERMES_HOME/cache/provider-patch-migration-v1.done"

_removed_provider_patch() {
  local deletion_commit
  deletion_commit="$(git -C "$REPO_DIR" log --diff-filter=D -1 --format=%H -- patches/seatbelt-claude-teams.patch)"
  if [ -n "$deletion_commit" ]; then
    git -C "$REPO_DIR" show "$deletion_commit^:patches/seatbelt-claude-teams.patch"
  else
    git -C "$REPO_DIR" show HEAD:patches/seatbelt-claude-teams.patch
  fi
}

_base_oauth_patch() {
  local change
  change="$(git -C "$REPO_DIR" log -1 -S'_CLAUDE_TEAMS_PROVIDERS' --format=%H -- patches/anthropic-oauth-identity.patch)"
  [ -n "$change" ] || return 1
  git -C "$REPO_DIR" show "$change^:patches/anthropic-oauth-identity.patch"
}

_generic_auxiliary_oauth_applied() {
  local file="$HERMES_AGENT_DIR/agent/auxiliary_client.py"
  grep -qF 'provider: Optional[str] = None' "$file" \
    && grep -qF 'is_oauth=anthropic_route_is_oauth(base_url, api_key, provider=provider)' "$file" \
    && grep -qF 'provider=provider_id' "$file" \
    && grep -qF 'provider=req.provider' "$file" \
    && grep -qF 'anthropic_route_is_oauth(custom_base, custom_key, provider=provider)' "$file"
}

_migrate_base_oauth_patch() {
  local patch file
  mkdir -p "$HERMES_HOME/cache"
  patch="$(mktemp "$HERMES_HOME/cache/base-oauth-patch.XXXXXX")"
  if ! _base_oauth_patch > "$patch" 2>/dev/null; then
    rm -f "$patch"
    return 0
  fi
  while IFS= read -r file; do
    [ -n "$file" ] || continue
    if [ "$file" = agent/auxiliary_client.py ] && _generic_auxiliary_oauth_applied; then
      :
    elif git -C "$HERMES_AGENT_DIR" apply --reverse --check --include="$file" "$patch" >/dev/null 2>&1; then
      if ! git -C "$HERMES_AGENT_DIR" apply --reverse --include="$file" "$patch"; then
        rm -f "$patch"
        log "ERROR: could not reverse base OAuth patch in $file"
        return 1
      fi
      log "reversed base OAuth patch: $file"
    elif git -C "$HERMES_AGENT_DIR" apply --reverse --check --include="$file" "$REPO_DIR/patches/anthropic-oauth-identity.patch" >/dev/null 2>&1; then
      :
    elif git -C "$HERMES_AGENT_DIR" apply --check --include="$file" "$patch" >/dev/null 2>&1; then
      :
    elif git -C "$HERMES_AGENT_DIR" apply --check --include="$file" "$REPO_DIR/patches/anthropic-oauth-identity.patch" >/dev/null 2>&1; then
      :
    else
      rm -f "$patch"
      log "ERROR: base OAuth patch conflicts with $file; resolve it before applying generic patches"
      return 1
    fi
  done < <(git -C "$HERMES_AGENT_DIR" apply --numstat "$patch" 2>/dev/null | awk -F'\t' '{print $3}')
  rm -f "$patch"
}

_legacy_tool_id_rewrite_active() {
  grep -qF 'tool_id.split("__thought__", 1)[0]' \
    "$HERMES_AGENT_DIR/agent/anthropic_message_convert.py" 2>/dev/null
}

_require_no_legacy_tool_id_rewrite() {
  local status=0
  _legacy_tool_id_rewrite_active || status=$?
  case "$status" in
    0)
      log "ERROR: legacy tool-ID rewrite is active but its removal patch is unavailable in this checkout"
      return 1
      ;;
    1) return 0 ;;
    *)
      log "ERROR: could not inspect $HERMES_AGENT_DIR/agent/anthropic_message_convert.py for the legacy tool-ID rewrite"
      return 1
      ;;
  esac
}

_reverse_removed_tool_id_patch() {
  local deletion_commit patch file
  deletion_commit="$(git -C "$REPO_DIR" log --diff-filter=D -1 --format=%H -- patches/truefoundry-tool-id.patch)"
  if [ -z "$deletion_commit" ]; then
    _require_no_legacy_tool_id_rewrite || return 1
    return 0
  fi
  mkdir -p "$HERMES_HOME/cache"
  patch="$(mktemp "$HERMES_HOME/cache/removed-tool-id-patch.XXXXXX")"
  if ! git -C "$REPO_DIR" show "$deletion_commit^:patches/truefoundry-tool-id.patch" > "$patch" 2>/dev/null; then
    rm -f "$patch"
    _require_no_legacy_tool_id_rewrite || return 1
    return 0
  fi
  while IFS= read -r file; do
    [ -n "$file" ] || continue
    if git -C "$HERMES_AGENT_DIR" apply --reverse --check --include="$file" "$patch" >/dev/null 2>&1; then
      if ! git -C "$HERMES_AGENT_DIR" apply --reverse --include="$file" "$patch"; then
        rm -f "$patch"
        log "ERROR: could not reverse removed tool-ID patch in $file"
        return 1
      fi
      log "reversed removed tool-ID patch: $file"
    elif git -C "$HERMES_AGENT_DIR" apply --check --include="$file" "$patch" >/dev/null 2>&1; then
      :
    else
      rm -f "$patch"
      log "ERROR: removed tool-ID patch conflicts with $file; resolve it before applying generic patches"
      return 1
    fi
  done < <(git -C "$HERMES_AGENT_DIR" apply --numstat "$patch" 2>/dev/null | awk -F'\t' '{print $3}')
  rm -f "$patch"
}

_reverse_removed_provider_patch() {
  local patch file
  [ -f "$PROVIDER_PATCH_MIGRATION" ] && return 0
  mkdir -p "$HERMES_HOME/cache"
  patch="$(mktemp "$HERMES_HOME/cache/removed-provider-patch.XXXXXX")"
  if ! _removed_provider_patch > "$patch" 2>/dev/null; then
    rm -f "$patch"
    return 0
  fi
  while IFS= read -r file; do
    [ -n "$file" ] || continue
    if git -C "$HERMES_AGENT_DIR" apply --reverse --check --include="$file" "$patch" >/dev/null 2>&1; then
      if ! git -C "$HERMES_AGENT_DIR" apply --reverse --include="$file" "$patch"; then
        rm -f "$patch"
        log "ERROR: could not reverse superseded provider patch in $file"
        return 1
      fi
      log "reversed superseded provider patch: $file"
    elif git -C "$HERMES_AGENT_DIR" apply --check --include="$file" "$patch" >/dev/null 2>&1; then
      :
    elif git -C "$HERMES_AGENT_DIR" apply --reverse --check --include="$file" "$REPO_DIR/patches/anthropic-oauth-identity.patch" >/dev/null 2>&1; then
      :
    else
      rm -f "$patch"
      log "ERROR: superseded provider patch conflicts with $file; resolve it before applying neutral patches"
      return 1
    fi
  done < <(git -C "$HERMES_AGENT_DIR" apply --numstat "$patch" 2>/dev/null | awk -F'\t' '{print $3}')
  rm -f "$patch"
}

apply_hermes_patches() {
  local patch name file applied=0 skipped=0 failed=0 required_failed=0
  if [ "${HERMES_SKIP_PATCHES:-false}" = true ]; then
    log "skipping Hermes source patches (HERMES_SKIP_PATCHES=true)"
    return 0
  fi
  if ! git -C "$HERMES_AGENT_DIR" rev-parse --git-dir >/dev/null 2>&1; then
    log "WARNING: $HERMES_AGENT_DIR is not a git checkout; Hermes source patches NOT applied"
    return 0
  fi
  _reverse_removed_provider_patch || return 1
  _reverse_removed_tool_id_patch || return 1
  _migrate_base_oauth_patch || return 1
  for patch in "$REPO_DIR"/patches/*.patch; do
    [ -f "$patch" ] || continue
    name="$(basename "$patch")"
    while IFS= read -r file; do
      [ -n "$file" ] || continue
      if [ "$name" = anthropic-oauth-identity.patch ] && [ "$file" = agent/auxiliary_client.py ] && _generic_auxiliary_oauth_applied; then
        skipped=$((skipped + 1))
      elif git -C "$HERMES_AGENT_DIR" apply --reverse --check --include="$file" "$patch" >/dev/null 2>&1; then
        skipped=$((skipped + 1))
      elif git -C "$HERMES_AGENT_DIR" apply --check --include="$file" "$patch" >/dev/null 2>&1; then
        if git -C "$HERMES_AGENT_DIR" apply --include="$file" "$patch"; then
          log "applied $name: $file"
          applied=$((applied + 1))
        else
          log "WARNING: $name failed to apply to $file; continuing"
          failed=$((failed + 1))
          case "$name" in anthropic-oauth-identity.patch) required_failed=$((required_failed + 1)) ;; esac
        fi
      else
        log "WARNING: !!! $name does NOT apply to $file (upstream drift or conflicting local edit) — resolve by hand; patch skipped for this file"
        failed=$((failed + 1))
        case "$name" in anthropic-oauth-identity.patch) required_failed=$((required_failed + 1)) ;; esac
      fi
    done < <(git -C "$HERMES_AGENT_DIR" apply --numstat "$patch" 2>/dev/null | awk -F'\t' '{print $3}')
  done
  log "Hermes source patches: $applied applied, $skipped already applied, $failed need attention"
  [ "$required_failed" -eq 0 ] || return 1
  date +%s > "$PROVIDER_PATCH_MIGRATION"
}
apply_hermes_patches || { log "ERROR: required provider patch migration failed"; exit 1; }

# 3c. hermes-session-reset-policy plugin: config.yaml's session_reset policy does nothing without it.
if command -v hermes >/dev/null 2>&1; then
  # Capture output first: `grep -q` on a pipe SIGPIPEs hermes and fails the pipeline under pipefail.
  plugin_rows="$(hermes plugins list --plain 2>/dev/null || true)"
  if printf '%s\n' "$plugin_rows" | grep -Eq "^enabled[[:space:]].*[[:space:]]hermes-session-reset-policy$"; then
    log "hermes-session-reset-policy plugin already installed and enabled"
  elif printf '%s\n' "$plugin_rows" | grep -Eq "[[:space:]]hermes-session-reset-policy$"; then
    log "enabling installed hermes-session-reset-policy plugin"
    hermes plugins enable hermes-session-reset-policy \
      || log "WARNING: could not enable hermes-session-reset-policy; session_reset policy inactive"
  else
    log "installing hermes-session-reset-policy plugin"
    hermes plugins install hermes-session-reset-policy --yes-deps --enable \
      || log "WARNING: hermes-session-reset-policy install failed; session_reset policy inactive"
  fi

  # 3d. hermes-hygiene weekly cron (storage/health sweep, script-only). Created only if no job has that
  # name; an existing job (e.g. the remote's Telegram-delivered one) is left alone.
  cron_rows="$(hermes cron list --all 2>/dev/null || true)"
  if printf '%s\n' "$cron_rows" | grep -Eq "Name:[[:space:]]+hermes-hygiene[[:space:]]*$"; then
    log "hermes-hygiene cron already present"
  elif [ -f "$HERMES_HOME/scripts/hermes-hygiene.py" ] || [ -f "$REPO_DIR/scripts/hermes-hygiene.py" ]; then
    mkdir -p "$HERMES_HOME/scripts"
    [ -f "$HERMES_HOME/scripts/hermes-hygiene.py" ] || cp "$REPO_DIR/scripts/hermes-hygiene.py" "$HERMES_HOME/scripts/hermes-hygiene.py"
    log "creating hermes-hygiene cron (0 4 * * 0, local delivery)"
    hermes cron create "0 4 * * 0" --name hermes-hygiene --script hermes-hygiene.py --no-agent --deliver local \
      || log "WARNING: hermes-hygiene cron creation failed"
  fi
fi

# 4. Hermes scripts + hooks (copied so watchdog check_script_drift sees exact byte parity)
log "syncing scripts -> $HERMES_HOME/scripts/"
COMMON_SCRIPTS=(
  _alert_relay.py
  _platform.py
  _watermark.py
  auth-canary-relay.py
  auth-canary.py
  auto_complete_merged.py
  claude-fireworks-config.sh
  deny-guard.sh
  error-journal.py
  hermes-hygiene.py
  orphan-reaper.py
  pr-wait.py
  setup-claude-k3.sh
  stt-gemini.py
  t3-stop-gate.py
  test-error-journal.py
  watch_ci_main.py
  watch_ci_main.json
  watch_tier_events.py
  watchdog.py
  hermes-state.py
)
for f in "${COMMON_SCRIPTS[@]}"; do
  [ -f "$REPO_DIR/scripts/$f" ] && cp "$REPO_DIR/scripts/$f" "$HERMES_HOME/scripts/$f"
done
cp "$REPO_DIR/config/state-manifest.yaml" "$HERMES_HOME/scripts/state-manifest.yaml"

chmod +x "$HERMES_HOME/scripts/"*.sh "$HERMES_HOME/scripts/t3-stop-gate.py" 2>/dev/null || true

log "syncing agent-hooks -> $HERMES_HOME/agent-hooks/"
cp "$REPO_DIR/scripts/subagent-ledger-hook.py" "$HERMES_HOME/agent-hooks/subagent-ledger.py"
cp "$REPO_DIR/scripts/red-gate-hook.py" "$HERMES_HOME/agent-hooks/red-gate.py"
cp "$REPO_DIR/scripts/capture-evidence.sh" "$HERMES_HOME/agent-hooks/capture-evidence.sh"
chmod +x "$HERMES_HOME/agent-hooks/subagent-ledger.py" "$HERMES_HOME/agent-hooks/red-gate.py" "$HERMES_HOME/agent-hooks/capture-evidence.sh"

# 5. synapse-mem Hermes provider activation, only from an up-to-date main checkout
SMEM_REPO="${SMEM_REPO:-$HOME/repos/synapse-mem}"
if [ -x "$SMEM_REPO/integrations/agents/hermes/activate.sh" ] && command -v smem >/dev/null 2>&1; then
  smem_branch="$(git -C "$SMEM_REPO" branch --show-current 2>/dev/null || true)"
  if [ "$smem_branch" != "main" ]; then
    log "skipping synapse-mem activation: $SMEM_REPO is on '${smem_branch:-detached}', not main"
  elif ! git -C "$SMEM_REPO" pull -q --ff-only origin main; then
    log "skipping synapse-mem activation: $SMEM_REPO cannot fast-forward to origin/main"
  else
    log "activating synapse-mem Hermes memory provider from main ($(git -C "$SMEM_REPO" rev-parse --short HEAD))"
    SMEM_BIN="$(command -v smem)" "$SMEM_REPO/integrations/agents/hermes/activate.sh" || true
  fi
fi

# 6. Claude Code config sync (shared rules, skills and plugins for the isolated Fireworks config)
link_claude_skills
[ -f "$CLAUDE_HOME/CLAUDE.md" ] && link_claude_skill "$CLAUDE_HOME/CLAUDE.md" "$FIREWORKS_DIR/CLAUDE.md"
link_claude_skill "$CLAUDE_HOME/plugins" "$FIREWORKS_DIR/plugins"

# Copy patched pr-review-toolkit specialist if pr-review-toolkit is in cache
for d in "$CLAUDE_HOME/plugins/cache/claude-plugins-official/pr-review-toolkit/"*; do
  if [ -d "$d/agents" ] && [ -f "$REPO_DIR/plugins/pr-review-toolkit/agents/state-transition-reviewer.md" ]; then
    cp "$REPO_DIR/plugins/pr-review-toolkit/agents/state-transition-reviewer.md" "$d/agents/"
    cp "$REPO_DIR/plugins/pr-review-toolkit/commands/review-pr.md" "$d/commands/"
  fi
done

# hermes-dev-process: agents and commands for the design-led dev process. This repo is registered
# as a local directory marketplace (hermes-setup); directory plugins are read in place, so repo
# edits apply at the next Claude Code session start. Installing at user scope enables it in
# ~/.claude/settings.json; the block below mirrors it into the isolated Fireworks settings.
install_dev_process_plugin() {
  local mp="hermes-setup" id="hermes-dev-process@hermes-setup" registered state
  if ! command -v claude >/dev/null 2>&1; then
    log "claude CLI not found; skipping hermes-dev-process plugin"
    return 0
  fi
  [ -f "$REPO_DIR/.claude-plugin/marketplace.json" ] || return 0
  registered="$(claude plugin marketplace list --json 2>/dev/null | python3 -c '
import json, sys
for m in json.load(sys.stdin):
    if m.get("name") == "hermes-setup":
        print(m.get("path", ""))
' 2>/dev/null || true)"
  if [ "$registered" = "$REPO_DIR" ]; then
    claude plugin marketplace update "$mp" >/dev/null
  else
    if [ -n "$registered" ]; then
      log "re-registering $mp marketplace ($registered -> $REPO_DIR)"
      claude plugin marketplace remove "$mp" >/dev/null || true
    fi
    claude plugin marketplace add "$REPO_DIR" >/dev/null
  fi
  state="$(claude plugin list --json 2>/dev/null | python3 -c '
import json, sys
state = "missing"
for p in json.load(sys.stdin):
    if p.get("id") == "hermes-dev-process@hermes-setup":
        state = "enabled" if p.get("enabled") else "disabled"
print(state)
' 2>/dev/null || echo missing)"
  case "$state" in
    enabled) log "$id already installed and enabled" ;;
    disabled) log "enabling $id"; claude plugin enable "$id" >/dev/null ;;
    *) log "installing $id"; claude plugin install "$id" >/dev/null ;;
  esac
}
install_dev_process_plugin || log "WARNING: hermes-dev-process plugin install failed; run: claude plugin marketplace add $REPO_DIR && claude plugin install hermes-dev-process@hermes-setup"

# Enable all installed Claude Code plugins in the isolated Fireworks settings.json
if [ -f "$CLAUDE_HOME/plugins/installed_plugins.json" ]; then
  python3 - "$CLAUDE_HOME/plugins/installed_plugins.json" "$FIREWORKS_DIR/settings.json" <<'PY'
import json, os, sys
inst_path, k3_settings_path = sys.argv[1:3]
installed = json.load(open(inst_path)).get("plugins", {})
settings = json.load(open(k3_settings_path)) if os.path.exists(k3_settings_path) else {}
settings["skipDangerousModePermissionPrompt"] = True
settings["enabledPlugins"] = {k: True for k in installed}
json.dump(settings, open(k3_settings_path, "w"), indent=2)
PY
fi

# 7. Global gitignore (.serena/, .ui-flow/, .graphify/, graphify-out/, .claude/settings.local.json)
GIT_IGNORE="$(git config --global core.excludesfile || true)"
if [ -z "$GIT_IGNORE" ]; then
  GIT_IGNORE="$HOME/.config/git/ignore"
  mkdir -p "$(dirname "$GIT_IGNORE")"
  git config --global core.excludesfile "$GIT_IGNORE"
fi
GIT_IGNORE="${GIT_IGNORE/#\~/$HOME}"
mkdir -p "$(dirname "$GIT_IGNORE")"
touch "$GIT_IGNORE"
for pat in "**/.claude/settings.local.json" ".serena/" ".ui-flow/" ".graphify/" "graphify-out/"; do
  grep -qxF "$pat" "$GIT_IGNORE" 2>/dev/null || echo "$pat" >> "$GIT_IGNORE"
done

# 8. Config templates — create missing config and migrate exact legacy entries.
FRESH_CONFIG=false
if [ ! -f "$HERMES_HOME/config.yaml" ]; then
  cp "$REPO_DIR/config/config.yaml.template" "$HERMES_HOME/config.yaml"
  FRESH_CONFIG=true
  log "copied config.yaml.template -> $HERMES_HOME/config.yaml"
fi
CONFIG_PY=python3
if [ -x "$HERMES_AGENT_DIR/venv/bin/python" ]; then
  CONFIG_PY="$HERMES_AGENT_DIR/venv/bin/python"
fi
"$CONFIG_PY" - "$HERMES_HOME/config.yaml" "$REPO_DIR/config/config.yaml.template" <<'PY'
import os
from pathlib import Path
import sys
import tempfile
import yaml

config_path = Path(sys.argv[1])
template_path = Path(sys.argv[2])
config = yaml.safe_load(config_path.read_text()) or {}
if not isinstance(config, dict):
    raise SystemExit("config.yaml must contain a mapping")
legacy = {"truefoundry", "truefoundry-gpt6"}
changed = False

providers = config.get("providers")
if isinstance(providers, dict):
    for name in legacy:
        if name in providers:
            del providers[name]
            changed = True

mcp_servers = config.get("mcp_servers")
if isinstance(mcp_servers, dict) and "ticoons" in mcp_servers:
    del mcp_servers["ticoons"]
    changed = True

model = config.get("model")
if isinstance(model, dict):
    aliases = model.get("aliases")
    if isinstance(aliases, dict):
        for name, value in list(aliases.items()):
            if isinstance(value, str) and value.split("/", 1)[0] in legacy:
                del aliases[name]
                changed = True
    if model.get("provider") in legacy:
        defaults = yaml.safe_load(template_path.read_text())["model"]
        for key in ("provider", "default", "base_url"):
            model[key] = defaults[key]
        changed = True

def without_legacy_routes(value):
    if not isinstance(value, list):
        return value, False
    kept = [entry for entry in value if not isinstance(entry, dict) or entry.get("provider") not in legacy]
    return kept, len(kept) != len(value)

if "fallback_providers" in config:
    config["fallback_providers"], route_changed = without_legacy_routes(config["fallback_providers"])
    changed = changed or route_changed
auxiliary = config.get("auxiliary")
if isinstance(auxiliary, dict):
    for task in auxiliary.values():
        if isinstance(task, dict) and "fallback_chain" in task:
            task["fallback_chain"], route_changed = without_legacy_routes(task["fallback_chain"])
            changed = changed or route_changed

overrides = config.get("model_overrides")
if isinstance(overrides, dict):
    for name in legacy:
        if name in overrides:
            del overrides[name]
            changed = True

hooks = config.get("hooks")
if isinstance(hooks, dict) and isinstance(hooks.get("post_tool_call"), list):
    entries = hooks["post_tool_call"]
    kept = []
    for entry in entries:
        command = entry.get("command", "").strip() if isinstance(entry, dict) else ""
        if command == "~/.hermes/agent-hooks/aws-token-refresh.sh" or command.endswith("/.hermes/agent-hooks/aws-token-refresh.sh"):
            changed = True
        else:
            kept.append(entry)
    if len(kept) != len(entries):
        if kept:
            hooks["post_tool_call"] = kept
        else:
            del hooks["post_tool_call"]

if changed:
    fd, tmp = tempfile.mkstemp(dir=config_path.parent, prefix=".config.", text=True)
    try:
        with os.fdopen(fd, "w") as stream:
            yaml.safe_dump(config, stream, sort_keys=False, allow_unicode=True)
        os.chmod(tmp, config_path.stat().st_mode & 0o777)
        os.replace(tmp, config_path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    print("[setup-hermes] migrated legacy provider config entries")
PY
if [ ! -f "$HERMES_HOME/.env" ]; then
  cp "$REPO_DIR/config/env.template" "$HERMES_HOME/.env"
  chmod 600 "$HERMES_HOME/.env"
  log "copied env.template -> $HERMES_HOME/.env (fill in secrets)"
fi

# 9. Host profile (hosts/<mac|sora|wsl>/): host-only scripts, units, cron jobs, plugins, watchdog.json and, only
# when config.yaml was freshly created above, per-host config overrides. Install-if-absent only; see
# devbox/host-profile.sh. Skipped in the Claude-only/skills-only modes (they exit earlier) and with
# HERMES_SKIP_HOST_PROFILE=true. HERMES_HOST_PROFILE=<name> overrides the mac/sora/wsl auto-selection.
host_rc=0
REPO_DIR="$REPO_DIR" HERMES_HOME="$HERMES_HOME" FRESH_CONFIG="$FRESH_CONFIG" \
  bash "$REPO_DIR/devbox/host-profile.sh" || host_rc=$?
if [ "$host_rc" -eq 3 ]; then
  log "finished WITH ERRORS: the gateway requested with HERMES_INSTALL_GATEWAY=true is not installed (see the ERROR block above)."
  exit 3
fi
if [ "$host_rc" -eq 4 ]; then
  log "ERROR: legacy host cleanup failed; rerun setup to retry"
  exit 4
fi
[ "$host_rc" -eq 0 ] || log "WARNING: host profile step failed; continuing"

# 10. Watchdog scheduler (every 30 min). Runs after the host profile, which is what installs a wsl gateway.
# Install only if absent; never overwrite an existing unit.
# watchdog.py itself is synced in step 4; its config (scripts/watchdog.json) is host-specific and not managed here.
if ! hermes_wants_watchdog; then
  log "watchdog timer not installed: on wsl it is installed with the gateway, which it reports on"
elif [ "$IS_MAC" = true ]; then
  WD_PLIST="$HOME/Library/LaunchAgents/ai.hermes.watchdog.plist"
  if [ -f "$WD_PLIST" ]; then
    log "watchdog launchd agent already installed"
  elif [ -f "$REPO_DIR/config/ai.hermes.watchdog.plist" ]; then
    mkdir -p "$HOME/Library/LaunchAgents" "$HERMES_HOME/logs"
    sed "s|__HOME__|$HOME|g" "$REPO_DIR/config/ai.hermes.watchdog.plist" > "$WD_PLIST"
    log "installed watchdog launchd agent"
    launchctl bootstrap "gui/$(id -u)" "$WD_PLIST" 2>/dev/null || log "note: load the watchdog with: launchctl bootstrap gui/$(id -u) $WD_PLIST"
  fi
elif command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
  WD_DIR="$HOME/.config/systemd/user"
  if [ -f "$WD_DIR/hermes-watchdog.timer" ] && [ -f "$WD_DIR/hermes-watchdog.service" ]; then
    log "watchdog systemd timer already installed"
  elif [ -f "$REPO_DIR/config/hermes-watchdog.timer" ]; then
    mkdir -p "$WD_DIR"
    for u in hermes-watchdog.service hermes-watchdog.timer; do
      [ -f "$WD_DIR/$u" ] || cp "$REPO_DIR/config/$u" "$WD_DIR/$u"
    done
    systemctl --user daemon-reload
    systemctl --user enable --now hermes-watchdog.timer \
      && log "installed watchdog systemd timer" \
      || log "WARNING: could not enable hermes-watchdog.timer"
  fi
fi

log "done — setup and sideloaded tools verified."
