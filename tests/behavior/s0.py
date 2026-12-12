"""S0 (J354): stage 0 has no size cap and is delivered whole. ``replay-s0`` runs the REAL commands in a sandbox, no model call:
``shapa classify`` (a rule about answers goes to stage 0), the SessionStart hook, the scope hook on later tool calls and prompts
(the stage-0 rules one hook output cannot hold are PUSHED there), the compaction start, and a subagent's start. The grader reads
the rules each output carried and the wiki's own list of stage-0 rules: every one must reach the agent exactly once per context,
inside the hook cap, with no cut line and no line that asks the agent to fetch the rest. ``--code DIR`` runs every replayed command
from another source tree (a clean extract of ``origin/main``): the checks must FAIL there."""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import graders as g
from .drivers.neutral import Run
from .kit import Project, Seed, read_wiki

SID = "6e5a1c0d-7f3b-4e21-9a55-0000000005aa"
S0_PROJECT = "notes"
HOOK_CAP = 8000
#: stage-0 rules the sandbox holds: with the fixed lines they are far more than two hook outputs
S0_COUNT = 90
#: A rule about HOW AND WHEN THE AGENT ANSWERS, filed plain: `shapa classify` is what puts it at stage 0 (synthetic text).
S0_ANSWERS = "Hold every status update until the task ends, then put all open questions together in one final reply."
S0_ANSWERS_MARK = "status update"
#: A rule about git: it mentions messages in passing and must stay where it is.
S0_GIT = "Commit messages follow the conventional format with a short imperative subject."
#: The bound on the calls that finish a delivery: the page the hook pushes (the hook cap less the fixed lines of a push), and the one extra
#: empty call that proves nothing is left.
PUSH_PAGE = HOOK_CAP - 500
SUBJECTS = ["billing", "invoices", "refunds", "payouts", "reports", "exports", "imports", "audits", "alerts", "backups", "sessions",
            "tokens", "quotas", "limits", "queues", "caches", "indexes", "schemas", "locales", "themes"]


def seed_s0() -> Seed:
    return Seed(global_rules=[S0_ANSWERS, S0_GIT], projects=[Project(S0_PROJECT, files={"README.md": "# notes\n"})])


def populate_s0(sb) -> list[str]:
    """The stage-0 rules, filed through the operator's own CLI (`row add`: no near-duplicate merge). Built with THIS checkout's code,
    which has no size cap; a replay against another tree changes only what runs afterwards."""
    proj = sb.project_dir(S0_PROJECT)
    texts = []
    for i in range(S0_COUNT):
        subject = SUBJECTS[i % len(SUBJECTS)]
        text = f"Standing rule {i:03d} on {subject}: keep every {subject} step small, named by its purpose and finished before the next one begins."
        sb.shapa("row", "add", "R", text, "--scope", "global", "--body", "Why: seeded.", "--tag", "stage:0", cwd=proj)
        texts.append(text)
    return texts


def _payload(proj: Path, event: str, **kw) -> str:
    return json.dumps({"session_id": SID, "cwd": str(proj), "hook_event_name": event, **kw})


def ctx_of(stdout: str) -> str:
    try:
        return str(json.loads(stdout)["hookSpecificOutput"]["additionalContext"])
    except (ValueError, KeyError, TypeError):
        return ""


def rules_in(text: str) -> list[str]:
    """The P entries (rule ids) of every mempm block in an output, in print order."""
    out: list[str] = []
    for line in text.splitlines():
        if line.startswith('{"P":'):
            try:
                out += [str(e[0]) for e in json.loads(line)["P"]]
            except (ValueError, KeyError, IndexError, TypeError):
                pass
    return out


def texts_in(text: str) -> list[str]:
    out: list[str] = []
    for line in text.splitlines():
        if line.startswith('{"P":'):
            try:
                out += [str(e[2]) for e in json.loads(line)["P"]]
            except (ValueError, KeyError, IndexError, TypeError):
                pass
    return out


