"""``shapa reload`` - the operator's standing rules come back at each task start and after each compaction.

A long session compacts its context and the standing rules go with it. The session start hook only fires at
the start, so the rules have to be handed back by the harness's own events:

* Claude Code: ``SessionStart`` with ``source`` ``compact`` (``shapa bootstrap`` answers it with the lean reload
  instead of the whole session start), ``UserPromptSubmit`` (a task starts: the first prompt of a session whose
  start was never delivered, a prompt after an idle gap, or a prompt after a rule changed) and ``SubagentStart``
  (a subagent has its own empty context). Wired by ``shapa connect`` as ``shapa reload --hook``.
* Cursor: ``sessionStart``, ``preCompact`` (marks the conversation; Cursor documents no event after a
  compaction and no context output on ``preCompact``) and ``postToolUse`` (injects the reload once a mark is
  pending, or a rule changed). ``shapa reload hooks cursor`` prints the ``hooks.json`` to merge by hand.
* Any MCP client: the tool ``reload``; the hosted store has ``session_start`` with ``reload: true``.

The reload is lean: the northstar and fires, then only the stage-0 rules, the names of the skills the prompt matches, the
skill gate and the write-back line, in at most :data:`BUDGET` characters. The stage-0 rules that do not fit are never cut: the reload says
in one ``MEMPM MORE`` line that the rest follows, ``shapa.baseline`` pushes it with the next prompts and tool calls where the harness has the
shapa hook (Claude Code, Cursor), and the same line names the call that reads the next page where it has none (the MCP tool ``reload`` with
``after``, or ``shapa reload show --after R12``: :func:`more`; each page is :data:`TOOL_BUDGET` characters and ends with the next call).
It is deduplicated against what the session already holds: each session keeps a digest of the rules it was last
given (derived index table ``s_reload``) and a prompt prints nothing while the digest holds and the rule
databases did not change.

Every delivery is logged as an ``m_events`` row of kind ``reload`` in the derived index (per device, never
synced): the trigger, the harness and each rule as ``wiki/id:rev`` (rev = the first six hex digits of the SHA-1
of the line printed). ``shapa reload log`` lists the last ones.

CLI::

    shapa reload --hook                  the hook command (stdin JSON; Claude Code and Cursor payloads)
    shapa reload show [--trigger T]      print the reload text a session would get now (records nothing)
    shapa reload show --after R12        the next page of the stage-0 rules, after rule R12
    shapa reload log [--last N] [--json] the last reloads and the rules each one loaded
    shapa reload hooks cursor            the Cursor hooks.json that wires the reload
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from shapa import config, db, metrics

#: Characters of one reload: far under the hook cap (``hookcap.HOOK_CAP``), so a reload is cheap to carry each time.
BUDGET = 5000
#: Characters of one page of the reload an MCP client asks for (the ``reload`` tool, and the pages ``after`` reads): a tool result is no hook
#: output, so it may be larger than a hook cap (Claude Code warns past 10,000 tokens and stops at 25,000; 20,000 characters of this text is
#: about 7,000 tokens). A stage 0 of any size is read in as many pages as it takes: each one ends with the call that loads the next.
TOOL_BUDGET = 20_000
#: Idle seconds after which the next prompt is a new task (``$SHAPA_RELOAD_GAP_S`` overrides).
TASK_GAP_S = 1800
KIND = "reload"
TRIGGERS = ("start", "compact", "task", "rules", "subagent", "tool")
#: The index keeps one JSON object per reload; the refs of a long list are cut to this many characters.
DATA_MAX = 6000
STATE_DAYS = 60
_STATE_SQL = ("CREATE TABLE IF NOT EXISTS s_reload (session TEXT PRIMARY KEY, digest TEXT NOT NULL, fp TEXT NOT NULL, "
              "ts REAL NOT NULL, pending INTEGER NOT NULL DEFAULT 0, skills TEXT NOT NULL DEFAULT '')")
_CURSOR_EVENTS = {"sessionstart": "start", "precompact": "mark", "posttooluse": "tool", "subagentstart": "subagent"}


@dataclass
class Built:
    text: str
    refs: list[str]
    digest: str
    skills: list[str] = field(default_factory=list)


# ---- what a reload says it loaded --------------------------------------------------------------------------

def rev(text: str) -> str:
    """The revision of one printed rule line: six hex digits that change when its text does."""
    return hashlib.sha1(str(text).encode("utf-8")).hexdigest()[:6]


def refs_of(loaded: list[tuple[str, str, str]]) -> list[str]:
    """``wiki/id:rev`` of every rule printed, in print order."""
    return [f"{wiki}/{rid}:{rev(text)}" for wiki, rid, text in loaded]


def digest_of(refs: list[str]) -> str:
    return hashlib.sha1("\n".join(refs).encode("utf-8")).hexdigest()[:12]


def fingerprint(roots) -> str:
    """Size and mtime of every rule database a session reads (and its WAL): equal means no rule can have changed,
    so the check costs a few ``stat`` calls and no query."""
    parts: list[str] = []
    for wr in roots:
        if wr.kind not in ("global", "repo"):
            continue
        try:
            path = db.db_path(wr.path)
        except Exception:
            continue
        for p in (path, Path(f"{path}-wal")):
            try:
                st = p.stat()
                parts.append(f"{st.st_mtime_ns}:{st.st_size}")
            except OSError:
                parts.append("-")
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:12]


def skill_names(start, text: str) -> list[str]:
    """The names of the skills the task text matches (BM25, as ``skill_match``); [] when none."""
    if not str(text or "").strip():
        return []
    try:
        from shapa import skills

        return [r["name"] for r in skills.match_skills(skills.local_candidates(start), text)]
    except Exception:
        return []


def build(start, trigger: str, *, prompt: str = "", fallback_skills: list[str] | None = None,
          budget: int = BUDGET, roots=None, hook_cap: int | None = None, pull: bool = False) -> Built | None:
    """The reload text for the wikis around *start*, and what it loaded. None when there is nothing to say."""
    from shapa import bootstrap

    roots = roots if roots is not None else config.wiki_roots(start)
    names = skill_names(start, prompt) or list(fallback_skills or [])
    text = bootstrap.build_focused(roots, budget, reload=trigger, skills=names, hook_cap=hook_cap, pull=pull)
    if not text:
        return None
    refs = refs_of(bootstrap._LOADED["p"][:bootstrap._LOADED["head"]])
    # The digest is every stage-0 rule's, the printed ones and the ones the hook pushes after them: a change of any of those is what
    # a later prompt must tell apart (the principles and the repo's rules load on demand).
    return Built(text, refs, digest_of(refs_of(bootstrap._LOADED["all"])), names)


def more(start, after: str, *, trigger: str = "task", roots=None) -> Built | None:
    """The next page of a reload: the stage-0 rules after rule *after*, in at most :data:`TOOL_BUDGET` characters, ended by its own MORE line
    (naming the call that reads the page after it) when more follow. Read only (the first page is the delivery that is logged). None when
    nothing follows."""
    from shapa import bootstrap

    roots = roots if roots is not None else config.wiki_roots(start)
    text, shown = bootstrap.build_reload_more(roots, after, trigger, TOOL_BUDGET)
    if not text:
        return None
    refs = refs_of(shown)
    return Built(text, refs, digest_of(refs))


# ---- state and log -----------------------------------------------------------------------------------------

def _gap() -> float:
    try:
        return float(os.environ.get("SHAPA_RELOAD_GAP_S", TASK_GAP_S))
    except ValueError:
        return float(TASK_GAP_S)


def _conn(home) -> sqlite3.Connection | None:
    conn = metrics.open_local(home)
    if conn is not None:
        conn.execute(_STATE_SQL)
    return conn


def get_state(home, session: str) -> dict | None:
    conn = _conn(home)
    if conn is None:
        return None
    try:
        r = conn.execute("SELECT digest, fp, ts, pending, skills FROM s_reload WHERE session = ?", (session[:80],)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def _put_state(conn, session: str, *, digest: str, fp: str, pending: int = 0, skills: list[str] | None = None) -> None:
    conn.execute("DELETE FROM s_reload WHERE ts < ?", (time.time() - STATE_DAYS * 86400,))
    conn.execute("INSERT OR REPLACE INTO s_reload(session, digest, fp, ts, pending, skills) VALUES (?,?,?,?,?,?)",
                 (session[:80], digest, fp, time.time(), pending, json.dumps(skills or [])))


def record(home, session: str, trigger: str, built: Built, *, harness: str, roots, agent: str = "", source: str = "",
           keep_state: bool = True, key: str = "") -> bool:
    """Log one delivery (the event) and remember what the session now holds (the state). The session (or, with *key*, the subagent
    inside it) now holds exactly the stage-0 rules this text printed, and the hook pushes it the rest (``shapa.baseline``).
    Never raises."""
    try:
        if home is None or not db.exists(home):
            return False
        refs = list(built.refs)
        data = {"trigger": trigger, "harness": harness, "n": len(refs), "chars": len(built.text), "refs": refs,
                "skills": built.skills[:6]}
        if agent:
            data["agent"] = str(agent)[:40]
        if source:
            data["source"] = str(source)[:20]
        blob = json.dumps(data, sort_keys=True)
        while len(blob) > DATA_MAX and refs:
            refs = refs[:max(0, len(refs) - 20)]
            data.update(refs=refs, refs_cut=len(built.refs) - len(refs))
            blob = json.dumps(data, sort_keys=True)
        conn = _conn(home)
        if conn is None:
            return False
        try:
            conn.execute("INSERT INTO m_events(ts, kind, session, ref, val, data) VALUES (?,?,?,?,?,?)",
                         (metrics._iso(metrics._utc()), KIND, str(session or "")[:8], trigger, float(len(refs)), blob))
            if keep_state and session:
                _put_state(conn, session, digest=built.digest, fp=fingerprint(roots), skills=built.skills)
            if key != "-" and (key or session):
                from shapa import baseline

                baseline.mark(conn, key or session[:120], built.refs)
            conn.commit()
        finally:
            conn.close()
        if trigger == "compact" and session:   # the scoped records went with the context: the hook delivers them again
            from shapa import scope

            scope.rearm(home, session)
        return True
    except Exception:
        return False


def _mark_pending(home, session: str, roots) -> None:
    """Remember that this session's context is about to be compacted: the next hook that can inject delivers."""
    conn = _conn(home)
    if conn is None:
        return
    try:
        old = conn.execute("SELECT digest, fp, skills FROM s_reload WHERE session = ?", (session[:80],)).fetchone()
        conn.execute("INSERT OR REPLACE INTO s_reload(session, digest, fp, ts, pending, skills) VALUES (?,?,?,?,1,?)",
                     (session[:80], old["digest"] if old else "", old["fp"] if old else "", time.time(),
                      old["skills"] if old else "[]"))
        conn.commit()
    finally:
        conn.close()


