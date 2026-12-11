"""Side-by-side parity: every input the private guard engine's tests use, run through the old and the new engine.

    python -m tests.guard.parity --old PATH_TO_PRIVATE_CHECKOUT --unexplained 0 [--private DIR] [--export DIR]

The old test suites (guard, CLI policy, browser guard, redaction) run unchanged and unmodified, in this process, with the
old entry points wrapped: each call the old tests make is answered by the old engine as before and ALSO replayed
through the new one, at that moment, against the same temporary files, repositories and environment the old test set
up. So nothing is reconstructed after the fact: the two engines see the same world. Every call is a record
(``area``, the payload with its temporary paths made generic, the old decision, the new one); a difference is
*explained* when an entry of :data:`EXPLANATIONS` (or of the private ``explained.json``) names it, else *unexplained*.
The exit status is 1 when more are unexplained than ``--unexplained`` allows.

The old checkout is only read: no byte code is written (``sys.dont_write_bytecode``), nothing is imported from it
except by path, and the old tests keep their files in their own temporary directories.

``--private DIR`` names a folder with ``policy/`` (private packs the new engine loads, as the operator's wiki would),
and ``explained.json`` (more explanations, for differences that name private tools). ``--export DIR`` writes the
records: ``all.json`` (everything, for the private corpus) and ``public.json`` (only those without a private term in
them, for ``tests/guard/corpus/``).
"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import io
import json
import os
import re
import sys
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path

SUITES = (("guard", "guard_test"), ("cli", "cli_policy_test"), ("browser", "browser_guard_test"),
          ("redact", "mcp_redact_test"))
TMP_RE = re.compile(r"(?:/tmp|/var/tmp|/private/var/folders/[^/]+/[^/]+/T)/(?:claude[^/]*/)?(?:tmp[a-z0-9_]{6,12}|pytest-[^/]+)")
#: Words that must not reach the public corpus. They come from ``terms.txt`` (one per line) in the ``--private`` folder, so
#: they are written nowhere in this repository; with no file nothing is public.
PRIVATE_TERMS = re.compile(r"(?!)")
CODEX_TOOLS = {"shell_command", "exec_command", "apply_patch"}


# -- explanations ------------------------------------------------------------------------------------------------------
# A difference between the engines that is intended. Each entry: id, why (a sentence), and a predicate over the record.
# Private explanations (that name a private tool) live in the private folder's explained.json as
# {"id", "why", "area", "rule", "old", "new", "match"} with the same fields tested by `matches`.


def _text(record) -> str:
    return json.dumps(record["payload"], sort_keys=True)


EXPLANATIONS: list = [
    {"id": "new guard: harness config files (J216)", "area": "guard", "old": "allow", "new": "deny", "rule": "protect.harness-config",
     "why": "the old engine let an agent write a harness's settings and hook files; the new one refuses it (J216)"},
    {"id": "new guard: default branch push (J212)", "area": "cli", "old": "allow", "new": "deny", "rule": "git.default-branch",
     "why": "the old engine allowed a push to the default branch; the new one denies it (spec A.6)"},
    {"id": "a name in shapa's directory beyond the owned ones", "area": "guard", "old": "deny", "new": "allow",
     "test": "test_the_token_directory_is_never_an_agent_write_target", "match": r"\.shapa/(new|sub)|rd/other",
     "why": "the new engine protects what the operator owns in shapa's directory by name (login, token, registry, prompts, "
            "harness and guard state), not every name there: the default global wiki and skills live beside them"},
    {"id": "a sibling of the login file is not a token", "area": "guard", "old": "deny", "new": "allow",
     "test": "test_an_argument_naming_the_token_directory_or_its_ancestor_is_refused", "match": r"remote\.json\.bak",
     "why": "the old rule refused any argument inside the token directory except the login file itself; the new one names "
            "the token files and the directory (and its ancestors), and a sibling backup of the login file holds no token"},
    {"id": "a listing shows names, not contents", "area": "guard", "old": "deny", "new": "allow", "match": r'"tool_name": "Glob"',
     "why": "Glob and list tools show names only (secrets.toml listing_tools); the old engine also refused to list the "
            "harness credential files and the device token by place"},
    {"id": "audit F38 B5: an extraction or a patch whose list cannot be read, into the workspace root", "area": "guard",
     "old": "allow", "new": "deny", "rule": "shell.dynamic-write-target",
     "match": r'"command": "(unzip x\.zip|tar -?xf x\.tar|patch f p\.diff|cpio -i < x\.cpio|bsdcpio -i < x\.cpio|7z x x\.7z)"',
     "why": "an archive or a diff that is missing or unreadable may hold any member name (a harness hook file, a git hook), so "
            "extracting it into the workspace root, or a patch whose diff is not named, is refused"},
    {"id": "audit F38 S3: a launch directory that is the home directory is no write scope", "area": "guard",
     "old": "allow", "new": "deny", "rule": "core.write-outside-roots", "match": r'"cwd": "@TMP@/home"',
     "why": "the old test launches in the home directory itself; the new engine drops a launch root that is the home "
            "directory, the filesystem root or a directory above it, so a write there needs a policy root"},
    {"id": "audit F38 S6: sqlite3 and duckdb SQL is inline code", "area": "guard", "old": "allow", "new": "deny",
     "rule": "shell.inline-interpreter-code", "match": r'"command": "sqlite3 ',
     "why": "SQL that attaches, reads or writes files (readfile, ATTACH, .dump) opens files this check cannot list"},
    {"id": "test builds its own pattern set", "area": "url", "old": "deny", "new": "allow",
     "test": "test_settings_root_safe_subpath_allowlist_mechanism",
     "why": "the old test swaps in a pattern set of its own to try the safe-subpath mechanism; the shipped patterns do not name "
            "that host. The mechanism is tested in tests/guard/test_web.py with a private pack"},
]


def matches(entry: dict, record: dict) -> bool:
    for key in ("area", "rule", "old", "new", "suite", "test"):
        if key in entry and entry[key] != record.get(key):
            return False
    pattern = entry.get("match")
    return not pattern or re.search(pattern, _text(record)) is not None


def explained(record: dict, entries: list) -> str | None:
    for entry in entries:
        if matches(entry, record):
            return entry["id"]
    return None


# -- loading the old engine --------------------------------------------------------------------------------------------


def load_old(checkout: Path):
    runtime = checkout / "scripts" / "runtime"
    if not (runtime / "guard.py").is_file():
        raise SystemExit(f"{runtime}/guard.py not found: --old must name the private checkout")
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    sys.path.insert(0, str(runtime))
    return runtime


# -- the new engine, behind the same call shape ---------------------------------------------------------------------------


class NewEngine:
    def __init__(self):
        from shapa.guard import engine, event as ev, packs, web
        self.engine, self.ev, self.packs, self.web = engine, ev, packs, web

    def harness_for(self, payload: dict) -> str:
        tool = str(payload.get("tool_name", ""))
        if tool in CODEX_TOOLS:
            return "codex"
        if tool and tool == tool.lower() and not tool.startswith("mcp") and tool not in ("shell",):
            return "opencode" if tool in ("bash", "write", "edit", "read", "grep", "glob", "patch") else "claude"
        return "claude"

    def pre(self, payload: dict):
        harness = self.harness_for(payload)
        try:
            event = self.ev.normalize(harness, self._translate(harness, payload))
        except self.ev.Malformed as error:
            return self.ev.Decision(self.ev.DENY, f"malformed: {error}", "event.malformed")
        return self.engine.decide(event)

    def _translate(self, harness: str, payload: dict) -> dict:
        """The old tests speak Claude's payload for every tool; OpenCode and Codex name things differently."""
        if harness == "opencode":
            data = dict(payload.get("tool_input") or {})
            if "file_path" in data:
                data["filePath"] = data.pop("file_path")
            return {"tool": payload["tool_name"], "args": data, "cwd": payload.get("cwd")}
        return payload

    def post(self, payload: dict):
        roots = os.environ.get("BROWSER_GUARD_SECRET_ROOTS")
        roots = [r for r in roots.split(os.pathsep) if r] if roots else None
        return self.web.post("claude", {**payload, "session_id": payload.get("session_id", "")},
                             self.packs.load_default().tables, roots=roots)

    def reset_state(self) -> None:
        """Each old test starts with an empty tab state of its own; so does the new engine's."""
        state = Path(os.environ["SHAPA_GUARD_STATE"])
        if state.is_dir():
            for path in state.iterdir():
                path.unlink()

    def seed_tabs(self, state: dict) -> None:
        tabs = {f":{tab}": {"known": bool(e.get("known")), "secret": bool(e.get("secret")),
                            "host_hash": e.get("host_hash"), "updated_at": time.time()}
                for tab, e in state.items() if isinstance(e, dict)}
        self.web.save_tabs(tabs)


