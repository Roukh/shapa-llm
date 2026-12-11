#!/usr/bin/env bash
#
# `shapa connect` timing and idempotence on a machine that has never seen it (J235).
#
#   bash tests/connect/timing.sh                # a throwaway HOME on this machine
#   CONNECT_IMAGE=python:3.12-slim bash tests/connect/timing.sh --container
#                                               # the same, inside a fresh container (docker or podman, image already pulled)
#
# It exits 1 when `shapa connect --all` takes longer than $CONNECT_LIMIT_S (default 60), when connect fails, when
# `--check` is not clean after it, when a second run changes anything (a file, or a report line that is not
# "unchanged"), or when `--uninstall` leaves the HOME different from what it was by one byte, one link or one folder
# (lock files aside). Every folder the harnesses and shapa write is under the throwaway HOME, the PATH holds stub
# binaries for every harness, and nothing outside the throwaway directory is touched.
#
# The HOME is seeded with what an operator already has: settings with their own keys and hooks (a doubled shapa hook and
# a prune hook among them), a Codex config with a server of their own, an OpenCode config with permissions, a gitconfig,
# a skill library and a response style. Without that, a byte-identical uninstall would prove little.

set -u

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
LIMIT="${CONNECT_LIMIT_S:-60}"

if [ "${1:-}" = "--container" ]; then
  runtime="$(command -v docker || command -v podman || true)"
  [ -n "$runtime" ] || { echo "timing: no container runtime (docker or podman) on this machine" >&2; exit 2; }
  [ -n "${CONNECT_IMAGE:-}" ] || { echo "timing: set CONNECT_IMAGE to an image with python3 (3.11 or newer), git and bash" >&2; exit 2; }
  exec "$runtime" run --rm -v "$REPO:/src:ro" -e CONNECT_LIMIT_S="$LIMIT" -e CONNECT_IN_CONTAINER=1 \
    "$CONNECT_IMAGE" bash /src/tests/connect/timing.sh
fi

PY="${PYTHON:-}"
if [ -z "$PY" ]; then
  if [ -x "$REPO/.venv/bin/python" ]; then PY="$REPO/.venv/bin/python"; else PY="$(command -v python3)"; fi
fi
[ -n "$PY" ] || { echo "timing: no python3" >&2; exit 2; }

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
H="$WORK/home"
BIN="$WORK/bin"
mkdir -p "$H" "$BIN"

fail() { echo "FAIL: $*" >&2; FAILED=1; }
FAILED=0

# --- a PATH of stubs --------------------------------------------------------------------------------------------
cat > "$BIN/shapa" <<EOF
#!/bin/sh
PYTHONPATH="$REPO\${PYTHONPATH:+:\$PYTHONPATH}" exec "$PY" -m shapa "\$@"
EOF
cat > "$BIN/claude" <<EOF
#!/bin/sh
reg="$WORK/claude-mcp.reg"
case "\$2" in
  get) grep -q "^\$3 " "\$reg" 2>/dev/null && { grep "^\$3 " "\$reg"; exit 0; }; exit 1 ;;
  add-json) echo "\$3 \$4" >> "\$reg" ;;
  remove) grep -v "^\$3 " "\$reg" > "\$reg.tmp" 2>/dev/null; mv "\$reg.tmp" "\$reg" ;;
