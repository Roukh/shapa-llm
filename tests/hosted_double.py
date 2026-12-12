"""An in-process reference double of the hosted store (test only).

It implements the contract in ``.shapa/arch/hosted.md`` - the sync op table, the
auth routes the client uses - behind the same ``transport(method, url, headers,
body, timeout)`` signature the client's HTTP layer takes, so tests need no
socket. The real server is tested separately; this double only has to agree
with the contract.
"""

import json
import re
import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

OWNER_KEY = "o" * 40
TOTP_CODE = "123456"   # the one-time code this double accepts, once per step-up (the real one is RFC 6238)
TOTP_SEED = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
MAX_OPS = 200
MAX_RECORD_BYTES = 1_000_000
MAX_REQUEST_BYTES = 8 * 1024 * 1024
MAX_WANT = 500
PAGE_BYTES = 8_000_000
RESERVED_NOTES = ("agents.md", "claude.md", "gemini.md", "placement.md")
CLOCK_SKEW = timedelta(minutes=5)


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")



def clamp_future(stamp):
    """A stamp more than five minutes ahead of the server clock is clamped to it."""
    limit = (datetime.now(timezone.utc) + CLOCK_SKEW).strftime("%Y-%m-%dT%H:%M:%SZ")
    return now_iso() if stamp > limit else stamp


class Wiki:
    def __init__(self, key, name="", kind="repo", origin=""):
        self.key, self.name, self.kind, self.origin = key, name, kind, origin
        self.records = {}   # id -> wire record (with rev, deleted, device)
        self.seq = 0
        self.counters = {}  # kind -> next number

    def next_rev(self):
        self.seq += 1
        return self.seq

    def bump(self, kind, n):
        self.counters[kind] = max(self.counters.get(kind, 1), n)

    def fresh_id(self, kind):
        n = self.counters.get(kind, 1)
        while f"{kind}{n}" in self.records:
            n += 1
        self.counters[kind] = n + 1
        return f"{kind}{n}"


