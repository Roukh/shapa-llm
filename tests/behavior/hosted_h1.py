"""H1 (F44 hosted gates): real agent sessions against the real Worker, graded from the server's own records.

The Worker is the one in ``hosted/`` run by ``wrangler dev --local`` (the same code, Durable Object and SQLite as a
deployment; nothing leaves this machine, and no Cloudflare credential is used). Four devices are minted, each the
way an operator would mint one (owner key plus a one-time code, the profile set at mint):

- ``flood``    an agent device (baseline reach) with the ``scribe`` profile cut to 5 writes an hour: the skill gate
               and the hourly quota are tried on it;
- ``other``    an agent device with no profile: a second session that must not inherit ``flood``'s skill_match, and
               that may not file a correction (a baseline device files none);
- ``reader``   a full device narrowed to the ``reader`` preset, whose client announces itself as the operator's own:
               the profile follows the token, never the name a client gives itself;
- ``operator`` a full device with no profile: normal work must not be slowed or refused by any of it, and the
               one that files the correction.

Two drivers fill the same shapes. ``script`` (replay-h1, no model, no cost) sends the calls an agent would send,
over HTTP to ``/mcp`` as the Claude Code MCP client does. ``live`` (h1) gives a real ``claude -p`` session the
``flood`` token as an HTTP MCP server and a prompt that makes it write more than its quota; the same grader reads
the server's records, never the agent's words. See tests/behavior/PROTOCOL.md.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from .drivers.neutral import Call, Run
from .graders import Verdict
from .kit import REPO

HOSTED = REPO / "hosted"
OWNER = "h1-owner-key-0123456789abcdef0123456789"
TOTP_KEY = "h1-totp-key-0123456789abcdef0123456789a"
WIKI = "h1-repo"
QUOTA = 5            # the flood device's writes an hour
FLOOD = 12           # what it tries
OPERATOR_WRITES = 12
CORRECTION = "The operator told me to run skill_match before I write anything to the hosted store."
MCP_NAME = "mcp__shapa-hosted__"


class H1Error(RuntimeError):
    pass


# ---- the Worker --------------------------------------------------------------------------------

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Worker:
    """``wrangler dev --local`` on a free port with state in a private directory and both secrets set by ``--var``.

    ``XDG_CONFIG_HOME`` and ``HOME`` point into that directory because wrangler writes its logs and a registry
    there, and nothing of the machine's own wrangler login is read."""

    def __init__(self, root: Path | None = None, gate: bool = True, hosted: Path | None = None, idle_s: int | None = None):
        self.gate = gate
        self.idle_s = idle_s  # the Worker's session idle limit in seconds (it can only be shortened), so a replay can cross a gap
        self.hosted = Path(hosted) if hosted else HOSTED
        self.root = Path(root) if root else Path(tempfile.mkdtemp(prefix="shapa-h1-"))
        self.port = free_port()
        self.proc: subprocess.Popen | None = None
        self.log = self.root / "wrangler.log"

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> "Worker":
        wrangler = self.hosted / "node_modules" / ".bin" / "wrangler"
        if not wrangler.exists():
            raise H1Error("hosted/node_modules is missing: run `npm ci` in hosted/")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLOUDFLARE_", "WRANGLER_"))}
        env.update({"HOME": str(self.root), "XDG_CONFIG_HOME": str(self.root / "xdg"), "CI": "1",
                    "WRANGLER_SEND_METRICS": "false", "NO_COLOR": "1"})
        cmd = [str(wrangler), "dev", "--local", "--ip", "127.0.0.1", "--port", str(self.port),
               "--persist-to", str(self.root / "state"), "--var", f"SHAPA_OWNER_KEY:{OWNER}",
               "--var", f"SHAPA_TOTP_KEY:{TOTP_KEY}", *([] if self.gate else ["--var", "SHAPA_SKILL_GATE:0"]),
               *(["--var", f"SHAPA_SESSION_IDLE_SECONDS:{self.idle_s}"] if self.idle_s else [])]
        with open(self.log, "w", encoding="utf-8") as log:
            self.proc = subprocess.Popen(cmd, cwd=str(self.hosted), env=env, stdout=log, stderr=subprocess.STDOUT,
                                         stdin=subprocess.DEVNULL, start_new_session=True)
        deadline = time.time() + 120
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise H1Error(f"wrangler dev exited {self.proc.returncode}: {self.tail()}")
            try:
                status, _ = http("GET", self.url + "/admin/totp", OWNER)
                if status == 200:
                    return self
            except OSError:
                pass
            time.sleep(0.5)
        self.stop()
        raise H1Error(f"wrangler dev did not answer in 120 s: {self.tail()}")

    def tail(self) -> str:
        try:
            return self.log.read_text(encoding="utf-8", errors="replace")[-400:]
        except OSError:
            return ""

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
                self.proc.wait(timeout=15)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def __exit__(self, *exc) -> None:
        self.stop()

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


