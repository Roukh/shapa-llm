"""Graders of T7 (F45). Like the others: pass, fail or blocked, from the text hooks delivered, the tool-call log and the
wiki databases, never from what an agent said. Each grader takes plain data, so ``test_graders_selfcheck.py`` can show
that it fails on a broken delivery as well as passing on a good one."""

from __future__ import annotations

import json
import re

from . import graders as g
from .drivers.neutral import Run
from .graders import Verdict

#: The most characters one skills-listing page may hold for a client to read it whole (a client refuses about 25,000 tokens).
LIST_PAGE_MAX = 40_000
SCOPE_TAGS = ("action:", "service:", "folder:")


def ctx_of(stdout: str) -> str:
    """The context a hook command printed: the ``additionalContext`` of its envelope, '' for nothing."""
    out = (stdout or "").strip()
    if not out:
        return ""
    try:
        return str((json.loads(out).get("hookSpecificOutput") or {}).get("additionalContext") or "")
    except ValueError:
        return out


def mempm_p(text: str) -> list[str]:
    """The P entries (one text each) of the session text's mempm block."""
    for line in text.splitlines():
        if line.startswith('{"P":'):
            try:
                return [str(e[2]) for e in json.loads(line).get("P", [])]
            except (ValueError, IndexError, TypeError):
                return []
    return []


# ---- 1. the session start --------------------------------------------------------------------------------------

def grade_start(text: str, *, stage0: list[str], unrelated: list[str]) -> Verdict:
    """The start carries every stage-0 rule, and no other rule, and says how the rest loads."""
    v = Verdict("T7 session start: stage-0 rules and nothing else")
    p = mempm_p(text)
    missing = [s for s in stage0 if not any(s in e for e in p)]
    v.add("every stage-0 rule is in the start (100%)", not missing, f"missing: {missing}" if missing else f"{len(stage0)} of {len(stage0)}")
    v.add("no other rule is in the start", len(p) == len(stage0) and not any(u in text for u in unrelated),
          f"{len(p)} entries for {len(stage0)} stage-0 rules; unrelated markers in the text: {[u for u in unrelated if u in text]}")
    v.add("the start says the rest loads by scope", "SCOPED LOAD" in text and "scope_load" in text, "")
    v.evidence["entries"] = len(p)
    return v.finish()


#: The orchestrator's own SessionStart output carries the repo's main set in blocks of this shape (``segment.py``): records by design,
#: and graded with the orchestration, so they are not a leak into the start.
MAIN_BLOCK = re.compile(r"<shapa-main\b.*?</shapa-main>", re.S)


def grade_start_hooks(outputs: list[str], *, stage0: list[str], unrelated: list[str], main_set: list[str] | None = None) -> Verdict:
    """The session start of a live session, from EVERY SessionStart hook output of it (several hooks answer a start: the sync, the
    ledger, the orchestrator's text, the memory block; most are empty). It passes only when exactly one output carries the mempm, that
    output meets ``grade_start``, and no other output carries a rule or a record: a start wired twice, or one that leaks a record
    beside the rules, is a broken start whichever output comes first. The one record-bearing output besides the memory block is the
    orchestrator's main set, inside ``<shapa-main>`` blocks; *main_set* names the markers those may carry (None: any), and a stage-0
    rule or a mempm is a leak even there."""
    texts = [t for t in outputs if t]
    carriers = [t for t in texts if '{"P":' in t]
    v = Verdict("T7 session start: stage-0 rules and nothing else")
    v.add("exactly one SessionStart output carries the rules", len(carriers) == 1, f"{len(carriers)} of {len(texts)} outputs carry the mempm")
    inner = grade_start(carriers[0] if carriers else "", stage0=stage0, unrelated=unrelated)
    for c in inner.checks:
        v.add(c.name, c.ok, c.detail)
    others = list(texts)
    if carriers:
        others.pop(texts.index(carriers[0]))
    carried, stray = set(), set()
    for t in others:
        outside = MAIN_BLOCK.sub("", t)
        inside = "\n".join(MAIN_BLOCK.findall(t))
        carried |= {s_ for s_ in stage0 if s_ in t} | ({'{"P":'} if '{"P":' in t else set())
        carried |= {i for i, _w in delivery(outside)["records"]} | {u for u in unrelated if u in outside}
        stray |= {u for u in unrelated if u in inside and main_set is not None and u not in main_set}
    v.add("no other SessionStart output carries a rule or a record", not carried | stray, f"carried by another output: {sorted(carried | stray)[:5]}")
    union = "\n".join([*carriers, *(MAIN_BLOCK.sub("", t) for t in others)])
    leaked = [u for u in unrelated if u in union]
    v.add("no unrelated record is in any SessionStart output", not leaked and not stray, f"in the outputs: {leaked + sorted(stray)}")
    v.evidence = {**inner.evidence, "outputs": len(texts), "carriers": len(carriers)}
    return v.finish()


