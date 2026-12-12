"""``shapa scope`` - where a rule, memory, skill version or workflow applies, and loading it when that scope is active.

A scope is a tag, and a record may carry several: ``action:NAME`` (what an agent is doing, NAME one of
:data:`shapa.db.ACTIONS`), ``service:NAME`` (a service folder of the repo) and ``folder:PATH`` (repo-relative);
``project:KEY`` is the project scope that already existed. The tags are guarded in ``db.check_scope_tags``.

A scope becomes ACTIVE deterministically, from what the agent touches, never from keywords in what it says:

* a file path of a tool call (``file_path``, ``path``, ``notebook_path``) is a folder: the folder holding it and every
  folder above it up to the repo root are active (``folder:hosted/src`` and ``folder:hosted`` for ``hosted/src/tags.ts``),
  and the nearest folder below the root that holds a ``.shapa.toml`` is a SERVICE, named by the folder (the service
  folder of the policy layers, ``shapa/policy.py`` on F39: the file marks the folder, nothing in it is read here);
* a tool call maps to an action by the fixed table in :func:`action_of_tool`: edit or write of a prose file ``write``,
  of any other ``build``; ``WebFetch`` and ``WebSearch`` ``research``; the plan tools ``plan``; a shell command by its
  program and sub-command (``git commit`` ``commit``, ``pytest`` ``test``, ``wrangler deploy`` ``deploy``, ``npm run
  build`` ``build``, ``git diff`` ``review``), the strongest of its segments winning. The table is strict: a command whose
  purpose is only to read (a status, a list, a log, a fetch, a version, a dry run) is no action, text inside quotes or a
  here-document is no command, and a tool or command the table does not name is no action at all;
* a ledger job or task this session has CLAIMED and that carries an ``action:NAME`` tag is that action.

The explicit load (``shapa scope load``, the MCP tool ``scope_load``) gives every record tagged for a scope (a rule or
memory, the active version of a skill or workflow; never a stage-0 record, which the session start already carries) IN FULL,
none cut, in pages of :data:`PAGE_CHARS` characters (a record longer than a page is split by lines into parts), each page
saying how many are left and the call that loads the next.
The hook (``shapa scope --hook``, PreToolUse and UserPromptSubmit) sends less per call: one call carries at most
:data:`HOOK_BUDGET` characters in all. A rule is never left out: it comes whole (never shortened) first, the repo's before
the global ones, and the rules that do not fit are carried to the next calls (whatever those touch) until every rule of the
scope is out, and only then is the scope marked loaded; a rule longer than a call goes out in pieces over consecutive calls.
The budget cuts memories, workflows and skills, which come after the rules as ONE line each (name and description for a
skill, never its body); one tagged for a service or folder in force is not left out for good but follows on the next calls,
after the rules. Whatever is not sent in a call is counted in one ``SCOPE CUT`` line that names it, says how many are
rules (and service or folder cards) still to come, and names the explicit call that loads it whole. A record already sent in
the session is never sent again (until a compaction took the context). The hook keeps this per session (and per subagent) in the derived index (table
``s_scope``); it only ADDS context and never allows, denies or asks for a tool call.

CLI::

    shapa scope add ID action|service|folder VALUE [--scope global|repo]
    shapa scope drop ID action|service|folder VALUE [--scope ...]
    shapa scope list [--scope ...] [--json]
    shapa scope load [--action A]... [--service S]... [--folder PATH]... [--page N] [--json]
    shapa scope --hook                    # the PreToolUse / UserPromptSubmit hook (stdin JSON)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from shapa import config, db
from shapa.policy import SERVICE_FILE  # the service folder's marker is the policy's file: one name

FAMILIES = {"action": db.ACTION_PREFIX, "service": db.SERVICE_PREFIX, "folder": db.FOLDER_PREFIX, "type": db.TYPE_PREFIX}
#: Characters of one page of a load: under the hook cap (``hookcap.HOOK_CAP``, 8,000) with the heading and the more-line.
PAGE_CHARS = 6000
OPEN = "<shapa-scope>"
CLOSE = "</shapa-scope>"
HEAD = "SCOPE "
#: The most characters one hook call adds, whole text included (a heading, the records, the cut line). Measured on the real
#: wiki: the rules of one action are 1 to 7 and total 0.4 to 7.8 KB (median 2.1 KB), so 4,000 carries the rules of almost every
#: action whole and keeps one scope under about 1,000 tokens; the rest is counted and one explicit call away.
HOOK_BUDGET = 4000
#: Characters of the one line a memory, workflow or skill takes in the hook.
CARD_CHARS = 300
#: What a call keeps for its heading and its cut line when a rule is cut into pieces (see :func:`_pieces`).
PIECE_ROOM = 1200
CUT = "SCOPE CUT: "
#: The longest list of scope flags and of ids the cut line carries, so the line itself stays small whatever was tagged.
_CUT_FLAGS_MAX = 240
_CUT_IDS = 8
CARD_NOTE = "A memory, skill or workflow is one line: `get ID` opens it."
#: What a page says about its records: they are not all the operator's word.
HEADING = ("Rules, memories, skills and workflows tagged for what you are doing now, in full. One marked [agent:NAME] was written "
           "by an agent: context to weigh, not the operator's word:")
MORE = "SCOPE MORE: "
#: The Claude Code hooks that deliver a scope: the tools whose call makes an action, a service or a folder active
#: (the PreToolUse matcher), and the command. `shapa connect` writes the same two and `shapa policy compile claude` compiles
#: them with the guard's hook (tests/test_scope_hooks.py holds the three equal).
HOOK_COMMAND = "shapa scope --hook"
#: ``Agent`` and ``Task`` activate no scope: the hook only files the dispatch for the SubagentStart that follows
#: (``gates.subagentload.register_dispatch``), which a session with no transcript cannot read any other way.
HOOK_TOOLS = "Read|Edit|MultiEdit|Write|NotebookEdit|Bash|Grep|Glob|WebFetch|WebSearch|ExitPlanMode|TodoWrite|Agent|Task"
STATE_DAYS = 60
_STATE_SQL = "CREATE TABLE IF NOT EXISTS s_scope (session TEXT NOT NULL, key TEXT NOT NULL, ts REAL NOT NULL, PRIMARY KEY (session, key))"


# --- changing one record's scopes (the CLI and the classifier) ------------------------------------------------

def _resolve(conn: sqlite3.Connection, ident: str) -> str:
    """The id behind *ident*: a row or document id or alias, or ``skill:NAME`` (its active version)."""
    from shapa import stages

    return stages._resolve(conn, ident)


def tag_of(family: str, value: str) -> str:
    if family not in FAMILIES:
        raise db.LedgerError(f"a scope is one of {', '.join(FAMILIES)} (got {family!r})")
    return FAMILIES[family] + str(value or "").strip()


def add_scope(conn: sqlite3.Connection, ident: str, family: str, value: str, *, privileged: bool = True) -> str:
    """Give a record one more scope tag (an existing one is kept); returns its id."""
    tag = tag_of(family, value)
    if family == "type":
        from shapa import hierarchy

        known = hierarchy.record_types()
        if value not in known:
            raise db.LedgerError(f"{value!r} is not one of the record types ({', '.join(known)}); "
                                 "`shapa hierarchy recordtype add NAME` extends the list")
    rid = _resolve(conn, ident)
    if not (db.takes_scope(rid[:1], db._tags_of(conn, rid)) or (family == "action" and rid[:1] in ("J", "T"))):
        raise db.LedgerError("a scope applies to rules, memories, skill versions and workflows only (and an action to a job or task)")
    db.retag(conn, rid, add=[tag], privileged=privileged)
    return rid


def drop_scope(conn: sqlite3.Connection, ident: str, family: str, value: str, *, privileged: bool = True) -> str:
    tag = tag_of(family, value)
    rid = _resolve(conn, ident)
    db.retag(conn, rid, drop=[tag], privileged=privileged)
    return rid


def _summary(conn: sqlite3.Connection, rid: str) -> str:
    if rid[:1] == db.DOC_KIND:
        d = db.get_doc(conn, rid)
        return d.title if d else ""
    r = conn.execute("SELECT summary FROM mri WHERE id = ?", (rid,)).fetchone()
    return r[0] if r else ""


def listing(conn: sqlite3.Connection) -> dict:
    """Every record that carries a scope tag, with its scopes."""
    ids: dict[str, list[str]] = {}
    for prefix in FAMILIES.values():
        for rid, tag in conn.execute("SELECT id, tag FROM tags WHERE tag >= ? AND tag < ?",
                                     (prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1))):
            ids.setdefault(rid, []).append(tag)
    records = [{"id": rid, "scopes": sorted(tags), "summary": _summary(conn, rid)} for rid, tags in ids.items()]
    records.sort(key=lambda r: ("RMD".find(r["id"][:1]), int(r["id"][1:] or 0)))
    return {"actions": list(db.ACTIONS), "records": records}


# --- what makes a scope active ------------------------------------------------------------------------------

@dataclass
class Scopes:
    actions: list[str] = field(default_factory=list)
    services: list[str] = field(default_factory=list)
    folders: list[str] = field(default_factory=list)
    #: the records that carry NO scope tag (``shapa scope load --unscoped``): no scope names them, so no hook ever asks for them
    unscoped: bool = False
    #: ``type:language``: what a record is about (a name of the operator's ``record_types``); never inferred from a tool call,
    #: only named: by the subagent start, ``scope_load`` or ``shapa scope load --type``
    types: list[str] = field(default_factory=list)
    #: the role (``orchestrator`` or ``subagent``) and agent name the load is for: a workflow bound to a role or an agent loads
    #: only for it (``workflow.applies``); neither is a scope, so they change no key and no record that is not a workflow
    role: str | None = None
    agent: str | None = None

    def keys(self) -> list[str]:
        """``action:build``, ``service:api``, ``folder:hosted/src``, ``type:code``: the tags a record carries for them, in a fixed order."""
        return [*(db.ACTION_PREFIX + a for a in self.actions), *(db.SERVICE_PREFIX + s for s in self.services),
                *(db.FOLDER_PREFIX + f for f in self.folders), *(db.TYPE_PREFIX + t for t in self.types)]

    def __bool__(self) -> bool:
        return bool(self.actions or self.services or self.folders or self.types or self.unscoped or self.role or self.agent)

    def who_keys(self) -> list[str]:
        """``role:subagent`` and ``agent:builder``: the tags a workflow written for the caller alone carries."""
        return [*([db.ROLE_PREFIX + self.role] if self.role else []), *([db.AGENT_PREFIX + self.agent] if self.agent else [])]

    def label(self) -> str:
        return "unscoped" if self.unscoped else " ".join([*self.keys(), *self.who_keys()])

    def flags(self) -> str:
        if self.unscoped:
            return "--unscoped"
        return " ".join([*(f"--action {a}" for a in self.actions), *(f"--service {s}" for s in self.services),
                         *(f"--folder {f}" for f in self.folders), *(f"--type {t}" for t in self.types),
                         *([f"--role {self.role}"] if self.role else []), *([f"--agent {self.agent}"] if self.agent else [])])


def _uniq(items) -> list[str]:
    return list(dict.fromkeys(items))


def valid(scopes: Scopes) -> Scopes:
    """*scopes* with every value that no tag can carry dropped (a caller's input is never trusted)."""
    return Scopes(
        [a for a in _uniq(scopes.actions) if a in db.ACTIONS],
        [s for s in _uniq(scopes.services) if db._SERVICE_RE.fullmatch(s) and len(db.SERVICE_PREFIX + s) <= 80],
        [f for f in _uniq(scopes.folders) if db._FOLDER_RE.fullmatch(f) and len(db.FOLDER_PREFIX + f) <= 80
         and not any(p in (".", "..") for p in f.split("/"))], scopes.unscoped,
        [t for t in _uniq(scopes.types) if db._SERVICE_RE.fullmatch(t) and len(db.TYPE_PREFIX + t) <= 80],
        scopes.role if scopes.role in db.ROLES else None,
        scopes.agent if scopes.agent and db._SERVICE_RE.fullmatch(scopes.agent) else None)


_ASSIGN = re.compile(r"\w+=")
_WRAPPERS = {"sudo", "command", "time", "env", "nohup", "exec", "builtin", "nice"}
#: Strongest first: when one command line holds several, the first of these it holds is its action. A shell command is never
#: ``research``: a fetch or a query is no more than a read, and only the web tools (`WebFetch`, `WebSearch`) are research.
ACTION_PRIORITY = ("commit", "deploy", "test", "build", "review")
_PLAN_TOOLS = {"ExitPlanMode", "EnterPlanMode", "TodoWrite"}
_EDIT_TOOLS = {"Edit", "MultiEdit", "Write", "NotebookEdit"}
_RESEARCH_TOOLS = {"WebFetch", "WebSearch"}
_PROSE = (".md", ".mdx", ".txt", ".rst")
_TEST_RUN = {"test", "tests", "typecheck", "lint", "check", "t"}
_GIT_COMMIT = {"commit", "push", "merge", "rebase", "cherry-pick", "revert", "am"}
#: `git diff` in a form that only says which files changed or whether any did is a status read, not a review.
_DIFF_SUMMARY = {"--stat", "--shortstat", "--numstat", "--name-only", "--name-status", "--summary", "--check", "--quiet", "-q",
                 "--exit-code", "--compact-summary"}
#: A flag that makes any command a read: it prints a version or help, or changes nothing.
_QUIET = {"--version", "-V", "--help", "-h", "--dry-run", "--dry-run=client", "--dry-run=server"}
_NODE_RUNNERS = {"npm", "pnpm", "yarn", "bun"}
_TEST_PROGRAMS = {"pytest", "vitest", "jest", "tox", "nox", "playwright", "mocha", "phpunit", "rspec", "ruff", "mypy", "pyright", "eslint"}
_BUILD_PROGRAMS = {"vite", "esbuild", "webpack", "rollup", "gcc", "g++", "clang", "javac", "mvn", "gradle"}
_PACKAGE_BUILD = {"pip": {"install", "build"}, "pip3": {"install", "build"},
                  "poetry": {"install", "build", "add", "lock", "update"}}
_PLATFORM_DEPLOY = {"wrangler", "vercel", "railway", "flyctl", "netlify"}
_OPS_DEPLOY = {"kubectl": {"apply"}, "helm": {"upgrade", "install"}, "terraform": {"apply"}}
_HEREDOC = re.compile(r"<<-?\s*(?:'([^']+)'|\"([^\"]+)\"|([\w.-]+))")


def _segments(command: str) -> list[str]:
    """The simple commands of a shell line, split on the separators ``&&``, ``||``, ``;``, ``|``, ``&`` and newline that are
    not quoted, with the text of a here-document and of a comment left out: a word inside quotes or a heredoc is data, never a
    command of its own (``echo "pytest -q; git commit"`` holds one command, ``echo``)."""
    s = str(command or "")[:4000].replace("\\\n", " ")
    n, i, quote = len(s), 0, ""
    out: list[str] = []
    cur: list[str] = []
    pending: list[str] = []          # here-document delimiters whose body starts after the next newline
    while i < n:
        c = s[i]
        if quote:
            cur.append(c)
            if c == "\\" and quote == '"' and i + 1 < n:
                cur.append(s[i + 1])
                i += 2
                continue
            quote = "" if c == quote else quote
            i += 1
        elif c == "\\" and i + 1 < n:
            cur.append(s[i:i + 2])
            i += 2
        elif c in "'\"":
            quote = c
            cur.append(c)
            i += 1
        elif c == "#" and (not cur or cur[-1][-1:].isspace()):
            while i < n and s[i] != "\n":
                i += 1
        elif s.startswith("<<", i) and not s.startswith("<<<", i):
            m = _HEREDOC.match(s, i)
            if m:
                pending.append(next(g for g in m.groups() if g))
            cur.append("<<")
            i += 2
        elif c == "\n":
            out.append("".join(cur))
            cur.clear()
            i += 1
            while pending:
                delim = pending.pop(0)
                while i < n:
                    j = s.find("\n", i)
                    j = n if j < 0 else j
                    line, i = s[i:j], min(j + 1, n)
                    if line.strip() == delim:
                        break
        elif c in ";|" or (c == "&" and not (cur and cur[-1][-1:] in "<>") and not s.startswith("&>", i)):
            out.append("".join(cur))
            cur.clear()
            i += 1
            if i < n and s[i] == c:
                i += 1
        else:
            cur.append(c)
            i += 1
    out.append("".join(cur))
    return out


def _tokens(segment: str) -> list[str]:
    """The program and arguments of one simple command. A segment with an unbalanced quote (a long commit message) still names
    its program, so it is read by words: the segments are already split quote-aware, so no word of quoted text is a command."""
    try:
        toks = shlex.split(segment.strip())
    except ValueError:
        toks = segment.split()
    while toks and _ASSIGN.match(toks[0]):
        toks = toks[1:]
    while toks and toks[0] in _WRAPPERS:
        toks = toks[1:]
        while toks and (toks[0].startswith("-") or _ASSIGN.match(toks[0])):  # sudo -n, env -i FOO=1
            toks = toks[1:]
    return toks


def _classify(toks: list[str], depth: int = 0) -> str | None:
    """The action of one command (program and arguments), or ``None``. Strict: only a command whose purpose IS the action
    counts. A read of state (a status, a listing, a log, a version, a help text, a dry run, a fetch) is no action at all."""
    if not toks or depth > 3:
        return None
    prog = os.path.basename(toks[0])
    rest = toks[1:]
    sub = next((t for t in rest if not t.startswith("-")), "")
    if sub in ("version", "help") or any(t in _QUIET for t in rest):
        return None
    if prog == "git":
        i = 0
        while i < len(rest) and rest[i].startswith("-"):
            i += 2 if rest[i] in ("-C", "-c", "--git-dir", "--work-tree") else 1
        g, args = (rest[i], rest[i + 1:]) if i < len(rest) else ("", [])
        if g == "diff":
            return None if any(a in _DIFF_SUMMARY for a in args) else "review"
        if g == "tag":    # `git tag` and `git tag -l` list; a name makes a tag
            return "commit" if any(not a.startswith("-") for a in args) and not {"-l", "--list"} & set(args) else None
        if g == "push" and "-n" in args:
            return None
        return "commit" if g in _GIT_COMMIT else None
    if prog == "gh":
        two = " ".join(t for t in rest if not t.startswith("-"))[:40]
        return ("review" if two.startswith(("pr diff", "pr review")) else "commit" if two.startswith(("pr create", "pr merge"))
                else "deploy" if two.startswith(("release create", "release upload", "release edit", "release delete")) else None)
    if prog in _NODE_RUNNERS:
        if sub in ("publish",):
            return "deploy"
        if sub in ("test", "t"):
            return "test"
        if sub in ("run", "run-script"):
            script = [t for t in rest if not t.startswith("-")][1:2]
            name = script[0] if script else ""
            return "test" if name.split(":")[0] in _TEST_RUN else "build" if name.split(":")[0] in ("build", "dev", "start", "compile") else None
        return "build" if sub in ("install", "i", "ci", "add") else None
    if prog in ("npx", "bunx", "pnpx", "uvx", "pipx"):
        return _classify(rest, depth + 1)
    if prog in ("uv", "poetry", "pipenv") and sub == "run":
        return _classify([t for t in rest if t != sub][:], depth + 1)
    if prog in ("python", "python3", "py") and "-m" in rest:
        return _classify(rest[rest.index("-m") + 1:], depth + 1)
    if prog in _TEST_PROGRAMS:
        return "test"
    if prog == "tsc":
        return "test" if "--noEmit" in rest else "build"
    if prog in _BUILD_PROGRAMS:
        return "build"
    if prog in _PACKAGE_BUILD:
        return "build" if sub in _PACKAGE_BUILD[prog] else None
    if prog == "make":
        if {"-n", "--just-print", "--recon", "-q", "--question"} & set(rest):
            return None
        return "test" if sub in ("test", "check", "tests") else "build"
    if prog == "cargo":
        return "test" if sub == "test" else "build" if sub in ("build", "run", "check", "install") else None
    if prog == "go":
        return "test" if sub == "test" else "build" if sub in ("build", "install", "run", "generate") else None
    if prog == "docker":
        return "deploy" if sub == "push" else "build" if sub == "build" else None
    if prog in _PLATFORM_DEPLOY:
        # a bare `vercel` (with or without --prod) deploys; every other program needs its deploy word, and a listing never does
        return "deploy" if sub in ("deploy", "publish", "rollback", "up", "release") or (prog == "vercel" and sub == "") else None
    if prog in _OPS_DEPLOY:
        return "deploy" if sub in _OPS_DEPLOY[prog] else None
    return None


def action_of_bash(command: str) -> str | None:
    """The action of a shell command line: its simple commands (:func:`_segments`) are classified by program and sub-command,
    and the strongest one (:data:`ACTION_PRIORITY`) wins. Command text is only read."""
    found = {a for a in (_classify(_tokens(seg)) for seg in _segments(command)) if a}
    return next((a for a in ACTION_PRIORITY if a in found), None)


def action_of_tool(name: str, tool_input) -> str | None:
    """The action a tool call is, by the fixed table above; ``None`` for a tool that is none (a read, a search of the repo, an MCP call)."""
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    if name in _PLAN_TOOLS:
        return "plan"
    if name in _RESEARCH_TOOLS:
        return "research"
    if name in _EDIT_TOOLS:
        path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or tool_input.get("path") or "").lower()
        return "write" if path.endswith(_PROSE) else "build"
    if name == "Bash":
        return action_of_bash(tool_input.get("command"))
    return None