esac
EOF
for name in codex opencode gemini cursor-agent qwen copilot droid; do printf '#!/bin/sh\nexit 0\n' > "$BIN/$name"; done
chmod +x "$BIN"/*
SYSTEM_PATH="/usr/bin:/bin"

export HOME="$H" SHAPA_HOME="$H/.shapa" SHAPA_MEMORY="$H/.shapa/memory" SHAPA_SKILLS_DIR="$H/.shapa/skills"
export CLAUDE_CONFIG_DIR="$H/.claude" CODEX_HOME="$H/.codex" XDG_CONFIG_HOME="$H/.config"
export SHAPA_REGISTRY="$WORK/registry.json" PATH="$BIN:$SYSTEM_PATH" LC_ALL=C.UTF-8 GIT_CONFIG_NOSYSTEM=1
unset GIT_CONFIG_GLOBAL CLAUDECODE CLAUDE_CODE_ENTRYPOINT CLAUDE_CODE_SESSION_ID CLAUDE_CODE_SSE_PORT CLAUDE_PID AI_AGENT \
  CODEX_SANDBOX CODEX_SANDBOX_NETWORK_DISABLED CODEX_THREAD_ID OPENCODE GEMINI_CLI CURSOR_AGENT   # connect does not run in an agent session

# --- what the operator already has ----------------------------------------------------------------------------------
mkdir -p "$H/.claude" "$H/.codex" "$H/.config/opencode" "$H/.gemini" "$H/.shapa/memory" "$H/.shapa/skills/dev/alpha" "$H/.qwen"
printf '# marker\n' > "$H/.shapa/memory/AGENTS.md"
printf 'Answer in short plain sentences.\n' > "$H/.shapa/memory/response-style.md"
printf -- '---\nname: alpha\ndescription: does alpha\n---\nbody\n' > "$H/.shapa/skills/dev/alpha/SKILL.md"
cat > "$H/.claude/settings.json" <<'JSON'
{"model":"opus",  "env": {"CLAUDE_CODE_SUBAGENT_MODEL": "sonnet"},
 "permissions": {"deny": ["Bash(cat ~/.aws/*)"]},
 "hooks": {"SessionStart": [{"matcher": "", "hooks": [{"type": "command", "command": "~/bin/agent-state.sh session"},
                                                    {"type": "command", "command": "shapa bootstrap"},
                                                    {"type": "command", "command": "shapa bootstrap"}]}],
           "Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "shapa maintain --prune"}]}]}}
JSON
printf '# my notes\nbe kind\n' > "$H/.claude/CLAUDE.md"
printf 'model = "gpt"\n\n[mcp_servers.other]\ncommand = "x"\n' > "$H/.codex/config.toml"
printf 'codex notes' > "$H/.codex/AGENTS.md"
printf '{"theme":"dark","permission":{"edit":{"*":"ask"}}}' > "$H/.config/opencode/opencode.json"
printf '{"theme":"light","mcpServers":{"mine":{"command":"m"}}}' > "$H/.gemini/settings.json"
printf 'gemini notes\n' > "$H/.gemini/GEMINI.md"
printf '{"theme":"x"}' > "$H/.qwen/settings.json"
printf '[user]\n\tname = A B\n' > "$H/.gitconfig"

snap() {
  (cd "$H" && {
    find . -type f ! -name '*.lock' -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum
    find . -type l -printf 'L %p -> %l\n' | LC_ALL=C sort
    find . -type d | LC_ALL=C sort | sed 's/^/D /'
  })
}

now() { date +%s.%N; }
elapsed() { awk -v a="$1" -v b="$2" 'BEGIN { printf "%.2f", b - a }'; }

BEFORE="$WORK/before.snap"
snap > "$BEFORE"

# --- 1. connect, timed -----------------------------------------------------------------------------------------
t0="$(now)"
shapa connect --all --relocate-gitconfig > "$WORK/run1.txt" 2>&1
code=$?
t1="$(now)"
secs="$(elapsed "$t0" "$t1")"
echo "connect --all: ${secs} s (limit ${LIMIT} s), exit ${code}$([ -n "${CONNECT_IN_CONTAINER:-}" ] && echo ', in a container' || echo ', in a throwaway HOME')"
[ "$code" -eq 0 ] || { fail "connect exited $code"; sed 's/^/  /' "$WORK/run1.txt" >&2; }
awk -v s="$secs" -v l="$LIMIT" 'BEGIN { exit !(s > l) }' && fail "connect took ${secs} s, over the ${LIMIT} s limit"
grep -q '^claude-code: wired' "$WORK/run1.txt" || fail "claude-code was not wired"
snap > "$WORK/after1.snap"

# --- 2. --check is clean ---------------------------------------------------------------------------------------
if ! shapa connect --all --relocate-gitconfig --check > "$WORK/check.txt" 2>&1; then
  fail "--check found a difference right after connect"; sed 's/^/  /' "$WORK/check.txt" >&2
fi

# --- 3. a second run changes nothing -----------------------------------------------------------------------------
shapa connect --all --relocate-gitconfig > "$WORK/run2.txt" 2>&1 || fail "the second run failed"
snap > "$WORK/after2.snap"
if ! diff -u "$WORK/after1.snap" "$WORK/after2.snap" > "$WORK/second.diff"; then fail "the second run changed files"; sed 's/^/  /' "$WORK/second.diff" >&2; fi
if grep -E '^[a-z-]+: (wired|removed|REFUSED)' "$WORK/run2.txt" >&2; then fail "the second run reported a change"; fi

# --- 4. --uninstall puts every byte back --------------------------------------------------------------------------------
shapa connect --all --uninstall > "$WORK/uninstall.txt" 2>&1 || { fail "--uninstall exited non-zero"; sed 's/^/  /' "$WORK/uninstall.txt" >&2; }
snap > "$WORK/after3.snap"
if ! diff -u "$BEFORE" "$WORK/after3.snap" > "$WORK/third.diff"; then
  fail "--uninstall did not restore the HOME byte for byte"; sed 's/^/  /' "$WORK/third.diff" >&2
fi

if [ "$FAILED" -eq 0 ]; then
  echo "OK: connect ${secs} s, --check clean, second run no diff, --uninstall byte-identical"
  exit 0
fi
exit 1
