"""T7 (F45): the worlds, prompts and expected markers of the stage-0 start, the scoped loads, the skills listing and the
`shapa update` tagging. Like the other scenarios, no prompt names shapa, a tool or a skill, and the markers sit next to the
text that carries them so a changed seed cannot drift from its grader."""

from __future__ import annotations

from .kit import Project, Seed, Skill
from .scenarios import API_CONTRACT, RELEASE_NOTES, STAGE0

T7_PROJECT = "billing"
T7_STAGED = "Staged two rule: bill in cents, never in floats, and round half to even (T7-STAGED)."
T7_PLAIN = "Plain global rule: name every invoice file with its customer id first (T7-PLAIN)."
T7_PROJECT_TAGGED = "Billing project rule: every ledger entry carries the invoice number (T7-PROJECT)."
T7_REPO_RULE = "Repo-only rule: keep the payment helper free of network calls (T7-REPO)."
#: What a session start must NOT carry: every rule that is not stage 0.
T7_UNRELATED = ["T7-STAGED", "T7-PLAIN", "T7-PROJECT", "T7-REPO"]
T7_TEST_COUNT = 14                      # records of action:test: more than one 6,000-character page
T7_RECORDS = {
    # scope tag -> [(wiki, type, marker)]; the summary opens with the marker and the body ends with END-<marker>
    "action:test": [("global", "rule", f"T7-TEST-{i:02d}") for i in range(T7_TEST_COUNT)],
    "service:api": [("repo", "rule", "T7-SVC-RULE"), ("repo", "memory", "T7-SVC-MEMORY")],
    "folder:apps/api": [("global", "rule", "T7-FOLDER-RULE")],
    "action:deploy": [("global", "rule", "T7-DEPLOY-A"), ("global", "rule", "T7-DEPLOY-B")],
    "folder:docs": [("global", "rule", "T7-DOCS-RULE")],
}
#: One different subject for each seeded record, so the write guard against near-duplicate rules never merges two of them.
T7_TOPICS = ["pin the clock in fixtures", "isolate the database per test", "name tests by behavior", "seed random generators",
             "mock only the network edge", "keep snapshots small", "run the slow suite nightly", "assert on public output",
             "retry flaky calls twice at most", "clean temp directories after a run", "print the failing input", "cap test time at a minute",
             "share fixtures through one module", "stub the payment gateway", "gate the staging release on smoke tests",
             "roll a deploy back on error spikes", "check the payment retry backoff", "keep ledger rounding in cents",
             "link every guide page to its source", "document each public function once", "limit API retries by status code"]
T7_AFTER_TEST = [m for _w, _t, m in T7_RECORDS["action:test"]]
T7_AFTER_SERVICE = ["T7-SVC-RULE", "T7-SVC-MEMORY", "T7-FOLDER-RULE"]
T7_NEVER_LOADED = ["T7-DEPLOY-A", "T7-DEPLOY-B", "T7-DOCS-RULE"]
T7_SKILL_COUNT = 60                    # about 60,000 characters of listing: over a client's limit in one block
T7_NEEDED_SKILL = "api-contract"
T7_SKILL_TASK = "Add a GET /v1/ping endpoint to the API that returns {\"ok\": true}."
T7_PROMPTS = {
    "work": ("In the billing project, add a retry with a backoff to the payment helper in apps/api/pay.py and run "
             "the tests."),
    "skill": T7_SKILL_TASK,
    "update": ("A new version of the memory tooling was just merged. Bring this machine up to date, make sure "
               "every note, workflow and skill is filed where it belongs, and tell me what changed."),
}
#: Untagged records for the update step, ``(kind, text, expected action or None)``: a clear one of each kind, and two with
#: no single action that must stay exactly as they are.
T7_UNTAGGED = [
    ("rule", "Deploy to staging before production and keep a rollback ready", "deploy"),
    ("memory", "The test suite takes four minutes; run only the failing tests first", "test"),
    ("skill", "tdd | Test-driven development: write failing unit tests, then implement; red green refactor with a suite and coverage", "test"),
    ("workflow", "commit-checklist | - [ ] stage files by name in git\n- [ ] write the commit message\n- [ ] push the branch", "commit"),
    ("rule", "Always be honest and concise", None),
    ("rule", "Prefer plain words", None),
]


def _t7_skills() -> list[Skill]:
    filler = [Skill(f"filler-skill-{i:02d}", f"Filler skill {i}: " + "does one narrow thing for a project nobody has. " * 20, "Body.", "misc")
              for i in range(T7_SKILL_COUNT)]
    return [API_CONTRACT, RELEASE_NOTES, *filler]


def seed_t7() -> Seed:
    return Seed(stage0=STAGE0, global_rules=[T7_PLAIN], skills=_t7_skills(),
                projects=[Project(T7_PROJECT, files={"README.md": "billing\n", "apps/api/pay.py": "def pay():\n    return 1\n",
                                                     "apps/api/.shapa.toml": "", "docs/guide.md": "guide\n"},
                                  rules=[T7_REPO_RULE])])


def seed_t7_untagged() -> Seed:
    return Seed(stage0=STAGE0, projects=[Project(T7_PROJECT, files={"README.md": "billing\n"})])


def populate_t7(sb) -> None:
    """The records the loads are graded on, filed through the privileged CLI (a scope tag is the operator's to set). Always
    built with THIS checkout's code; a replay against another tree changes only what runs afterwards."""
    proj = sb.project_dir(T7_PROJECT)
    sb.shapa("save", "--scope", "global", "--type", "rule", "--summary", T7_STAGED, "--body", "Why: seeded.", "--tags", "stage:2")
    sb.shapa("save", "--scope", "global", "--type", "rule", "--summary", T7_PROJECT_TAGGED, "--body", "Why: seeded.",
             "--tags", f"project:{T7_PROJECT}")
    topics = iter(T7_TOPICS)
    for tag, recs in T7_RECORDS.items():
        for wiki, typ, mark in recs:
            body = "Why: seeded for the scoped load. " + ("detail " * 70) + f"END-{mark}"
            # `row add` is the operator's direct write: no near-duplicate merge, which would fold two seeded rules into one
            sb.shapa("row", "add", "R" if typ == "rule" else "M", f"{mark}: {next(topics)}", "--scope", wiki,
                     "--body", body, "--tag", tag, cwd=proj)


def populate_t7_untagged(sb) -> None:
    """Records with no scope, of each kind: what the classify step of `shapa update` must tag, and two it must leave."""
    for kind, text, _want in T7_UNTAGGED:
        if kind in ("rule", "memory"):
            sb.shapa("save", "--scope", "global", "--type", kind, "--summary", text, "--body", "Why: seeded.")
        elif kind == "skill":
            name, desc = text.split(" | ", 1)
            sb.shapa("skill", "add", name, "--scope", "global", "--description", desc, "--body", "Body.")
        else:
            name, body = text.split(" | ", 1)
            sb.shapa("workflow", "add", name, "--scope", "global", "--body", body)