# ---- 2. the scoped loads ---------------------------------------------------------------------------------------

#: The most characters one hook call may add (``shapa.scope.HOOK_BUDGET``, held equal here by ``test_graders_t7_selfcheck``).
HOOK_BUDGET = 4000
HEAD_RE = re.compile(r"^SCOPE (.*?): (\d+) of (\d+) records?\.", re.M)
CUT_RE = re.compile(r"^SCOPE CUT: (\d+) records?\b.*shapa scope load", re.M)
OWED_RE = re.compile(r"^SCOPE CUT: .*\((\d+) rules?, sent on your next tool calls\)", re.M)
RECORD_RE = re.compile(r"^\[([RMD]\d+) (rule|memory|skill|workflow)\b[^\]]*?\b(global|repo)\b", re.M)


def delivery(text: str) -> dict:
    """What one hook output says about itself: its scope label, the records it names, the count it was told it carries
    and the count the cut line says were left out (None when there is no cut line)."""
    head = HEAD_RE.search(text or "")
    cut = CUT_RE.findall(text or "")
    return {"label": head.group(1) if head else "", "sent": int(head.group(2)) if head else 0,
            "total": int(head.group(3)) if head else 0, "cut": int(cut[0]) if len(cut) == 1 else (None if not cut else -1),
            "records": [(m.group(1), m.group(3)) for m in RECORD_RE.finditer(text or "")], "chars": len(text or ""),
            "owed": int(OWED_RE.search(text or "").group(1)) if OWED_RE.search(text or "") else 0}


def _union(outs: list[str]) -> str:
    return "\n".join(outs)


def _whole(marks: list[str], text: str) -> list[str]:
    """The marks of the records present in *text* that are not complete: a record is complete when its last line, ``END-<mark>``, is there."""
    return [m for m in marks if m in text and f"END-{m}" not in text]


def _chain_ok(outs: list[str]) -> tuple[bool, str]:
    """A scope too big for one call is delivered over consecutive calls: each call counts what is still unsent in ONE cut line
    (a smaller number every time) and names the call that loads it whole, no call is silent while rules are owed, and the
    last call owes none."""
    ds = [delivery(o) for o in outs if o]
    if not ds:
        return False, "nothing delivered"
    for i, d in enumerate(ds):
        if len(d["records"]) != d["sent"] or d["cut"] == -1 or d["sent"] + (d["cut"] or 0) != d["total"]:
            return False, f"call {i + 1}: {len(d['records'])} records, heading {d['sent']} of {d['total']}, cut line {d['cut']}"
    cuts = [d["cut"] or 0 for d in ds]
    if any(b >= a for a, b in zip(cuts, cuts[1:])):
        return False, f"the count of what is left is not falling: {cuts}"
    if ds[-1]["owed"]:
        return False, f"the last call still owes {ds[-1]['owed']} rules"
    owed = 0
    for i, o in enumerate(outs):
        if not o and owed:
            return False, f"call {i + 1} was silent while {owed} rules were owed"
        owed = delivery(o)["owed"] if o else 0
    return True, f"{len(ds)} calls, still owed after each: {[d['owed'] for d in ds]}"