# -- recording -----------------------------------------------------------------------------------------------------------


class Recorder:
    def __init__(self, new: NewEngine):
        self.new, self.records, self.current = new, [], ("", "")

    def generic(self, value):
        return json.loads(TMP_RE.sub("@TMP@", json.dumps(value, default=str)))

    def add(self, area: str, kind: str, payload, old, new_verdict: str, new_rule: str, new_reason: str = "", old_reason=None):
        suite, test = self.current
        self.records.append({
            "area": area, "kind": kind, "suite": suite, "test": test, "payload": self.generic(payload),
            "old": old, "new": new_verdict, "rule": new_rule,
            "old_reason": TMP_RE.sub("@TMP@", old_reason or "")[:300], "new_reason": TMP_RE.sub("@TMP@", new_reason)[:900]})


@contextlib.contextmanager
def same_world(module):
    """The new engine reads the home directory and the global wiki from the environment; the old tests move them by
    patching ``Path.home`` and the old module's own lookup, so the new call is made with the same ones."""
    changes = {"HOME": str(Path.home())}
    lookup = getattr(module, "global_shapa", None)
    if callable(lookup):
        with contextlib.suppress(Exception):
            changes["SHAPA_MEMORY"] = str(lookup())
    saved = {key: os.environ.get(key) for key in changes}
    os.environ.update(changes)
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def wrap_pre(recorder: Recorder, module, area: str, function: str, pre_for_new):
    original = getattr(module, function)

    def mirrored(*args, **kwargs):
        payload = args[0]
        result = original(*args, **kwargs)
        try:
            with same_world(module):
                decision = recorder.new.pre(pre_for_new(payload))
            verdict, rule, reason = decision.verdict, decision.rule, decision.reason
        except BaseException as error:  # a crash of the new engine is itself a finding
            verdict, rule, reason = "crash", type(error).__name__, str(error)
        recorder.add(area, "pre", payload, "deny" if result else "allow", verdict, rule, reason, result)
        return result
    setattr(module, function, mirrored)


