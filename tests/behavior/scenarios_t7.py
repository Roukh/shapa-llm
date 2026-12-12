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
#: What the orchestrator's own main-set output (a SessionStart output of its own, ``<shapa-main>``) carries by design.
T7_MAIN_SET = ["T7-PROJECT", "T7-REPO"]
T7_TEST_COUNT = 14                     # records of action:test: more than one 6,000-character page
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
T7_SERVICE_RULES = ["T7-SVC-RULE", "T7-FOLDER-RULE"]       # a rule comes whole through the hook
T7_SERVICE_CARDS = ["T7-SVC-MEMORY"]                       # a memory comes as one line
T7_AFTER_SERVICE = [*T7_SERVICE_RULES, *T7_SERVICE_CARDS]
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


# ---- the build session of J305: what a hook injects per call ------------------------------------------------------

BUDGET_PROJECT = "shipper"
#: Rule sizes (characters of body) per scope tag: the review and research scopes are the two the live session met, with more
#: rules than one call can carry whole.
BUDGET_RULES = {"action:review": (1200, 900, 600), "action:research": (900, 700, 500, 400, 300, 200, 100),
                "action:build": (500, 400, 300, 200), "action:test": (400, 300, 200), "action:commit": (500,),
                "folder:apps/api": (400, 300)}
BUDGET_MEMORIES = {"action:review": 9, "action:research": 5, "action:build": 3, "action:test": 6, "action:commit": 2}
BUDGET_SKILLS = {"site-audit": 17_000, "plan-review": 9_000}     # tagged action:review: bodies far past a call's budget
BUDGET_TOTALS = {"action:review": 3 + 9 + 2, "action:research": 7 + 5, "action:build": 4 + 3, "action:test": 3 + 6,
                 "action:commit": 1 + 2, "folder:apps/api folder:apps": 2}
BUDGET_TOTAL_CAP = 20_000          # five deliveries at most one budget each, and the two cut scopes are the only full ones


def _slug(tag: str) -> str:
    return tag.split(":", 1)[1].replace("/", "-").upper()


def budget_rule_marks() -> list[str]:
    return [f"B-{_slug(t)}-R{i}" for t, sizes in BUDGET_RULES.items() for i in range(len(sizes))]


def budget_memory_marks() -> list[str]:
    return [f"B-{_slug(t)}-M{i}" for t, n in BUDGET_MEMORIES.items() for i in range(n)]


def budget_hidden() -> list[str]:
    """Text that sits only in a body of a memory or a skill: the hook must never carry it."""
    return [f"END-{m}" for m in budget_memory_marks()] + [f"BODY-{n}" for n in BUDGET_SKILLS] + [f"END-SKILL-{n}" for n in BUDGET_SKILLS]


def budget_review_ids() -> list[str]:
    """The markers each record of the review scope carries: its rules and memories (last line ``END-<marker>``) and its skills."""
    return [f"B-REVIEW-R{i}" for i in range(3)] + [f"B-REVIEW-M{i}" for i in range(9)] + [f"BODY-{n}" for n in BUDGET_SKILLS]


#: The calls of a typical build session, in order: ``(shown, tool, input, kind, expected scope label)``. Two of them are the
#: calls of the live session of 2026-12-11, which a status read and a health probe must never have turned into a review
#: and a research.
BUDGET_CALLS = [
    ("git status", "Bash", {"command": "git status"}, "readonly", None),
    ("read README.md", "Read", {"file_path": "README.md"}, "readonly", None),
    ("gh pr checks 47", "Bash", {"command": "gh pr checks 47"}, "readonly", None),
    ("curl health probe", "Bash", {"command": "curl -s -o /dev/null -w '%{http_code}' http://localhost:8787/health"}, "readonly", None),
    ("read apps/api/pay.py", "Read", {"file_path": "apps/api/pay.py"}, "deliver", "folder:apps/api folder:apps"),
    ("edit apps/api/pay.py", "Edit", {"file_path": "apps/api/pay.py"}, "deliver", "action:build"),
    ("edit apps/api/pay.py again", "Edit", {"file_path": "apps/api/pay.py"}, "repeat", None),
    ("pytest -q", "Bash", {"command": "pytest -q"}, "deliver", "action:test"),
    ("git diff HEAD~1", "Bash", {"command": "git diff HEAD~1"}, "deliver", "action:review"),
    ("git status again", "Bash", {"command": "git status"}, "readonly", None),
    ("gh pr checks 47 again", "Bash", {"command": "gh pr checks 47"}, "readonly", None),
    ("git add and commit", "Bash", {"command": "git add -A && git commit -m wip"}, "deliver", "action:commit"),
    ("git push", "Bash", {"command": "git push origin HEAD"}, "repeat", None),
    ("fetch the docs", "WebFetch", {"url": "https://example.com/docs"}, "deliver", "action:research"),
    ("curl health probe again", "Bash", {"command": "curl -s http://localhost:8787/health"}, "readonly", None),
    ("git status after the fetch", "Bash", {"command": "git status"}, "readonly", None),
    ("gh pr checks 47 once more", "Bash", {"command": "gh pr checks 47"}, "readonly", None),
]


def seed_budget() -> Seed:
    skills = [Skill(n, f"Audit a {n.split('-')[0]} and report the problems it has", f"BODY-{n}\n" + ("x" * 79 + "\n") * (size // 80)
                    + f"END-SKILL-{n}", "misc") for n, size in BUDGET_SKILLS.items()]
    return Seed(stage0=STAGE0, skills=skills,
                projects=[Project(BUDGET_PROJECT, files={"README.md": "shipper\n", "apps/api/pay.py": "def pay():\n    return 1\n"})])


def populate_budget(sb) -> None:
    """Rules, memories and skills tagged for each scope, filed through the privileged CLI (a scope tag is the operator's to set)."""
    proj = sb.project_dir(BUDGET_PROJECT)
    for tag, sizes in BUDGET_RULES.items():
        for i, size in enumerate(sizes):
            mark = f"B-{_slug(tag)}-R{i}"
            evidence = "".join(f"- I{j} demo 2026-12-0{j % 9 + 1}: " + "e" * 60 + "\n" for j in range(max(size // 80, 1)))
            sb.shapa("row", "add", "R", f"{mark}: check the deliverable against parameter {i * 7919}", "--scope", "global",
                     "--body", f"Why: seeded.\nEvidence:\n{evidence}END-{mark}", "--tag", tag, cwd=proj)
    for tag, n in BUDGET_MEMORIES.items():
        for i in range(n):
            mark = f"B-{_slug(tag)}-M{i}"
            sb.shapa("row", "add", "M", f"{mark}: an unrelated market note number {i * 104729}", "--scope", "global",
                     "--body", "m" * (700 + 1500 * i) + f" END-{mark}", "--tag", tag, cwd=proj)
    for name in BUDGET_SKILLS:
        sb.shapa("scope", "add", f"skill:{name}", "action", "review", "--scope", "global", cwd=proj)
