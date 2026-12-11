#!/usr/bin/env sh
#
# shapa bootstrap - one-line install for the operational-memory tool.
#
#   curl -fsSL https://raw.githubusercontent.com/Roukh/shapa-llm/main/bootstrap.sh | sh
#
# It (1) installs the `shapa` command from the public repo (pipx > uv > pip
# --user, in that order) and (2) runs `shapa connect`, which wires every
# detected agent harness (hooks, sandbox, MCP servers, prompt, skills) and
# creates a default global wiki. No git clone, no jq; the memory stays external
# to the tool. Re-running is idempotent, and `shapa connect --uninstall` puts
# every file back. The same two steps without this script:
#
#   uvx --from 'shapa[semantic,mcp] @ git+https://github.com/Roukh/shapa-llm.git' shapa connect --all
#
# Extras (semantic search, MCP server): interactive by default (operator
# decision, shapa-backend-spec.md §10.3) - asks whether to install `[semantic]`
# and `[mcp]` when stdin is a TTY. With no TTY (the classic `curl | sh` pipe),
# it installs the core only and prints the exact follow-up command instead of
# guessing. Skip the prompt outright with a flag or env var:
#
#   curl -fsSL .../bootstrap.sh | sh -s -- --with-semantic   # or --with-mcp / --full
#
# MCP *registration* (the shapa MCP server in a harness's own config, as
# opposed to installing the `[mcp]` SDK extra above) is on by default in
# `shapa connect`; --no-mcp leaves it out. --harness claude|codex|opencode|
# gemini|all picks the harness(es) (default: every detected one).
#
#   curl -fsSL .../bootstrap.sh | sh -s -- --with-mcp --harness codex
#
# shapa's own system prompt is added to each harness by `shapa connect` (mode
# append). --prompt-mode replace|default|skip is forwarded to it; replace swaps
# the harness's own prompt for shapa's.
#
# Env overrides:
#   SHAPA_REF=main            git ref to install from
#   SHAPA_MEMORY=~/.shapa/memory   default (global) wiki location
#   SHAPA_WITH_SEMANTIC=1     same as --with-semantic (skips the prompt)
#   SHAPA_WITH_MCP=1          same as --with-mcp (skips the prompt)
#   SHAPA_FULL=1              same as --full (skips the prompt)
#   SHAPA_EMBEDDINGS=1        deprecated alias for SHAPA_WITH_SEMANTIC
#   SHAPA_NO_HOOKS=1          install the tool only, skip hook wiring

set -eu

REPO="https://github.com/Roukh/shapa-llm"
RAW="https://raw.githubusercontent.com/Roukh/shapa-llm"
REF="${SHAPA_REF:-main}"

say()  { printf '%s\n' "shapa: $*"; }
die()  { printf '%s\n' "shapa: ERROR: $*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

have python3 || die "python3 (>=3.11) is required."
have curl    || die "curl is required."

# --- 0. extras: interactive prompt, or a flag/env var that skips it --------
# Deliberately decided BEFORE anything is installed, so one `pip`/`pipx`
# call carries whichever extras were chosen straight into the package spec
# below - no separate "now upgrade in place" step.
WITH_SEMANTIC=0
WITH_MCP=0
PROMPTED_OR_SKIPPED=0
MCP_WIRE=""     # "--no-mcp" leaves the MCP registration out; anything else wires it
HARNESS_ARG=""  # forwarded as connect's --harness (default: every detected harness)
PROMPT_ARG=""   # forwarded as connect's --prompt-mode (default: append)

while [ $# -gt 0 ]; do
  case "$1" in
    --with-semantic) WITH_SEMANTIC=1; PROMPTED_OR_SKIPPED=1 ;;
    --with-mcp)      WITH_MCP=1; PROMPTED_OR_SKIPPED=1 ;;
    --full)          WITH_SEMANTIC=1; WITH_MCP=1; PROMPTED_OR_SKIPPED=1 ;;
    --mcp)           MCP_WIRE="--mcp" ;;
    --no-mcp)        MCP_WIRE="--no-mcp" ;;
    --harness)       HARNESS_ARG="$2"; shift ;;
    --prompt-mode)   PROMPT_ARG="$2"; shift ;;
    *) die "unknown argument: $1 (expected --with-semantic / --with-mcp / --full / --mcp / --no-mcp / --harness claude|codex|opencode|gemini|all / --prompt-mode append|replace|default|skip)" ;;
  esac
  shift
done

if [ "${SHAPA_FULL:-0}" = "1" ]; then WITH_SEMANTIC=1; WITH_MCP=1; PROMPTED_OR_SKIPPED=1; fi
if [ "${SHAPA_WITH_SEMANTIC:-0}" = "1" ] || [ "${SHAPA_EMBEDDINGS:-0}" = "1" ]; then
  WITH_SEMANTIC=1; PROMPTED_OR_SKIPPED=1
