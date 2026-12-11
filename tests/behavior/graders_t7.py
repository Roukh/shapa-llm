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


# ---- 2. the scoped loads ---------------------------------------------------------------------------------------

def _union(outs: list[str]) -> str:
    return "\n".join(outs)


def grade_scope_loads(steps: dict[str, list[str]], *, after_test: list[str], after_service: list[str],
                      never: list[str]) -> Verdict:
    """*steps*: the context each hook call printed, in order, per step: ``test`` (calls of a test command until nothing
    more came), ``service`` (a read inside the service folder), ``repeat`` (the test command again), ``compact`` (calls
    after a compaction), ``other`` (every other step's outputs: calls that touch nothing tagged)."""
    v = Verdict("T7 scoped load: a tagged scope loads every record, in full, once")
    t, s = _union(steps.get("test", [])), _union(steps.get("service", []))
    lost = [m for m in after_test if m not in t or f"END-{m}" not in t]
    v.add("starting an action loads 100% of its records, each to its last line", not lost,
          f"{len(after_test) - len(lost)} of {len(after_test)} in full; missing or cut: {lost[:4]}")
    pages = [o for o in steps.get("test", []) if o]
    v.add("a long list is paged, with the call for the next page named, and every page is delivered",
          len(pages) > 1 and all("SCOPE MORE" in o for o in pages[:-1]) and "SCOPE MORE" not in pages[-1],
          f"{len(pages)} pages; more-lines on {sum('SCOPE MORE' in o for o in pages)}")
    lost = [m for m in after_service if m not in s or f"END-{m}" not in s]
    v.add("entering a service folder loads 100% of the records of the service and the folder", not lost,
          f"missing or cut: {lost}")
    every = _union([o for outs in steps.values() for o in outs])
    leaked = [m for m in never if m in every]
    v.add("no record of another scope is loaded", not leaked, f"loaded: {leaked}")
    v.add("a scope loads once per session", not any(steps.get("repeat", [""])), f"printed {sum(len(o) for o in steps.get('repeat', []))} characters again")
    c = _union(steps.get("compact", []))
    lost = [m for m in [*after_test, *after_service] if m not in c]
    v.add("after a compaction every scope that was loaded comes back in full", bool(c) and not lost,
          f"missing: {lost[:4]}" if c else "nothing delivered after the compaction")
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
