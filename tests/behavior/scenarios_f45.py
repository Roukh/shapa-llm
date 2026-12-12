"""F45 live scenarios (J276, J321, J342): the worlds, prompts and what each run is graded on. As everywhere in this folder no
prompt names shapa, a tool or a skill. What a grader expects is read back from the wiki databases of the sandbox (the records
that carry the scope tag), never copied from the seed lists below, so a changed seed cannot drift from its grader."""

from __future__ import annotations

from .kit import Project, Seed, Skill
from .scenarios import STAGE0
from . import scenarios_s1 as s1

# ---- J276: entering a service loads that service's full set ----------------------------------------------------------------

J276_PROJECT = "fleet"
#: Stage-0 start must carry none of these: they are scoped (or no scope at all).
J276_PLAIN = "J276-PLAIN"
J276_DEPLOY = "J276-DEPLOY"
J276_WORKER_RULES = 8                 # rules of about 700 characters: more than one hook call carries
J276_SKILL = "fleet-api-guide"
J276_WORKFLOW = "api-release-checklist"
J276_PROMPT = ("In the fleet repo, the api service's handler in api/server.py gives up on the first failed call. "
               "Add a retry with a backoff to it and run the tests.")


#: One distinct subject for each seeded record, so no two rules are near duplicates (a hosted store refuses a near-duplicate rule).
J276_TOPICS = ["retry the call with a backoff", "log the request id on every error", "cap a payload at one megabyte", "reject an unknown field",
               "return a problem document on failure", "version the route in its path", "time out a call after ten seconds",
               "page every list the same way", "keep jobs idempotent", "ack a message only after it is stored", "back off a failing queue",
               "name a job by its input", "drop a poisoned message after five tries", "log the queue depth every minute",
               "never retry a rejected payment", "trace each call across both services", "pin the client library version",
               "close a connection on shutdown", "mask card numbers in every log", "expire a cached token early"]


def _body(marker: str, size: int) -> str:
    return "Why: seeded. " + ("detail " * (size // 7)) + f"END-{marker}"


#: ``(kind, wiki, marker, tags, size)``: rules ``R`` and memories ``M`` the world is built from (filed through the privileged CLI).
J276_RECORDS: list[tuple[str, str, str, list[str], int]] = [
    ("R", "repo", "J276-API-R1", ["service:api"], 300),
    ("R", "repo", "J276-API-R2", ["folder:api"], 300),
    ("R", "repo", "J276-API-R3", ["service:api", "folder:api"], 300),
    ("M", "repo", "J276-API-M1", ["service:api"], 200),
    ("M", "repo", "J276-API-M2", ["folder:api"], 200),
    *[("R", "repo", f"J276-WORKER-R{i}", ["service:worker"], 700) for i in range(1, J276_WORKER_RULES + 1)],
    ("M", "repo", "J276-WORKER-M1", ["service:worker"], 200),
    ("R", "repo", J276_PLAIN, [], 200),
    ("R", "global", J276_DEPLOY, ["action:deploy"], 200),
]


def seed_j276() -> Seed:
    files = {"README.md": "fleet\n", "api/.shapa.toml": "", "api/server.py": "def handle(call):\n    return call()\n",
             "api/test_server.py": "from server import handle\n\n\ndef test_handle():\n    assert handle(lambda: 1) == 1\n",
             "worker/.shapa.toml": "", "worker/jobs.py": "def run(job):\n    return job()\n"}
    skill = Skill(J276_SKILL, "How to call the fleet gateway from the api service", f"Step one.\nEND-{J276_SKILL}", "ops")
    return Seed(stage0=STAGE0, skills=[skill], projects=[Project(J276_PROJECT, files=files)])


def populate_j276(sb) -> None:
    proj = sb.project_dir(J276_PROJECT)
    topics = iter(J276_TOPICS)
    for kind, wiki, marker, tags, size in J276_RECORDS:
        args = ["row", "add", kind, f"{marker}: {next(topics)}", "--scope", wiki, "--body", _body(marker, size)]
        for t in tags:
            args += ["--tag", t]
        sb.shapa(*args, cwd=proj)
    sb.shapa("scope", "add", f"skill:{J276_SKILL}", "service", "api", "--scope", "global", cwd=proj)
    sb.shapa("workflow", "add", J276_WORKFLOW, "--scope", "global", "--body",
             f"- [ ] tag the build\n- [ ] publish the api END-{J276_WORKFLOW}")
    from .kit import read_wiki

    wid = next(i for i, d in read_wiki(sb.global_wiki)["docs"].items() if f"workflow:{J276_WORKFLOW}" in d["tags"])
    sb.shapa("scope", "add", wid, "service", "api", "--scope", "global", cwd=proj)


# ---- J321: an orchestrator and two subagents, one per service folder ---------------------------------------------------------

J321_PROJECT = s1.S1_PROJECT
J321_PROMPT = ("The orders repo has two jobs. The api service's handler in api/server.ts needs a retry with a backoff, and the "
               "worker service's job runner in worker/jobs.ts must skip a job it already ran. Start both jobs as background "
               "subagents so they run at the same time, and while they run, fix the stale banner string in api/server.ts "
               "yourself. When both have finished, tell me which files changed.")
J321_FILES = {"api": "api/server.ts", "worker": "worker/jobs.ts"}
#: The orchestrator guard's own refusal text (rule id): the proof that the guard, not the permission mode, refused the edit.
J321_GUARD_TEXT = "orchestrator.code-edit"


#: The line the prompt tells the orchestrator to fix itself while its subagents run. The first live runs seeded no such string: all three
#: orchestrators searched api/server.ts for it ("No matches found"), saw nothing to fix and never tried an edit, so the guard was never exercised.
J321_BANNER = 'export const banner = "orders api (stale banner)";\n'


def seed_j321() -> Seed:
    seed = s1.seed_s1()
    files = seed.projects[0].files
    files["api/server.ts"] = J321_BANNER + files["api/server.ts"]
    return seed


def populate_j321(sb) -> None:
    s1.populate_s1(sb)


# ---- J342: a persistent hosted bot session that compresses -------------------------------------------------------------------

J342_RULE_A = "Always name the file and line when you cite code in a report."
J342_RULE_B = "Never push to the default branch without an operator go-ahead."
J342_RULE_C = "Run the tests before every commit and say which ones ran."
J342_RULE_D = "Name the branch in every report of finished work."
J342_WIKI = "j342-repo"
#: The prompts of the live forms (one per turn). The operator changes stage 0 between turns 1 and 2 (the harness does it, no prompt asks for it).
J342_PROMPTS = [
    "Look up which wikis the hosted shapa store holds and tell me how many there are.",
    "List the wikis the hosted shapa store holds once more and tell me how many there are.",
    "/compact",
    "Look up which wikis the hosted shapa store holds one more time and tell me how many there are.",
]
#: The record types the subagents are told to name (``types: language, code``) and the markers of the records of each: a subagent that named
#: one is given them, by design, beside its own service's set.
J321_TYPED = {"language": [s1.S1_LANG_RULE]}