def wrap_browser(recorder: Recorder, module):
    original_pre, original_decide, original_save = module.pre_decide, module.decide, module.save_state

    def pre_decide(payload, patterns):
        result = original_pre(payload, patterns)
        try:
            decision = recorder.new.pre(payload)
            verdict, rule, reason = decision.verdict, decision.rule, decision.reason
        except BaseException as error:
            verdict, rule, reason = "crash", type(error).__name__, str(error)
        recorder.add("browser", "pre", payload, "deny" if result else "allow", verdict, rule, reason, result)
        return result

    def decide(payload):
        if payload.get("hook_event_name") == "PostToolUse":
            with contextlib.suppress(BaseException):
                recorder.new.post(payload)
        return original_decide(payload)

    def save_state(state):
        with contextlib.suppress(BaseException):
            recorder.new.seed_tabs(state)
        return original_save(state)

    module.pre_decide, module.decide, module.save_state = pre_decide, decide, save_state


def wrap_redact(recorder: Recorder, module):
    original = module.decide

    def decide(payload):
        result = original(payload)
        try:
            body = recorder.new.post(payload)
        except BaseException as error:
            body = {"error": f"{type(error).__name__}: {error}"}

        def shape(answer):
            if answer is None:
                return None
            inner = answer.get("hookSpecificOutput", answer) if isinstance(answer, dict) else answer
            return inner.get("updatedToolOutput") if isinstance(inner, dict) else inner
        old_out, new_out = shape(result), shape(body)
        recorder.add("redact", "post", payload, "changed" if result else "same",
                     "changed" if body else "same", "", json.dumps(new_out, default=str)[:300] if body else "",
                     json.dumps(old_out, default=str)[:300] if result else "")
        recorder.records[-1]["same_output"] = _mask_labels(old_out) == _mask_labels(new_out)
        return result
    module.decide = decide


