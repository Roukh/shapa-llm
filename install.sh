#!/usr/bin/env sh
#
# shapa install.sh - a thin caller of `shapa connect`, kept for a clone.
#
# Wiring hooks, MCP servers, the prompt and the host extras is `shapa connect` now (pure Python, no jq): run
#
#   shapa connect [--all | --harness NAME] [--dry-run] [--check] [--uninstall]
#
# directly when shapa is installed (`uv tool install`, `pipx`, or `uvx --from <spec> shapa connect --all`). This
# script only finds a shapa to run (on PATH, the clone's .venv, or one it makes there) and maps the flags it always
# took onto connect's:
#
#   --harness claude|codex|opencode|gemini|all   same        --prompt-mode append|replace|default|skip   same
#   --memory DIR   same     --dry-run   same     --uninstall   same     --no-auto-commit   same     --no-mcp   same
#   --no-prompt    -> --prompt-mode skip         --mcp, --no-obsidian, --no-embeddings   accepted, nothing to do
#   --settings PATH   refused: set CLAUDE_CONFIG_DIR to the folder that holds the settings file

set -eu

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
HERE="$PWD"
want_venv=1

n=$#
while [ "$n" -gt 0 ]; do
  a="$1"; shift; n=$((n - 1))
  case "$a" in
    --harness)
      [ "$n" -gt 0 ] || { echo "install.sh: --harness needs a value" >&2; exit 2; }
      if [ "$1" = "all" ]; then set -- "$@" --all; else set -- "$@" --harness "$1"; fi
      shift; n=$((n - 1)) ;;
    --prompt-mode|--memory)
      [ "$n" -gt 0 ] || { echo "install.sh: $a needs a value" >&2; exit 2; }
      set -- "$@" "$a" "$1"; shift; n=$((n - 1)) ;;
    --no-prompt) set -- "$@" --prompt-mode skip ;;
    --dry-run|--uninstall|--no-auto-commit|--no-mcp) set -- "$@" "$a" ;;
    --mcp|--no-obsidian) ;;
    --no-embeddings) want_venv=0 ;;
    --settings) echo "install.sh: --settings is gone: set CLAUDE_CONFIG_DIR to the folder of the settings file" >&2; exit 2 ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    *) echo "install.sh: unknown argument: $a (see: shapa connect --help)" >&2; exit 2 ;;
  esac
done

if command -v shapa >/dev/null 2>&1; then
  SHAPA="shapa"
elif [ -x "$REPO_DIR/.venv/bin/shapa" ]; then
  SHAPA="$REPO_DIR/.venv/bin/shapa"
elif [ "$want_venv" -eq 1 ]; then
  echo "install.sh: setting up $REPO_DIR/.venv with shapa (one time)..." >&2
  python3 -m venv "$REPO_DIR/.venv" && "$REPO_DIR/.venv/bin/pip" install --quiet -e "$REPO_DIR" >&2 \
    || { echo "install.sh: could not install shapa; install it (uv tool install, pipx) and run: shapa connect" >&2; exit 1; }
  SHAPA="$REPO_DIR/.venv/bin/shapa"
else
  echo "install.sh: shapa is not installed; install it (uv tool install, pipx) and run: shapa connect" >&2
  exit 1
fi

# a path with a space is quoted for the shell the harness runs the hooks in
case "$SHAPA" in */*) SHAPA_CMD="'$SHAPA'" ;; *) SHAPA_CMD="$SHAPA" ;; esac
set -- "$@" --shapa "$SHAPA_CMD" --repo "$HERE"
code=0
"$SHAPA" connect "$@" || code=$?
case " $* " in
  *" --dry-run "*|*" --uninstall "*) ;;
  *) "$SHAPA" upgrade --all --check || echo "install.sh: the wikis marked behind need the shapa-upgrade skill: ask your agent to run it." ;;
esac
exit "$code"
