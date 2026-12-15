# shellcheck shell=bash
# Sourced helper for the isolated Fireworks Claude Code config.

FIREWORKS_CONFIG_DIRNAME="claude-code-fireworks"
LEGACY_FIREWORKS_CONFIG_DIRNAME="claude-k3-config"

migrate_claude_fireworks_config() {
  local hermes_home="$1" target legacy
  target="$hermes_home/$FIREWORKS_CONFIG_DIRNAME"
  legacy="$hermes_home/$LEGACY_FIREWORKS_CONFIG_DIRNAME"
  if [ -L "$legacy" ] || [ ! -e "$legacy" ]; then
    return 0
  fi
  if [ ! -d "$legacy" ]; then
    echo "Fireworks config: $legacy is not a directory; move it aside to use $target" >&2
    return 1
  fi
  if [ -e "$target" ] || [ -L "$target" ]; then
    echo "Fireworks config: both $legacy and $target exist; merge them by hand and remove $legacy" >&2
    return 1
  fi
  mv "$legacy" "$target"
  ln -s "$FIREWORKS_CONFIG_DIRNAME" "$legacy"
  echo "Fireworks config: moved $legacy to $target (legacy path kept as a link)"
}
