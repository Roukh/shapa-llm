"""J217: the public parity corpus. Synthetic cases, each with the decision the new engine must give and the decision the
private engine gave (``old``), so a difference between them is written down with its reason, not left to a diff.

A case is::

    {"id": "...", "source": "J161", "old": "allow", "expect": "deny", "why": "...",
     "setup": {"files": {"secrets/.env": "x"}, "links": {"q": "secrets"}, "env": {"NAME": "value"}},
     "tool": "Bash", "input": {"command": "..."}, "cwd": ".", "harness": "claude"}

``@ROOT@`` (the launch directory), ``@OUT@`` (a directory beside it, outside every root), ``@HOME@`` and ``@WIKI@`` are
filled in everywhere. A case whose ``old`` differs from ``expect`` must say why. ``python -m tests.guard.parity`` is the
side-by-side run over the private engine's own tests; this corpus is what stays checkable without it.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest

from shapa.guard import engine, event as ev

CORPUS = Path(__file__).with_name("corpus")


def load_cases() -> list:
    cases = []
    for path in sorted(CORPUS.glob("*.json")):
        for case in json.loads(path.read_text()):
            case["file"] = path.name
            cases.append(case)
    return cases


CASES = load_cases()


def test_every_case_has_the_fields_it_needs_and_a_reason_when_it_differs_from_the_old_engine():
    ids = [case["id"] for case in CASES]
    assert len(ids) == len(set(ids)), "duplicate ids"
    for case in CASES:
        assert case["expect"] in ("deny", "allow") and case["old"] in ("deny", "allow", "n/a"), case["id"]
        assert case.get("tool") and isinstance(case.get("input"), dict), case["id"]
        if case["old"] != case["expect"]:
            assert case.get("why"), f"{case['id']}: the engines differ and no reason is given"


def materialize(case, root: Path, outside: Path, home: Path, wiki: Path, monkeypatch) -> dict:
    def fill(text: str) -> str:
        return (text.replace("@ROOT@", str(root)).replace("@OUT@", str(outside)).replace("@HOME@", str(home))
                .replace("@WIKI@", str(wiki)))

    setup = case.get("setup", {})
    for name, content in setup.get("files", {}).items():
        path = Path(fill(name)) if name.startswith("@") else root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(fill(content))
    for name, count in setup.get("many", {}).items():  # a directory of this many plain files
        directory = root / name
        directory.mkdir(parents=True, exist_ok=True)
        for index in range(count):
            (directory / f"f{index}.txt").write_text("x")
    for name, target in setup.get("links", {}).items():
        path = Path(fill(name)) if name.startswith("@") else root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(fill(target) if target.startswith("@") else target)
    if setup.get("git"):
        env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
        (root / "tracked.txt").write_text("one\n")
        for args in (["init", "-q", "-b", "work"], ["add", "tracked.txt"],
                     ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "first"]):
            subprocess.run(["git", *args], cwd=root, check=True, env=env, capture_output=True)
        if setup["git"] == "dirty":
            (root / "tracked.txt").write_text("two\n")
    for name, value in setup.get("env", {}).items():
        monkeypatch.setenv(name, fill(value))
    tool_input = json.loads(fill(json.dumps(case["input"])))
    cwd = fill(case.get("cwd", "@ROOT@")) if case.get("cwd", "").startswith("@") else str(root / case.get("cwd", "."))
    return {"tool_name": case["tool"], "tool_input": tool_input, "cwd": str(Path(cwd).resolve()), "session_id": "s1"}


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_the_new_engine_gives_the_decision_the_case_records(case, tmp_path, guard_world, monkeypatch):
    root, outside = tmp_path / "repo", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    monkeypatch.setenv("SHAPA_GUARD_STATE", str(tmp_path / "state"))
    payload = materialize(case, root, outside, guard_world["home"], guard_world["wiki"], monkeypatch)
    decision = engine.decide(ev.normalize(case.get("harness", "claude"), payload))
    assert decision.verdict == case["expect"], (case["id"], case.get("why"), decision)


# -- the side-by-side runner ------------------------------------------------------------------------------------------


def test_an_explanation_matches_only_what_it_names():
    from tests.guard import parity
    record = {"area": "guard", "old": "allow", "new": "deny", "rule": "protect.harness-config", "test": "t",
              "payload": {"tool_name": "Write", "tool_input": {"file_path": "/x/.mcp.json"}}}
    assert parity.explained(record, parity.EXPLANATIONS) == "new guard: harness config files (J216)"
    assert parity.explained({**record, "old": "deny"}, parity.EXPLANATIONS) is None
    assert parity.explained({**record, "rule": "core.write-outside-roots"}, parity.EXPLANATIONS) is None
    assert parity.matches({"match": r"\.mcp\.json"}, record) and not parity.matches({"match": r"\.env"}, record)


@pytest.mark.skipif(not os.environ.get("SHAPA_PARITY_OLD"), reason="needs the private checkout: set SHAPA_PARITY_OLD")
def test_every_input_of_the_private_engines_tests_is_replayed_with_no_unexplained_difference():
    import sys
    command = [sys.executable, "-m", "tests.guard.parity", "--old", os.environ["SHAPA_PARITY_OLD"], "--unexplained", "0"]
    if os.environ.get("SHAPA_PARITY_PRIVATE"):
        command += ["--private", os.environ["SHAPA_PARITY_PRIVATE"]]
    run = subprocess.run(command, capture_output=True, text=True, cwd=Path(__file__).resolve().parents[2], timeout=900,
                         env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-1000:]
    assert "unexplained: 0" in run.stdout