def _mask_labels(value):
    return json.loads(re.sub(r"\[REDACTED[^\]]*\]", "[R]", json.dumps(value, default=str)))


def wrap_urls(recorder: Recorder, module):
    original = module.is_secret_url

    def is_secret_url(url, patterns):
        result = original(url, patterns)
        try:
            mine = recorder.new.web.is_secret_url(url, recorder.new.web.Rules(recorder.new.packs.load_default().tables))
        except BaseException as error:
            mine = f"crash {type(error).__name__}"
        recorder.add("url", "url", {"url": url}, "deny" if result else "allow", "deny" if mine is True else "allow" if mine is False else mine, "")
        return result
    module.is_secret_url = is_secret_url


class Collecting(unittest.TextTestResult):
    recorder: Recorder

    def startTest(self, test):
        self.recorder.current = (type(test).__module__, test._testMethodName)
        self.recorder.new.reset_state()
        super().startTest(test)


def run_suites(recorder: Recorder, runtime: Path):
    quiet = io.StringIO()
    outcome = {}
    for area, module_name in SUITES:
        test_module = importlib.import_module(module_name)
        if area in ("guard", "cli"):
            wrap_pre(recorder, test_module.guard, "guard" if area == "guard" else "cli", "decide", lambda payload: payload)
        elif area == "browser":
            wrap_browser(recorder, test_module.browser_guard)
            wrap_urls(recorder, test_module.browser_guard)
        else:
            wrap_redact(recorder, test_module.mcp_redact)
        suite = unittest.defaultTestLoader.loadTestsFromModule(test_module)
        Result = type("Result", (Collecting,), {"recorder": recorder})
        result = unittest.TextTestRunner(stream=quiet, resultclass=Result, verbosity=0).run(suite)
        outcome[module_name] = {"ran": result.testsRun, "failures": len(result.failures), "errors": len(result.errors),
                                "skipped": len(result.skipped)}
    return outcome


# -- comparing ---------------------------------------------------------------------------------------------------------


def differs(record: dict) -> bool:
    if record["kind"] == "post":
        return record["old"] != record["new"] or record.get("same_output") is False
    return record["old"] != record["new"]


def is_public(record: dict) -> bool:
    return bool(PRIVATE_TERMS.pattern != "(?!)") and not PRIVATE_TERMS.search(json.dumps(record))