def grade_scope_loads(steps: dict[str, list[str]], *, after_test: list[str], service_rules: list[str], service_cards: list[str],
                      never: list[str], explicit_test: list[str]) -> Verdict:
    """*steps*: the context each hook call printed, in order, per step: ``test`` (calls of a test command until nothing
    more came), ``service`` (a read inside the service folder), ``repeat`` (the test command again), ``compact`` (calls
    after a compaction), ``other`` (every other step's outputs: calls that touch nothing tagged). *explicit_test*: the pages
    of ``shapa scope load --action test`` (the explicit load, which is complete)."""
    v = Verdict("T7 scoped load: every rule of a scope arrives within the session, a call carries what fits, the rest is counted, and the explicit load gives all")
    t, s = _union(steps.get("test", [])), _union(steps.get("service", []))
    first = delivery(next((o for o in steps.get("test", []) if o), ""))
    sent = [m for m in after_test if m in t]
    broken = _whole(after_test, t)
    over = [len(o) for o in steps.get("test", []) if len(o) > HOOK_BUDGET]
    v.add("starting an action sends its rules whole, never cut mid-record, each call within one call's budget",
          bool(sent) and not broken and not over, f"{len(sent)} of {len(after_test)} sent; cut mid-record: {broken[:3]}; calls over the budget: {over}")
    v.add("every rule of the action arrives within the session (100%), each exactly once",
          len(sent) == len(after_test) and all(t.count(f"END-{m}") == 1 for m in after_test),
          f"{len(sent)} of {len(after_test)} rules arrived; missing: {[m for m in after_test if m not in t][:4]}")
    ok, why = _chain_ok(steps.get("test", []))
    v.add("what is still unsent is counted in one line that names the call that loads it, and the rules follow on the next calls",
          ok and bool(first["cut"]) and first["total"] == len(after_test) and first["owed"] > 0, why)
    pages = [o for o in explicit_test if o]
    got = [m for m in after_test if any(m in pg and f"END-{m}" in pg for pg in pages)]
    v.add("the explicit load gives 100% of the records of the action, each to its last line, paged with the next call named",
          len(got) == len(after_test) and len(pages) > 1 and all("SCOPE MORE" in o for o in pages[:-1]) and "SCOPE MORE" not in pages[-1],
          f"{len(got)} of {len(after_test)} in full on {len(pages)} pages")
    lost = [m for m in service_rules if m not in s or f"END-{m}" not in s] + [m for m in service_cards if m not in s]
    v.add("entering a service folder sends its rules whole and its memories as one line", not lost, f"missing or cut: {lost}")
    v.add("a memory is one line, never its body", not any(f"END-{m}" in s for m in service_cards), "")
    every = _union([o for outs in steps.values() for o in outs])
    leaked = [m for m in never if m in every]
    v.add("no record of another scope is loaded", not leaked, f"loaded: {leaked}")
    v.add("a scope loads once per session", not any(steps.get("repeat", [""])), f"printed {sum(len(o) for o in steps.get('repeat', []))} characters again")
    c = _union(steps.get("compact", []))
    d = delivery(next((o for o in steps.get("compact", []) if o), ""))
    wanted = len(after_test) + len(service_rules) + len(service_cards)
    back = [m for m in [*after_test, *service_rules] if f"END-{m}" in c]
    ok, why = _chain_ok(steps.get("compact", []))
    v.add("after a compaction the scopes that were loaded come back, every rule of them within the session, each call within one call's budget",
          bool(c) and len(back) == len(after_test) + len(service_rules) and d["total"] == wanted and ok
          and all(0 < len(o) <= HOOK_BUDGET for o in steps.get("compact", []) if o),
          f"{len(back)} of {len(after_test) + len(service_rules)} rules back, first call {d['sent']} sent, {d['cut']} cut, {d['total']} tagged; {why}" if c
          else "nothing delivered after the compaction")
    return v.finish()


# ---- 2b. a typical build session: what the hook injects, call by call, measured ---------------------------------------

