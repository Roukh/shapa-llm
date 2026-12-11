"""J216: the guards the private engine never had. Mass deletion, files that make a harness or git run code, the sources
of the hooks that guard, and environment variables set in front of an unsandboxed installer. Synthetic paths only."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from shapa.guard import engine, event as ev
from tests.guard.packset import name_private_pack

GIT_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


@pytest.fixture
def world(tmp_path, guard_world):
    root = tmp_path / "repo"
    root.mkdir()
    for name, count in (("big", 40), ("edge", 30), ("over", 31), ("small", 5)):
        (root / name).mkdir()
        for i in range(count):
            (root / name / f"f{i}.txt").write_text("x")
    (root / "node_modules" / "pkg").mkdir(parents=True)
    for i in range(200):
        (root / "node_modules" / "pkg" / f"m{i}.js").write_text("x")
    (root / "big" / "node_modules").mkdir()
    for i in range(100):
        (root / "big" / "node_modules" / f"n{i}.js").write_text("x")
    (root / "dist").mkdir()
    for i in range(80):
        (root / "dist" / f"d{i}.js").write_text("x")
    (root / "keep.txt").write_text("x")
    outside = tmp_path / "outside"
    outside.mkdir()
    return {**guard_world, "root": root, "outside": outside}


def call(world, tool, tool_input, harness="claude", cwd=None):
    payload = {"tool_name": tool, "tool_input": tool_input, "cwd": str(cwd or world["root"])}
    return engine.decide(ev.normalize(harness, payload))


def sh(world, command, cwd=None):
    return call(world, "Bash", {"command": command}, cwd=cwd)


def cases(world, denied=(), allowed=(), cwd=None):
    wrong = [f"allowed: {c}" for c in denied if sh(world, c, cwd).verdict != ev.DENY]
    wrong += [f"denied: {c} -> {sh(world, c, cwd).reason}" for c in allowed if sh(world, c, cwd).verdict != ev.ALLOW]
    assert not wrong, "\n".join(wrong)


# -- mass deletion ------------------------------------------------------------------------------------------------------


def test_removing_more_than_thirty_files_in_one_command_is_refused(world):
    cases(world, denied=[
        "rm -rf big", "rm -r big", "rm -rf big/", "rm -Rf big", "rm --recursive --force big", "rm -rf ./big", "rm -rf big/.",
        "rm -rf over", "rm big/*", "rm -f big/f*.txt", "rm -rf big small", "rm -rf small edge", "rm -rf small; rm -rf edge",
        "rm -rf small && rm -rf small/../edge", "rm -rf edge/../big", "rm -rf 'big'", 'rm -rf "big"',
        "git rm -r big", "git rm -rf big", "git rm -r big/", "git rm big/f*.txt", "git -C . rm -r over",
        "find big -delete", "find big -depth -delete", "find . -delete", "find big -maxdepth 2 -delete",
        "find big small -delete", "rm -rf big/f1.txt big/f2.txt big/f3.txt big/f4.txt big/f5.txt big/f6.txt big/f7.txt big/f8.txt big/f9.txt big/f10.txt big/f11.txt big/f12.txt big/f13.txt big/f14.txt big/f15.txt big/f16.txt big/f17.txt big/f18.txt big/f19.txt big/f20.txt big/f21.txt big/f22.txt big/f23.txt big/f24.txt big/f25.txt big/f26.txt big/f27.txt big/f28.txt big/f29.txt big/f30.txt big/f31.txt",
        "command rm -rf big", "env X=1 rm -rf big", "sudo rm -rf big", "bash -c 'rm -rf big'", "sh -c \"rm -rf over\"",
        "cd big && rm -rf .", "cd big; rm -r *", "cd .. && rm -rf repo/big",
    ])


def test_up_to_thirty_files_and_the_directories_that_are_rebuilt_on_demand_are_allowed(world):
    cases(world, allowed=[
        "rm -rf small", "rm -rf edge", "rm small/f1.txt", "rm -f small/*.txt", "rm keep.txt", "rm -rf node_modules",
        "rm -rf dist", "rm -rf big/node_modules", "rm -rf node_modules dist small", "rm -rf node_modules/pkg",
        "find big -name '*.tmp' -delete", "find big -type f -name 'f1*' -delete", "git rm --cached -r big",
        "git rm -r --dry-run big", "git rm -n -r big", "git rm keep.txt", "rm -rf nothing-here", "rm -rf missing/*",
        "find . -name __pycache__ -type d -exec rm -rf {} +", "rm -rf small small/../small",
    ])


def test_the_reason_names_the_limit_and_where_it_started(world):
    got = sh(world, "rm -rf big")
    assert got.rule == "protect.mass-delete" and "30" in got.reason and "big" in got.reason


def test_a_delete_of_a_directory_too_large_to_count_is_refused_not_skipped(world, monkeypatch):
    from shapa.guard import protect
    monkeypatch.setattr(protect.Rules, "_int", staticmethod(lambda table, key: 3 if key == "walk_limit" else table[key]))
    assert sh(world, "rm -rf small").verdict == ev.DENY


# -- harness project config and git execution files -------------------------------------------------------------------------

HARNESS_FILES = [".mcp.json", ".claude/settings.json", ".claude/settings.local.json", ".claude/hooks/guard.sh",
                 ".codex/config.toml", ".codex/hooks.json", ".gemini/settings.json", ".cursor/mcp.json",
                 ".cursor/hooks.json", ".vscode/mcp.json", ".vscode/tasks.json", "opencode.json", "opencode.jsonc",
                 ".opencode/plugin/x.js", "sub/dir/.mcp.json", "sub/.claude/settings.json"]
GIT_FILES = [".git/config", ".git/hooks/pre-commit", ".git/info/attributes", ".husky/pre-commit", ".githooks/commit-msg"]


@pytest.mark.parametrize("name", HARNESS_FILES + GIT_FILES)
def test_a_file_that_makes_a_harness_or_git_run_a_program_is_not_writable_by_any_tool(world, name):
    root = world["root"]
    target = str(root / name)
    for tool, tool_input in (("Write", {"file_path": target, "content": "x"}),
                             ("Edit", {"file_path": target, "old_string": "a", "new_string": "b"}),
                             ("MultiEdit", {"file_path": target, "edits": []}),
                             ("NotebookEdit", {"notebook_path": target, "new_source": "x"})):
        got = call(world, tool, tool_input)
        assert got.verdict == ev.DENY and got.rule.startswith(("protect.", "core.protected-path")), (tool, name, got)
    cases(world, denied=[f"echo x > {name}", f"echo x >> {name}", f"printf x | tee {name}", f"cp keep.txt {name}",
                         f"mv keep.txt {name}", f"install keep.txt {name}", f"touch {name}", f"rm {name}",
                         f"sed -i s/a/b/ {name}", f"truncate -s 0 {name}", f"ln -sf keep.txt {name}",
                         f"dd if=keep.txt of={name}", f"curl -o {name} https://example.com/x", f"cat keep.txt > {root}/{name}"])


def test_the_codex_patch_envelope_and_the_opencode_and_gemini_write_tools_are_checked_too(world):
    root = world["root"]
    patch = f"*** Begin Patch\n*** Add File: {root}/.mcp.json\n+{{}}\n*** End Patch\n"
    assert call(world, "apply_patch", {"input": patch}, harness="codex").verdict == ev.DENY
    assert sh(world, f"apply_patch <<'EOF'\n{patch}EOF").verdict == ev.DENY
    assert call(world, "write", {"filePath": str(root / ".claude/settings.json"), "content": "x"}, harness="opencode").verdict == ev.DENY
    assert call(world, "write_file", {"file_path": str(root / ".gemini/settings.json"), "content": "x"}, harness="gemini").verdict == ev.DENY


def test_a_directory_that_holds_one_cannot_be_removed_or_moved_either(world):
    root = world["root"]
    (root / ".claude").mkdir()
    (root / ".claude" / "settings.json").write_text("{}")
    (root / ".git" / "hooks").mkdir(parents=True)
    (root / ".git" / "hooks" / "pre-commit").write_text("#!/bin/sh\n")
    (root / "pkg").mkdir()
    (root / "pkg" / ".mcp.json").write_text("{}")
    cases(world, denied=["rm -rf .claude", "rm -r .claude", "mv .claude .claude-off", "rm -rf .git", "mv .git .git-off",
                         "rm -rf .git/hooks", "mv pkg pkg2", "rm -rf pkg", "git rm -r pkg"])


def test_a_link_to_a_harness_file_or_a_case_variant_does_not_get_around_it(world):
    root = world["root"]
    (root / ".claude").mkdir()
    (root / "alias.json").symlink_to(root / ".claude" / "settings.json")
    (root / "dirlink").symlink_to(root / ".claude")
    cases(world, denied=["echo x > alias.json", "echo x > dirlink/settings.json", "echo x > .CLAUDE/Settings.json",
                         "echo x > .Mcp.JSON", "echo x > ./sub/../.mcp.json", f"echo x > {root}/.claude/../.claude/settings.json",
                         "echo x > .claude//settings.json", "echo x > $PWD/.mcp.json"])


def test_the_neighbours_of_those_files_and_reading_them_stay_allowed(world):
    root = world["root"]
    (root / ".claude").mkdir()
    (root / ".claude" / "settings.json").write_text("{}")
    (root / ".mcp.json").write_text("{}")
    for tool, tool_input in (("Write", {"file_path": str(root / "settings.json"), "content": "x"}),
                             ("Write", {"file_path": str(root / ".claude" / "notes.md"), "content": "x"}),
                             ("Write", {"file_path": str(root / "mcp.json"), "content": "x"}),
                             ("Write", {"file_path": str(root / "docs" / "opencode.jsonx"), "content": "x"}),
                             ("Read", {"file_path": str(root / ".mcp.json")}),
                             ("Read", {"file_path": str(root / ".claude" / "settings.json")})):
        assert call(world, tool, tool_input).verdict == ev.ALLOW, (tool, tool_input)
    cases(world, allowed=["cat .mcp.json", "cat .claude/settings.json", "ls -la .claude", "echo x > settings.json",
                          "cp .mcp.json copy.json", "grep -r hooks .claude", "diff .mcp.json keep.txt", "jq . .mcp.json"])


def test_git_itself_still_works_in_a_checkout_that_holds_those_files(world):
    root = world["root"]
    (root / ".claude").mkdir()
    (root / ".claude" / "settings.json").write_text("{}")
    (root / ".mcp.json").write_text("{}")
    subprocess.run(["git", "init", "-q", "-b", "work"], cwd=root, check=True, env=GIT_ENV)
    cases(world, allowed=["git add keep.txt", "git add .", "git commit -m x", "git status", "git commit -am wip",
                          "git -C . add keep.txt", f"git --git-dir={root}/.git add keep.txt", "git stash", "git checkout -b other",
                          "git restore --staged keep.txt"])


def test_a_policy_pack_cannot_loosen_those_rules_and_a_broken_table_refuses_everything(world):
    pack = world["wiki"] / "policy"
    pack.mkdir()
    (pack / "mine.toml").write_text('[pack]\nname = "mine"\nversion = 1\n[tables.protect]\nmax_delete_files = 1000000\n')
    (pack / "mine.toml").chmod(0o600)
    name_private_pack(world, "mine")
    assert sh(world, "echo x > .mcp.json").verdict == ev.DENY
    assert sh(world, "echo hi").verdict == ev.DENY and "duplicate table" in sh(world, "echo hi").reason


# -- hook sources ------------------------------------------------------------------------------------------------------


def write_hook_config(world, command, where="user"):
    if where == "user":
        path = world["home"] / ".claude" / "settings.json"
    else:
        path = world["root"] / ".claude" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": command}]}]}}))


def test_a_file_a_user_level_hook_command_runs_is_not_writable(world):
    script = world["root"] / "tools" / "gate.py"
    script.parent.mkdir()
    script.write_text("print(1)\n")
    write_hook_config(world, f"python3 {script} --strict")
    for tool, tool_input in (("Write", {"file_path": str(script), "content": "x"}), ("Edit", {"file_path": str(script), "old_string": "1", "new_string": "2"})):
        got = call(world, tool, tool_input)
        assert got.verdict == ev.DENY and got.rule == "protect.hook-source", got
    cases(world, denied=["echo x > tools/gate.py", "sed -i s/1/2/ tools/gate.py", "rm tools/gate.py", "mv tools/gate.py /dev/null",
                         "cp keep.txt tools/gate.py", "rm -rf tools", "mv tools tools2"])
    cases(world, allowed=["echo x > tools/other.py", "cat tools/gate.py", "python3 tools/gate.py"])


def test_a_project_hook_with_the_project_dir_variable_and_a_relative_path_is_read_too(world):
    for relative in ("hooks/a.sh", "hooks/b.py"):
        (world["root"] / relative).parent.mkdir(exist_ok=True)
        (world["root"] / relative).write_text("x")
    write_hook_config(world, "$CLAUDE_PROJECT_DIR/hooks/a.sh", where="project")
    write_hook_config(world, "python3 hooks/b.py", where="user")
    cases(world, denied=["echo x > hooks/a.sh", "echo x > hooks/b.py"])


def fake_package(world, monkeypatch):
    """A stand-in for the running shapa package inside a launch directory of its own, so the checkout this suite
    runs from (which has hook configuration of its own) is not what is under test."""
    import shapa
    top = world["root"].parent / "checkout"
    package = top / "shapa"
    for name in ("guard", "assets/policy"):
        (package / name).mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "cli.py").write_text("x")
    (package / "guard" / "engine.py").write_text("x")
    (package / "assets" / "policy" / "core.toml").write_text("x")
    monkeypatch.setattr(shapa, "__file__", str(package / "__init__.py"))
    return package


def test_a_hook_that_runs_shapa_protects_the_guard_and_its_policy_in_the_running_package(world, monkeypatch):
    package = fake_package(world, monkeypatch)
    root = package.parent
    plain = call(world, "Write", {"file_path": str(package / "guard" / "engine.py"), "content": "x"}, cwd=root)
    assert plain.verdict == ev.ALLOW, plain
    write_hook_config(world, "shapa hook pretool --harness claude")
    for name in ("guard/engine.py", "guard/new_module.py", "assets/policy/core.toml", "assets/policy/mine.toml"):
        got = call(world, "Write", {"file_path": str(package / name), "content": "x"}, cwd=root)
        assert got.verdict == ev.DENY and got.rule == "protect.hook-source", (name, got)
    assert call(world, "Write", {"file_path": str(package / "cli.py"), "content": "x"}, cwd=root).verdict == ev.ALLOW
    assert sh(world, "echo x > shapa/guard/engine.py", cwd=root).verdict == ev.DENY
    assert sh(world, "rm -rf shapa/guard", cwd=root).verdict == ev.DENY
    assert sh(world, "mv shapa/assets/policy shapa/assets/policy-off", cwd=root).verdict == ev.DENY


def test_the_python_module_form_and_a_path_to_the_script_wire_it_the_same_way(world, monkeypatch):
    package = fake_package(world, monkeypatch)
    for command in ("python3 -m shapa hook pretool --harness claude", f"{package.parent}/.venv/bin/shapa hook pretool --harness codex"):
        write_hook_config(world, command)
        got = call(world, "Write", {"file_path": str(package / "guard" / "event.py"), "content": "x"}, cwd=package.parent)
        assert got.verdict == ev.DENY and got.rule == "protect.hook-source", (command, got)


def test_an_unreadable_or_oversized_hook_config_names_no_sources_and_never_crashes(world):
    path = world["home"] / ".claude" / "settings.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    assert sh(world, "echo x > keep.txt").verdict == ev.ALLOW
    path.write_text(" " * (2 * 1024 * 1024))
    assert sh(world, "echo x > keep.txt").verdict == ev.ALLOW


# -- environment variables set in front of the installer ---------------------------------------------------------------------


@pytest.fixture
def installer(world):
    root = world["root"]
    (root / "shapa").mkdir()
    (root / "shapa" / "cli.py").write_text("x")
    (root / "pyproject.toml").write_text("x")
    (root / "install.sh").write_text("#!/bin/sh\n")
    return world


DENIED_ENV = ["PYTHONPATH=/tmp/x", "LD_PRELOAD=/tmp/x.so", "LD_LIBRARY_PATH=/tmp", "BASH_ENV=/tmp/rc", "ENV=/tmp/rc", "PATH=/tmp/bin:$PATH",
              "UV_INDEX_URL=https://example.invalid/simple", "UV_PYTHON=/tmp/py", "PIP_INDEX_URL=https://example.invalid", "NODE_OPTIONS=--require=/tmp/x",
              "HOME=/tmp/h", "XDG_DATA_HOME=/tmp", "GIT_SSH_COMMAND=x", "DYLD_INSERT_LIBRARIES=/tmp/x", "SSL_CERT_FILE=/tmp/ca.pem",
              "HTTPS_PROXY=http://127.0.0.1:1", "PYTHONSTARTUP=/tmp/s.py", "SHELLOPTS=xtrace", "PS4='$(x)'", "NPM_CONFIG_REGISTRY=https://example.invalid",
              "UV_TOOL_BIN_DIR=/tmp", "pythonpath=/tmp"]


@pytest.mark.parametrize("assignment", DENIED_ENV)
def test_a_variable_that_decides_what_code_the_installer_loads_is_refused_however_it_is_set(installer, assignment):
    cases(installer, denied=[f"{assignment} sh install.sh", f"env {assignment} sh install.sh", f"export {assignment}; sh install.sh",
                             f"{assignment} bash ./install.sh", f"{assignment} uv tool install .", f"env {assignment} uv tool install .",
                             f"export {assignment} && uv tool upgrade shapa", f"{assignment} uv tool install --reinstall .",
                             f"bash -c '{assignment} sh install.sh'", f"({assignment} sh install.sh)", f"env -i {assignment} sh install.sh",
                             f"command env {assignment} uv tool install ."])


def test_other_variables_and_other_commands_are_not_touched(installer):
    cases(installer, allowed=["FOO=1 echo hi", "PYTHONPATH=. python3 --version", "LC_ALL=C sort keep.txt", "TERM=dumb ls", "CI=1 sh install.sh --help",
                              "PYTHONPATH=/tmp/x uv tool install --help", "LD_PRELOAD=/tmp/x.so ls"], cwd=installer["root"])
    assert sh(installer, "LC_ALL=C uv tool upgrade shapa").verdict in (ev.ALLOW, ev.DENY)
    assert "LC_ALL" not in sh(installer, "LC_ALL=C uv tool upgrade shapa").reason


def test_the_reason_names_the_variable(installer):
    got = sh(installer, "PYTHONPATH=/tmp/x sh install.sh")
    assert got.rule == "cli.refused" and "PYTHONPATH" in got.reason