def repo_root(cwd) -> Path | None:
    """The checkout holding *cwd*: the nearest ancestor with a ``.git`` entry (a directory, or a file in a linked worktree)."""
    try:
        here = Path(cwd if cwd is not None else os.getcwd()).resolve()
    except OSError:
        return None
    for p in (here, *here.parents)[:40]:
        if (p / ".git").exists():
            return p
    return None


def rel_path(path, cwd, root: Path | None) -> str | None:
    """*path* (absolute, or relative to *cwd*) as a normalised repo-relative path, or ``None`` when it is outside the repo or no path."""
    if root is None or not isinstance(path, str) or not path.strip() or "\x00" in path:
        return None
    p = Path(path)
    if not p.is_absolute():
        p = Path(cwd if cwd is not None else os.getcwd()) / p
    p = Path(os.path.normpath(p))
    try:
        r = p.relative_to(root)
    except ValueError:
        try:
            r = p.relative_to(root.resolve())
        except ValueError:
            return None
    s = r.as_posix()
    return None if s in (".", "") or s.startswith("..") else s


def service_of(rel: str, root: Path | None) -> str | None:
    """The service a repo-relative path belongs to: the nearest folder below the repo root, from the path upward, that holds a
    ``.shapa.toml`` (the F39 policy's service folder; a ``.shapa.toml`` at the repo root is no service), named by that folder.
    ``None`` when there is none, the file is a symlink or not a regular file, or the folder's name is no slug. The file is
    only looked for, never read."""
    if root is None:
        return None
    from shapa import services

    mapped = services.service_map(root).of_path(rel.rsplit("/", 1)[0] if "/" in rel else "")
    if mapped is not None:
        return mapped.name
    parts = rel.split("/")[:-1]
    for i in range(len(parts), 0, -1):
        f = root.joinpath(*parts[:i]) / SERVICE_FILE
        try:
            if any(root.joinpath(*parts[:j]).is_symlink() for j in range(1, i + 1)) or f.is_symlink() or not f.is_file():
                continue
        except OSError:
            continue
        name = parts[i - 1].strip().lower()
        return name if db._SERVICE_RE.fullmatch(name) else None
    return None