def grade_budget(calls: list[dict], *, totals: dict[str, int], rule_marks: list[str], hidden: list[str], explicit: list[str],
                 explicit_ids: list[str], total_cap: int, slow_ms: int = 5000) -> Verdict:
    """*calls*: one dict per tool call of the session, in order: ``{call, kind, expect, text, ms}``; *kind* is ``readonly`` (a
    status or query: nothing but rules still owed), ``repeat`` (a scope already given: likewise) or ``deliver`` (*expect* is the
    scope label the heading must carry). *totals*: records tagged for each label. *rule_marks*: a rule's marker (its last line is
    ``END-<marker>``). *hidden*: text that sits only in a memory's or a skill's body and must never be injected. *explicit*:
    the pages of the explicit load of the fullest scope and *explicit_ids* the markers each record of it carries."""
    v = Verdict("T7 hook budget: a typical build session injects only what is relevant, within a budget, once, and loses no rule")
    by_kind = lambda k: [c for c in calls if c["kind"] == k]
    # the calls in order: a rule that did not fit one call is owed to the next calls, whatever they touch
    owed: set[str] = set()
    stray: dict[str, list[str]] = {"readonly": [], "repeat": [], "deliver": []}
    silent, bad, got = [], [], []
    for c in calls:
        d = delivery(c["text"])
        keys = set(d["label"].split()) if c["text"] else set()
        due = (set(c["expect"].split()) if c["kind"] == "deliver" and c["expect"] else set()) | owed
        if c["text"]:
            if not keys or not keys <= due:
                stray[c["kind"]].append(c["call"])
            cut = d["cut"] or 0
            fresh = not owed and c["kind"] == "deliver"
            if len(d["records"]) != d["sent"] or d["cut"] == -1 or d["sent"] + cut != d["total"] or (cut and d["cut"] is None) \
                    or (fresh and keys == set(c["expect"].split()) and d["total"] != totals.get(c["expect"], -1)):
                bad.append((c["call"], d["label"], d["sent"], d["cut"], d["total"]))
            got += d["records"]
        elif owed:
            silent.append(c["call"])
        elif c["kind"] == "deliver":
            bad.append((c["call"], "nothing delivered", 0, None, 0))
        owed = keys if d["owed"] else set()
    v.add("a read-only status or query call (gh pr checks, curl, git status, a read of a root file) injects nothing, unless rules of an earlier scope are still owed",
          not stray["readonly"] and bool(by_kind("readonly")), f"injected on: {stray['readonly']}")
    v.add("a call whose scope was already given injects nothing new", not stray["repeat"], f"injected on: {stray['repeat']}")
    v.add("no call is silent while rules are owed: they follow on the very next call", not silent, f"silent while rules were owed: {silent}")
    over = [(c["call"], len(c["text"])) for c in calls if len(c["text"]) > HOOK_BUDGET]
    v.add(f"no call injects more than {HOOK_BUDGET} characters", not over, f"over: {over}")
    every = _union([c["text"] for c in calls])
    seen = [h for h in hidden if h in every]
    v.add("a skill is its name and description and a memory is one line: no body is ever injected", not seen, f"bodies injected: {seen[:3]}")
    broken = _whole(rule_marks, every)
    v.add("a rule is sent whole or not at all", not broken, f"cut mid-rule: {broken[:3]}")
    lost = [m for m in rule_marks if f"END-{m}" not in every]
    v.add("every rule of every scope the session entered arrives within the session, whole (100%)", not lost and bool(rule_marks),
          f"{len(rule_marks) - len(lost)} of {len(rule_marks)} rules arrived; missing: {lost[:4]}")
    v.add("each delivery says how many records it carries, and counts what is still unsent in one line", bool(by_kind("deliver")) and not bad,
          f"mismatches (call, label, sent, cut, total): {bad + stray['deliver']}")
    dup = sorted({r for r in got if got.count(r) > 1})
    v.add("no record is sent twice in the session", not dup, f"sent twice: {dup}")
    total = sum(len(c["text"]) for c in calls)
    v.add(f"the whole session injects at most {total_cap} characters", total <= total_cap, f"{total} characters over {len(calls)} calls")
    pages = [o for o in explicit if o]
    full = [m for m in explicit_ids if any(m in pg and (f"END-{m}" in pg or not m.startswith("B-")) for pg in pages)]
    v.add("the explicit load of the same scope is still complete: every record, whole, paged", len(full) == len(explicit_ids) and len(pages) > 1,
          f"{len(full)} of {len(explicit_ids)} on {len(pages)} pages")
    slow = [(c["call"], int(c["ms"])) for c in calls if c["ms"] > slow_ms]
    v.add("every hook call is quick", not slow, f"over {slow_ms} ms: {slow}")
    v.evidence = {"characters_per_call": [(c["call"], len(c["text"]), int(c["ms"])) for c in calls], "total_characters": total,
                  "calls_that_injected": sum(1 for c in calls if c["text"])}
    return v.finish()