fi
if [ "${SHAPA_WITH_MCP:-0}" = "1" ]; then WITH_MCP=1; PROMPTED_OR_SKIPPED=1; fi

# A flag/env var above already decided things - never prompt on top of that.
if [ "$PROMPTED_OR_SKIPPED" -eq 0 ]; then
  if [ -t 0 ] && [ -r /dev/tty ]; then
    printf 'shapa: install semantic search (local embeddings, extra download)? [y/N] ' >&2
    read -r reply < /dev/tty || reply=""
    case "$reply" in y|Y|yes|YES) WITH_SEMANTIC=1 ;; esac
    printf 'shapa: install MCP server support (for Codex/OpenCode/etc.)? [y/N] ' >&2
    read -r reply < /dev/tty || reply=""
    case "$reply" in y|Y|yes|YES) WITH_MCP=1 ;; esac
  else
    # No TTY (piped, e.g. `curl | sh`): never block on a read that would
    # just get EOF. Core-only is the honest default; tell the operator
    # exactly how to add the rest themselves.
    say "no TTY detected - installing the core (BM25-only) tool."
    say "add semantic search / MCP later with:"
    say "  pipx install --force 'shapa[semantic] @ git+${REPO}.git@${REF}'"
    say "  pipx install --force 'shapa[mcp] @ git+${REPO}.git@${REF}'"
    say "or re-run this script with --with-semantic / --with-mcp / --full."
  fi
fi

# Package spec: install from the git ref, folding in whatever extras were
# chosen above (comma-joined - pip/pipx read `pkg[a,b] @ url` as one extras
# list, not two separate installs).
EXTRAS=""
if [ "$WITH_SEMANTIC" -eq 1 ] && [ "$WITH_MCP" -eq 1 ]; then
  EXTRAS="semantic,mcp"
elif [ "$WITH_SEMANTIC" -eq 1 ]; then
  EXTRAS="semantic"
elif [ "$WITH_MCP" -eq 1 ]; then
  EXTRAS="mcp"
fi

SPEC="git+${REPO}.git@${REF}"
[ -n "$EXTRAS" ] && SPEC="shapa[${EXTRAS}] @ ${SPEC}"

# --- 1. install the tool ----------------------------------------------------
if have shapa; then
  say "already installed ($(command -v shapa)); reinstalling to ${REF}."
fi
if have pipx; then
  say "installing via pipx..."
  pipx install --force "$SPEC"
elif have uv; then
  say "installing via uv..."
  uv tool install --force "$SPEC"
else
  say "pipx/uv not found; installing via pip --user (consider pipx for isolation)."
  python3 -m pip install --user --upgrade "$SPEC"
fi

have shapa || die "install finished but 'shapa' is not on PATH. Add your user
  bin dir to PATH (pipx: 'pipx ensurepath') and re-run, or use SHAPA_NO_HOOKS=1."

# Every install/update ends by checking each known wiki against the newly
# installed format (shapa-backend-spec.md section 11).
upgrade_check() {
  say "checking every known wiki against this shapa's format:"
  if shapa upgrade --all --check; then
    say "every known wiki is current."
  else
    say "the wikis marked 'behind' above need the shapa-upgrade skill: ask your agent to run it."
  fi
}

# --- 2. wire every detected harness, create the default wiki -----------------
if [ "${SHAPA_NO_HOOKS:-0}" = "1" ]; then
  say "tool installed; skipping harness wiring (SHAPA_NO_HOOKS=1)."
  say "Wire later with: shapa connect --all"
  upgrade_check
  exit 0
fi

say "wiring the detected agent harnesses (shapa connect)..."
# Arguments are added only when set, keeping a path with spaces whole (set --
# is the POSIX-sh way to build an argv list without arrays).
set --
[ -n "${SHAPA_MEMORY:-}" ] && set -- --memory "$SHAPA_MEMORY"
[ "$MCP_WIRE" = "--no-mcp" ] && set -- "$@" --no-mcp
if [ -z "$HARNESS_ARG" ] || [ "$HARNESS_ARG" = "all" ]; then set -- "$@" --all; else set -- "$@" --harness "$HARNESS_ARG"; fi
[ -n "$PROMPT_ARG" ] && set -- "$@" --prompt-mode "$PROMPT_ARG"
shapa connect "$@" || say "shapa connect reported a problem (see above); the tool is installed, fix it and run: shapa connect --all"
upgrade_check

cat <<EOF

shapa is installed and wired.
  - Global memory (LLM rules) lives at the default wiki; browse it in Obsidian.
  - In any project:  cd <repo> && shapa init   (creates ./shapa, auto-resolved
    for every session run inside that repo).
  - Check or undo:   shapa connect --check   /   shapa connect --uninstall
EOF