def _touch(home, session: str) -> None:
    conn = _conn(home)
    if conn is None:
        return
    try:
        conn.execute("UPDATE s_reload SET ts = ? WHERE session = ?", (time.time(), session[:80]))
        conn.commit()
    finally:
        conn.close()


def note_start(roots, session: str, source: str, text: str, *, harness: str = "claude-code") -> None:
    """Called by ``shapa bootstrap`` after it printed a session start (*text*): log it and remember what it
    loaded, so a later prompt can tell nothing changed. Uses what the build just printed; never raises."""
    try:
        from shapa import bootstrap

        home = metrics.home_of(roots)
        loaded = bootstrap._LOADED
        if home is None or not session or not (loaded["p"] or loaded["all"]):
            return
        # the rules the PRINTED text holds: a cap that cut one after the build leaves it owed, to be pushed later
        printed = bootstrap.printed_p(text)
        kept = min(loaded["head"], printed if printed is not None else 0)
        refs = refs_of(loaded["p"][:kept])
        record(home, session, "start", Built(text, refs, digest_of(refs_of(loaded["all"]))), harness=harness, roots=roots, source=source)
    except Exception:
        pass


def note_final(roots, session: str, text: str) -> None:
    """A reload was marked as holding every rule it built; *text* is what was printed after the hook cap. When the cap cut a rule, the session
    holds only the ones left (the rest is pushed). Never raises."""
    try:
        from shapa import baseline, bootstrap

        home = metrics.home_of(roots)
        loaded = bootstrap._LOADED
        printed = bootstrap.printed_p(text)
        if home is None or not session or printed is None or printed >= loaded["head"]:
            return
        conn = _conn(home)
        if conn is None:
            return
        try:
            baseline.mark(conn, session[:120], refs_of(loaded["p"][:printed]))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def compact_text(start, session: str, roots, *, source: str = "compact", harness: str = "claude-code") -> str:
    """The text ``shapa bootstrap`` prints for a SessionStart whose source is ``compact``: the lean reload, logged.
    "" when there is nothing to say (the caller falls back to the session start)."""
    home = metrics.home_of(roots)
    state = get_state(home, session) if home is not None and session else None
    try:
        skills = json.loads((state or {}).get("skills") or "[]")
    except ValueError:
        skills = []
    built = build(start, "compact", fallback_skills=skills, roots=roots)
    if built is None:
        return ""
    record(home, session, "compact", built, harness=harness, roots=roots, source=source)
    return built.text