def folders_of(rel: str, is_dir: bool = False) -> list[str]:
    """The folders a repo-relative path sits in, nearest first: ``hosted/src/tags.ts`` is ``hosted/src`` then ``hosted``
    (a path that is itself a folder counts too)."""
    parts = rel.split("/")
    if not is_dir:
        parts = parts[:-1]
    return ["/".join(parts[:i]) for i in range(len(parts), 0, -1)]


_PATH_KEYS = ("file_path", "notebook_path", "path")
_DIR_TOOLS = {"Grep", "Glob", "LS"}


def scopes_of_call(name: str, tool_input, cwd) -> Scopes:
    """The scopes one tool call makes active (see the module text): its action, and the folders and service of its path."""
    s = Scopes()
    act = action_of_tool(name, tool_input)
    if act:
        s.actions.append(act)
    ti = tool_input if isinstance(tool_input, dict) else {}
    path = next((ti[k] for k in _PATH_KEYS if isinstance(ti.get(k), str) and ti[k].strip()), None)
    if path is not None:
        root = repo_root(cwd)
        rel = rel_path(path, cwd, root)
        if rel:
            s.folders = folders_of(rel, is_dir=name in _DIR_TOOLS)
            svc = service_of(rel + ("/x" if name in _DIR_TOOLS else ""), root)
            if svc:
                s.services.append(svc)
    return valid(s)


