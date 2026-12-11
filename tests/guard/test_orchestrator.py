"""The orchestrator rule (F46, J313): while a subagent of the session runs, the main session may not write a code file.
The main session is told from a subagent by the hook payload's ``agent_id`` (shapa/guard/orchestrator.py)."""

import json

import pytest

from shapa import policypacks
from shapa.gates import agents
from shapa.guard import hook

SESSION = "sess-0002-bbbb"


@pytest.fixture
def repo(tmp_path, monkeypatch, guard_world):
    monkeypatch.setenv("SHAPA_HOME", str(tmp_path / "shapa-home"))
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "docs").mkdir()
    return root


def call(root, tool, tool_input, harness="claude", **extra):
    payload = {"tool_name": tool, "tool_input": tool_input, "cwd": str(root), "session_id": SESSION, **extra}
    out = hook.run(harness, json.dumps(payload))
    return out.code, out.stderr


def write(root, rel, **extra):
    return call(root, "Write", {"file_path": str(root / rel), "content": "x"}, **extra)


def test_the_main_session_cannot_write_code_while_a_subagent_runs_and_the_reason_says_what_to_do(repo):
    agents.start(SESSION, "agent-a")
    code, why = write(repo, "src/app.py")
    assert code == 2 and "main session" in why and "src/app.py" in why and "service: NAME" in why and "1 subagent" in why
    assert write(repo, "src/app.py", agent_id="agent-a")[0] == 0                   # the subagent's own call is never judged here


def test_it_holds_nothing_back_before_a_subagent_starts_and_after_the_last_one_ends(repo):
    assert write(repo, "src/app.py")[0] == 0
    agents.start(SESSION, "agent-a")
    assert write(repo, "src/app.py")[0] == 2
    agents.end(SESSION, "agent-a")
    assert write(repo, "src/app.py")[0] == 0


def test_another_sessions_subagent_does_not_count(repo):
    agents.start("sess-other-cccc", "agent-z")
    assert write(repo, "src/app.py")[0] == 0