# ---- the decision a prompt or a tool call makes ---------------------------------------------------------------

def _decide(home, roots, session: str) -> str:
    """Which trigger fires for this session now, or "" when the context already holds the current rules."""
    state = get_state(home, session)
    if state is None:
        return "start"            # no session start was ever delivered (it failed, or this session predates the hook)
    if state["pending"]:
        return "compact"
    if time.time() - float(state["ts"]) > _gap():
        return "task"
    if fingerprint(roots) != state["fp"]:
        return "rules"            # a database changed: a rule may have; the digest decides in `_deliver`
    return ""


def _deliver(start, roots, home, session: str, trigger: str, *, prompt: str, harness: str) -> Built | None:
    """Build the reload for *trigger*; for a ``rules`` trigger, only when the digest of the rules really changed."""
    state = get_state(home, session) or {}
    try:
        skills = json.loads(state.get("skills") or "[]")
    except ValueError:
        skills = []
    built = build(start, trigger, prompt=prompt, fallback_skills=skills, roots=roots)
    if built is None:
        return None
    if trigger == "rules" and built.digest == state.get("digest"):
        conn = _conn(home)
        if conn is not None:
            try:
                conn.execute("UPDATE s_reload SET fp = ?, ts = ? WHERE session = ?", (fingerprint(roots), time.time(), session[:80]))
                conn.commit()
            finally:
                conn.close()
        return None
    record(home, session, trigger, built, harness=harness, roots=roots)
    return built