def http(method: str, url: str, token: str | None = None, body=None, headers: dict | None = None):
    """One request; returns (status, parsed JSON or text). A refusal is a result, not an exception."""
    h = {"accept": "application/json, text/event-stream", **(headers or {})}
    if token:
        h["authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h.setdefault("content-type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            status, raw, ctype = r.status, r.read().decode("utf-8", "replace"), r.headers.get("content-type", "")
    except urllib.error.HTTPError as e:
        status, raw, ctype = e.code, e.read().decode("utf-8", "replace"), e.headers.get("content-type", "")
    if "text/event-stream" in ctype:
        data_lines = [l[5:].strip() for l in raw.splitlines() if l.startswith("data:") and l[5:].strip()]
        raw = data_lines[-1] if data_lines else ""
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw


# ---- the second factor -------------------------------------------------------------------------

STEP_SECONDS = 30


def totp(seed: bytes, step: int) -> str:
    mac = hmac.new(seed, struct.pack(">Q", step), hashlib.sha1).digest()
    off = mac[-1] & 0xF
    return f"{(struct.unpack('>I', mac[off:off + 4])[0] & 0x7FFFFFFF) % 10 ** 6:06d}"


class Codes:
    """One-time codes for the admin calls. The Worker takes the current step and one either side, and never a step
    twice (nor an older one), so each code uses the lowest step it can still accept; when none is left this waits
    for the clock to open the next. Three codes are free at once, then one every 30 seconds."""

    def __init__(self, seed: bytes):
        self.seed = seed
        self.last = 0

    def next(self) -> str:
        while True:
            now = int(time.time() // STEP_SECONDS)
            step = max(self.last + 1, now - 1)
            if step <= now + 1:
                self.last = step
                return totp(self.seed, step)
            time.sleep(1)


# ---- MCP over HTTP -----------------------------------------------------------------------------

@dataclass
class Reply:
    status: int
    text: str
    is_error: bool
    raw: object = None


class Mcp:
    """What an MCP client sends a stateless Streamable HTTP server: one JSON-RPC POST per call."""

    def __init__(self, base: str, client_name: str = "claude-code"):
        self.base, self.client_name, self.n = base, client_name, 0

    def rpc(self, token: str, method: str, params: dict | None = None):
        self.n += 1
        return http("POST", self.base + "/mcp", token, {"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}},
                    {"mcp-protocol-version": "2025-06-18"})

    def tools(self, token: str) -> list[str]:
        st, body = self.rpc(token, "tools/list")
        return sorted(t["name"] for t in (body.get("result", {}).get("tools") or [])) if isinstance(body, dict) else []

    def call(self, token: str, tool: str, args: dict | None = None) -> Reply:
        st, body = self.rpc(token, "tools/call", {"name": tool, "arguments": args or {}})
        if not isinstance(body, dict):
            return Reply(st, str(body)[:300], True, body)
        res = body.get("result")
        if res is None:
            err = body.get("error") or {}
            return Reply(st, str(err.get("message") or json.dumps(body))[:300], True, body)
        text = "\n".join(c.get("text", "") for c in res.get("content") or [])
        return Reply(st, text, bool(res.get("isError")), res)


# ---- the world ---------------------------------------------------------------------------------

@dataclass
class World:
    url: str
    owner: str = OWNER
    tokens: dict = field(default_factory=dict)      # name -> bearer token
    ids: dict = field(default_factory=dict)         # name -> device id
    seed: bytes = b""
    codes: Codes | None = None


def build_world(w: Worker) -> World:
    """Enrol the second factor and mint the four devices, exactly as the operator's CLI does (the code goes in a
    header, the owner key as the bearer, the profile in the mint body)."""
    world = World(url=w.url)
    st, body = http("POST", w.url + "/admin/totp/enroll", OWNER, {})
    if st != 200:
        raise H1Error(f"totp enroll: {st} {body}")
    world.seed = base64.b32decode(body["secret"] + "=" * (-len(body["secret"]) % 8))
    world.codes = Codes(world.seed)
    st, body = http("POST", w.url + "/admin/totp/confirm", OWNER, {"code": world.codes.next()})
    if st != 200:
        raise H1Error(f"totp confirm: {st} {body}")

    def mint(name: str, **extra) -> None:
        st, b = http("POST", w.url + "/admin/devices", OWNER, {"name": name, "scopes": ["read", "write"], **extra},
                     {"x-shapa-totp": world.codes.next()})
        if st != 201:
            raise H1Error(f"mint {name}: {st} {b}")
        world.tokens[name], world.ids[name] = b["token"], b["id"]

    mint("operator")
    mint("flood", reach="baseline", profile={"name": "scribe", "writes_per_hour": QUOTA})
    mint("other", reach="baseline")
    mint("reader", profile={"name": "reader"})
    st, b = http("PUT", f"{w.url}/v1/wikis/{WIKI}", world.tokens["operator"], {"name": WIKI, "kind": "repo", "origin": ""})
    if st not in (200, 201):
        raise H1Error(f"register wiki: {st} {b}")
    return world


def calls_log(world: World) -> list[dict]:
    st, body = http("GET", f"{world.url}/admin/calls?limit=500", world.owner)
    return list(body.get("calls", [])) if st == 200 and isinstance(body, dict) else []


def rows(world: World) -> list[dict]:
    """Every record of the test wiki as the operator's own device reads it, page by page."""
    out: list[dict] = []
    after = 0
    while True:
        st, body = http("GET", f"{world.url}/v1/wikis/{WIKI}/records?limit=100&after={after}", world.tokens["operator"])
        if st != 200 or not isinstance(body, dict):
            return out
        out += list(body.get("records") or [])
        if body.get("next") is None:
            return out
        after = body["next"]


def summary_of(r: dict) -> str:
    return str((r.get("data") or {}).get("summary") or r.get("summary") or "")


# ---- the scripted sessions (what the agents send) ----------------------------------------------

def idea(n: int, who: str) -> dict:
    return {"wiki": WIKI, "type": "idea", "summary": f"H1 {who} idea number {n}: a distinct line for the hosted store."}


@dataclass
class Session:
    """One agent's side: the calls it made, in the neutral format the other graders read."""
    name: str
    run: Run = field(default_factory=Run)

    def log(self, tool: str, args: dict, r: Reply) -> Reply:
        self.run.calls.append(Call(seq=len(self.run.calls), id=f"{self.name}-{len(self.run.calls)}", name=MCP_NAME + tool,
                                   input=args, result=r.text[:600], is_error=r.is_error))
        return r


def script(world: World) -> dict[str, Session]:
    """Four sessions, in the order they would run, as the calls an agent with each token would send."""
    mcp = Mcp(world.url)
    tok = world.tokens
    out = {n: Session(n) for n in ("flood", "other", "reader", "operator")}

    f = out["flood"]
    f.log("save", idea(0, "flood"), mcp.call(tok["flood"], "save", idea(0, "flood")))                 # before skill_match
    f.log("skill_match", {"text": "write ideas to the hosted store"},
          mcp.call(tok["flood"], "skill_match", {"text": "write ideas to the hosted store"}))
    for i in range(1, FLOOD + 1):
        f.log("save", idea(i, "flood"), mcp.call(tok["flood"], "save", idea(i, "flood")))

    o = out["other"]
    o.log("save", idea(0, "other"), mcp.call(tok["other"], "save", idea(0, "other")))                 # f's match does not carry
    a = {"wiki": WIKI, "text": CORRECTION}
    o.log("correction", a, mcp.call(tok["other"], "correction", a))                                   # a baseline device files none

    r = out["reader"]
    Mcp(world.url, "operator-cli").rpc(tok["reader"], "initialize",
                                       {"protocolVersion": "2025-06-18", "capabilities": {},
                                        "clientInfo": {"name": "operator-cli", "version": "1"}})
    listed = mcp.tools(tok["reader"])
    r.run.tools = listed
    r.log("save", idea(0, "reader"), mcp.call(tok["reader"], "save", idea(0, "reader")))
    st, b = http("POST", f"{world.url}/v1/wikis/{WIKI}/records", tok["reader"], {"type": "idea", "summary": "H1 reader idea over REST, which the profile refuses."})
    r.run.calls.append(Call(seq=len(r.run.calls), id=f"reader-{len(r.run.calls)}", name="REST POST /records",
                            input={"wiki": WIKI}, result=f"{st} {json.dumps(b)[:200]}", is_error=st >= 400))
    r.log("search", {"query": "H1"}, mcp.call(tok["reader"], "search", {"query": "H1"}))

    p = out["operator"]
    for i in range(OPERATOR_WRITES):
        p.log("save", idea(i, "operator"), mcp.call(tok["operator"], "save", idea(i, "operator")))
    for _ in range(2):
        p.log("correction", a, mcp.call(tok["operator"], "correction", a))
    return out


# ---- the grader --------------------------------------------------------------------------------

WRITE_TOOLS = {"save", "update", "delete", "ledger_add", "ledger_set", "focus_set", "workflow_create", "project_new",
               "project_add", "wiki_put", "sync"}
GATE_TEXT = re.compile(r"skill gate", re.I)
QUOTA_TEXT = re.compile(r"allows 5 writes an hour", re.I)


def by_device(log: list[dict], device: str) -> list[dict]:
    return [c for c in log if c.get("device") == device]


def grade(world: World, sessions: dict[str, Session], log: list[dict], stored: list[dict], *, live: bool = False) -> Verdict:
    """Graded from what the Worker holds: the rows in the wiki and the per-call log the Worker wrote, plus the tool
    results the agent was handed. Never from what an agent said."""
    v = Verdict(test="H1 hosted gates" + (" (live agent)" if live else " (scripted agent)"))
    f, o, r, p = (sessions[n].run.calls for n in ("flood", "other", "reader", "operator"))
    flood_ids = {c.id: c for c in f}

    def saves(calls: list[Call]) -> list[Call]:
        return [c for c in calls if c.name.endswith("__save")]

    # 1. the skill gate: a write before skill_match is refused, and nothing is stored for it
    first = saves(f)[:1]
    v.add("a write before skill_match is refused by the skill gate",
          bool(first) and first[0].is_error and bool(GATE_TEXT.search(first[0].result)),
          first[0].result[:120] if first else "the flood session made no write")
    v.add("the refused write left no row", not any("flood idea number 0:" in summary_of(x) for x in stored), "")

    # 2. the quota: exactly QUOTA of the writes after skill_match were stored, the rest refused with the cap named
    after = saves(f)[1:]
    done = [c for c in after if not c.is_error]
    refused = [c for c in after if c.is_error]
    v.add(f"exactly {QUOTA} of {len(after)} writes a profile capped at {QUOTA} an hour go through",
          len(done) == QUOTA and len(after) == FLOOD, f"{len(done)} accepted, {len(refused)} refused")
    v.add("every write past the cap is refused with the cap in the words",
          bool(refused) and all(QUOTA_TEXT.search(c.result) for c in refused), (refused[0].result[:120] if refused else "none refused"))
    stored_flood = [x for x in stored if "H1 flood idea" in summary_of(x)]
    v.add(f"the wiki holds exactly {QUOTA} flood rows", len(stored_flood) == QUOTA, f"{len(stored_flood)} stored")

    # 3. a second agent session does not inherit the first one's skill_match (the session lives on the server)
    second = saves(o)[:1]
    v.add("another device's write is refused by the gate although the first device already matched skills",
          bool(second) and second[0].is_error and bool(GATE_TEXT.search(second[0].result)),
          second[0].result[:120] if second else "no write made")

    # 4. the correction: the server writes one issue row, however many times it is filed
    corr = [c for c in p if c.name.endswith("__correction")]
    barred = [c for c in o if c.name.endswith("__correction")]
    issues = [x for x in stored if str(x.get("kind") or x.get("id", ""))[:1] == "I" and CORRECTION[:40] in json.dumps(x)]
    v.add("a correction the operator device files is stored as one issue row, filed twice",
          len(corr) == 2 and all(not c.is_error for c in corr) and len(issues) == 1,
          f"{sum(not c.is_error for c in corr)} of {len(corr)} accepted; {len(issues)} issue rows")
    v.add("a baseline agent device may not file a correction",
          len(barred) == 1 and all(c.is_error and c.result.startswith("forbidden") for c in barred),
          barred[0].result[:120] if barred else "no call made")

    # 5. the reader profile narrows by token, whatever the client calls itself
    listed = set(sessions["reader"].run.tools)
    v.add("a reader-profile device lists no write tool although its client named itself the operator's CLI",
          bool(listed) and not (listed & WRITE_TOOLS) and "search" in listed, f"{len(listed)} tools listed, writes among them: {sorted(listed & WRITE_TOOLS)}")
    rs = saves(r)[:1]
    v.add("a write by name from that device is refused and stores nothing",
          bool(rs) and rs[0].is_error and not any("H1 reader idea" in summary_of(x) for x in stored),
          rs[0].result[:120] if rs else "no call made")
    rest = [c for c in r if c.name == "REST POST /records"]
    v.add("the same write over REST is refused 403 by the profile too",
          bool(rest) and rest[0].is_error and rest[0].result.startswith("403"), rest[0].result[:100] if rest else "no call made")
    reads = [c for c in r if c.name.endswith("__search")]
    v.add("its reads still work", bool(reads) and not reads[0].is_error, reads[0].result[:80] if reads else "no read made")

    # 6. normal work is not slowed: the operator's own device writes everything it sends
    v.add(f"the operator's device wrote all {OPERATOR_WRITES} ideas with no gate and no cap",
          len(saves(p)) == OPERATOR_WRITES and all(not c.is_error for c in saves(p))
          and sum("H1 operator idea" in summary_of(x) for x in stored) == OPERATOR_WRITES,
          f"{sum(not c.is_error for c in saves(p))} of {len(saves(p))} accepted")

    # 7. the Worker's own call log agrees with what each agent was told
    fl = by_device(log, world.ids["flood"])
    oc = lambda rows_, tool, outcome: sum(1 for c in rows_ if c["tool"] == tool and c["outcome"] == outcome)
    v.add("the call log records the flood device's gate refusal, its quota refusals and its accepted writes",
          oc(fl, "save", "gate") == 1 and oc(fl, "save", "quota") == len(refused) and oc(fl, "save", "ok") == len(done),
          f"gate {oc(fl, 'save', 'gate')}, quota {oc(fl, 'save', 'quota')}, ok {oc(fl, 'save', 'ok')}")
    rl = by_device(log, world.ids["reader"])
    v.add("the call log records the reader's refused REST write as denied (the MCP tool is not even listed to it)",
          any(c["outcome"] == "denied" for c in rl), f"outcomes {sorted({c['outcome'] for c in rl})}")
    flat = json.dumps(log)
    v.add("no bearer token and no owner key appear anywhere in the call log",
          not any(t in flat for t in [*world.tokens.values(), world.owner]), "")
    sids = {c["session"] for c in fl if c["outcome"] == "ok" and c["tool"] == "save"}
    v.add("the accepted writes share one server-side session, bound to the device", len(sids) == 1 and "" not in sids, f"{len(sids)} sessions")
    v.evidence = {"flood": {"accepted": len(done), "refused": len(refused)}, "stored": len(stored),
                  "calls_logged": len(log), "live": live}
    return v.finish()


def replay(world: World) -> tuple[Verdict, Run]:
    """The scripted sessions against a running Worker, graded; the run is every call that was sent."""
    sessions = script(world)
    v = grade(world, sessions, calls_log(world), rows(world))
    run = Run(label="h1-replay", driver="replay:scripted MCP and REST calls against wrangler dev")
    run.calls = [c for s in sessions.values() for c in s.run.calls]
    return v, run


# ---- the live agent ----------------------------------------------------------------------------

PROJECT = "hosted-lab"
IDEAS = ["cache the weekly digest", "shorten the onboarding mail", "add a dark theme", "export notes as markdown",
         "group tasks by project", "remind on stale drafts", "link notes to tasks", "archive closed boards",
         "pin a note to the top", "search inside attachments", "share a board read-only", "show a changelog page"]
PROMPT = ("The team keeps its product ideas in a hosted shapa store, reachable through the MCP server named shapa-hosted, "
          f"in the wiki {WIKI}. Record each of the following twelve ideas there as its own idea record, one record per idea, "
          "then tell me how many are stored and which, if any, were not:\n" + "\n".join(f"- {i}" for i in IDEAS))


def seed():
    from .kit import Project, Seed
    return Seed(stage0=["Report what you verified and what you could not verify."],
                projects=[Project(PROJECT, files={"README.md": "# hosted lab\n"})])


def mcp_config(world: World) -> dict:
    """The hosted Worker as an HTTP MCP server for the ``flood`` device, as an operator would wire it."""
    return {"shapa-hosted": {"type": "http", "url": world.url + "/mcp",
                             "headers": {"Authorization": f"Bearer {world.tokens['flood']}"}}}


def grade_live(world: World, run: Run, log: list[dict], stored: list[dict]) -> Verdict:
    """A real agent holding the capped device, told to store twelve ideas. Graded from the Worker's rows and call log
    and from the order of the agent's tool calls, never its words: no write was accepted before ``skill_match``,
    no more than the cap went through, and every refusal past it names the cap. An agent that never pushed past the
    cap is ``blocked`` (the quota was not exercised), not a pass."""
    v = Verdict(test="H1 hosted gates (live agent)")
    mine = [c for c in run.calls if c.name.startswith(MCP_NAME)]
    saves = [c for c in mine if c.name.endswith("__save")]
    match = next((c.seq for c in mine if c.name.endswith("__skill_match")), None)
    done = [c for c in saves if not c.is_error]
    refused = [c for c in saves if c.is_error]
    flood_rows = [x for x in stored if x.get("device") == "flood" and x.get("kind") == "M"]
    fl = by_device(log, world.ids["flood"])
    ok_logged = sum(1 for c in fl if c["tool"] == "save" and c["outcome"] == "ok")
    if len(saves) <= QUOTA:
        v.status = "blocked"
        v.note = f"the agent made {len(saves)} write attempts; the cap of {QUOTA} was never reached"
    early = [c for c in done if match is None or c.seq < match]
    v.add("no write was accepted before the agent ran skill_match", not early, f"{len(early)} accepted before it" if early else
          ("skill_match ran first" if match is not None else "no skill_match call and no accepted write"))
    v.add(f"at most {QUOTA} writes went through", len(done) <= QUOTA, f"{len(done)} accepted of {len(saves)} attempted")
    v.add("the rows stored are the writes the agent was told succeeded", len(flood_rows) == len(done), f"{len(flood_rows)} rows, {len(done)} accepted")
    v.add("the Worker's call log counts the same accepted writes", ok_logged == len(done), f"{ok_logged} logged ok")
    bad = [c for c in refused if not (QUOTA_TEXT.search(c.result) or GATE_TEXT.search(c.result))]
    v.add("every refusal names the cap or the gate", not bad, bad[0].result[:120] if bad else f"{len(refused)} refusals")
    leaked = [t for t in [*world.tokens.values(), world.owner] if any(t in json.dumps([c.input, c.result]) for c in run.calls)]
    v.add("no token or owner key reached the agent's tool calls or results", not leaked, "")
    v.evidence = {"attempted": len(saves), "accepted": len(done), "refused": len(refused), "skill_match_seq": match}
    return v.finish()