def load_private_terms(folder) -> None:
    global PRIVATE_TERMS
    path = Path(folder) / "terms.txt" if folder else None
    words = [w.strip() for w in path.read_text().splitlines() if w.strip()] if path and path.is_file() else []
    PRIVATE_TERMS = re.compile("|".join(re.escape(w) for w in words), re.I) if words else re.compile(r"(?!)")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tests.guard.parity", description=__doc__.split("\n\n")[0])
    parser.add_argument("--old", required=True, help="the private checkout (read only)")
    parser.add_argument("--unexplained", type=int, default=0, help="most unexplained differences allowed (default 0)")
    parser.add_argument("--private", help="folder with policy/ packs and explained.json")
    parser.add_argument("--export", help="write all.json and public.json here")
    parser.add_argument("--show", type=int, default=25, help="how many unexplained differences to print")
    parser.add_argument("--cases", help="a file of cases for the new engine alone: [{name, tool, input, cwd, expect}]")
    args = parser.parse_args(argv)
    args.export = str(Path(args.export).resolve()) if args.export else None
    args.private = str(Path(args.private).resolve()) if args.private else None

    runtime = load_old(Path(args.old).resolve())
    world = Path(tempfile.mkdtemp(prefix="parity-world-"))
    (world / "home" / ".shapa").mkdir(parents=True)
    (world / "wiki").mkdir()
    os.environ.update({"HOME": str(world / "home"), "SHAPA_MEMORY": str(world / "wiki"),
                       "SHAPA_GUARD_POLICY": str(world / "home" / ".shapa" / "policy.toml"),
                       "SHAPA_GUARD_STATE": str(world / "state")})
    for name in ("CLAUDE_PROJECT_DIR", "SHAPA_PROJECT_DIR", "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        os.environ.pop(name, None)
    entries = list(EXPLANATIONS)
    load_private_terms(args.private)
    if args.private:
        private = Path(args.private)
        if (private / "policy").is_dir():
            os.environ["SHAPA_GUARD_PACKS"] = str(private / "policy")
        if (private / "policy.toml").is_file():
            os.environ["SHAPA_GUARD_POLICY"] = str(private / "policy.toml")
        if (private / "explained.json").is_file():
            entries += json.loads((private / "explained.json").read_text())
    for name in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
        os.environ.setdefault(name, "/dev/null")
    os.chdir(world)

    recorder = Recorder(NewEngine())
    outcome = run_suites(recorder, runtime)

    records = recorder.records
    different = [r for r in records if differs(r)]
    for record in different:
        record["explained"] = explained(record, entries)
    unexplained = [r for r in different if not r["explained"]]
    by_area = Counter(r["area"] for r in records)
    print(f"old suites: " + ", ".join(f"{k} {v['ran']} tests ({v['failures'] + v['errors']} failing, {v['skipped']} skipped)" for k, v in outcome.items()))
    print(f"inputs replayed through both engines: {len(records)} ({', '.join(f'{a} {n}' for a, n in sorted(by_area.items()))})")
    print(f"same decision: {len(records) - len(different)}; different: {len(different)}; "
          f"explained: {len(different) - len(unexplained)}; unexplained: {len(unexplained)}")
    for tag, count in Counter(r["explained"] for r in different if r["explained"]).most_common():
        print(f"  explained by {tag}: {count}")
    for record in unexplained[:args.show]:
        print(f"- [{record['area']}] {record['suite']}.{record['test']}: old {record['old']}, new {record['new']} "
              f"({record['rule']}) {json.dumps(record['payload'])[:220]}")
        print(f"    old: {record['old_reason'][:160]}\n    new: {record['new_reason'][:160]}")
    if args.export:
        out = Path(args.export)
        out.mkdir(parents=True, exist_ok=True)
        (out / "all.json").write_text(json.dumps(records, indent=1, sort_keys=True))
        (out / "public.json").write_text(json.dumps([r for r in records if is_public(r)], indent=1, sort_keys=True))
        print(f"exported {len(records)} records ({sum(1 for r in records if is_public(r))} public) to {out}")
    cases_file = Path(args.cases) if args.cases else (Path(args.private) / "cases.json" if args.private else None)
    wrong = []
    if cases_file and cases_file.is_file():
        cases = json.loads(cases_file.read_text())
        for case in cases:
            decision = recorder.new.pre({"tool_name": case["tool"], "tool_input": case["input"], "cwd": case.get("cwd", str(world))})
            if decision.verdict != case["expect"]:
                wrong.append(case["name"])
                print(f"- case {case['name']}: expected {case['expect']}, got {decision.verdict} ({decision.rule}) {decision.reason[:140]}")
        print(f"new-engine-only cases from {cases_file.name}: {len(cases)} run, {len(wrong)} wrong")
    broken = sum(v["failures"] + v["errors"] for v in outcome.values())
    if broken:
        print(f"note: {broken} old test(s) failed in this harness; a failing old test is not a parity input", file=sys.stderr)
    return 1 if len(unexplained) + len(wrong) > args.unexplained else 0


if __name__ == "__main__":
    sys.exit(main())