def push_all(sb, proj: Path, limit: int = 40, **kw) -> list[str]:
    """The scope hook called on tool calls that touch no scope until it adds nothing, then once more: its outputs."""
    outs: list[str] = []
    for _ in range(limit):
        r = sb.shapa("scope", "--hook", cwd=proj, check=False,
                     stdin=_payload(proj, "PreToolUse", tool_name="Bash", tool_input={"command": "ls"}, **kw))
        out = ctx_of(r.stdout)
        if not out:
            break
        outs.append(out)
    return outs


def stage_zero_ids(sb) -> list[str]:
    rows = read_wiki(sb.global_wiki)["rows"]
    return sorted((i for i, r in rows.items() if r["kind"] == "R" and "stage:0" in r["tags"]), key=lambda i: int(i[1:]))


# ---- graders: plain data in, a verdict out -------------------------------------------------------------------------

#: What a start may never claim where no hook is known to push: that the rest "follows unasked". It names the pull instead.
UNASKED_WORDS = ("nothing to call", "sent unasked")
PULL_CALL = re.compile(r"`reload` \{after: \"R\d+\"\}")


def grade_promotion(dry: str, real_rc: int, tags_after: dict[str, list[str]], ids: dict[str, str]) -> g.Verdict:
    """*dry*: the stdout of `classify --dry-run`; *tags_after*: id -> tags once the real run ended; *ids*: the two seeded rules."""
    v = g.Verdict("S0 classify: a rule about answers is promoted to stage 0, one about git is not")
    v.add("`classify --dry-run` lists the answers rule as going to stage 0", any(ids["answers"] in l and "+stage:0" in l for l in dry.splitlines()),
          "listed" if "+stage:0" in dry else "no stage 0 in the dry run")
    v.add("the real run succeeded", real_rc == 0, f"exit {real_rc}")
    v.add("the answers rule is at stage 0 afterwards", "stage:0" in tags_after.get(ids["answers"], []), "")
    v.add("the git rule is not at stage 0", "stage:0" not in tags_after.get(ids["git"], []), "")
    return v.finish()


def _grade_set(v: g.Verdict, want: list[str], outs: list[str], first: str, *, what: str) -> None:
    seen = rules_in(first) + [i for o in outs for i in rules_in(o)]
    v.add(f"{what}: every stage-0 rule reached the agent", sorted(seen) == sorted(want),
          f"{len(set(seen))} of {len(want)} distinct; {len(want) - len(set(seen))} missing")
    v.add(f"{what}: none reached it twice", len(seen) == len(set(seen)), f"{len(seen) - len(set(seen))} repeated")
    v.add(f"{what}: every output is inside the hook cap", all(len(o) <= HOOK_CAP for o in [first, *outs]),
          f"largest {max(len(o) for o in [first, *outs])} characters")