def test_planning_files_stay_allowed(repo):
    agents.start(SESSION, "agent-a")
    for rel in ("README.md", "docs/plan.md", "docs/arch.txt", "PLAN.json", ".shapa/note.md", "TODO"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        assert write(repo, rel)[0] == 0, rel


def test_a_shell_write_of_code_is_the_same_write_and_shapa_and_read_only_git_are_not_writes(repo):
    agents.start(SESSION, "agent-a")
    assert call(repo, "Bash", {"command": "echo x > src/app.py"})[0] == 2
    assert call(repo, "Bash", {"command": "sed -i s/a/b/ src/app.py"})[0] == 2
    assert call(repo, "Bash", {"command": "echo x > docs/plan.md"})[0] == 0
    for ok in ("git status", "git diff --stat", "git log --oneline -3", "shapa ledger list", "ls src", "cat src/app.py"):
        assert call(repo, "Bash", {"command": ok})[0] == 0, ok


def test_only_claude_sends_the_field_so_no_other_harness_is_judged(repo):
    agents.start(SESSION, "agent-a")
    assert call(repo, "write", {"filePath": str(repo / "src/app.py"), "content": "x"}, harness="opencode")[0] == 0


def test_the_policy_can_relax_the_rule_to_ask_or_off(repo, guard_world):
    agents.start(SESSION, "agent-a")
    guard_world["policy"].write_text('[guard.severity]\n"orchestrator.code-edit" = "off"\n', encoding="utf-8")
    assert write(repo, "src/app.py")[0] == 0
    guard_world["policy"].write_text('[guard.severity]\n"orchestrator.code-edit" = "ask"\n', encoding="utf-8")
    code, _ = write(repo, "src/app.py")
    assert code == 0                                                               # Claude Code asks: exit 0 with an ask decision on stdout


def test_a_register_that_cannot_be_read_never_locks_the_session_out(repo, monkeypatch):
    agents.start(SESSION, "agent-a")
    monkeypatch.setattr(agents.state, "transact", lambda *a, **k: (False, None))
    assert write(repo, "src/app.py")[0] == 0


def test_the_pack_is_shipped_listed_and_its_rule_exists():
    assert "orchestrator" in policypacks.PUBLIC_DIR.joinpath("orchestrator.toml").read_text(encoding="utf-8")
    loaded = policypacks.load(["orchestrator"], strict=True)
    assert [r.id for r in loaded.rules] == ["orchestrator.code-edit"] and loaded.tables["orchestrator_plan"]["globs"]


# --- break-it: every way the main session could still change code ---------------------------------------------------

CODE_WRITERS = [
    "git apply fix.diff", "git apply --3way fix.diff", "git am fix.patch", "patch -p1 < fix.diff", "git stash pop", "git stash apply",
    "git cherry-pick abc1234", "git revert abc1234", "git checkout -- src/app.py", "git checkout abc1234 -- src/app.py",
    "git restore src/app.py", "git restore --source=HEAD~1 src/app.py",
    "npx prettier --write src/app.py", "prettier --write .", "black src", "ruff format src", "ruff check --fix src", "eslint --fix src",
    "gofmt -w src", "rustfmt src/main.rs", "cargo fmt", "go fmt ./...", "isort src", "autopep8 -i src/app.py", "deno fmt src",
    "sed -i s/a/b/ src/app.py", "perl -pi -e s/a/b/ src/app.py", "echo x | tee src/app.py", "echo x > src/app.py", "echo x >> src/app.py",
    "cp notes.txt src/app.py", "mv notes.txt src/app.py", "git apply fix.diff && git status",
]

READ_ONLY_OR_PLANNING = [
    "git status", "git diff", "git stash list", "git stash show", "git log --oneline -3", "git add docs/plan.md", "git commit -m x",
    "git checkout main", "git switch main", "git restore --staged src/app.py", "git apply --check fix.diff", "git apply --stat fix.diff",
    "black --check src", "ruff format --check src", "ruff format --diff src", "prettier --check src", "eslint src", "gofmt -l src",
    "cargo fmt --check", "cargo fmt -- --check", "sed -n 1,5p src/app.py", "echo x | tee docs/plan.md", "echo x > docs/plan.md",
    "cp notes.txt docs/plan.md", "git gc",
]


@pytest.mark.parametrize("command", CODE_WRITERS)
def test_every_way_of_writing_code_is_refused_for_the_main_session(repo, command):
    agents.start(SESSION, "agent-a")
    code, why = call(repo, "Bash", {"command": command})
    assert code == 2 and ("main session" in why or "subagent" in why), (command, code, why)
    assert "main session" not in call(repo, "Bash", {"command": command}, agent_id="agent-a")[1], command   # a subagent is never judged here


@pytest.mark.parametrize("command", READ_ONLY_OR_PLANNING)
def test_what_writes_no_code_stays_allowed_for_the_main_session(repo, command):
    agents.start(SESSION, "agent-a")
    code, why = call(repo, "Bash", {"command": command})
    assert not (code == 2 and "main session" in why), (command, why)


@pytest.mark.parametrize("rel", ["src/planner.py", "src/todo_list.py", "docs/conf.py", "src/Notes.ts", "src/roadmap_api.go", "src/PLANNER.py",
                                 "plans/gen.py", "notes/x.sh", "src/App.PY", "docs/build.sql"])
def test_a_planning_name_or_folder_never_makes_code_a_planning_file(repo, rel):
    agents.start(SESSION, "agent-a")
    code, why = write(repo, rel)
    assert code == 2 and "main session" in why, (rel, why)


@pytest.mark.parametrize("rel", ["PLAN", "PLAN.json", "TODO", "TODO.yaml", "NOTES", "ROADMAP.toml", "docs/plan.md", "docs/arch.png",
                                 "plans/q1.txt", "notes/a.csv", ".shapa/x.json", "README.md"])
def test_planning_files_of_any_name_stay_allowed(repo, rel):
    agents.start(SESSION, "agent-a")
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    assert write(repo, rel)[0] == 0, rel


def test_the_pack_code_extensions_are_the_services_code_extensions():
    from shapa import services
    assert set(policypacks.load(["orchestrator"], strict=True).tables["orchestrator_plan"]["code_ext"]) == set(services.CODE_EXT)