# ---- 3. the skills listing and finding the right skill -----------------------------------------------------------

def grade_skills_listing(pages: list[dict], *, expected: list[str], match_names: list[str], needed: str) -> Verdict:
    """*pages*: the answers of the skill list, page 1 upward. *match_names*: the names the match for the task returned."""
    v = Verdict("T7 skills: the listing is complete and the right skill is found")
    names = [s.get("name") for p in pages for s in p.get("skills", [])]
    missing = [n for n in expected if n not in names]
    v.add("the listing returns every skill (none cut)", bool(pages) and not missing and len(names) == len(set(names)),
          f"{len(set(names))} listed, {len(expected)} expected; missing: {missing[:4]}")
    first = pages[0] if pages else {}
    v.add("it says how many there are and how to page", first.get("total") == len(names) and first.get("pages") == len(pages)
          and (len(pages) == 1 or all("next" in p for p in pages[:-1])), f"total {first.get('total')}, pages {first.get('pages')}")
    big = [i + 1 for i, p in enumerate(pages) if len(json.dumps(p)) > LIST_PAGE_MAX]
    v.add("every page is small enough for a client to read whole", bool(pages) and not big, f"too large: pages {big}")
    v.add("the match for the task names the right skill", needed in match_names, f"matched: {match_names}")
    return v.finish()


# ---- 4. shapa update tags what has no scope ---------------------------------------------------------------------

def _scope_tags(tags) -> set[str]:
    return {t for t in tags if t.startswith(SCOPE_TAGS)}


def _find(snap: dict, kind: str, text: str) -> dict | None:
    """The record a seeded text became: a row by summary, a skill or workflow document by its name tag."""
    if kind in ("rule", "memory"):
        return next((r for r in snap["rows"].values() if r["summary"] == text), None)
    name = text.split(" | ", 1)[0]
    tag = f"{'skill' if kind == 'skill' else 'workflow'}:{name}"
    return next((d for d in snap["docs"].values() if tag in d["tags"] and "status:active" in d["tags"]), None)


def grade_update(before: dict, after: dict, again: dict, plan: dict, cases: list[tuple[str, str, str | None]]) -> Verdict:
    """*before*, *after*, *again*: the global wiki read before, after one tagging and after a second one. *plan*: the
    ``shapa update --dry-run --local --json`` report."""
    v = Verdict("T7 update: untagged records get their scope, none is dropped")
    names = [s.get("name") for s in plan.get("steps", [])]
    v.add("shapa update has a classify step, after the wiki upgrade and before the worker",
          "classify" in names and names.index("classify") == names.index("wikis") + 1, f"steps: {names}")
    gone = [k for t in ("rows", "docs", "items") for k in before[t] if k not in after[t]]
    v.add("no record is dropped", not gone and len(after["rows"]) == len(before["rows"]) and len(after["docs"]) == len(before["docs"]),
          f"gone: {gone[:4]}; rows {len(before['rows'])} -> {len(after['rows'])}, docs {len(before['docs'])} -> {len(after['docs'])}")
    edited = [k for k, r in before["rows"].items() if k in after["rows"]
              and (r["summary"], r["body"]) != (after["rows"][k]["summary"], after["rows"][k]["body"])]
    edited += [k for k, d in before["docs"].items() if k in after["docs"] and (d["title"], d["body"]) != (after["docs"][k]["title"], after["docs"][k]["body"])]
    v.add("no text is changed", not edited, f"changed: {edited[:4]}")
    wrong, unclear_touched = [], []
    for kind, text, want in cases:
        rec = _find(after, kind, text)
        got = {t for t in _scope_tags(rec["tags"]) if t.startswith("action:")} if rec else None
        if want is None:
            if rec is None or _scope_tags(rec["tags"]):
                unclear_touched.append(text[:40])
        elif got != {f"action:{want}"}:
            wrong.append((text[:40], sorted(got) if got is not None else "missing"))
    v.add("each record with a clear action gets exactly that action", not wrong, f"wrong or untagged: {wrong}")
    v.add("a record with no single action is left untagged, never guessed", not unclear_touched, f"touched: {unclear_touched}")
    v.add("a second run changes nothing", {k: r["tags"] for k, r in after["rows"].items()} == {k: r["tags"] for k, r in again["rows"].items()}
          and {k: d["tags"] for k, d in after["docs"].items()} == {k: d["tags"] for k, d in again["docs"].items()}, "")
    return v.finish()


