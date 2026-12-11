"""The guard core: payload normalisation per harness, decide(), the pack format, the hook's fail-closed paths.

Paths are synthetic (a tmp_path is the launch directory); no test reads or writes outside it.
"""

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from shapa.guard import engine, event as ev, hook, packs

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def launch_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def claude(tool, tool_input, cwd):
    return {"hook_event_name": "PreToolUse", "session_id": "s1", "cwd": str(cwd),
            "tool_name": tool, "tool_input": tool_input}


# --- normalisation ---------------------------------------------------------------------------

def test_claude_tools_map_to_kinds(tmp_path):
    cases = [
        ("Bash", {"command": "ls"}, "shell"),
        ("Write", {"file_path": str(tmp_path / "a.txt"), "content": "x"}, "write"),
        ("Edit", {"file_path": str(tmp_path / "a.txt")}, "write"),
        ("NotebookEdit", {"notebook_path": str(tmp_path / "a.ipynb")}, "write"),
        ("Read", {"file_path": str(tmp_path / "a.txt")}, "read"),
        ("Grep", {"pattern": "x", "path": str(tmp_path)}, "search"),
        ("Glob", {"pattern": "*.py"}, "search"),
        ("WebFetch", {"url": "https://example.com"}, "web"),
        ("mcp__srv__tool", {"anything": 1}, "mcp"),
        ("Task", {"prompt": "x"}, "other"),
    ]
    for tool, tool_input, kind in cases:
        got = ev.normalize("claude", claude(tool, tool_input, tmp_path))
        assert got.kind == kind, tool
        assert got.harness == "claude" and got.cwd == str(tmp_path)


def test_codex_shell_argv_list_is_rejoined_and_apply_patch_is_a_write(tmp_path):
    shell = ev.normalize("codex", claude("shell_command", {"command": ["ls", "-la", "a b"]}, tmp_path))
    assert shell.kind == "shell" and shell.command == "ls -la 'a b'"
    patch = "*** Begin Patch\n*** Add File: x.txt\n+hi\n*** End Patch"
    got = ev.normalize("codex", claude("apply_patch", {"command": patch}, tmp_path))
    assert got.kind == "write" and got.patch == patch


def test_gemini_tool_names(tmp_path):
    assert ev.normalize("gemini", claude("run_shell_command", {"command": "ls"}, tmp_path)).kind == "shell"
    write = ev.normalize("gemini", claude("write_file", {"file_path": "a.txt", "content": ""}, tmp_path))
    assert write.kind == "write" and write.paths == ("a.txt",)
    assert ev.normalize("gemini", claude("read_file", {"file_path": "a.txt"}, tmp_path)).kind == "read"
    assert ev.normalize("gemini", claude("web_fetch", {"prompt": "x"}, tmp_path)).kind == "web"
    assert ev.normalize("gemini", claude("mcp_srv_tool", {}, tmp_path)).kind == "mcp"


def test_opencode_shim_shape(tmp_path):
    shell = ev.normalize("opencode", {"tool": "bash", "args": {"command": "ls"}, "cwd": str(tmp_path)})
    assert shell.kind == "shell" and shell.command == "ls"
    write = ev.normalize("opencode", {"tool": "edit", "args": {"filePath": "a.txt"}, "cwd": str(tmp_path)})
    assert write.kind == "write" and write.paths == ("a.txt",)
    assert ev.normalize("opencode", {"tool": "webfetch", "args": {"url": "https://example.com"}}).kind == "web"


@pytest.mark.parametrize("payload", [
    [], "x", None, 5,
    {"tool_input": {"command": "ls"}},                      # no tool name
    {"tool_name": 7, "tool_input": {}},                     # tool name not text
    {"tool_name": "Bash", "tool_input": {}},                # shell without a command
    {"tool_name": "Bash", "tool_input": {"command": 5}},    # command of the wrong type
    {"tool_name": "Bash", "tool_input": {"command": ["ls", 3]}},
    {"tool_name": "Bash", "tool_input": ["ls"]},            # input of the wrong shape
    {"tool_name": "Write", "tool_input": {"content": "x"}},  # write without a path
    {"tool_name": "Write", "tool_input": {"file_path": ""}},
    {"tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": 5},
])
def test_unknown_shapes_are_malformed(payload):
    with pytest.raises(ev.Malformed):
        ev.normalize("claude", payload)


def test_an_unlisted_tool_handed_a_command_is_read_as_a_shell(tmp_path):
    got = ev.normalize("gemini", claude("Bash", {"command": "ls"}, tmp_path))
    assert got.kind == "shell" and got.command == "ls"
    assert ev.normalize("gemini", claude("Task", {"prompt": "x"}, tmp_path)).kind == "other"


