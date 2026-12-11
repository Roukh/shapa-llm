"""What the guard (F38), the policy (F39), the env tools (F41), the lifecycle (F42) and scoped loading (F45) promise each
other: one pack loader, one policy file, one prune detector, and the secret-file sandbox with the one command that must
read them."""

import re
from pathlib import Path

import pytest

from shapa import policy, policycompile

ROOT = Path(__file__).resolve().parents[1]
SOURCES = sorted((ROOT / "shapa").rglob("*.py"))


@pytest.fixture
def tree(wikis, monkeypatch, tmp_path):
    monkeypatch.chdir(wikis.repo)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return wikis


@pytest.mark.parametrize("preset", ["standard", "strict"])
def test_the_sandbox_hides_the_env_files_and_leaves_shapa_env_run_outside_it(tree, preset):
    (tree.global_wiki / "shapa.toml").write_text(f'preset = "{preset}"\n', encoding="utf-8")
    settings, _ = policycompile.claude(policy.load(tree.repo))
    sandbox = settings["sandbox"]
    assert ".env" in sandbox["filesystem"]["denyRead"]
    assert {"shapa env run", "shapa env run *"} <= set(sandbox["excludedCommands"])
    assert "bash *" not in sandbox["excludedCommands"]


def test_there_is_one_pack_loader_and_one_policy_file():
    assert not (ROOT / "shapa" / "guard" / "packs.py").exists()
    loaders = [p for p in SOURCES if "def load(names" in p.read_text(encoding="utf-8")]
    assert [p.name for p in loaders] == ["policypacks.py"]
    for path in SOURCES:
        text = path.read_text(encoding="utf-8")
        assert "SHAPA_GUARD_POLICY" not in text and "extra_roots" not in text, path.name
        assert "guard.packs import" not in text and "from shapa.guard import packs" not in text, path.name


def test_there_is_one_prune_detector():
    holders = [p.name for p in SOURCES if re.search(r"re\.compile\(.*--prune", p.read_text(encoding="utf-8"))]
    assert holders == ["status.py"]


def test_the_behavior_driver_wires_no_prune_hook():
    text = (ROOT / "tests" / "behavior" / "drivers" / "claude_code.py").read_text(encoding="utf-8")
    assert "maintain" not in text