class HostedDouble:
    def __init__(self, *, page_size=500, page_bytes=PAGE_BYTES):
        self.page_bytes = page_bytes
        self.refuse = None     # fn(record) -> error message: the server refuses that record
        self.wikis = {}
        self.devices = {}      # id -> {name, scopes, token, revoked}
        self.page_size = page_size
        self.calls = []        # (method, path) of every request, for assertions
        self.sync_requests = []
        self.lock = threading.Lock()
        self.hang = None       # a threading.Event the next request waits on
        self.mutate_response = None  # fn(path, payload) -> payload, to play hostile server
        self.redirect_to = None
        self.on_sync = None    # fn(key, request) called before a sync request is processed
        self.totp = {"enrolled": False, "pending": False}
        self.events = []       # the audit log: dicts as the Worker lists them
        self.reverify_bodies = []  # the places the re-verification requests named ("" when none)
        self.codes_seen = []   # the one-time codes the step-up routes were sent
        self.profile_bodies = []   # the profile bodies the profile route was sent
        self.call_log = []     # the per-call log: dicts as the Worker lists them
        self.call_queries = []  # the query of every /admin/calls request
        self.last_query = {}
        self.node_keys = set()  # wikis a repo node of the hierarchy names: removed only with force=1
        self.single_use_codes = False  # when set, a one-time code is accepted once, as the Worker does
        self.used_codes = set()
        self.batch_bodies = []  # the bodies the batch wiki removal was sent
        self.merge_bodies = []  # the bodies the wiki merge was sent
        self.edited_after_delete = 0  # what the miniature merge reports as edited after a delete

    # -- transport ---------------------------------------------------------------------
    def transport(self, method, url, headers, body, timeout):
        parts = urlsplit(url)
        path = parts.path
        self.calls.append((method, path))
        if self.hang is not None:
            self.hang.wait(30)
        if self.redirect_to:
            return 302, {"location": self.redirect_to}, b""
        status, payload = self.route(method, path, parse_qs(parts.query), headers, body)
        if self.mutate_response is not None and isinstance(payload, dict):
            payload = self.mutate_response(path, payload)
        if isinstance(payload, str):
            return status, {"content-type": "text/plain"}, payload.encode()
        return status, {"content-type": "application/json"}, json.dumps(payload).encode()

    # -- routing -----------------------------------------------------------------------
    def route(self, method, path, query, headers, body):
        auth = {k.lower(): v for k, v in headers.items()}.get("authorization", "")
        bearer = auth[7:] if auth.startswith("Bearer ") else ""
        if path == "/health":
            return 200, {"ok": True}
        if path.startswith("/admin/"):
            if bearer != OWNER_KEY:
                return 401, self.err("unauthorized", "bad owner key")
            self.last_query = {k: v[0] for k, v in query.items()}
            return self.admin(method, path, body, {k.lower(): v for k, v in headers.items()})
        device = self.device_for(bearer)
        if device is None:
            return 401, self.err("unauthorized", "bad token")
        if path == "/v1/whoami":
            return 200, {"id": device["id"], "name": device["name"], "scopes": device["scopes"]}
        if path == "/v1/wikis" and method == "GET":
            return 200, {"wikis": [{"key": w.key, "name": w.name, "kind": w.kind, "origin": w.origin, "created": now_iso(),
                                    "counts": {"memory": sum(1 for r in w.records.values() if not r.get("deleted"))}}
                                   for w in self.wikis.values()]}
        m = re.fullmatch(r"/v1/wikis/([^/]+)", path)
        if m and method == "PUT":
            return self.put_wiki(m.group(1), json.loads(body or b"{}"))
        m = re.fullmatch(r"/v1/wikis/([^/]+)/sync", path)
        if m and method == "POST":
            return self.sync(m.group(1), device, json.loads(body or b"{}"))
        return 404, self.err("not_found", path)

    def merge_pair(self, src, into, dry_run):
        """The merge of the contract in miniature: by uid, copied / duplicate / replaced (the copy is newer) / kept; then the copy goes."""
        base = {"src": src, "into": into, "dry_run": dry_run}
        if src == "global" or into == "global":
            return {**base, "status": "refused", "message": "the global wiki is never merged"}
        if src not in self.wikis or into not in self.wikis:
            return {**base, "status": "not_found", "message": f"no wiki {src if src not in self.wikis else into}"}
        totals = {"copied": 0, "duplicate": 0, "replaced": 0, "kept": 0, "tombstoned": 0}
        counts = {}
        dst = self.wikis[into]
        held = {r.get("uid"): r for r in dst.records.values()}
        for rec in list(self.wikis[src].records.values()):
            if rec.get("deleted"):
                continue
            there = held.get(rec.get("uid"))
            if there is None:
                verdict = "copied"
            elif there.get("data") == rec.get("data"):
                verdict = "duplicate"
            else:
                verdict = "replaced" if rec.get("updated", "") > there.get("updated", "") else "kept"
            totals[verdict] += 1
            kind = {"M": "memory", "R": "rule", "J": "job"}.get(rec["id"][0], "record")
            counts.setdefault(kind, {"copied": 0, "duplicate": 0, "replaced": 0, "kept": 0, "tombstoned": 0})[verdict] += 1
            if verdict == "replaced" and not dry_run:
                there.update({"data": rec["data"], "updated": rec["updated"]})
            if verdict == "copied" and not dry_run:
                dst.records[rec["id"] if rec["id"] not in dst.records else dst.fresh_id(rec["id"][0])] = rec
        out = {**base, "status": "dry_run" if dry_run else "merged", "counts": counts, "totals": totals, "relabelled": 0,
               "refused": [], "refused_total": 0, "future_dated": 0, "edited_after_delete": self.edited_after_delete, "history": []}
        if not dry_run:
            gone = self.wikis.pop(src)
            out["removed"] = {"records": sum(1 for r in gone.records.values() if not r.get("deleted")), "node": src in self.node_keys}
        return out

    @staticmethod
    def err(code, message):
        return {"error": {"code": code, "message": message}}

    def device_for(self, bearer):
        for d in self.devices.values():
            if d["token"] == bearer and not d["revoked"]:
                return d
        return None

    def step_up(self, headers):
        """The Worker's second factor on a mint, a re-verification and revoke-all: a header with a current code."""
        code = headers.get("x-shapa-totp", "")
        self.codes_seen.append(code)
        if not code:
            return 401, self.err("unauthorized", "a one-time code is required (header x-shapa-totp)")
        if code != TOTP_CODE or (self.single_use_codes and code in self.used_codes):
            return 401, self.err("unauthorized", "wrong or already used code")
        self.used_codes.add(code)
        return None

    def admin(self, method, path, body, headers=None):
        headers = headers or {}
        if (path == "/admin/devices" and method == "POST") or path == "/admin/revoke-all" \
                or re.fullmatch(r"/admin/devices/[^/]+/(reverify|profile)", path) \
                or (method == "DELETE" and path.startswith("/admin/wikis/")) \
                or (method == "POST" and path in ("/admin/wikis/remove", "/admin/wikis/merge")):
            refused = self.step_up(headers)
            if refused:
                return refused
        if path == "/admin/wikis/remove" and method == "POST":
            sent = json.loads(body or b"{}")
            self.batch_bodies.append(sent)
            results = []
            for key in sent.get("keys", []):
                if key == "global":
                    results.append({"key": key, "status": "refused", "records": 0, "node": False,
                                    "message": "the global wiki is never removed"})
                elif key not in self.wikis:
                    results.append({"key": key, "status": "not_found", "records": 0, "node": False, "message": f"no wiki {key}"})
                elif key in self.node_keys and not sent.get("force"):
                    results.append({"key": key, "status": "refused", "records": 0, "node": False,
                                    "message": f"wiki {key} is named by a repo node of the hierarchy: removing it takes force=1"})
                else:
                    gone = self.wikis.pop(key)
                    results.append({"key": key, "status": "removed", "node": key in self.node_keys,
                                    "records": sum(1 for r in gone.records.values() if not r.get("deleted"))})
            return 200, {"results": results}
        if path == "/admin/wikis/merge" and method == "POST":
            sent = json.loads(body or b"{}")
            self.merge_bodies.append(sent)
            return 200, {"results": [self.merge_pair(p["src"], p["into"], bool(sent.get("dry_run"))) for p in sent.get("pairs", [])]}
        m = re.fullmatch(r"/admin/wikis/([^/]+)", path)
        if m and method == "DELETE":
            key = m.group(1)
            if key == "global":
                return 409, self.err("conflict", "the global wiki is never removed")
            if key not in self.wikis:
                return 404, self.err("not_found", f"no wiki {key}")
            if key in self.node_keys and self.last_query.get("force") != "1":
                return 409, self.err("conflict", f"wiki {key} is named by a repo node of the hierarchy: removing it takes force=1")
            gone = self.wikis.pop(key)
            return 200, {"removed": key, "records": sum(1 for r in gone.records.values() if not r.get("deleted")),
                         "node": key in self.node_keys}
        if path == "/admin/totp" and method == "GET":
            return 200, {**self.totp, "key_configured": True}
        if path == "/admin/totp/enroll" and method == "POST":
            if self.totp["enrolled"]:
                refused = self.step_up(headers)
                if refused:
                    return refused
            self.totp["pending"] = True
            return 200, {"secret": TOTP_SEED, "uri": f"otpauth://totp/shapa%3Ahosted.example?secret={TOTP_SEED}&issuer=shapa&algorithm=SHA1&digits=6&period=30"}
        if path == "/admin/totp/confirm" and method == "POST":
            if json.loads(body).get("code") != TOTP_CODE or not self.totp["pending"]:
                return 401, self.err("unauthorized", "wrong or already used code")
            self.totp = {"enrolled": True, "pending": False}
            return 200, {"enrolled": True}
        if path == "/admin/revoke-all" and method == "POST":
            ids = [d["id"] for d in self.devices.values() if not d["revoked"]]
            for i in ids:
                self.devices[i]["revoked"] = True
            return 200, {"revoked": ids}
        m = re.fullmatch(r"/admin/devices/([^/]+)/reverify", path)
        if m and method == "POST":
            d = self.devices.get(m.group(1))
            if d is None:
                return 404, self.err("not_found", "no such device")
            sent = json.loads(body or b"{}").get("place", "") if body else ""
            self.reverify_bodies.append(sent)
            if d.get("pending_place") and sent != d["pending_place"]:
                return 409, self.err("conflict", "the place waiting for approval is not the one you confirmed")
            d["verified"] = True
            d["pending_place"] = ""
            return 200, {"device": {"id": d["id"], "verify_expires": "2099-01-15T00:00:00Z"}}
        m = re.fullmatch(r"/admin/devices/([^/]+)/profile", path)
        if m and method == "PUT":
            from shapa import profiles

            d = self.devices.get(m.group(1))
            if d is None:
                return 404, self.err("not_found", "no such device")
            spec = json.loads(body)["profile"]
            self.profile_bodies.append(dict(spec) if spec else spec)
            if spec is None:
                d["profile"] = None
            else:
                try:
                    name = spec.pop("name")
                    d["profile"] = profiles.resolve(name, spec)
                except profiles.ProfileError as e:
                    return 400, self.err("invalid", str(e))
            return 200, {"device": {k: v for k, v in d.items() if k != "token"}}
        m = re.fullmatch(r"/admin/clients/(.+)", path)
        if m and method == "DELETE":
            return 200, {"revoked": [i for i, d in self.devices.items() if d.get("client_id") == m.group(1)]}
        if path == "/admin/events" and method == "GET":
            return 200, {"events": self.events}
        if path == "/admin/calls" and method == "GET":
            self.call_queries.append(dict(self.last_query))
            keep = [c for c in self.call_log
                    if (not self.last_query.get("device") or c["device"] == self.last_query["device"])
                    and (not self.last_query.get("outcome") or c["outcome"] == self.last_query["outcome"])]
            return 200, {"calls": keep[:int(self.last_query.get("limit", 100))]}
        if path == "/admin/devices" and method == "POST":
            req = json.loads(body)
            did = f"d{len(self.devices) + 1}"
            token = f"shp_{did}_" + "s3cr3t" * 6
            self.devices[did] = {"id": did, "name": req["name"], "scopes": req["scopes"],
                                 "wikis": req.get("wikis"), "reach": req.get("reach", "full"), "profile": req.get("profile"),
                                 "token": token, "revoked": False}
            return 200, {"id": did, "token": token, "reach": self.devices[did]["reach"]}
        if path == "/admin/devices" and method == "GET":
            return 200, {"devices": [{k: v for k, v in d.items() if k != "token"}
                                     for d in self.devices.values()]}
        m = re.fullmatch(r"/admin/devices/([^/]+)", path)
        if m and method == "DELETE":
            if m.group(1) not in self.devices:
                return 404, self.err("not_found", "no such device")
            self.devices[m.group(1)]["revoked"] = True
            return 200, {"ok": True}
        return 404, self.err("not_found", path)

    def put_wiki(self, key, req):
        wiki = self.wikis.get(key)
        if wiki is None:
            self.wikis[key] = Wiki(key, req.get("name", ""), req.get("kind", "repo"),
                                   req.get("origin", ""))
        elif (req.get("origin") or "") != wiki.origin:
            return 409, self.err("conflict", "origin differs")
        return 200, {"key": key}

    # -- the sync op table -------------------------------------------------------------
    def sync(self, key, device, req):
        wiki = self.wikis.get(key)
        if wiki is None:
            return 404, self.err("not_found", "no such wiki")
        ops = req.get("ops") or []
        if len(ops) > MAX_OPS:
            return 400, self.err("invalid", "too many ops")
        if len(json.dumps(req)) > MAX_REQUEST_BYTES or len(req.get("want") or []) > MAX_WANT:
            return 413, self.err("too_large", "request too large")
        for op in ops:
            if op["op"] == "put" and len(json.dumps(op["record"], separators=(",", ":"))) > MAX_RECORD_BYTES:
                return 413, self.err("too_large", "record too large")
        self.sync_requests.append((key, req))
        if self.on_sync is not None:
            self.on_sync(key, req)
        for kind, n in (req.get("counters") or {}).items():
            wiki.bump(kind, int(n))
        results, rejected, renames = [], [], {}
        for op in ops:
            if op["op"] == "del" and "delete" not in device["scopes"] and not self.own(wiki, device, op):
                res = {"id": op["id"], "status": "rejected", "rev": 0,
                       "error": "this device lacks the delete scope"}
            else:
                res = self.apply_op(wiki, device, op, renames)
            results.append(res)
            if res["status"] == "rejected":
                rejected.append(res.get("new_id") or (op["record"]["id"] if op["op"] == "put" else op["id"]))
        cursor = int(req.get("cursor") or 0)
        pending = sorted((r for r in wiki.records.values() if r["rev"] > cursor),
                         key=lambda r: r["rev"])
        page, size = [], 0
        for r in pending:  # a page holds at most page_size records and page_bytes of JSON
            n = len(json.dumps(r))
            if page and (len(page) >= self.page_size or size + n > self.page_bytes):
                break
            page.append(r)
            size += n
        more = len(page) < len(pending)
        extra = [wiki.records[i] for i in list(req.get("want") or []) + rejected
                 if i in wiki.records and wiki.records[i] not in page]
        out_cursor = page[-1]["rev"] if more else wiki.seq
        return 200, {"cursor": out_cursor, "results": results, "changes": page + extra,
                     "counters": dict(wiki.counters), "more": more}

    def apply_op(self, wiki, device, op, renames):
        if op["op"] == "put":
            return self.apply_put(wiki, device, op, renames)
        return self.apply_del(wiki, device, op)

    def apply_put(self, wiki, device, op, renames):
        rec = json.loads(json.dumps(op["record"]))
        orig = rec["id"]
        # a rename earlier in this request rewrites later references to the old id
        data = rec.get("data") or {}
        if data.get("parent") in renames:
            data["parent"] = renames[data["parent"]]
        rec["links"] = [[renames.get(dst, dst), rel] for dst, rel in rec.get("links") or []]
        base_rev = op.get("base_rev")
        if rec["kind"] == "N" and rec["id"].rsplit("/", 1)[-1].lower() in RESERVED_NOTES:
            return {"id": orig, "status": "rejected", "rev": 0, "error": "reserved note name"}
        if self.refuse is not None and (msg := self.refuse(rec)):
            return {"id": orig, "status": "rejected", "rev": 0, "error": msg}
        if rec["kind"] == "N":  # a note path is its identity
            twin = wiki.records.get(orig)
            # as the Worker: a note's tags are the server's (a sync put keeps the stored ones; none on create)
            rec["tags"] = list(twin["tags"]) if twin is not None and not twin["deleted"] else []
        else:
            twin = next((r for r in wiki.records.values() if r["uid"] == rec["uid"]), None)
        if twin is not None:  # the uid already lives here, maybe under another id
            res = self.same_uid(wiki, device, twin, rec, base_rev)
            if twin["id"] != orig:
                res["new_id"] = twin["id"]
                renames[orig] = twin["id"]
            return {**res, "id": orig}
        held = self.focus_holder(wiki, rec)
        if held is not None:  # a wiki has one focus record (the Worker refuses a second uid)
            return {"id": orig, "status": "rejected", "rev": 0,
                    "error": f"this wiki already has its focus record {held}"}
        cur = wiki.records.get(orig)
        if cur is None:
            return self.store(wiki, device, rec, "accepted", orig)
        new = wiki.fresh_id(rec["kind"])  # the id is held by another uid
        renames[orig] = new
        rec["id"] = new
        res = self.store(wiki, device, rec, "renamed", orig)
        res["new_id"] = new
        return res

    @staticmethod
    def focus_holder(wiki, rec):
        """The id of the live focus record of another uid, if *rec* is a focus record."""
        if rec["kind"] != "D" or "focus" not in (rec.get("tags") or []):
            return None
        for other in wiki.records.values():
            if (other["kind"] == "D" and not other["deleted"] and other["uid"] != rec["uid"]
                    and "focus" in (other.get("tags") or [])):
                return other["id"]
        return None

    def same_uid(self, wiki, device, cur, rec, base_rev):
        rec = {**rec, "id": cur["id"]}
        if not cur["deleted"] and self.same_content(cur, rec):
            return {"status": "noop", "rev": cur["rev"]}
        if base_rev is not None and base_rev == cur["rev"]:
            return self.store(wiki, device, rec, "accepted", cur["id"])
        if rec["kind"] == "N" and base_rev is None and not cur["deleted"]:
            return {"status": "rejected", "rev": cur["rev"]}  # a file mtime is not an edit time
        if rec["updated"] > cur["updated"]:
            return self.store(wiki, device, rec, "accepted", cur["id"])
        return {"status": "rejected", "rev": cur["rev"]}

    @staticmethod
    def same_content(cur, rec):
        return all(cur.get(f) == rec.get(f) for f in ("data", "tags", "links", "updated"))

    def store(self, wiki, device, rec, status, orig):
        rev = wiki.next_rev()
        data = {k: v for k, v in (rec.get("data") or {}).items() if k != "verify"}  # never stored
        stored = {"id": rec["id"], "uid": rec.get("uid", ""), "kind": rec["kind"],
                  "created": rec["created"],
                  "updated": clamp_future(rec["updated"]), "rev": rev, "deleted": False,
                  "device": device["name"], "data": data,
                  "tags": sorted(set(rec.get("tags") or [])),
                  "links": sorted(rec.get("links") or [])}
        wiki.records[rec["id"]] = stored
        m = re.fullmatch(r"([A-Z])(\d+)", rec["id"])
        if m:
            wiki.bump(m.group(1), int(m.group(2)) + 1)
        return {"id": orig, "status": status, "rev": rev}

    @staticmethod
    def target(wiki, op):
        """The live record a delete names: by uid under any id, a note (no uid) by its path."""
        if op["uid"]:
            return next((r for r in wiki.records.values()
                         if r["uid"] == op["uid"] and not r["deleted"] and r["kind"] != "N"), None)
        cur = wiki.records.get(op["id"])
        return cur if cur is not None and not cur["deleted"] and cur["kind"] == "N" else None

    def own(self, wiki, device, op):
        """A device may delete a note it wrote last (a note has no uid) without the delete scope."""
        cur = self.target(wiki, op)
        return not op["uid"] and cur is not None and cur["device"] == device["name"]

    def apply_del(self, wiki, device, op):
        cur = self.target(wiki, op)
        if cur is None:
            return {"id": op["id"], "status": "noop", "rev": 0}
        if op.get("base_rev") == cur["rev"] or cur["updated"] <= op["deleted_at"]:
            cur["deleted"], cur["rev"], cur["device"] = True, wiki.next_rev(), device["name"]
            return {"id": op["id"], "status": "accepted", "rev": cur["rev"]}
        return {"id": op["id"], "status": "rejected", "rev": cur["rev"]}

    # -- test helpers ------------------------------------------------------------------
    def add_device(self, name="dev", scopes=("read", "write", "delete")):
        did = f"d{len(self.devices) + 1}"
        token = f"shp_{did}_" + "s3cr3t" * 6
        self.devices[did] = {"id": did, "name": name, "scopes": list(scopes), "token": token,
                             "revoked": False}
        return did, token

    def remote_delete(self, key, record_id):
        """Play a delete made through the REST API: tombstone the record."""
        wiki = self.wikis[key]
        rec = wiki.records[record_id]
        rec["deleted"], rec["rev"] = True, wiki.next_rev()

    def remote_put(self, key, rec):
        """Play a write made through REST/MCP: store a full record under a new rev."""
        wiki = self.wikis[key]
        wiki.records[rec["id"]] = {**rec, "rev": wiki.next_rev(), "deleted": False, "device": "rest"}
        m = re.fullmatch(r"([A-Z])(\d+)", rec["id"])
        if m:
            wiki.bump(m.group(1), int(m.group(2)) + 1)

    def wiki(self, key):
        return self.wikis[key]

    def live(self, key):
        return {i: r for i, r in self.wikis[key].records.items() if not r["deleted"]}