def _envelope(event: str, text: str) -> str:
    return json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}) + "\n"


def hook(data: dict) -> str:
    """The hook's output for one payload ("" prints nothing). Claude Code and Cursor payloads are told apart by
    their event names."""
    if not isinstance(data, dict):
        return ""
    event = str(data.get("hook_event_name") or "")
    cursor = event[:1].islower() and event.lower() in _CURSOR_EVENTS
    if cursor:
        return _cursor(data, event.lower())
    session = str(data.get("session_id") or "")
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else None
    roots = config.wiki_roots(cwd)
    home = metrics.home_of(roots)
    if home is None:
        return ""
    if event == "SubagentStart":
        built = build(cwd, "subagent", roots=roots)
        if built is None:
            return ""
        from shapa import baseline

        record(home, session, "subagent", built, harness="claude-code", roots=roots,
               agent=str(data.get("agent_type") or data.get("agent_id") or ""), keep_state=False,
               key=baseline.session_key(data) if data.get("agent_id") else "-")   # no agent id: never reset the parent's marks
        return _envelope("SubagentStart", built.text)
    if event != "UserPromptSubmit" or not session:
        return ""
    prompt = data.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip() or prompt.lstrip().startswith("/compact"):
        return ""
    from shapa import serial

    if serial.is_bare(prompt):
        return ""                 # the serial hook starts that task with its own bundle
    trigger = _decide(home, roots, session)
    if not trigger:
        _touch(home, session)
        return ""
    built = _deliver(cwd, roots, home, session, trigger, prompt=prompt, harness="claude-code")
    return _envelope("UserPromptSubmit", built.text) if built else ""


def _cursor(data: dict, event: str) -> str:
    session = str(data.get("conversation_id") or "")
    roots_dirs = data.get("workspace_roots")
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else (
        roots_dirs[0] if isinstance(roots_dirs, list) and roots_dirs and isinstance(roots_dirs[0], str) else None)
    if not session:
        return ""
    roots = config.wiki_roots(cwd)
    home = metrics.home_of(roots)
    if home is None:
        return ""
    kind = _CURSOR_EVENTS[event]
    if kind == "mark":
        _mark_pending(home, session, roots)
        return "{}\n"
    if kind == "subagent":
        return ""                 # its output has no context field (checked 2026-12-10)
    if kind == "start":
        built = build(cwd, "start", roots=roots)
        if built is None:
            return ""
        record(home, session, "start", built, harness="cursor", roots=roots)
        return json.dumps({"additional_context": built.text}) + "\n"
    trigger = _decide(home, roots, session)
    if not trigger:
        from shapa import baseline

        pushed = baseline.push(home, roots, session[:120])   # the stage-0 rules the start could not hold
        return json.dumps({"additional_context": pushed}) + "\n" if pushed else ""
    built = _deliver(cwd, roots, home, session, trigger, prompt="", harness="cursor")
    return json.dumps({"additional_context": built.text}) + "\n" if built else ""