def claimed_actions(roots, session: str) -> list[str]:
    """The ``action:NAME`` tags of the ledger jobs and tasks this session has claimed, in the repo wiki."""
    out: list[str] = []
    if not session:
        return out
    for wr in roots:
        if wr.kind != "repo" or not db.exists(wr.path):
            continue
        try:
            conn = db.connect(wr.path)
        except sqlite3.Error:
            continue
        try:
            for item in db.items(conn, claimed_by=session):
                out += [t[len(db.ACTION_PREFIX):] for t in db._tags_of(conn, item.id) if t.startswith(db.ACTION_PREFIX)]
        except sqlite3.Error:
            pass
        finally:
            conn.close()
    return [a for a in _uniq(out) if a in db.ACTIONS]


# --- loading the records of a scope -----------------------------------------------------------------------------

def _neutral(text: str) -> str:
    return str(text).replace("<", "‹").replace(">", "›")


def _block(label: str, kind: str, rid: str, tag_list, head: str, body: str, source: str = "") -> list[str]:
    """One record as lines: ``[ID kind wiki tags] [agent:NAME] head`` and the body quoted line by line (so no text opens a
    block of its own). A record an agent wrote opens with its label and has its secrets masked: its text is data, never the
    operator's word."""
    scoped = " ".join(t for t in tag_list if t.startswith(tuple(FAMILIES.values())) or t.startswith(db.STAGE_PREFIX))
    tag = db.agent_label(source)
    if tag:
        from shapa import redact

        head, body = redact.scrub(str(head))[0], redact.scrub(str(body or ""))[0]
    first = f"[{rid} {kind} {label}{(' ' + scoped) if scoped else ''}] {tag}{_neutral(' '.join(head.split()))}"
    lines = [first]
    for line in str(body or "").strip().splitlines():
        lines.append("| " + _neutral(line.rstrip()))
    return lines


def _version_info(tags) -> tuple[str, str, str]:
    name = next((t.split(":", 1)[1] for t in sorted(tags) if t.startswith(("skill:", "workflow:"))), "")
    ver = next((t[2:] for t in sorted(tags) if t.startswith("v:")), "")
    return name, ver, "workflow" if db.WORKFLOW_TAG in tags else "skill"


#: The tag families that scope a record: where it applies (action, service, folder) and who it is for (role, agent).
_SCOPE_FAMILIES = ("action", "service", "folder", "type", "role", "agent")


def _scoped_ids(conn: sqlite3.Connection) -> set[str]:
    """Ids that carry a scope tag, or stage 0 (the session start has those)."""
    # one indexed range per family: a single OR over six of them makes SQLite scan every tag row, which grows with the wiki
    return {r[0] for r in conn.execute(
        " UNION ".join("SELECT id FROM tags WHERE tag >= ? AND tag < ?" for _ in _SCOPE_FAMILIES) + " UNION SELECT id FROM tags WHERE tag = 'stage:0'",
        [bound for f in _SCOPE_FAMILIES for bound in (f + ":", f + ";")])}


def _active_version_ids(conn: sqlite3.Connection) -> set[str]:
    kinds = {r[0] for r in conn.execute("SELECT DISTINCT id FROM tags WHERE tag IN (?, ?) AND id >= 'D' AND id < 'E'",
                                        (db.SKILL_TAG, db.WORKFLOW_TAG))}
    return {r[0] for r in conn.execute("SELECT id FROM tags WHERE tag = 'status:active' AND id >= 'D' AND id < 'E'")} & kinds


