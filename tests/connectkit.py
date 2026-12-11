"""A temp HOME for ``shapa connect`` tests: every folder a harness or shapa writes is inside it, the PATH holds only
stub binaries, and nothing here can reach the real home. Import ``box`` into a test module to use the fixture."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SYSTEM_PATH = "/usr/bin:/bin"


class Box:
    def __init__(self, root: Path):
        self.root = root
        self.home = root / "home"
        self.home.mkdir()
        self.bin = root / "bin"
        self.bin.mkdir()
        self.claude = self.home / ".claude"
        self.codex = self.home / ".codex"
        self.xdg = self.home / ".config"
        self.opencode = self.xdg / "opencode"
        self.gemini = self.home / ".gemini"
        self.shapa = self.home / ".shapa"
        self.calls = root / "calls.log"

    def env(self, **extra) -> dict:
        env = {"HOME": str(self.home), "SHAPA_HOME": str(self.shapa), "CLAUDE_CONFIG_DIR": str(self.claude),
               "CODEX_HOME": str(self.codex), "XDG_CONFIG_HOME": str(self.xdg),
               "SHAPA_REGISTRY": str(self.root / "registry.json"), "SHAPA_MEMORY": str(self.shapa / "memory"), "SHAPA_SKILLS_DIR": str(self.shapa / "skills"), "PATH": f"{self.bin}:{SYSTEM_PATH}",
               "PYTHONPATH": str(REPO), "GIT_CONFIG_GLOBAL": str(self.home / ".gitconfig"), "GIT_CONFIG_NOSYSTEM": "1",
               "LC_ALL": "C.UTF-8"}
        env.update(extra)
        return env

    def stub(self, name: str, script: str = "") -> Path:
        """A harness binary that records its argv and does what *script* says."""
        path = self.bin / name
        path.write_text(f"#!/bin/sh\necho \"{name} $*\" >> {self.calls}\n{script}\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    def shapa_bin(self) -> Path:
        """A ``shapa`` on the PATH that runs this checkout."""
        path = self.bin / "shapa"
        path.write_text(f"#!/bin/sh\nexec {sys.executable} -m shapa \"$@\"\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    def run(self, *args: str, check: bool = False, stdin: str | None = None, **extra) -> subprocess.CompletedProcess:
        r = subprocess.run([sys.executable, "-m", "shapa", *args], env=self.env(**extra), cwd=str(self.root), text=True,
                           capture_output=True, timeout=120, input=stdin if stdin is not None else None,
                           stdin=None if stdin is not None else subprocess.DEVNULL)
        if check:
            assert r.returncode == 0, r.stdout + r.stderr
        return r

    def connect(self, *args: str, check: bool = False, **extra) -> subprocess.CompletedProcess:
        return self.run("connect", *args, check=check, **extra)

    def snapshot(self) -> dict[str, bytes]:
        """Every file under HOME (locks and empty folders aside): what a byte-identical uninstall must restore."""
        out = {}
        for p in sorted(self.home.rglob("*")):
            if p.is_symlink():
                out[str(p.relative_to(self.home))] = b"->" + os.readlink(p).encode()
            elif p.is_file() and p.suffix != ".lock":
                out[str(p.relative_to(self.home))] = p.read_bytes()
        return out

    def settings(self) -> dict:
        return json.loads((self.claude / "settings.json").read_text(encoding="utf-8"))


def hook_commands(settings: dict, event: str) -> list[str]:
    return [h["command"] for g in settings.get("hooks", {}).get(event, []) for h in g["hooks"] if "command" in h]


@pytest.fixture
def box(tmp_path, monkeypatch):
    b = Box(tmp_path)
    for k, v in b.env().items():
        monkeypatch.setenv(k, v)
    from shapa import agentproc, config

    for name in agentproc.AGENT_ENV_VARS:  # the suite may run inside an agent session: connect refuses to write there
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(config, "CONFIG_FILE", b.shapa / "config.json")  # computed at import from the real home
    (b.shapa / "memory").mkdir(parents=True)  # a machine that already has its global wiki
    (b.shapa / "memory" / "AGENTS.md").write_text("# marker\n")
    monkeypatch.chdir(tmp_path)
    return b
