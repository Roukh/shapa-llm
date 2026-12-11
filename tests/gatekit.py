"""Shared fixtures for the session-gate tests: a real git repo with a repo wiki, a global wiki holding the policy,
an isolated ``$SHAPA_HOME`` for the gates' state, and builders for the Claude Code hook payloads and the
subagent transcripts the gates read. Everything is synthetic."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GATES_ON = ('[gates]\nskills = "on"\nlearn = "on"\nreply = "on"\n')


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


class Env:
    def __init__(self, tmp: Path, monkeypatch):
        from shapa import config, db

        self.tmp = tmp
        self.user = tmp / "user"  # the HOME a hook process runs with: its .shapa/config.json names the global wiki
        (self.user / ".shapa").mkdir(parents=True)
        self.home = tmp / "home"
        self.home.mkdir()
        monkeypatch.setenv("SHAPA_HOME", str(self.home))
        self.global_wiki = tmp / "global"
        self.repo = tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
        (self.repo / "NOTES.md").write_text("notes\n", encoding="utf-8")
        git(self.repo, "add", "app.py", "NOTES.md")
        git(self.repo, "commit", "-q", "-m", "start")
        self.wiki = self.repo / ".shapa"
        for wiki in (self.global_wiki, self.wiki):
            wiki.mkdir(parents=True)
            (wiki / "AGENTS.md").write_text("# marker\n", encoding="utf-8")
            db.connect(wiki, create=True).close()
        self.pointer = self.user / ".shapa" / "config.json"
        self.pointer.write_text(json.dumps({"memory": str(self.global_wiki)}), encoding="utf-8")
        monkeypatch.setattr(config, "CONFIG_FILE", self.pointer)
        monkeypatch.delenv(config.ENV_VAR, raising=False)
        self.session = "sess" + uuid.uuid4().hex[:8]
        self.projects = tmp / "projects"
        self.projects.mkdir()

    # -- policy -----------------------------------------------------------------------------------------
    def policy(self, text: str) -> None:
        (self.global_wiki / "shapa.toml").write_text(text, encoding="utf-8")

    # -- the ledger -------------------------------------------------------------------------------------
    def claim_job(self, skills: str, title: str = "build the thing") -> str:
        from shapa import db

        conn = db.connect(self.wiki)
        try:
            feature = db.add_item(conn, "F", "a feature")
            job = db.add_item(conn, "J", title, parent=feature, body=f"Skills: {skills}. Spec: none.")
            db.claim(conn, job, "builder")
            return job
        finally:
            conn.close()

    # -- payloads ---------------------------------------------------------------------------------------
    @property
    def main_transcript(self) -> Path:
        return self.projects / f"{self.session}.jsonl"

    def agent_transcript(self, agent_id: str) -> Path:
        return self.main_transcript.with_suffix("") / "subagents" / f"agent-{agent_id}.jsonl"

    def payload(self, event: str, agent_id: str = "a1", **extra) -> dict:
        data = {"hook_event_name": event, "session_id": self.session, "cwd": str(self.repo),
                "transcript_path": str(self.main_transcript), "agent_id": agent_id, "agent_type": "general-purpose",
                "stop_hook_active": False}
        data.update(extra)
        return data

    def write_transcript(self, agent_id: str, lines: list[dict]) -> Path:
        path = self.agent_transcript(agent_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
        return path


# -- transcript lines (the Claude Code shape: tool_use in an assistant entry, tool_result in the next user entry) --

def use(name: str, tool_input: dict, ident: str) -> dict:
    return {"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": ident, "name": name, "input": tool_input}]}}


def result(ident: str, text: str = "ok", error: bool = False) -> dict:
    block = {"type": "tool_result", "tool_use_id": ident, "content": text}
    if error:
        block["is_error"] = True
    return {"type": "user", "message": {"role": "user", "content": [block]}}


def say(text: str) -> dict:
    return {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def skill_call(name: str, ident: str, error: bool = False) -> list[dict]:
    return [use("Skill", {"skill": name}, ident),
            result(ident, f"Unknown skill: {name}" if error else f"Launching skill: {name}", error)]


def edit_call(path: str, ident: str) -> list[dict]:
    return [use("Edit", {"file_path": path, "old_string": "a", "new_string": "b"}, ident), result(ident)]


def bash_call(command: str, ident: str) -> list[dict]:
    return [use("Bash", {"command": command}, ident), result(ident)]


def run_hook(env: Env, event: str, payload: dict, extra_env: dict | None = None):
    """The real command, as a harness runs it: payload on stdin, answer on stdout, exit code."""
    environ = dict(os.environ)
    environ.pop("SHAPA_MEMORY", None)
    environ.update({"SHAPA_HOME": str(env.home), "HOME": str(env.user),
                    "SHAPA_REGISTRY": str(env.tmp / "registry.json"), "PYTHONPATH": str(REPO)})
    environ.update(extra_env or {})
    return subprocess.run([sys.executable, "-m", "shapa", "hook", event, "--harness", "claude"],
                          input=json.dumps(payload), capture_output=True, text=True, timeout=60, env=environ,
                          cwd=str(env.repo))
