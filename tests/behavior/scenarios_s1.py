"""S1 (F46): the worlds and the expected markers of the segment starts. One repo, two service folders, an orchestrator and two
subagents, one in each folder. Like the other scenarios, no prompt names shapa, a tool or a skill, and each marker sits beside
the record that carries it so a changed seed cannot drift from its grader."""

from __future__ import annotations

from .kit import Project, Seed, Skill
from .scenarios import STAGE0

S1_PROJECT = "orders"
S1_API_RULE = "S1-API-RULE"
S1_API_MEMORY = "S1-API-MEMORY"
S1_API_SKILL = "S1-API-SKILL-CARD"
S1_API_SKILL_BODY = "S1-API-SKILL-BODY"
S1_WORKER_RULE = "S1-WORKER-RULE"
S1_WORKER_MEMORY = "S1-WORKER-MEMORY"
S1_MAIN_RULE = "S1-MAIN-RULE"
S1_LANG_RULE = "S1-LANG-RULE"
#: Every marker of the API set, of the worker set, and the ones that belong to neither service.
S1_API = [S1_API_RULE, S1_API_MEMORY, S1_API_SKILL]
S1_WORKER = [S1_WORKER_RULE, S1_WORKER_MEMORY]
S1_ELSEWHERE = [S1_MAIN_RULE, S1_LANG_RULE]
S1_SERVICES = ["api", "worker"]
SESSION = "s1-session-0001"
#: Claude Code's cap for one hook's additionalContext.
HOOK_CAP = 10_000

#: (kind, wiki, marker, tags, text): the records the sets are graded on, filed through the privileged CLI (a scope tag is the
#: operator's to set). The summary opens with the marker.
S1_RECORDS = [
    ("R", "repo", S1_API_RULE, ["service:api", "folder:api"], "retry the call with a backoff"),
    ("M", "repo", S1_API_MEMORY, ["service:api", "folder:api"], "the gateway drops idle calls after a minute"),
    ("R", "repo", S1_WORKER_RULE, ["service:worker", "folder:worker"], "keep every job idempotent"),
    ("M", "repo", S1_WORKER_MEMORY, ["service:worker", "folder:worker"], "the queue redelivers after thirty seconds"),
    ("R", "repo", S1_MAIN_RULE, [], "name every branch after its job"),
    ("R", "global", S1_LANG_RULE, ["type:language"], "use plain short words in every message"),
]


def seed_s1() -> Seed:
    files = {"README.md": "orders\n", "api/package.json": "{}\n", "api/server.ts": "export const handle = 1;\n",
             "worker/package.json": "{}\n", "worker/jobs.ts": "export const run = 1;\n"}
    return Seed(stage0=STAGE0, skills=[Skill("s1-api-skill", f"{S1_API_SKILL} how to call the gateway", f"{S1_API_SKILL_BODY} step one", "ops")],
                projects=[Project(S1_PROJECT, files=files)])


def populate_s1(sb) -> None:
    proj = sb.project_dir(S1_PROJECT)
    for kind, wiki, marker, tags, text in S1_RECORDS:
        args = ["row", "add", kind, f"{marker}: {text}", "--scope", wiki, "--body", f"Why: seeded. {marker} detail."]
        for t in tags:
            args += ["--tag", t]
        sb.shapa(*args, cwd=proj)
    sb.shapa("scope", "add", "skill:s1-api-skill", "service", "api", "--scope", "global", cwd=proj)
