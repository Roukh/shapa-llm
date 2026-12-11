"""Hermetic scope for every guard test: the global wiki, the policy file and the home directory are synthetic."""

import pytest


@pytest.fixture(autouse=True)
def guard_world(tmp_path_factory, monkeypatch):
    base = tmp_path_factory.mktemp("guard-world")
    home = base / "home"
    (home / ".shapa").mkdir(parents=True)
    wiki = base / "global-wiki"
    wiki.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SHAPA_MEMORY", str(wiki))
    monkeypatch.setenv("SHAPA_GUARD_POLICY", str(home / ".shapa" / "policy.toml"))
    for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "SHAPA_REMOTE_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("SHAPA_PROJECT_DIR", raising=False)
    return {"home": home, "wiki": wiki, "policy": home / ".shapa" / "policy.toml"}