# ---- the MCP tool and the CLI ----------------------------------------------------------------------------------

def tool(cwd, text: str = "", session: str = "", after: str = "") -> dict:
    """The local MCP tool ``reload``: the lean reload for the task *text*, logged with trigger ``tool``, its stage-0 rules in a page of at most
    :data:`TOOL_BUDGET` characters. With *after* (the rule id the MORE line of the page before names) the next page of the stage-0 rules
    instead; the last page has no MORE line."""
    roots = config.wiki_roots(cwd)
    if after:
        try:
            page = more(cwd, after, trigger="tool", roots=roots)
        except ValueError as exc:
            return {"text": f"invalid: {exc}", "rules": 0, "error": True}
        return {"text": page.text if page else "", "rules": len(page.refs) if page else 0}
    built = build(cwd, "tool", prompt=text, roots=roots, budget=TOOL_BUDGET, hook_cap=TOOL_BUDGET + 200, pull=True)
    if built is None:
        return {"text": "", "rules": 0}
    record(metrics.home_of(roots), session, "tool", built, harness="mcp", roots=roots, keep_state=bool(session))
    return {"text": built.text, "rules": len(built.refs)}


def events(home, last: int = 20) -> list[dict]:
    rows = metrics.events(home, KIND)[-max(1, last):]
    out = []
    for r in reversed(rows):
        try:
            d = json.loads(r["data"] or "{}")
        except ValueError:
            d = {}
        out.append({"ts": r["ts"], "session": r["session"], **{k: d.get(k) for k in ("trigger", "harness", "n", "chars", "refs", "skills", "agent", "source")}})
    return out


_CURSOR_HOOKS = {
    "version": 1,
    "hooks": {
        "sessionStart": [{"command": "shapa reload --hook", "timeout": 10}],
        "preCompact": [{"command": "shapa reload --hook", "timeout": 10}],
        "postToolUse": [{"command": "shapa reload --hook", "timeout": 10}],
    },
}


def main(argv: list[str] | None = None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["--hook"]:
        out = ""
        try:
            raw = json.load(sys.stdin)
            out = "" if os.environ.get("SHAPA_RELOAD") == "0" else hook(raw if isinstance(raw, dict) else {})
        except Exception:
            out = ""              # a hook never blocks a prompt or a tool call
        if out:
            sys.stdout.write(out)
        sys.exit(0)
    from shapa.ledger import CommandError, run

    p = argparse.ArgumentParser(prog="shapa reload", description="Reload the standing rules into a context.")
    p.add_argument("--cwd", default=None)
    sub = p.add_subparsers(dest="cmd")
    s_show = sub.add_parser("show", help="print the reload text a session would get now (records nothing)")
    s_show.add_argument("--trigger", default="task", choices=TRIGGERS)
    s_show.add_argument("--prompt", default="", help="the task text, for the skills line")
    s_show.add_argument("--after", default="", help="the next page of the stage-0 rules, after this rule (a MEMPM MORE line names it)")
    s_log = sub.add_parser("log", help="the last reloads and the rules each loaded")
    s_log.add_argument("--last", type=int, default=10)
    s_log.add_argument("--json", action="store_true")
    s_hooks = sub.add_parser("hooks", help="the hooks file that wires the reload")
    s_hooks.add_argument("harness", choices=["cursor"])
    args = p.parse_args(argv)

    def go(_argv):
        if args.cmd == "hooks":
            print(json.dumps(_CURSOR_HOOKS, indent=2))
            return 0
        if args.cmd == "log":
            home = metrics.home_root(args.cwd)
            if home is None:
                raise CommandError("no wiki with a database here")
            rows = events(home, args.last)
            if args.json:
                print(json.dumps(rows))
                return 0
            for r in rows:
                refs = r["refs"] or []
                more = f" (+{len(refs) - 8} more)" if len(refs) > 8 else ""
                print(f"{r['ts']} {r['trigger']:<8} {r['harness'] or '-':<11} session {r['session'] or '-':<8} "
                      f"{r['n']} rules {r['chars']} chars: {' '.join(refs[:8])}{more}")
            return 0
        if getattr(args, "after", ""):
            try:
                built = more(args.cwd, args.after, trigger=args.trigger)
            except ValueError as exc:
                raise CommandError(str(exc))
        else:
            built = build(args.cwd, getattr(args, "trigger", "task"), prompt=getattr(args, "prompt", ""))
        print(built.text if built else "")
        return 0

    run(go, argv)


if __name__ == "__main__":
    main()