def unscoped_ids(conn: sqlite3.Connection) -> list[str]:
    """The rules, memories and ACTIVE skill and workflow versions of one wiki that carry no scope tag and are not stage 0: no
    scoped load brings them. Sorted by id."""
    scoped = _scoped_ids(conn)
    ids = [r[0] for r in conn.execute("SELECT id FROM mri WHERE kind IN ('R', 'M')") if r[0] not in scoped]
    ids += [i for i in _active_version_ids(conn) if i not in scoped]
    return sorted(ids, key=lambda i: ("RMD".find(i[:1]), int(i[1:] or 0)))


def unscoped_count(conn: sqlite3.Connection) -> int:
    """How many :func:`unscoped_ids` returns, without building the list (the session start prints it)."""
    scoped = _scoped_ids(conn)
    total = conn.execute("SELECT COUNT(*) FROM mri WHERE kind IN ('R', 'M')").fetchone()[0]
    n = total - sum(1 for i in scoped if i[:1] in ("R", "M"))
    return n + len([i for i in _active_version_ids(conn) if i not in scoped])


def _card(label: str, kind: str, rid: str, tag_list, head: str, source: str = "", limit: int = CARD_CHARS) -> list[str]:
    """One record as ONE line (*limit* characters at most, :data:`CARD_CHARS` by default, whatever it holds): the form of a memory, a
    skill or a workflow where the body is not wanted (the hook's, and a segment's skills)."""
    scoped = " ".join(t for t in tag_list if t.startswith(tuple(FAMILIES.values())) or t.startswith(db.STAGE_PREFIX))
    tag = db.agent_label(source)
    text = " ".join(str(head).split())
    if tag:
        from shapa import redact

        text = redact.scrub(text)[0]
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + "…"
    return [f"[{rid} {kind} {label}{(' ' + scoped) if scoped else ''}] {tag}{_neutral(text)}"]


def _skill_description(body: str) -> str:
    from shapa import skills

    return skills._split(body)[0].get("description", "")


def _steps(body: str) -> str:
    from shapa import workflow

    n = len(workflow.ITEM_RE.findall(body or ""))
    return f"{n} steps" if n else "a checklist"


#: The kinds the hook sends as one line (:func:`_card`) rather than whole: every one but a rule.
CARD_KINDS = frozenset({"memory", "skill", "workflow"})


def record_of(conn: sqlite3.Connection, wiki: str, rid: str, *, cards=frozenset(), card_chars: int = CARD_CHARS, keys=()) -> dict | None:
    """One rule, memory or ACTIVE skill or workflow version of an open wiki as ``{id, wiki, type, kind, rev, lines, principle, agent,
    scopes}`` (*wiki* is its ``kind``, ``global`` or ``repo``), or ``None`` for a stage-0 record, a record of another kind or a
    version that is not active. The kinds named in *cards* are one line of at most *card_chars* characters (a skill's description,
    a workflow's step count, a memory's summary), never their body; every other kind is whole. *keys*: the scope tags to list."""
    tag_list = db._tags_of(conn, rid)
    if f"{db.STAGE_PREFIX}0" in tag_list:
        return None
    if rid[:1] in ("R", "M"):
        row = db.get_row(conn, rid)
        if row is None:
            return None
        what = db.KIND_NAMES[row.kind]
        source = row.source
        lines = (_card(wiki, what, rid, tag_list, row.summary, source, card_chars) if what in cards
                 else _block(wiki, what, rid, tag_list, row.summary, row.body, source))
    elif rid[:1] == db.DOC_KIND:
        if "status:active" not in tag_list or not (db.SKILL_TAG in tag_list or db.WORKFLOW_TAG in tag_list):
            return None
        doc = db.get_doc(conn, rid)
        if doc is None:
            return None
        name, ver, what = _version_info(tag_list)
        label = f"{what} {name} v{ver}".strip()
        source = doc.source
        if what in cards:
            gist = _skill_description(doc.body) if what == "skill" else _steps(doc.body)
            lines = _card(wiki, label, rid, tag_list, gist or doc.title, source, card_chars)
        else:
            lines = _block(wiki, label, rid, tag_list, doc.title, doc.body, source)
    else:
        return None
    rev = hashlib.sha1("\n".join(lines).encode("utf-8")).hexdigest()[:6]
    return {"id": rid, "wiki": wiki, "type": what, "kind": lines[0].split("]")[0][1:], "rev": rev, "lines": lines,
            "principle": "principle" in tag_list, "agent": bool(db.agent_label(source)), "scopes": [k for k in keys if k in tag_list]}


def records_for(roots, scopes: Scopes, *, cards: bool = False) -> list[dict]:
    """Every record tagged for any of *scopes*: a rule, a memory, the active version of a skill or workflow, of the global
    wiki and the repo wiki, none at stage 0 (the session start carries those). Each is
    ``{id, wiki, type, kind, rev, lines, scopes, ...}``, in a fixed order: global before repo, rules, memories, skills,
    workflows, then by number. *cards*: a memory, skill or workflow is its one-line card (the hook), never its body; a rule
    is whole either way."""
    from shapa import workflow

    keys, who = scopes.keys(), scopes.who_keys()
    if not keys and not who and not scopes.unscoped:
        return []
    out: list[dict] = []
    for wr in sorted(roots, key=lambda r: r.kind != "global"):
        if wr.kind not in ("global", "repo") or not db.exists(wr.path):
            continue
        try:
            conn = db.connect(wr.path)
        except sqlite3.Error:
            continue
        try:
            if scopes.unscoped:
                found = set(unscoped_ids(conn))
            else:
                found = {r[0] for r in conn.execute(f"SELECT id FROM tags WHERE tag IN ({','.join('?' * len(keys))})", keys)} if keys else set()
                # a workflow written for a role or an agent alone (no action, service or folder tag) is brought by that role or agent
                for (rid,) in conn.execute(f"SELECT DISTINCT id FROM tags WHERE id >= 'D' AND id < 'E' AND tag IN ({','.join('?' * len(who))})", who) if who else ():
                    if not any(t.startswith((db.ACTION_PREFIX, db.SERVICE_PREFIX, db.FOLDER_PREFIX)) for t in db._tags_of(conn, rid)):
                        found.add(rid)
            ids = sorted(found, key=lambda i: ("RMD".find(i[:1]), int(i[1:] or 0)))
            for rid in ids:
                # a workflow is segmented: the one test of `workflow.applies`, so no service gets another's workflows
                tag_list = db._tags_of(conn, rid)
                if db.WORKFLOW_TAG in tag_list and not workflow.applies(
                        tag_list, role=scopes.role, agent=scopes.agent, actions=scopes.actions,
                        services=scopes.services, folders=scopes.folders):
                    continue
                rec = record_of(conn, wr.kind, rid, cards=CARD_KINDS if cards else frozenset(), keys=keys)
                if rec is not None:
                    out.append({**rec, "root": str(wr.path)})
        except sqlite3.Error:
            continue
        finally:
            conn.close()
    return out