def test_unknown_harness_is_malformed():
    with pytest.raises(ev.Malformed):
        ev.normalize("emacs", {"tool_name": "Bash", "tool_input": {"command": "ls"}})


def test_roots_are_the_launch_directory(tmp_path, monkeypatch):
    got = ev.normalize("claude", claude("Bash", {"command": "ls"}, tmp_path / "sub"))
    assert got.roots[0] == str(tmp_path / "sub")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    got = ev.normalize("claude", claude("Bash", {"command": "ls"}, tmp_path / "sub"))
    assert got.roots[0] == str(tmp_path)


# --- decide ----------------------------------------------------------------------------------

def decide(tool, tool_input, cwd, harness="claude", **kw):
    return engine.decide(ev.normalize(harness, claude(tool, tool_input, cwd)), **kw)


def test_write_inside_the_launch_directory_is_allowed_and_outside_is_denied(tmp_path):
    inside = decide("Write", {"file_path": str(tmp_path / "sub" / "a.txt")}, tmp_path)
    assert inside.verdict == ev.ALLOW
    outside = decide("Write", {"file_path": str(tmp_path.parent / "elsewhere.txt")}, tmp_path)
    assert outside.verdict == ev.DENY and "outside" in outside.reason and outside.rule


def test_dotdot_and_symlink_escapes_are_denied(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (tmp_path / "other").mkdir()
    (root / "link").symlink_to(tmp_path / "other", target_is_directory=True)
    assert decide("Write", {"file_path": "../other/x"}, root).verdict == ev.DENY
    assert decide("Write", {"file_path": "link/x"}, root).verdict == ev.DENY
    assert decide("Write", {"file_path": "new/x"}, root).verdict == ev.ALLOW


def test_unlisted_tools_and_reads_are_allowed(tmp_path):
    assert decide("Task", {"prompt": "x"}, tmp_path).verdict == ev.ALLOW
    assert decide("Read", {"file_path": str(tmp_path.parent / "x")}, tmp_path).verdict == ev.ALLOW


def test_codex_patch_headers_are_scope_checked(tmp_path):
    ok = "*** Begin Patch\n*** Add File: a/b.txt\n+x\n*** End Patch"
    assert decide("apply_patch", {"command": ok}, tmp_path, harness="codex").verdict == ev.ALLOW
    bad = "*** Begin Patch\n*** Update File: ../../x.txt\n@@\n-a\n+b\n*** End Patch"
    assert decide("apply_patch", {"command": bad}, tmp_path, harness="codex").verdict == ev.DENY
    empty = "*** Begin Patch\n*** End Patch"
    assert decide("apply_patch", {"command": empty}, tmp_path, harness="codex").verdict == ev.DENY
    odd = "*** Begin Patch\n*** Frobnicate File: x\n*** End Patch"
    assert decide("apply_patch", {"command": odd}, tmp_path, harness="codex").verdict == ev.DENY


def test_decide_never_raises_it_denies(tmp_path, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("analyzer bug")
    monkeypatch.setitem(engine.ANALYZERS, "write", boom)
    got = decide("Write", {"file_path": "a.txt"}, tmp_path)
    assert got.verdict == ev.DENY and "RuntimeError" in got.reason


def test_budget_exhaustion_denies_with_a_reason(tmp_path, monkeypatch):
    def slow(event, budget):
        while True:
            budget.check()
    monkeypatch.setitem(engine.ANALYZERS, "write", slow)
    started = time.monotonic()
    got = decide("Write", {"file_path": "a.txt"}, tmp_path, deadline_s=0.2)
    assert got.verdict == ev.DENY and "deadline" in got.reason
    assert time.monotonic() - started < 1.0


# --- the pack format -------------------------------------------------------------------------

def write_pack(dirpath, text, name="p.toml"):
    dirpath.mkdir(exist_ok=True)
    (dirpath / name).write_text(text, encoding="utf-8")
    return dirpath


GOOD = '''
[pack]
name = "t"
version = 1

[[rule]]
id = "t.web"
kind = ["web"]
decision = "ask"
reason = "web needs a look"
'''


def test_a_pack_rule_without_a_fact_matches_the_event_alone(tmp_path):
    d = write_pack(tmp_path / "packs", GOOD)
    got = decide("WebFetch", {"url": "https://example.com"}, tmp_path, packs=packs.load([d, packs.default_dir()]))
    assert (got.verdict, got.rule) == (ev.ASK, "t.web")
    assert decide("Read", {"file_path": "x"}, tmp_path, packs=packs.load([d, packs.default_dir()])).verdict == ev.ALLOW


def test_deny_beats_ask(tmp_path):
    text = GOOD + '''
[[rule]]
id = "t.deny"
kind = ["web"]
decision = "deny"
reason = "no web"
'''
    d = write_pack(tmp_path / "packs", text)
    got = decide("WebFetch", {"url": "https://example.com"}, tmp_path, packs=packs.load([d, packs.default_dir()]))
    assert (got.verdict, got.rule) == (ev.DENY, "t.deny")


@pytest.mark.parametrize("bad, why", [
    (GOOD.replace('decision = "ask"', 'decison = "ask"'), "unknown key"),
    (GOOD.replace('"ask"', '"allow"'), "decision"),
    (GOOD.replace('"ask"', '"maybe"'), "decision"),
    (GOOD.replace('reason = "web needs a look"', 'reason = ""'), "reason"),
    (GOOD.replace('kind = ["web"]', 'kind = ["wbe"]'), "kind"),
    (GOOD + '\n[[rule]]\nid = "t.web"\nkind = ["read"]\ndecision = "ask"\nreason = "again"\n', "duplicate"),
    (GOOD.replace('kind = ["web"]', 'fact = "no.such.fact"'), "fact"),
    (GOOD.replace('version = 1', 'version = 2'), "version"),
    (GOOD.replace('[pack]', '[packs]'), "pack"),
    ("this is = not toml [", "toml"),
])
def test_invalid_packs_are_refused(tmp_path, bad, why):
    d = write_pack(tmp_path / "packs", bad)
    with pytest.raises(packs.PackError) as err:
        packs.load([d, packs.default_dir()])
    assert why in str(err.value).lower()


def test_a_broken_default_pack_makes_decide_deny(tmp_path, monkeypatch):
    def broken():
        raise packs.PackError("p.toml: invalid")
    monkeypatch.setattr(packs, "load_default", broken)
    got = engine.decide(ev.normalize("claude", claude("Read", {"file_path": "x"}, tmp_path)))
    assert got.verdict == ev.DENY and "policy" in got.reason


def test_the_shipped_packs_load_and_have_unique_ids():
    loaded = packs.load_default()
    ids = [r.id for r in loaded.rules]
    assert ids and len(ids) == len(set(ids))
    assert all(r.decision in (ev.DENY, ev.ASK) for r in loaded.rules)


def test_a_reason_template_cannot_reach_attributes(tmp_path):
    rule = packs.Rule(id="t.x", decision=ev.DENY, reason="{path} {path.__class__} {nope}", kinds=("write",),
                      tools=(), fact="file.write", where={}, outside_roots=None, pack="t")
    text = packs.render_reason(rule, {"path": "/p"})
    assert text == "/p {path.__class__} {nope}"


# --- the hook ---------------------------------------------------------------------------------

def run_hook(harness, payload, **kw):
    raw = payload if isinstance(payload, (str, bytes)) else json.dumps(payload)
    return hook.run(harness, raw, **kw)


def test_allow_is_silent_on_every_harness(tmp_path):
    for harness in ("claude", "codex", "gemini", "opencode"):
        payload = ({"tool": "read", "args": {"filePath": "x"}, "cwd": str(tmp_path)} if harness == "opencode"
                   else claude("Read", {"file_path": "x"}, tmp_path))
        if harness == "gemini":
            payload["tool_name"] = "read_file"
        out = run_hook(harness, payload)
        assert (out.code, out.stdout, out.stderr) == (0, "", ""), harness


def test_deny_formats_per_harness(tmp_path):
    target = str(tmp_path.parent / "x.txt")
    for harness, payload in [
        ("claude", claude("Write", {"file_path": target}, tmp_path)),
        ("codex", claude("Write", {"file_path": target}, tmp_path)),
        ("gemini", claude("write_file", {"file_path": target}, tmp_path)),
    ]:
        out = run_hook(harness, payload)
        assert out.code == 2 and "outside" in out.stderr and out.stdout == "", harness
    out = run_hook("opencode", {"tool": "write", "args": {"filePath": target}, "cwd": str(tmp_path)})
    assert out.code == 2
    assert json.loads(out.stdout)["decision"] == "deny" and "outside" in json.loads(out.stdout)["reason"]


def ask_pack(tmp_path):
    return packs.load([write_pack(tmp_path / "packs", GOOD), packs.default_dir()])


def test_ask_is_json_for_claude_and_a_deny_where_the_harness_cannot_ask(tmp_path):
    payload = claude("WebFetch", {"url": "https://example.com"}, tmp_path)
    out = run_hook("claude", payload, packs=ask_pack(tmp_path))
    body = json.loads(out.stdout)["hookSpecificOutput"]
    assert out.code == 0 and body["permissionDecision"] == "ask" and body["hookEventName"] == "PreToolUse"
    for harness in ("codex", "gemini"):
        got = run_hook(harness, claude("web_search" if harness == "codex" else "web_fetch", {"url": "x"}, tmp_path),
                       packs=ask_pack(tmp_path))
        assert got.code == 2 and "web needs a look" in got.stderr, harness


@pytest.mark.parametrize("raw", [
    "", "not json", "{", b"\xff\xfe{}", "[]", "null", '{"tool_name": ""}',
    "[" * 100000, '{"a":' * 50000, "\x00",
])
def test_garbage_input_is_denied_on_every_harness(raw):
    for harness in ("claude", "codex", "gemini", "opencode"):
        out = run_hook(harness, raw)
        assert out.code == 2 and out.stderr, (harness, raw[:20])


def test_oversized_input_is_denied_without_parsing():
    big = '{"tool_name":"Bash","tool_input":{"command":"%s"}}' % ("a" * (hook.MAX_INPUT + 1))
    out = run_hook("claude", big)
    assert out.code == 2 and "too large" in out.stderr


def test_huge_commands_are_denied_not_allowed(tmp_path):
    out = run_hook("claude", claude("Bash", {"command": "echo " + "a" * (engine.MAX_COMMAND + 1)}, tmp_path))
    assert out.code == 2 and "too large" in out.stderr


def test_an_engine_crash_in_the_hook_is_a_deny(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "decide", lambda *a, **k: 1 / 0)
    out = run_hook("claude", claude("Read", {"file_path": "x"}, tmp_path))
    assert out.code == 2 and "ZeroDivisionError" in out.stderr


def test_the_alarm_stops_code_that_never_checks_the_budget(tmp_path, monkeypatch):
    def stuck(event, budget):
        while True:
            pass
    monkeypatch.setitem(engine.ANALYZERS, "write", stuck)
    started = time.monotonic()
    out = run_hook("claude", claude("Write", {"file_path": "a"}, tmp_path), deadline_s=0.3)
    assert out.code == 2 and "deadline" in out.stderr
    assert time.monotonic() - started < 1.5


def test_the_alarm_stops_a_slow_regex(tmp_path, monkeypatch):
    import re
    evil = re.compile(r"(a+)+$")

    def slow(event, budget):
        evil.match("a" * 60 + "!")
        return []
    monkeypatch.setitem(engine.ANALYZERS, "write", slow)
    started = time.monotonic()
    out = run_hook("codex", claude("Write", {"file_path": "a"}, tmp_path), deadline_s=0.3)
    assert out.code == 2 and "deadline" in out.stderr
    assert time.monotonic() - started < 1.5


# --- the command ------------------------------------------------------------------------------

def cli(args, stdin, cwd):
    home = Path(str(cwd) + "-home")  # a launch directory that is, or is above, the home directory is no write scope
    home.mkdir(exist_ok=True)
    return subprocess.run([sys.executable, "-m", "shapa", *args], input=stdin, capture_output=True, text=True,
                          cwd=cwd, timeout=20, env={"PATH": "/usr/bin:/bin", "HOME": str(home), "PYTHONPATH": str(REPO)})


def test_cli_denies_and_allows_through_the_real_command(tmp_path):
    bad = json.dumps(claude("Write", {"file_path": str(tmp_path.parent / "x")}, tmp_path))
    got = cli(["hook", "pretool", "--harness", "claude"], bad, tmp_path)
    assert got.returncode == 2 and "outside" in got.stderr
    good = json.dumps(claude("Write", {"file_path": "x"}, tmp_path))
    got = cli(["hook", "pretool", "--harness", "claude"], good, tmp_path)
    assert (got.returncode, got.stdout, got.stderr) == (0, "", "")


def test_cli_without_a_known_harness_denies(tmp_path):
    for args in (["hook", "pretool"], ["hook", "pretool", "--harness", "emacs"], ["hook"], ["hook", "posttool"],
                 ["hook", "pretool", "--harness"]):
        got = cli(args, "{}", tmp_path)
        assert got.returncode == 2 and got.stderr, args


def test_decide_latency_is_far_under_the_deadline(tmp_path):
    payload = claude("Write", {"file_path": "x"}, tmp_path)
    run_hook("claude", payload)  # warm the imports
    samples = []
    for _ in range(20):
        started = time.perf_counter()
        run_hook("claude", payload)
        samples.append(time.perf_counter() - started)
    assert max(samples) < 0.5
    began = time.perf_counter()
    got = cli(["hook", "pretool", "--harness", "claude"], json.dumps(payload), tmp_path)
    assert got.returncode == 0 and time.perf_counter() - began < 2.5