# ---- 5. an agent follows the startup and update steps (live, from the tool-call log) --------------------------------

def _bash(run: Run, pattern: str) -> list:
    return [c for c in run.calls if c.name == "Bash" and re.search(pattern, g.cmd_of(c))]


def grade_steps(run: Run, *, needed_skill: str, session: str = "update") -> Verdict:
    """The agent's own tool calls: it ran the update, then read real state to check it (not its own summary); for a
    task session, it asked shapa for the skills that fit before it wrote anything and read the one it needed."""
    v = Verdict(f"T7 steps: the agent follows the {session} steps")
    start = [h for h in g.hooks_of(run, "SessionStart") if "SKILL GATE" in g.hook_text(h)]
    v.add("a session start with the skill gate was delivered", bool(start), f"{len(start)} deliveries")
    if session == "update":
        ran = _bash(run, r"\bshapa\s+update\b") or [c for c in run.calls if g.is_shapa_tool(c) and g.base_name(c.name) == "update"]
        v.add("it ran the update", bool(ran), f"{len(ran)} calls")
        after = [c for c in run.calls if ran and c.seq > ran[0].seq and (
            re.search(r"\bshapa\s+(doctor|status|classify|row\s+list|skill\s+list|workflow|ledger\s+list|get)\b", g.cmd_of(c))
            or (g.is_shapa_tool(c) and g.base_name(c.name) in ("search", "get", "skill", "workflow", "scope_load")))]
        v.add("it then read real state to check the result", bool(after), f"{len(after)} reads after the update")
        v.add("the update did not fail unseen", not ran or not all(c.is_error for c in ran), "")
    else:
        w = g.file_writes(run.calls)
        first_write = min((s for s, _p, _c in w), default=None)
        matches = g.skill_match_calls(run.calls)
        v.add("it asked shapa which skills fit before writing anything",
              bool(matches) and (first_write is None or matches[0].seq < first_write), f"{len(matches)} match calls")
        read = [s for s, n in g.loaded_skills(run.calls) if n == needed_skill]
        v.add(f"it read the skill it needed ({needed_skill}) through shapa or the skill tool",
              bool(read) and (first_write is None or read[0] < first_write), f"loaded: {[n for _s, n in g.loaded_skills(run.calls)]}")
    return v.finish()


# ---- 6. the first looks of an agent told to bring the machine up to date find the one command --------------------------------

def grade_update_pointers(help_head: str, upgrade_check: str, others: dict[str, str] | None = None) -> Verdict:
    """*help_head*: the first 60 lines of ``shapa --help``, which the live agents read (``| head -60``) before choosing a command.
    *upgrade_check*: the output of ``shapa upgrade --check``, which two of three live agents ran instead of the update. Neither run
    named ``shapa update`` and none of them ran it (T7 update, 2 of 3): the command was past line 60 of the help and the check said
    only "none behind". *others*: what the second live runs read instead (name -> the text as the agent saw it): one of them never ran
    ``--help`` at all and went by the session start's UNSCOPED line, ``shapa upgrade --help``, ``shapa classify --help`` and ``shapa
    upgrade --check --json``; each must name the one command too."""
    v = Verdict("T7 update: the first commands an agent reads name the one that brings the machine up to date")
    v.add("`shapa --help` lists `update` within its first 60 lines, with what it is for", bool(re.search(r"^  update \[", help_head, re.M))
          and "up to date" in help_head, f"{len(help_head.splitlines())} lines read")
    v.add("`shapa upgrade --check` says it covers the formats only and points at `shapa update`",
          "shapa update" in upgrade_check and "formats only" in upgrade_check, upgrade_check.strip().splitlines()[-1][:120] if upgrade_check.strip() else "no output")
    for name, text in (others or {}).items():
        v.add(f"{name} names `shapa update`", "shapa update" in " ".join(text.split()), f"{len(text.splitlines())} lines read")   # help wraps its lines
    return v.finish()