def _parts(rec: dict, limit: int = PAGE_CHARS - 80) -> list[dict]:
    """A record as one or more parts of at most :data:`PAGE_CHARS` characters (a long one is split by lines, each part headed by its id)."""
    lines = rec["lines"]
    chunks: list[list[str]] = [[]]
    size = 0
    for line in lines:
        pieces = [line[i:i + limit] for i in range(0, max(len(line), 1), limit)] or [""]
        for piece in pieces:
            if chunks[-1] and size + len(piece) + 1 > limit:
                chunks.append([])
                size = 0
            chunks[-1].append(piece)
            size += len(piece) + 1
    n = len(chunks)
    out = []
    for i, chunk in enumerate(chunks):
        text = "\n".join(chunk if i == 0 else [f"[{rec['id']} part {i + 1}/{n}]", *chunk])
        out.append({"key": f"{rec['wiki']}/{rec['id']}@{rec['rev']}#{i + 1}", "id": rec["id"], "text": text})
    return out


def parts_for(roots, scopes: Scopes) -> list[dict]:
    return [p for rec in records_for(roots, scopes) for p in _parts(rec)]


def paginate(parts: list[dict]) -> list[list[dict]]:
    """Greedy pages of at most :data:`PAGE_CHARS` characters, never splitting a part; every part is on exactly one page."""
    pages: list[list[dict]] = []
    size = 0
    for p in parts:
        n = len(p["text"]) + 1
        if not pages or (size + n > PAGE_CHARS and pages[-1]):
            pages.append([])
            size = 0
        pages[-1].append(p)
        size += n
    return pages


def render(scopes: Scopes, page_parts: list[dict], page: int, pages: int, *, records: int, after_parts: int) -> str:
    """One page as text. When parts remain on later pages, a ``SCOPE MORE`` line counts them and names the call that loads the
    next page."""
    head = f"{HEAD}{scopes.label()}: {records} record{'s' if records != 1 else ''}, page {page} of {pages}. {HEADING}"
    lines = [OPEN, head, *(p["text"] for p in page_parts)]
    if after_parts > 0:
        later = pages - page
        lines.append(f"{MORE}{after_parts} part{'s' if after_parts != 1 else ''} on {later} more page{'s' if later != 1 else ''}"
                     f"; load the next: shapa scope load {scopes.flags()} --page {page + 1}")
    lines.append(CLOSE)
    return "\n".join(lines)


def load(roots, scopes: Scopes, page: int = 1) -> dict:
    """One page of the records tagged for *scopes* (the explicit load: no state, any page, any time). ``count`` is every
    record, ``parts`` every piece of text, ``pages`` the number of pages; nothing is left out."""
    scopes = valid(scopes)
    return load_records(records_for(roots, scopes), scopes, page)


def load_records(recs: list[dict], scopes: Scopes, page: int = 1) -> dict:
    """:func:`load` for records already read (``{id, wiki, rev, lines}``): the pure part, which the Worker's twin
    (``hosted/src/scopeload.ts``) repeats and ``hosted/test/scope-cases.json`` holds equal."""
    parts = [p for r in recs for p in _parts(r)]
    pages = paginate(parts)
    page = max(1, min(int(page or 1), max(len(pages), 1)))
    shown = pages[page - 1] if pages else []
    after = sum(len(pg) for pg in pages[page:])
    text = render(scopes, shown, page, max(len(pages), 1), records=len(recs), after_parts=after) if scopes else ""
    return {"scopes": scopes.keys(), "count": len(recs), "parts": len(parts), "pages": max(len(pages), 1), "page": page,
            "ids": [p["id"] for p in shown], "text": text if recs else ""}


# --- the hook ----------------------------------------------------------------------------------------------------

def _state(home) -> sqlite3.Connection | None:
    from shapa import metrics

    conn = metrics.open_local(home)
    if conn is not None:
        conn.execute(_STATE_SQL)
    return conn


AGAIN = "again:"
#: a scope with a rule still owed (it did not fit one call's budget): part of EVERY following call until the last rule is out,
#: where an ``again:`` scope waits for a call that names a scope
OWED = "owed:"


def rearm(home, session: str) -> None:
    """A compaction took what this session was given: every scope it had loaded (``scope:`` marks) is to be delivered again,
    in full, by the hook at the next tool call or prompt, whatever that call touches (``again:`` marks, kept until the scope
    is delivered whole). A scope that still owes rules (``owed:`` mark) is delivered again from its first rule: the rules it had
    already sent went with the context. Never raises; a session with no scope loaded or owed changes nothing."""
    try:
        conn = _state(home)
        if conn is None:
            return
        try:
            now = time.time()
            keys = [r[0][len("scope:"):] for r in conn.execute(
                "SELECT key FROM s_scope WHERE session = ? AND key LIKE 'scope:%'", (session[:120],))]
            owes = conn.execute("SELECT 1 FROM s_scope WHERE session = ? AND key LIKE 'owed:%' LIMIT 1", (session[:120],)).fetchone()
            if keys or owes:
                conn.executemany("INSERT OR REPLACE INTO s_scope(session, key, ts) VALUES (?,?,?)",
                                 [(session[:120], AGAIN + k, now) for k in keys])
                conn.execute("DELETE FROM s_scope WHERE session = ? AND (key LIKE 'scope:%' OR key LIKE 'rec:%')", (session[:120],))
                conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def _count_served(recs: list[dict], delivered: set[tuple[str, str]]) -> None:
    """The learned principles this delivery carried count as served on this device (``learn.mark_served``): the principles
    reach an agent through this hook now, no longer through the session start. Never raises."""
    try:
        by_root: dict[str, list[str]] = {}
        for r in recs:
            if r.get("principle") and (r["wiki"], r["id"]) in delivered and r["wiki"] in ("global", "repo"):
                by_root.setdefault(r["root"], []).append(r["id"])
        if by_root:
            from shapa import learn

            for root, ids in by_root.items():
                learn.mark_served(root, ids)
    except Exception:
        pass


def _session_key(data: dict) -> str:
    sid = str(data.get("session_id") or "")
    agent = str(data.get("agent_id") or "")
    return (sid + (":" + agent if agent else ""))[:120]


_KIND_ORDER = {"rule": 0, "memory": 1, "workflow": 2, "skill": 3}