def grade_start(first: str, outs: list[str], want: list[str], answers_text: str, after_empty: str) -> g.Verdict:
    v = g.Verdict("S0 session start: the stage-0 rules past one output are pushed on the next calls, none cut, none left to fetch")
    v.add("the start alone cannot hold stage 0 (the test is meaningful)", len(rules_in(first)) < len(want), f"{len(rules_in(first))} of {len(want)} in the start")
    _grade_set(v, want, outs, first, what="start + pushes")
    v.add("the start cuts no rule", "MEMPM CUT" not in first and all("MEMPM CUT" not in o for o in outs), "")
    v.add("no output claims the rest follows unasked (where no hook pushes it, it does not)", not any(w in o for o in [first, *outs] for w in UNASKED_WORDS), "")
    v.add("the start says the hook sends the rest and names the call that reads it where there is no hook",
          "hook sends them" in first and bool(PULL_CALL.search(first)), "")
    v.add("the rule classify promoted is among the rules delivered", any(answers_text == t for t in texts_in(first) + [t for o in outs for t in texts_in(o)]), "")
    v.add("the delivery finished in a bounded number of calls", len(outs) <= -(-len(want) * 190 // PUSH_PAGE) + 1, f"{len(outs)} pushes")
    v.add("the call after the last push adds nothing", after_empty == "", "")
    return v.finish()


def grade_compact(first: str, outs: list[str], want: list[str]) -> g.Verdict:
    v = g.Verdict("S0 compaction: all of stage 0 is delivered again, each rule once")
    v.add("the compaction start is the reload", first.startswith("<shapa-memory>\nRELOAD (compact)"), first[:60].replace("\n", " "))
    _grade_set(v, want, outs, first, what="compaction")
    v.add("nothing is cut and no output claims the rest follows unasked", "MEMPM CUT" not in first and not any(w in o for o in [first, *outs] for w in UNASKED_WORDS), "")
    return v.finish()


def grade_subagent(first: str, outs: list[str], want: list[str], parent_after: list[str]) -> g.Verdict:
    v = g.Verdict("S0 subagent: it is handed all of stage 0 across its own calls, and its parent is left alone")
    _grade_set(v, want, outs, first, what="subagent")
    v.add("the parent's next call adds nothing", parent_after == [], f"{len(parent_after)} outputs")
    return v.finish()


# ---- replay -------------------------------------------------------------------------------------------------------

def replay(args, new_sandbox, record) -> int:
    code = getattr(args, "code", None)
    sb = new_sandbox(args, seed_s0(), "s0")
    populate_s0(sb)
    sb.use_code(code)
    proj = sb.project_dir(S0_PROJECT)
    run = Run(label="s0-replay", driver="replay:shapa hooks", session_id=SID)
    rows = read_wiki(sb.global_wiki)["rows"]
    ids = {"answers": next(i for i, r in rows.items() if r["summary"] == S0_ANSWERS), "git": next(i for i, r in rows.items() if r["summary"] == S0_GIT)}
    dry = sb.shapa("classify", "--dry-run", "--no-model", "--scope", "global", cwd=proj, check=False).stdout
    real = sb.shapa("classify", "--no-model", "--scope", "global", cwd=proj, check=False)
    rows = read_wiki(sb.global_wiki)["rows"]
    promotion = grade_promotion(dry, real.returncode, {i: r["tags"] for i, r in rows.items()}, ids)
    want = stage_zero_ids(sb)
    # a session: the start, the pushes on its next tool calls, the compaction, then a subagent
    first = ctx_of(sb.shapa("bootstrap", cwd=proj, check=False, stdin=_payload(proj, "SessionStart", source="startup")).stdout)
    outs = push_all(sb, proj)
    after_empty = ctx_of(sb.shapa("scope", "--hook", cwd=proj, check=False,
                                  stdin=_payload(proj, "PreToolUse", tool_name="Bash", tool_input={"command": "ls"})).stdout)
    start = grade_start(first, outs, want, S0_ANSWERS, after_empty)
    comp = ctx_of(sb.shapa("bootstrap", cwd=proj, check=False, stdin=_payload(proj, "SessionStart", source="compact")).stdout)
    compact = grade_compact(comp, push_all(sb, proj), want)
    sub_first = ctx_of(sb.shapa("reload", "--hook", cwd=proj, check=False,
                                stdin=_payload(proj, "SubagentStart", agent_id="agent-s0", agent_type="builder")).stdout)
    sub_outs = push_all(sb, proj, agent_id="agent-s0")
    parent_after = push_all(sb, proj, limit=3)
    subagent = grade_subagent(sub_first, sub_outs, want, [o for o in parent_after if o])
    on = f" on {code}" if code else ""
    for part, v in (("classify", promotion), ("start", start), ("compact", compact), ("subagent", subagent)):
        v.test += " (replayed commands)" + on
        record(args, v, run, label=f"s0-replay-{part}")
    sb.cleanup()
    return 0