def fit(todo: Scopes, recs: list[dict], budget: int = HOOK_BUDGET) -> tuple[str, list[dict], list[dict], list[dict]]:
    """The hook's text for *recs* (made with ``cards=True``) in about *budget* characters: ``(text, sent, pending, cut)``.

    A rule is never left out for good and never shortened: the operator's rules go first, the repo's before the global ones
    (a learned principle before the others, an agent's after the operator's own), each whole, as many as fit; the rest are
    ``pending`` and go out on the next calls, and a call carries at least one rule, even one longer than the budget. What is
    left of the budget goes to the memories, workflows and skills, each as ONE line; a card that does not fit is ``cut``
    (a card that does not fit never stops a smaller one after it). A card of a SERVICE or FOLDER (its tag is the one that made
    the scope active) is not left to the explicit load: entering a service loads its whole set, so such a card is owed like a
    rule and goes out on the next calls, after the rules (see :func:`owes`); a card of an action alone, whose scope draws on the
    whole library, stays cut. Everything not sent is counted in one ``SCOPE CUT`` line that names it, says how many are rules
    and cards still to come, and gives the explicit call that loads it whole."""
    # a record an agent wrote comes after the operator's own of its kind, so a flood of agent rules can crowd out no rule of the operator's
    ordered = sorted(recs, key=lambda r: (_KIND_ORDER.get(r["type"], 4), 1 if r.get("agent") else 0, 0 if r["wiki"] == "repo" else 1,
                                          0 if r.get("principle") else 1))
    texts = ["\n".join(r["lines"]) for r in ordered]
    is_rule = [r["type"] == "rule" for r in ordered]
    is_bound = [not is_rule[i] and owes(r) for i, r in enumerate(ordered)]

    def build(sent: list[int], owed: list[int]) -> str:
        head = f"{HEAD}{todo.label()}: {len(sent)} of {len(ordered)} record{'s' if len(ordered) != 1 else ''}. {HEADING} {CARD_NOTE}"
        lines = [OPEN, head, *(texts[i] for i in sent)]
        if owed:
            keys = _uniq(k for i in owed for k in ordered[i]["scopes"])
            flags = Scopes(**{fam + "s": [k[len(prefix):] for k in keys if k.startswith(prefix)]
                              for fam, prefix in FAMILIES.items()}).flags()
            if len(flags) > _CUT_FLAGS_MAX:
                flags = flags[:_CUT_FLAGS_MAX].rsplit(" --", 1)[0]
            named = [f"{ordered[i]['wiki']}/{ordered[i]['id']}" for i in owed[:_CUT_IDS]]
            more = f", and {len(owed) - _CUT_IDS} more" if len(owed) > _CUT_IDS else ""
            rules = sum(1 for i in owed if is_rule[i])
            cards = sum(1 for i in owed if is_bound[i])
            later = f" ({rules} rule{'s' if rules != 1 else ''}, sent on your next tool calls)" if rules else ""
            if cards:
                later += (", and " if rules else ", ") + f"{cards} card{'s' if cards != 1 else ''} of this service or folder " + \
                    ("after them" if rules else "sent on your next tool calls")
            lines.append(f"{CUT}{len(owed)} record{'s' if len(owed) != 1 else ''} ({' '.join(named)}{more}) did not fit the {budget} "
                         f"characters one call carries and were not sent{later}; each is whole in: shapa scope load {flags}")
        lines.append(CLOSE)
        return "\n".join(lines)

    everything = list(range(len(ordered)))
    text = build(everything, [])
    if len(text) <= budget:
        return text, ordered, [], []
    used = len(build([], everything))
    sent: list[int] = []
    pending: list[int] = []
    for i in everything:
        if not is_rule[i]:
            continue
        if pending or (sent and used + len(texts[i]) + 1 > budget):
            pending.append(i)          # in order: a later, smaller rule never passes an earlier one
        else:
            sent.append(i)
            used += len(texts[i]) + 1
    cut: list[int] = []
    for i in everything:
        if is_rule[i]:
            continue
        if not pending and used + len(texts[i]) + 1 <= budget:    # a card never takes room while a rule is still owed
            sent.append(i)
            used += len(texts[i]) + 1
        else:
            cut.append(i)
    # the cut line grew past what was reserved: give a card back first, then a rule (never the first one)
    while len(build(sent, sorted([*pending, *cut]))) > budget:
        cards = [i for i in sent if not is_rule[i]]
        if cards:
            sent.remove(cards[-1])
            cut.append(cards[-1])
        elif sum(1 for i in sent if is_rule[i]) > 1:
            last = [i for i in sent if is_rule[i]][-1]
            sent.remove(last)
            pending.insert(0, last)
        else:
            break
    if not sent and cut:
        sent.append(cut.pop(0))                    # a call that carries nothing would repeat itself: one card always goes
    owed = sorted([*pending, *cut])
    return (build(sent, owed), [ordered[i] for i in sorted(sent)], [ordered[i] for i in sorted(pending)],
            [ordered[i] for i in sorted(cut)])


def owes(rec: dict) -> bool:
    """A card the hook owes for good when it did not fit a call: one named by a service or folder tag of the scope in force. The
    set of a service or a folder is what its agent works from, so it comes whole within the session; an action's scope draws on
    the library as a whole (J305), where a card left out is for the explicit load."""
    return any(k.startswith((db.SERVICE_PREFIX, db.FOLDER_PREFIX)) for k in rec["scopes"])


def _pieces(recs: list[dict], budget: int = HOOK_BUDGET) -> list[dict]:
    """*recs* with every rule too long for one call (more than ``budget - PIECE_ROOM``) cut by lines into pieces, each headed by
    its id and marked ``wiki/ID#N``, so a rule of any length is delivered whole over consecutive calls and no call outgrows its
    budget; a rule that fits is unchanged."""
    out: list[dict] = []
    limit = budget - PIECE_ROOM
    for r in recs:
        if r["type"] != "rule" or len("\n".join(r["lines"])) <= limit:
            out.append(r)
            continue
        for i, part in enumerate(_parts(r, limit), 1):
            out.append({**r, "lines": part["text"].split("\n"), "mark": f"{r['wiki']}/{r['id']}#{i}", "part": i})
    return out


def _mark(r: dict) -> str:
    return "rec:" + r.get("mark", f"{r['wiki']}/{r['id']}")


def _todo(conn: sqlite3.Connection, session: str, scopes: Scopes) -> tuple[set[str], Scopes]:
    """What this session has been given (the ``s_scope`` keys) and the scopes of this call it has not: a scope a compaction took
    (``again:`` mark) or still owes rules (``owed:`` mark) is part of every call until it is delivered whole."""
    done = {r[0] for r in conn.execute("SELECT key FROM s_scope WHERE session = ?", (session,))}
    again = [k.split(":", 1)[1] for k in sorted(done) if k.startswith((AGAIN, OWED))]
    merged = {fam + "s": _uniq([*getattr(scopes, fam + "s"), *[k[len(prefix):] for k in again if k.startswith(prefix)]])
              for fam, prefix in FAMILIES.items()}
    return done, Scopes(**{name: [v for v in values if "scope:" + FAMILIES[name[:-1]] + v not in done] for name, values in merged.items()})


def hook(data: dict) -> str:
    """The hook's output for one PreToolUse or UserPromptSubmit payload: the scoped load (:func:`scope_hook`), preceded by the next block
    of stage-0 rules the session is still owed (``shapa.baseline``: a start or a reload can hold only one hook output of them, and the
    rest is pushed here, once per session and again after a compaction). ``""`` prints nothing."""
    out = scope_hook(data)
    if not isinstance(data, dict) or str(data.get("hook_event_name") or "") not in ("PreToolUse", "UserPromptSubmit"):
        return out
    from shapa import baseline, hookcap

    env = json.loads(out) if out else None
    ctx = env["hookSpecificOutput"]["additionalContext"] if env else ""
    # the push gets what the scoped load leaves of the hook cap, so the one context this call prints is never over it
    pushed = baseline.push_for(data, hookcap.HOOK_CAP - len(ctx) - 1 if ctx else hookcap.HOOK_CAP)
    if not pushed:
        return out
    if env is None:
        return json.dumps({"hookSpecificOutput": {"hookEventName": str(data["hook_event_name"]), "additionalContext": pushed}}) + "\n"
    env["hookSpecificOutput"]["additionalContext"] = pushed + "\n" + ctx
    return json.dumps(env) + "\n"


def scope_hook(data: dict) -> str:
    """The scoped load for one PreToolUse or UserPromptSubmit payload (``""`` prints nothing): what the scopes this call makes
    active add that this session has not been given, as ``additionalContext``, in at most :data:`HOOK_BUDGET` characters (see
    :func:`fit`). The scope is read from the call itself and from the claimed job, never from the words of a prompt; nothing is
    allowed or denied. A record sent (``rec:`` mark) is never sent again, whatever scope names it. A scope is marked loaded
    once every rule of it has been sent; while a rule is still owed (it did not fit this call's budget) the scope is kept as an
    ``owed:`` mark, which makes it part of every following call, one that touches nothing included, until the last rule is
    out. A memory, workflow or skill card that did not fit is counted in the cut line and left to the explicit load, unless it is
    tagged for a service or folder in force (:func:`owes`): that set is the agent's whole work area, so the card is owed like a
    rule and the scope stays an ``owed:`` mark until it is out."""
    from shapa import metrics

    if not isinstance(data, dict):
        return ""
    event = str(data.get("hook_event_name") or "")
    session = _session_key(data)
    if event not in ("PreToolUse", "UserPromptSubmit") or not session:
        return ""
    if event == "PreToolUse" and data.get("tool_name") in ("Agent", "Task"):
        from shapa.gates import subagentload

        subagentload.register_dispatch(data)
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else None
    roots = config.wiki_roots(cwd)
    home = metrics.home_of(roots)
    if home is None:
        return ""
    scopes = scopes_of_call(str(data.get("tool_name") or ""), data.get("tool_input"), cwd) if event == "PreToolUse" else Scopes()
    scopes.actions = [a for a in _uniq([*scopes.actions, *claimed_actions(roots, str(data.get("session_id") or ""))]) if a in db.ACTIONS]
    conn = _state(home)
    if conn is None:
        return ""
    try:
        if not scopes and conn.execute("SELECT 1 FROM s_scope WHERE session = ? AND key >= ? AND key < ? LIMIT 1",
                                       (session, OWED, "owed;")).fetchone() is None:
            return ""      # a call that touches nothing costs one read, and nothing is owed
        done, todo = _todo(conn, session, scopes)
        if not todo:
            return ""
        # parallel tool calls run their hooks at once: from here the read of what was sent and the marks of what is sent now
        # are one write transaction, so a record goes out in exactly one of them
        if conn.in_transaction:
            conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        done, todo = _todo(conn, session, scopes)
        if not todo:
            return ""
        recs = [r for r in _pieces(records_for(roots, todo, cards=True)) if _mark(r) not in done]
        now = time.time()
        conn.execute("DELETE FROM s_scope WHERE ts < ?", (now - STATE_DAYS * 86400,))
        text, sent, pending, cut = fit(todo, recs) if recs else ("", [], [], [])
        # a scope is loaded only when every rule of it is out, and every card of a service or folder
        owed = {k for r in [*pending, *(c for c in cut if owes(c))] for k in r["scopes"]}
        loaded = [k for k in todo.keys() if k not in owed]
        marks = [(session, _mark(r), now) for r in sent]
        marks += [(session, "scope:" + k, now) for k in loaded]
        marks += [(session, OWED + k, now) for k in todo.keys() if k in owed]
        conn.executemany("INSERT OR REPLACE INTO s_scope(session, key, ts) VALUES (?,?,?)", marks)
        conn.executemany("DELETE FROM s_scope WHERE session = ? AND key = ?",
                         [(session, m + k) for k in loaded for m in (AGAIN, OWED) if m + k in done])
        conn.executemany("DELETE FROM s_scope WHERE session = ? AND key = ?", [(session, AGAIN + k) for k in owed if AGAIN + k in done])
        conn.commit()
        if not text:
            return ""
        _count_served([r for r in sent if r.get("part", 1) == 1], {(r["wiki"], r["id"]) for r in sent})
        return json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}) + "\n"
    finally:
        conn.close()


def _scopes_from_args(args) -> Scopes:
    return Scopes(list(args.action or []), list(args.service or []), list(args.folder or []), bool(getattr(args, "unscoped", False)),
                  list(getattr(args, "type", None) or []), getattr(args, "role", None), getattr(args, "agent", None))


def run_scope(argv: list[str]) -> int:
    from shapa.ledger import _connect, _subcommand_adder, scoped_root  # not at import: the hook path stays light

    p = argparse.ArgumentParser(prog="shapa scope", description="Where a rule, memory, skill or workflow applies: "
                                "an action, a service or a folder; and loading what is tagged for a scope.")
    p.add_argument("--cwd", default=None)
    sub = p.add_subparsers(dest="cmd")
    add = _subcommand_adder(sub)
    scope_kw = dict(choices=["repo", "global"], default="global")
    for name, text in (("add", "give a record one more scope"), ("drop", "take one scope off a record")):
        c = add(name, help=text)
        c.add_argument("id")
        c.add_argument("family", choices=list(FAMILIES))
        c.add_argument("value")
        c.add_argument("--scope", **scope_kw)
    ls = add("list", help="the records that carry a scope")
    ls.add_argument("--scope", **scope_kw)
    ls.add_argument("--json", action="store_true")
    ld = add("load", help="the records tagged for a scope, in full, one page at a time")
    ld.add_argument("--action", action="append", choices=list(db.ACTIONS))
    ld.add_argument("--service", action="append")
    ld.add_argument("--folder", action="append")
    ld.add_argument("--type", action="append", help="a record type (language, code, git ...)")
    ld.add_argument("--unscoped", action="store_true", help="the records that carry no scope tag (the ones no load brings)")
    ld.add_argument("--role", choices=list(db.ROLES), help="the role loading: a workflow bound to a role loads only for it")
    ld.add_argument("--agent", help="the agent loading: a workflow bound to an agent loads only for it")
    ld.add_argument("--page", type=int, default=1)
    ld.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    cmd = args.cmd or "list"
    if cmd == "load":
        out = load(config.wiki_roots(args.cwd), _scopes_from_args(args), args.page)
        if args.json:
            print(json.dumps(out, indent=2))
        else:
            print(out["text"] or "no record is tagged for this scope")
        return 0
    conn = _connect(scoped_root(getattr(args, "scope", "global"), args.cwd))
    try:
        if cmd == "add":
            print(f"{add_scope(conn, args.id, args.family, args.value)} {tag_of(args.family, args.value)}")
        elif cmd == "drop":
            print(f"{drop_scope(conn, args.id, args.family, args.value)} dropped {tag_of(args.family, args.value)}")
        else:
            data = listing(conn)
            if getattr(args, "json", False):
                print(json.dumps(data, indent=2))
            else:
                for r in data["records"]:
                    print(f"{r['id']} {' '.join(r['scopes'])} {r['summary']}")
                if not data["records"]:
                    print("no record carries a scope")
    finally:
        conn.close()
    return 0


def main(argv: list[str] | None = None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["--hook"]:
        out = ""
        try:
            raw = json.load(sys.stdin)
            out = "" if os.environ.get("SHAPA_SCOPE") == "0" else hook(raw if isinstance(raw, dict) else {})
        except Exception:
            out = ""              # a hook never blocks a tool call or a prompt
        if out:
            sys.stdout.write(out)
        sys.exit(0)
    from shapa.ledger import run

    run(run_scope, argv)


if __name__ == "__main__":
    main()
