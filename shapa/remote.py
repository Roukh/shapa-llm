"""``shapa remote`` - the opt-in hosted store (``.shapa/arch/hosted.md``).

::

    shapa remote login URL [--device NAME] [--scopes read,write,delete] [--token-stdin]
    shapa remote sync [--cwd DIR] [--all] [--key KEY] [--hook] [--if-changed] [--dry-run] [--json]
    shapa remote status [--check] [--json]   (--check exits 0 logged in, 1 logged out or unreachable, 2 token not readable here)
    shapa remote devices [--revoke ID | --revoke-all | --reverify ID | --delete-client ID]
    shapa remote devices --mint NAME --env-file PATH --env-var VAR [--reach baseline|full]
                         [--wikis KEYS] [--scopes read,write] [--profile NAME [PROFILE FLAGS]]
    shapa remote devices --profile NAME|none --device ID [--tools-allow T,T] [--tools-deny T,T]
                         [--kinds K,K] [--profile-wikis W,W] [--writes-per-hour N]
    shapa remote devices --profiles        (the built-in profiles, from this install: no server call)
    shapa remote reverify                  (this machine's device: owner key + a one-time code)
    shapa remote totp enroll | confirm | status
    shapa remote wikis [--json]            (the hosted wikis)
    shapa remote wikis --delete KEY[,KEY] [--delete KEY ...] [--force]   (remove up to 50: ONE owner key + ONE one-time code; never the global wiki)
    shapa remote wikis --merge SRC --into DST [--merge SRC --into DST ...] [--dry-run] [--force]   (merge a hosted copy into its repo's live wiki by
        record uid, the newest version of a record winning, then remove the copy: ONE owner key + ONE one-time code for up to 20 pairs;
        --dry-run changes nothing)
    shapa remote events [--limit N] [--device ID] [--json]
    shapa remote events --calls [--outcome ok|denied|quota|gate|error] [--limit N] [--device ID] [--json]
    shapa remote logout

The login lives in ``~/.shapa`` (``$SHAPA_REMOTE_DIR``): ``remote.json`` (url,
device name, device id) and ``remote.token`` (mode 0600). The owner key comes
from ``$SHAPA_OWNER_KEY`` or a hidden prompt - never from argv, never stored,
never printed. The second factor is a one-time code (RFC 6238) from the owner's
authenticator app, asked with the owner key for every action that grants or
widens access (login, mint, re-verify, revoke-all, a new enrolment): from
``$SHAPA_TOTP_CODE`` or a hidden prompt, never from argv. Its seed is made and
kept by the server; ``totp enroll`` shows it once, on a terminal, and nowhere
else. A first enrolment needs the owner key alone; replacing an enrolled seed
also needs a current code. ``reverify``
of a device refused from a new place prints that place and asks to confirm it
before the code is sent; the server accepts exactly that place. Nothing here is needed unless a remote is configured; the engine works
unchanged without one.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

from shapa import db, profiles, remotesync, sync, syncstate
from shapa.remotehttp import Client, RemoteError, check_url, clean_text

OWNER_KEY_ENV = "SHAPA_OWNER_KEY"
TOTP_CODE_ENV = "SHAPA_TOTP_CODE"
#: The header a one-time code travels in, and the interval a device stays trusted (the Worker's values:
#: ``hosted/src/totp.ts`` and ``verify.ts``; ``tests/test_parity.py`` holds them equal).
TOTP_HEADER = "x-shapa-totp"
TOTP_DIGITS = 6
REVERIFY_DAYS = 14
SCOPES = ("read", "write", "delete")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_TOKEN_RE = re.compile(r"^shp_([A-Za-z0-9-]{1,64})_[A-Za-z0-9_-]{8,200}$")

#: Tests inject an in-process transport here; ``None`` means real HTTP.
TRANSPORT = None


class UsageError(Exception):
    pass


class NeedInput(UsageError):
    """A secret comes from a variable or a prompt and there is neither: exit 2, one line, no traceback."""


def _can_prompt() -> bool:
    """A hidden prompt needs a terminal on stdin and stderr: without one getpass falls back to reading stdin with the echo on,
    and prints a library warning first."""
    return sys.stdin.isatty() and sys.stderr.isatty()


def _secret(env_name: str, prompt: str) -> str:
    """A secret from ``$env_name`` or a hidden prompt, never argv. With no terminal to ask on, name the variable to set."""
    value = os.environ.get(env_name)
    if value:
        return value
    if not _can_prompt():
        raise NeedInput(f"no terminal to ask on: set ${env_name} and run it again")
    try:
        return getpass.getpass(prompt)
    except EOFError:
        raise NeedInput(f"no terminal to ask on: set ${env_name} and run it again") from None


def _owner_key() -> str:
    key = _secret(OWNER_KEY_ENV, "Owner key: ")
    if not key or not key.strip():
        raise UsageError(f"an owner key is required (${OWNER_KEY_ENV} or the prompt)")
    return key.strip()


def _totp_code(prompt: str = "One-time code: ") -> str:
    """The owner's one-time code, from ``$SHAPA_TOTP_CODE`` or a hidden prompt: six digits, never from argv."""
    code = re.sub(r"[\s-]", "", _secret(TOTP_CODE_ENV, prompt))
    if not re.fullmatch(rf"\d{{{TOTP_DIGITS}}}", code):
        raise UsageError(f"a one-time code is {TOTP_DIGITS} digits (${TOTP_CODE_ENV} or the prompt)")
    return code


def _step_up() -> dict:
    return {TOTP_HEADER: _totp_code()}


def _is_tty() -> bool:
    return sys.stdout.isatty()


def _device_name() -> str:
    name = re.sub(r"[^A-Za-z0-9._ -]+", "-", socket.gethostname()).strip(" -.")
    return name[:40] or "device"


def _creds():
    creds = syncstate.load_credentials()
    if creds is None:
        raise UsageError("not logged in - run `shapa remote login URL`")
    return creds


def _client(creds, **kw) -> Client:
    return Client(creds.url, creds.token, transport=TRANSPORT, **kw)


# --- login / logout --------------------------------------------------------------------------

def _parse_scopes(text: str) -> list[str]:
    scopes = [s for s in re.split(r"[,\s]+", text) if s]
    if not scopes or any(s not in SCOPES for s in scopes):
        raise UsageError(f"--scopes must be a list drawn from {', '.join(SCOPES)}")
    return sorted(set(scopes))


def cmd_login(args) -> int:
    url = check_url(args.url)
    device = clean_text(args.device or _device_name(), 40)
    if args.token_stdin:
        token = sys.stdin.read().strip()
        m = _TOKEN_RE.match(token)
        if not m:
            raise UsageError("the token on stdin is not a device token (shp_<id>_<secret>)")
        who = Client(url, token, transport=TRANSPORT).request("GET", "/v1/whoami", timeout=10)
        device_id = who.get("id") if isinstance(who.get("id"), str) else m.group(1)
        device = clean_text(who.get("name") or device, 40)
    else:
        scopes = _parse_scopes(args.scopes)
        owner = Client(url, _owner_key(), transport=TRANSPORT)
        minted = owner.request("POST", "/admin/devices", {"name": device, "scopes": scopes},
                               timeout=15, headers=_step_up())
        token, device_id = minted.get("token"), minted.get("id")
        if not (isinstance(token, str) and _TOKEN_RE.match(token) and isinstance(device_id, str)
                and _ID_RE.match(device_id)):
            raise RemoteError("the server did not return a usable device token")
    syncstate.save_credentials(syncstate.Credentials(url, device, device_id, token))
    print(f"logged in as {device} ({device_id}) at {url}")
    return 0


def cmd_logout(args) -> int:
    gone = syncstate.clear_credentials()
    print("logged out (the device stays registered on the server; revoke it with "
          "`shapa remote devices --revoke ID`)" if gone else "not logged in")
    return 0


# --- sync -------------------------------------------------------------------------------------

def _print_result(r: sync.SyncResult) -> None:
    if r.status in ("ok", "unchanged"):
        if r.dry_run:
            print(f"{r.key}: would send {r.sent_put} record(s) and {r.sent_del} delete(s), "
                  f"re-fetch {r.wanted}; the server has {r.received} record(s) past the cursor")
        elif r.status == "unchanged":
            print(f"{r.key}: nothing changed locally")
        else:
            extra = "".join(f", {n} {label}" for n, label in
                            ((r.renamed, "renamed"), (r.skipped, "skipped"), (r.invalid, "ignored"))
                            if n)
            print(f"{r.key}: sent {r.sent_put} record(s) and {r.sent_del} delete(s), "
                  f"received {r.received}, applied {r.applied}{extra}")
        for rid, message in r.refused[:10]:
            print(f"{r.key}: the server refused {rid}: {message}", file=sys.stderr)
        for rid, message in r.notes[:10]:
            print(f"{r.key}: note on {rid}: {message}")
        if r.oversized:
            print(f"{r.key}: skipped {len(r.oversized)} record(s) over the server limit of 1 MB: "
                  f"{', '.join(r.oversized[:10])}", file=sys.stderr)
        if r.notes_skipped:
            print(f"{r.key}: note files skipped - this checkout is not on its default branch "
                  "(database records still synced)", file=sys.stderr)
    else:
        print(f"{r.key}: {r.status}" + (f" - {r.message}" if r.message else ""), file=sys.stderr)


def cmd_sync(args) -> int:
    creds = syncstate.load_credentials()
    if args.hook:
        return remotesync.run_hook(args, creds, transport=TRANSPORT)
    if creds is None:
        raise UsageError("not logged in - run `shapa remote login URL`")
    if args.key is not None and (args.all or not remotesync.KEY_RE.match(args.key)):
        raise UsageError("--key must be a lowercase slug and cannot be combined with --all")
    roots = remotesync.wikis_in_scope(args.cwd, args.all)
    if not roots:
        raise UsageError("no wiki in scope (run `shapa init`, or use --all)")
    results = remotesync.run_sync(_client(creds), syncstate.remote_dir(), roots, key=args.key,
                                  dry_run=args.dry_run, if_changed=args.if_changed)
    if args.json:
        print(json.dumps({"wikis": [r.as_dict() for r in results]}, indent=2))
    else:
        for r in results:
            _print_result(r)
    return 1 if any(r.status in ("error", "busy", "needs-key", "clone") for r in results) else 0


# --- status / devices -----------------------------------------------------------

def _global_store() -> str:
    """``global_store`` of the global config; ``local`` when it cannot be read."""
    from shapa import config, hierarchy

    try:
        return hierarchy.load_global(config.global_root())["global_store"]
    except hierarchy.HierarchyError:
        return "local"


def hosted_mcp_url() -> str | None:
    """The hosted MCP's URL while logged in with ``global_store = hosted``, else ``None``. The token never appears
    here: a harness reads it from the environment variable it names."""
    creds = syncstate.load_credentials()
    if creds is None or _global_store() != "hosted":
        return None
    try:
        return f"{check_url(creds.url)}/mcp"  # a stored URL is re-checked: it goes into a harness config next to a token variable
    except RemoteError:
        return None


def cmd_mcp(args) -> int:
    """The hosted MCP's URL, for an installer: printed only while logged in with ``global_store = hosted``
    (exit 1 and no output otherwise, so a default install wires nothing)."""
    url = hosted_mcp_url()
    if url is None:
        return 1
    print(url)
    return 0


def cmd_status(args) -> int:
    """Exit codes with ``--check``: 0 logged in (the server answered), 1 logged out or the server did not answer,
    2 a login is stored and its token is present but not readable here (an agent sandbox hides it)."""
    login = syncstate.login_state()
    creds = login.creds
    out: dict = {"logged_in": login.state != "out", "login": {"ok": "ok", "unreadable": "token-unreadable",
                                                              "out": "out"}[login.state],
                 "wikis": [], "global_store": _global_store()}
    last = syncstate.read_hook_record()
    if last is not None:
        out["last_hook"] = {"line": last[0] or "moved nothing, failed at nothing", "age_s": last[1]}
    code = 0
    if login.state == "out":
        code = 1 if args.check else 0
    else:
        out.update(url=login.url, device=login.device, device_id=login.device_id,
                   token="readable" if creds else "present, not readable here")
        rdir = syncstate.remote_dir()
        for root in remotesync.wikis_in_scope(args.cwd, args.all):
            primary = None if remotesync.is_global(root) else remotesync.clone_of(root, named=remotesync.is_named(root, rdir=rdir))
            if primary is not None:
                out["wikis"].append({"key": None, "name": remotesync.folder_name(root), "path": str(root),
                                     "pending": None, "last_sync": None, "clone_of": str(primary)})
                continue
            key = remotesync.wiki_key(root, rdir=rdir)
            if key is None:
                out["wikis"].append({"key": None, "name": remotesync.folder_name(root),
                                     "path": str(root), "pending": None, "last_sync": None,
                                     "needs_key": True})
                continue
            pending = sync.pending_changes(root, key=key, url=login.url, rdir=rdir)
            state = syncstate.load_state(syncstate.state_path(rdir, db.db_path(root)), key, login.url)
            out["wikis"].append({"key": key, "path": str(root), "pending": pending,
                                 "last_sync": state.get("last_sync") or None})
        if args.check and creds is None:
            out["server"], code = "not checked", 2  # the token is what the check needs, and it is hidden here
        elif args.check:
            try:
                _client(creds).request("GET", "/v1/whoami", timeout=5)
                out["server"] = "ok"
            except RemoteError as exc:
                out["server"], out["error"], code = "unreachable", clean_text(exc), 1
    if args.json:
        print(json.dumps(out, indent=2))
        return code
    if login.state == "out":
        print("not logged in" + (" (a login is stored but its token cannot be read here)"
                                 if (syncstate.remote_dir() / syncstate.CONFIG_NAME).exists() else ""))
        return code
    note = "" if creds else " (token present, not readable here)"
    print(f"logged in as {login.device} ({login.device_id}) at {login.url}{note}")
    if out["global_store"] == "hosted":
        print("global wiki: a cache of the hosted store (global_store = hosted)")
    for w in out["wikis"]:
        if w.get("clone_of"):
            print(f"  {w['name']}: a clone of {clean_text(w['clone_of'], 200)} (its wiki is a copy: sync from there)")
            continue
        if w.get("needs_key"):
            print(f"  {w['name']}: needs --key (no git origin; run `shapa remote sync --key KEY` once)")
            continue
        pending = "no database" if w["pending"] is None else f"{w['pending']} pending"
        print(f"  {w['key']}: {pending}, last sync {w['last_sync'] or 'never'}")
    if "last_hook" in out:
        print(f"last sync hook, {out['last_hook']['age_s']} s ago: {clean_text(out['last_hook']['line'], 200)}")
    if args.check:
        print(f"server: {out['server']}" + (f" ({out['error']})" if out.get("error") else ""))
    return code


_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_WIKI_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,127}$")
REACHES = ("full", "baseline")


def _git_out(folder, *argv) -> "subprocess.CompletedProcess | None":
    try:
        return subprocess.run(["git", *argv], cwd=folder, capture_output=True, text=True, timeout=10,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None


def _check_env_file(path: Path) -> Path:
    """The file a minted token goes into: not a symlink, not a directory, not tracked by git.
    Raises :class:`UsageError`."""
    path = Path(os.path.abspath(os.path.expanduser(str(path))))
    if path.is_symlink():
        raise UsageError("--env-file is a symlink: refusing to write a token through it")
    if path.exists() and not path.is_file():
        raise UsageError("--env-file is not a regular file")
    folder = path.parent
    if not folder.is_dir():
        raise UsageError("the folder of --env-file does not exist")
    tracked = _git_out(folder, "ls-files", "--error-unmatch", "--", path.name)
    if tracked is not None and tracked.returncode == 0:
        raise UsageError("--env-file is tracked by git: a token must never be committed "
                         "(untrack it, or choose an ignored file)")
    return path


def _set_env_line(existing: str, var: str, value: str) -> str:
    """*existing* with the ``VAR=`` line replaced (every other line untouched), or one appended."""
    lines = existing.splitlines(keepends=True)
    pat = re.compile(rf"^\s*(export\s+)?{re.escape(var)}\s*=")
    new = f"{var}={value}\n"
    done = False
    out = []
    for line in lines:
        if pat.match(line):
            if not done:
                out.append(new)
                done = True
            continue  # a repeated assignment of the same variable is dropped
        out.append(line)
    if not done:
        if out and not out[-1].endswith("\n"):
            out[-1] += "\n"
        out.append(new)
    return "".join(out)


def _write_env_file(path: Path, var: str, token: str) -> None:
    try:
        existing = path.read_text(encoding="utf-8") if path.exists() else ""
    except (OSError, UnicodeDecodeError):
        raise UsageError("--env-file cannot be read as text") from None
    syncstate.atomic_write(path, _set_env_line(existing, var, token), 0o600)


_PROFILE_FLAGS = (("tools_allow", "tools_allow"), ("tools_deny", "tools_deny"), ("kinds", "kinds"),
                  ("profile_wikis", "wikis"), ("writes_per_hour", "writes_per_hour"))


def _names(text: str) -> list[str]:
    return [t for t in re.split(r"[,\s]+", text) if t]


def _profile_spec(args) -> dict | None:
    """The profile the operator asked for as the Worker takes it (``{name, ...overrides}``), checked here first with the same
    rules the Worker applies again; ``None`` when no profile flag was given. A profile only narrows a device: a device that
    is given none keeps the reach its credential has."""
    overrides: dict = {}
    for attr, field in _PROFILE_FLAGS:
        value = getattr(args, attr, None)
        if value is None:
            continue
        if field == "writes_per_hour":
            overrides[field] = None if str(value) == "none" else value
        elif field in ("tools_allow", "kinds", "wikis") and value == "all":
            overrides[field] = None
        else:
            overrides[field] = _names(value)
    if args.profile is None:
        if overrides:
            raise UsageError("--tools-allow, --tools-deny, --kinds, --profile-wikis and --writes-per-hour go with --profile NAME")
        return None
    if args.profile == "none":
        if overrides:
            raise UsageError("--profile none lifts the profile: it takes no other profile flag")
        return {"name": "none"}
    try:
        profiles.resolve(args.profile, overrides)
    except profiles.ProfileError as e:
        raise UsageError(str(e)) from None
    return {"name": args.profile, **overrides}


def _describe_profile(p: dict) -> str:
    def lst(v):
        return "all" if v is None else (",".join(str(x) for x in v) or "none")
    cap = "unlimited" if p.get("writes_per_hour") is None else str(p["writes_per_hour"])
    return (f"profile {clean_text(p.get('name', '?'), 32)}: tools {lst(p.get('tools_allow'))}"
            f" minus {lst(p.get('tools_deny')) if p.get('tools_deny') else 'none'}, kinds {lst(p.get('kinds'))},"
            f" wikis {lst(p.get('wikis'))}, writes/hour {cap}")


def cmd_profile(args, admin: Client, spec: dict) -> int:
    """Narrow one device with a profile, or lift it (owner key and a one-time code, like every change of a device's access)."""
    if not args.device or not _ID_RE.match(args.device):
        raise UsageError("--profile needs --device ID (the id `shapa remote devices` lists)")
    body = {"profile": None if spec["name"] == "none" else spec}
    out = admin.request("PUT", f"/admin/devices/{args.device}/profile", body, timeout=15, headers=_step_up())
    device = out.get("device") if isinstance(out.get("device"), dict) else {}
    p = device.get("profile")
    if isinstance(p, dict):
        print(f"{clean_text(args.device, 64)}  {_describe_profile(p)}")
    else:
        print(f"{clean_text(args.device, 64)}  no profile: the device has the reach its credential gives it")
    return 0


def cmd_profiles() -> int:
    print("built-in profiles (a profile only narrows a device; none is set unless you set it):")
    for name in sorted(profiles.PRESETS):
        print(f"  {_describe_profile({'name': name, **profiles.PRESETS[name]})}")
    print(f"tools: {', '.join(profiles.TOOLS)}")
    print(f"kinds: {', '.join(profiles.KINDS)}")
    return 0


def cmd_mint(args, admin: Client) -> int:
    """Mint a device token and put it in an env file; the token is printed nowhere."""
    name, var = args.mint, args.env_var
    if not (isinstance(name, str) and 1 <= len(name) <= 64 and name == name.strip()
            and not re.search(r"[\x00-\x1f\x7f]", name)):
        raise UsageError("--mint NAME: 1-64 characters, no control characters, no surrounding spaces")
    if not args.env_file or not var:
        raise UsageError("--mint needs --env-file PATH and --env-var VAR (the token is never printed)")
    if not _ENV_VAR_RE.match(var):
        raise UsageError("--env-var must be a shell variable name")
    scopes = _parse_scopes(args.scopes)
    wikis = None
    if args.wikis and args.wikis != "all":
        wikis = [w for w in re.split(r"[,\s]+", args.wikis) if w]
        if not wikis or any(not _WIKI_RE.match(w) for w in wikis):
            raise UsageError("--wikis is a comma list of wiki keys, or `all`")
    path = _check_env_file(Path(args.env_file))  # before the server is asked: no token without a place for it
    body = {"name": name, "scopes": scopes, "reach": args.reach, "wikis": wikis}
    spec = _profile_spec(args)
    if spec is not None:
        if spec["name"] == "none":
            raise UsageError("--profile none lifts a profile: a minted device has none to lift")
        body["profile"] = spec
    minted = admin.request("POST", "/admin/devices", body, timeout=15, headers=_step_up())
    token, device_id = minted.get("token"), minted.get("id")
    if not (isinstance(token, str) and _TOKEN_RE.match(token) and isinstance(device_id, str)
            and _ID_RE.match(device_id)):
        raise RemoteError("the server did not return a usable device token")
    try:
        _write_env_file(path, var, token)
    except (OSError, UsageError):
        try:  # no token is kept anywhere: the device is of no use, so it is revoked again
            admin.request("DELETE", f"/admin/devices/{device_id}", timeout=15)
        except RemoteError:
            pass
        raise UsageError(f"could not write {path}; the new device {device_id} was revoked") from None
    reach = minted.get("reach") if minted.get("reach") in REACHES else args.reach
    print(f"minted {clean_text(name, 64)} ({device_id}), reach {reach}: {var} written to {path}")
    return 0


def cmd_devices(args) -> int:
    if args.profiles:
        return cmd_profiles()
    creds = syncstate.load_credentials()
    url = check_url(args.url) if args.url else (creds.url if creds else None)
    if url is None:
        raise UsageError("not logged in - pass --url URL, or run `shapa remote login URL`")
    if args.mint is None and (args.env_file or args.env_var):
        raise UsageError("--env-file and --env-var go with --mint")
    admin = Client(url, _owner_key(), transport=TRANSPORT)
    if args.mint is not None:
        return cmd_mint(args, admin)
    spec = _profile_spec(args)
    if spec is not None:
        return cmd_profile(args, admin, spec)
    if args.device:
        raise UsageError("--device goes with --profile")
    if args.revoke:
        if not _ID_RE.match(args.revoke):
            raise UsageError("not a device id")
        admin.request("DELETE", f"/admin/devices/{args.revoke}", timeout=15)
        print(f"revoked {args.revoke}")
        return 0
    if args.revoke_all:
        out = admin.request("POST", "/admin/revoke-all", {}, timeout=30, headers=_step_up())
        revoked = out.get("revoked") if isinstance(out.get("revoked"), list) else []
        print(f"revoked {len(revoked)} device(s); every token and grant stopped")
        return 0
    if args.reverify:
        return _reverify(admin, args.reverify)
    if args.delete_client:
        if not re.fullmatch(r"[A-Za-z0-9._~:/-]{1,300}", args.delete_client):
            raise UsageError("not a client id")
        out = admin.request("DELETE", f"/admin/clients/{quote(args.delete_client, safe='')}", timeout=30)
        revoked = out.get("revoked") if isinstance(out.get("revoked"), list) else []
        print(f"client deleted; {len(revoked)} grant(s) revoked, their live tokens stopped")
        return 0
    listing = admin.request("GET", "/admin/devices", timeout=15).get("devices")
    if not isinstance(listing, list):
        raise RemoteError("unexpected device list from the server")
    for d in listing:
        if isinstance(d, dict):
            scopes = ",".join(str(s) for s in d.get("scopes", []) if isinstance(s, str))
            state = " revoked" if d.get("revoked") else ""
            reach = f" {clean_text(d['reach'], 10)}" if d.get("reach") in REACHES else ""
            until = f" verified until {clean_text(d['verify_expires'], 25)}" if d.get("verify_expires") else \
                ("" if d.get("revoked") else " NOT VERIFIED")
            prof = d.get("profile")
            narrowed = f" profile {clean_text(prof['name'], 32)}" if isinstance(prof, dict) and isinstance(prof.get("name"), str) else ""
            print(f"{clean_text(d.get('id', '?'), 64)}  {clean_text(d.get('name', ''), 60)}  "
                  f"{scopes}{reach}{narrowed}{state}{until}")
    return 0


#: A place as the Worker lists it: ``country|network number`` (``hosted/src/app.ts``, ``ReverifyIn``).
_PLACE_RE = re.compile(r"[A-Za-z0-9]{0,8}\|[0-9]{0,12}")


def _confirm(prompt: str) -> bool:
    try:
        answer = input(prompt)
    except EOFError:
        raise UsageError("this device waits for a new place to be approved: run this in a terminal to confirm it") from None
    return answer.strip().lower() in ("y", "yes")


def _pending_place(admin: Client, device_id: str) -> str:
    """The new place that is waiting for the owner's approval on this device, or ``""``."""
    listing = admin.request("GET", "/admin/devices", timeout=15).get("devices")
    for d in listing if isinstance(listing, list) else []:
        if isinstance(d, dict) and d.get("id") == device_id:
            place = d.get("pending_place")
            if isinstance(place, str) and place:
                if not _PLACE_RE.fullmatch(place):
                    raise RemoteError("the server sent a place that is not a country and a network")
                return place
    return ""


def _reverify(admin: Client, device_id: str) -> int:
    if not _ID_RE.match(device_id):
        raise UsageError("not a device id")
    # A device refused for coming from a new place is verified again only for that place, which the owner sees and confirms
    # before any code is sent: the server accepts exactly the place named here, never whatever is waiting by then.
    place = _pending_place(admin, device_id)
    body: dict = {}
    if place:
        country, _, network = place.partition("|")
        print(f"{clean_text(device_id, 64)} was refused from a new place: country {country or 'unknown'}, "
              f"network {'AS' + network if network else 'unknown'}.")
        print("Verify it only if that is where you, or your app, just connected from.")
        if not _confirm("Accept this place? [y/N] "):
            print("not verified")
            return 1
        body = {"place": place}
    out = admin.request("POST", f"/admin/devices/{device_id}/reverify", body, timeout=15, headers=_step_up())
    device = out.get("device") if isinstance(out.get("device"), dict) else {}
    until = f" until {clean_text(device['verify_expires'], 25)}" if device.get("verify_expires") else ""
    print(f"verified {clean_text(device_id, 64)}{until}")
    return 0


#: The most wikis one removal names (the Worker's ``MAX_WIKI_BATCH``; ``tests/test_parity.py`` holds them equal).
MAX_WIKI_BATCH = 50


def _wiki_keys(values: list[str]) -> list[str]:
    """The keys of every ``--delete`` (each may be a comma list), in order, each once, every one a wiki key."""
    keys: list[str] = []
    for piece in (p.strip() for v in values for p in v.split(",")):
        if not remotesync.KEY_RE.match(piece):
            raise UsageError("not a wiki key (lowercase letters, digits, . _ -, at most 64)")
        if piece not in keys:
            keys.append(piece)
    if len(keys) > MAX_WIKI_BATCH:
        raise UsageError(f"at most {MAX_WIKI_BATCH} wikis in one removal")
    return keys


#: The most merges one request names (the Worker's ``MAX_WIKI_MERGES``; ``tests/test_parity.py`` holds them equal).
MAX_WIKI_MERGES = 20


def _merge_pairs(sources: list[str], targets: list[str]) -> list[dict]:
    """``--merge SRC --into DST`` pairs in the order given. A malformed list is refused here, before any prompt and before a code is spent."""
    if len(sources) != len(targets):
        raise UsageError("every --merge SRC needs its own --into DST, in the same order")
    if len(sources) > MAX_WIKI_MERGES:
        raise UsageError(f"at most {MAX_WIKI_MERGES} merges in one request")
    pairs = []
    for src, into in zip(sources, targets):
        src, into = src.strip(), into.strip()
        if not remotesync.KEY_RE.match(src) or not remotesync.KEY_RE.match(into):
            raise UsageError("not a wiki key (lowercase letters, digits, . _ -, at most 64)")
        if "global" in (src, into):
            raise UsageError("the global wiki is never merged")
        if src == into:
            raise UsageError("a wiki is not merged into itself")
        pairs.append({"src": src, "into": into})
    if len({p["src"] for p in pairs}) != len(pairs):
        raise UsageError("a source wiki is named once")
    if any(p["src"] == q["into"] for p in pairs for q in pairs):
        raise UsageError("a wiki cannot be both a source and a destination")
    return pairs


def _count(c, key: str) -> int:
    v = c.get(key, 0) if isinstance(c, dict) else 0
    return v if isinstance(v, int) and not isinstance(v, bool) else 0


def _tally(c) -> str:
    return (f"{_count(c, 'copied')} copied, {_count(c, 'duplicate')} duplicate, {_count(c, 'replaced')} replaced, "
            f"{_count(c, 'kept')} kept, {_count(c, 'tombstoned')} deleted there")


def _merge_wikis(admin: Client, pairs: list[dict], dry_run: bool, force: bool) -> int:
    """Merge hosted wikis into their repos' live wikis: ONE owner key and ONE one-time code for every pair. Prints each pair's counts
    (per kind too) and what happened to the copy. Exit 1 unless every pair went (a dry run: unless every pair would, with none refused)."""
    out = admin.request("POST", "/admin/wikis/merge", {"pairs": pairs, "dry_run": dry_run, "force": force}, timeout=120, headers=_step_up())
    results = out.get("results")
    if not isinstance(results, list) or not all(isinstance(r, dict) for r in results):
        raise RemoteError("unexpected answer from the server")
    failed = 0
    for r in results:
        src, into, status = clean_text(r.get("src", "?"), 64), clean_text(r.get("into", "?"), 64), r.get("status")
        refused_total = _count(r, "refused_total")
        if status in ("dry_run", "merged"):
            verb = "would merge" if status == "dry_run" else "merged"
            print(f"{verb} {src} into {into}: {_tally(r.get('totals'))}, {_count(r, 'relabelled')} relabelled")
            counts = r.get("counts") if isinstance(r.get("counts"), dict) else {}
            for kind, c in sorted(counts.items()):
                if isinstance(c, dict):
                    print(f"  {clean_text(kind, 20):<10} {_tally(c)}")
            if _count(r.get("totals"), "replaced") or _count(r.get("totals"), "kept"):
                print("  replaced: the copy's version was newer and took the record's place; kept: the live wiki's was newer or equal and stayed."
                      " The losing version of each is a tombstone row of the live wiki (data.was), never a live record."
                      " Newer means `updated`, the last time a record was touched (a retag counts), not the last text edit."
                      " A note is never replaced (its time is the file's mtime): the live wiki's note stays and the copy's goes to a tombstone row.")
            if _count(r, "edited_after_delete"):
                print(f"  {_count(r, 'edited_after_delete')} record(s) were edited in the copy after the live wiki deleted them: they stay deleted, and the edit is kept as a tombstone row.")
            if _count(r, "future_dated"):
                print(f"  {_count(r, 'future_dated')} record(s) of the copy are stamped in the future: a stamp no write can store, so each was kept, not preferred.")
            history = r.get("history") if isinstance(r.get("history"), list) else []
            if history:
                print(f"  history rows written: {', '.join(clean_text(h, 20) for h in history[:12])}" + (f" and {len(history) - 12} more" if len(history) > 12 else ""))
            removed = r.get("removed")
            if isinstance(removed, dict):
                print(_removed_line(src, removed.get("records"), removed.get("node")))
            if r.get("message"):
                print(f"  {clean_text(r['message'], 300)}")
                failed += 1
            if status == "dry_run" and refused_total:
                failed += 1
        else:
            label = "not found" if status == "not_found" else "refused" if status == "refused" else "failed"
            print(f"{label} {src}: {clean_text(r.get('message', ''), 300)}")
            failed += 1
        refused = r.get("refused") if isinstance(r.get("refused"), list) else []
        if refused_total:
            print(f"  {refused_total} record(s) would be refused:")
            for x in refused[:20]:
                if isinstance(x, dict):
                    print(f"    {clean_text(x.get('id', '?'), 40)}: {clean_text(x.get('reason', ''), 160)}")
    return 1 if failed else 0


def _removed_line(key: str, records, node) -> str:
    count = records if isinstance(records, int) and not isinstance(records, bool) else 0
    return f"removed {clean_text(key, 64)} ({count} records" + (", and its node document" if node is True else "") + ")"


def _delete_wikis(admin: Client, keys: list[str], force: bool) -> int:
    """Several wikis, ONE owner key and ONE one-time code: a single request, and a line for each key. Exit 1 unless all went."""
    out = admin.request("POST", "/admin/wikis/remove", {"keys": keys, "force": force}, timeout=60, headers=_step_up())
    results = out.get("results")
    if not isinstance(results, list) or not all(isinstance(r, dict) for r in results):
        raise RemoteError("unexpected answer from the server")
    failed = len(keys) - len([r for r in results if r.get("status") == "removed"])
    for r in results:
        key, status = clean_text(r.get("key", "?"), 64), r.get("status")
        if status == "removed":
            print(_removed_line(key, r.get("records"), r.get("node")))
        else:
            label = "not found" if status == "not_found" else "refused" if status == "refused" else "failed"
            print(f"{label} {key}: {clean_text(r.get('message', ''), 200)}")
    return 1 if failed else 0


def cmd_wikis(args) -> int:
    """The hosted wikis (a device token is enough), or with ``--delete KEY`` remove one: the owner key and a one-time code, both
    from the environment or a hidden prompt, never argv. The Worker refuses the global wiki, and a wiki a repo node of the hierarchy
    names unless ``--force`` (which removes that node document too)."""
    if args.merge is not None or args.into is not None:
        if args.delete is not None:
            raise UsageError("--merge and --delete are separate commands")
        pairs = _merge_pairs(args.merge or [], args.into or [])
        if not pairs:
            raise UsageError("--into goes with --merge")
        return _merge_wikis(Client(_admin_url(args), _owner_key(), transport=TRANSPORT), pairs, args.dry_run, args.force)
    if args.dry_run:
        raise UsageError("--dry-run goes with --merge")
    if args.force and not args.delete:
        raise UsageError("--force goes with --delete or --merge")
    if args.delete is not None:
        keys = _wiki_keys(args.delete)
        admin = Client(_admin_url(args), _owner_key(), transport=TRANSPORT)
        if len(keys) > 1:
            return _delete_wikis(admin, keys, args.force)
        key = keys[0]
        out = admin.request("DELETE", f"/admin/wikis/{key}" + ("?force=1" if args.force else ""), timeout=30,
                            headers=_step_up())
        print(_removed_line(key, out.get("records"), out.get("node")))
        return 0
    wikis = _client(_creds()).request("GET", "/v1/wikis", timeout=15).get("wikis")
    if not isinstance(wikis, list):
        raise RemoteError("unexpected wiki list from the server")
    keep = ("key", "name", "kind", "origin", "created", "counts", "path", "type")
    rows = [{k: w[k] for k in keep if k in w} for w in wikis if isinstance(w, dict)]
    if args.json:
        print(json.dumps([{k: (clean_text(v, 300) if isinstance(v, str) else v) for k, v in r.items()} for r in rows]))
        return 0
    for r in rows:
        counts = r.get("counts") if isinstance(r.get("counts"), dict) else {}
        held = ", ".join(f"{clean_text(k, 20)} {v}" for k, v in counts.items() if isinstance(v, int))
        print(f"{clean_text(r.get('key', '?'), 64):<24} {clean_text(r.get('kind', ''), 8):<7} "
              f"{clean_text(r.get('origin', '') or '-', 80)}  {held}")
    return 0


def cmd_reverify(args) -> int:
    """Verify this machine's own device again (its check lapses every few days)."""
    creds = _creds()
    return _reverify(Client(creds.url, _owner_key(), transport=TRANSPORT), creds.device_id)


# --- the second factor -----------------------------------------------------------------------

def _admin_url(args) -> str:
    creds = syncstate.load_credentials()
    url = check_url(args.url) if getattr(args, "url", None) else (creds.url if creds else None)
    if url is None:
        raise UsageError("not logged in - pass --url URL, or run `shapa remote login URL`")
    return url


def cmd_totp(args) -> int:
    admin = Client(_admin_url(args), _owner_key(), transport=TRANSPORT)
    if args.action == "status":
        st = admin.request("GET", "/admin/totp", timeout=15)
        print(f"enrolled: {bool(st.get('enrolled'))}  waiting for its first code: {bool(st.get('pending'))}  "
              f"server key set: {bool(st.get('key_configured'))}")
        return 0
    if args.action == "confirm":
        return _totp_confirm(admin)
    # enroll: the seed is shown once, here, on a terminal. A redirected stdout would put it in a file or a log.
    if not _is_tty():
        raise UsageError("`totp enroll` shows the seed once: run it in a terminal, not a pipe or a file")
    status = admin.request("GET", "/admin/totp", timeout=15)
    headers = {TOTP_HEADER: _totp_code("Current one-time code (replaces the enrolled seed): ")} \
        if status.get("enrolled") else None
    out = admin.request("POST", "/admin/totp/enroll", {}, timeout=15, headers=headers)
    uri, secret = out.get("uri"), out.get("secret")
    if not (isinstance(uri, str) and uri.startswith("otpauth://totp/") and isinstance(secret, str)
            and re.fullmatch(r"[A-Z2-7]{32}", secret)):
        raise RemoteError("the server did not return a usable enrolment")
    print("Add this to your authenticator app (shown once; Python's standard library has no QR encoder,")
    print("so paste the URI into a QR generator you trust, or type the key by hand):")
    print()
    print(f"  {uri}")
    print(f"  key (manual entry): {' '.join(secret[i:i + 4] for i in range(0, 32, 4))}")
    print("  SHA-1, 6 digits, 30 seconds")
    print()
    return _totp_confirm(admin)


def _totp_confirm(admin: Client) -> int:
    for attempt in range(3):
        code = _totp_code("First code from the app: ")
        try:
            admin.request("POST", "/admin/totp/confirm", {"code": code}, timeout=15)
        except RemoteError as exc:
            if exc.status != 401 or attempt == 2:
                raise
            print("that code was not accepted: wait for the next one", file=sys.stderr)
            os.environ.pop(TOTP_CODE_ENV, None)  # a wrong code from the environment is not tried again
            continue
        print("enrolled: every sign-in, mint and re-verification now needs the owner key and a code")
        return 0
    return 1


# --- the audit log -----------------------------------------------------------------------------

CALL_OUTCOMES = ("ok", "denied", "quota", "gate", "error")


def cmd_calls(args, admin: Client) -> int:
    """The per-call log (``hosted/src/calls.ts``): what each device called and how it ended, apart from the security events."""
    path = f"/admin/calls?limit={int(args.limit)}" + (f"&device={args.device}" if args.device else "") \
        + (f"&outcome={args.outcome}" if args.outcome else "")
    calls = admin.request("GET", path, timeout=15).get("calls")
    if not isinstance(calls, list):
        raise RemoteError("unexpected call list from the server")
    rows = [c for c in calls if isinstance(c, dict)]
    if args.json:
        keep = ("id", "ts", "device", "tool", "wiki", "outcome", "code", "detail", "ip", "country", "session")
        print(json.dumps([{k: clean_text(c.get(k, ""), 200) for k in keep} for c in rows]))
        return 0
    for c in rows:
        what = clean_text(c.get("outcome", ""), 8) + (f" {clean_text(c['code'], 24)}" if c.get("code") else "")
        print(f"{clean_text(c.get('ts', ''), 25)}  {clean_text(c.get('device', '') or '-', 16):<16} "
              f"{clean_text(c.get('tool', ''), 32):<14} {clean_text(c.get('wiki', '') or '-', 32):<12} {what}"
              + (f"  {clean_text(c['detail'], 120)}" if c.get("detail") else ""))
    return 0


def cmd_events(args) -> int:
    admin = Client(_admin_url(args), _owner_key(), transport=TRANSPORT)
    if args.device and not _ID_RE.match(args.device):
        raise UsageError("not a device id")
    if args.outcome and not args.calls:
        raise UsageError("--outcome goes with --calls")
    if args.calls:
        return cmd_calls(args, admin)
    path = f"/admin/events?limit={int(args.limit)}" + (f"&device={args.device}" if args.device else "")
    events = admin.request("GET", path, timeout=15).get("events")
    if not isinstance(events, list):
        raise RemoteError("unexpected event list from the server")
    rows = [e for e in events if isinstance(e, dict)]
    if args.json:
        keep = ("id", "ts", "device", "event", "ip", "country", "asn", "ua", "detail")
        print(json.dumps([{k: clean_text(e.get(k, ""), 300) for k in keep} for e in rows]))
        return 0
    for e in rows:
        where = " ".join(x for x in (clean_text(e.get("ip", ""), 64), clean_text(e.get("country", ""), 4),
                                     f"AS{clean_text(e['asn'], 10)}" if e.get("asn") else "") if x)
        print(f"{clean_text(e.get('ts', ''), 25)}  {clean_text(e.get('event', ''), 14):<13} "
              f"{clean_text(e.get('device', '') or '-', 16):<16} {where}  {clean_text(e.get('detail', ''), 120)}")
    return 0


# --- entry point -------------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="shapa remote", description="The opt-in hosted store.")
    sub = p.add_subparsers(dest="cmd", required=True)
    lg = sub.add_parser("login", help="register this machine as a device")
    lg.add_argument("url")
    lg.add_argument("--device", default=None, help="device name (default: this host's name)")
    lg.add_argument("--scopes", default=",".join(SCOPES))
    lg.add_argument("--token-stdin", action="store_true",
                    help="read an already minted device token from stdin instead of the owner key")
    sy = sub.add_parser("sync", help="two-way sync of every wiki in scope")
    sy.add_argument("--cwd", default=None)
    sy.add_argument("--all", action="store_true", help="every registered wiki, not just this repo's")
    sy.add_argument("--key", default=None, help="override this repo wiki's key")
    sy.add_argument("--hook", action="store_true", help="harness hook: stdin JSON, 8 s, never fails")
    sy.add_argument("--if-changed", action="store_true", help="skip the network when nothing changed here")
    sy.add_argument("--dry-run", action="store_true")
    sy.add_argument("--json", action="store_true")
    st = sub.add_parser("status", help="login and pending changes")
    st.add_argument("--cwd", default=None)
    st.add_argument("--all", action="store_true")
    st.add_argument("--check", action="store_true", help="check the login against the server: exit 1 if logged out or unreachable, "
                    "2 if the token is present but not readable here (a sandbox)")
    st.add_argument("--json", action="store_true")
    dv = sub.add_parser("devices", help="list, revoke or mint devices (needs the owner key)")
    dv.add_argument("--revoke", default=None, metavar="ID")
    dv.add_argument("--revoke-all", action="store_true",
                    help="revoke every device and grant (needs a one-time code)")
    dv.add_argument("--reverify", default=None, metavar="ID",
                    help="trust a device for another interval (owner key and a one-time code)")
    dv.add_argument("--delete-client", default=None, metavar="CLIENT_ID",
                    help="delete an OAuth client and revoke every grant it holds; its live tokens stop at once")
    dv.add_argument("--url", default=None)
    dv.add_argument("--mint", default=None, metavar="NAME",
                    help="mint a device token and write it to --env-file as --env-var (never printed)")
    dv.add_argument("--reach", default="baseline", choices=REACHES,
                    help="with --mint: baseline reads stage 0 and writes rules (stage 0 included), "
                         "notes, tasks, ideas, decisions and files, edits issues and skills, and "
                         "deletes with a survivor (default); full is a device like this machine")
    dv.add_argument("--wikis", default=None, metavar="KEYS",
                    help="with --mint: comma list of wiki keys the device may use (default: all)")
    dv.add_argument("--scopes", default="read,write", help="with --mint (default read,write)")
    dv.add_argument("--env-file", default=None, metavar="PATH",
                    help="with --mint: the file that gets VAR=<token> (mode 0600; not a symlink, "
                         "not tracked by git; other lines are kept)")
    dv.add_argument("--env-var", default=None, metavar="VAR", help="with --mint: the variable name")
    dv.add_argument("--profile", default=None, metavar="NAME",
                    help="narrow a device with a built-in profile (--profiles lists them), or `none` to lift it; "
                         "with --device ID, or with --mint. Needs a one-time code. A device has none unless you set it")
    dv.add_argument("--device", default=None, metavar="ID", help="with --profile: the device")
    dv.add_argument("--profiles", action="store_true", help="list the built-in profiles (no server call)")
    dv.add_argument("--tools-allow", dest="tools_allow", default=None, metavar="T,T",
                    help="with --profile: replace its allowed tools (`all` for every tool)")
    dv.add_argument("--tools-deny", dest="tools_deny", default=None, metavar="T,T",
                    help="with --profile: replace its denied tools")
    dv.add_argument("--kinds", default=None, metavar="K,K",
                    help="with --profile: replace the record kinds it may write (`all` for every kind)")
    dv.add_argument("--profile-wikis", dest="profile_wikis", default=None, metavar="W,W",
                    help="with --profile: the wikis it may use, inside the device's own (`all`: no further limit)")
    dv.add_argument("--writes-per-hour", dest="writes_per_hour", default=None, metavar="N",
                    type=lambda v: v if v == "none" else int(v),
                    help="with --profile: writes an hour (0 none, `none` unlimited)")
    sub.add_parser("reverify", help="verify this machine's device again (owner key and a one-time code)")
    tp = sub.add_parser("totp", help="the second factor: enroll, confirm, status (needs the owner key)")
    tp.add_argument("action", choices=("enroll", "confirm", "status"))
    tp.add_argument("--url", default=None)
    ev = sub.add_parser("events", help="the audit log, 90 days (needs the owner key)")
    ev.add_argument("--limit", type=int, default=50)
    ev.add_argument("--device", default=None, metavar="ID")
    ev.add_argument("--calls", action="store_true",
                    help="the per-call log instead (every call a device made, 30 days): tool, wiki, outcome")
    ev.add_argument("--outcome", default=None, choices=CALL_OUTCOMES, help="with --calls: only calls that ended so")
    ev.add_argument("--url", default=None)
    ev.add_argument("--json", action="store_true")
    wk = sub.add_parser("wikis", help="list the hosted wikis, or --delete KEY one (the owner key and a one-time code)")
    wk.add_argument("--delete", action="append", default=None, metavar="KEY[,KEY]",
                    help=f"remove hosted wikis and their records (never the global wiki): repeat the flag or comma-separate, "
                         f"up to {MAX_WIKI_BATCH}, all with ONE owner key and ONE one-time code")
    wk.add_argument("--merge", action="append", default=None, metavar="SRC",
                    help=f"merge this hosted wiki into the live wiki named by the --into that follows (repeat both for up to {MAX_WIKI_MERGES} pairs, "
                         f"all with ONE owner key and ONE one-time code); by record uid, the newest version of a record wins, then the copy is removed")
    wk.add_argument("--into", action="append", default=None, metavar="DST", help="with --merge: the repo's live wiki that receives it")
    wk.add_argument("--dry-run", action="store_true", dest="dry_run", help="with --merge: count what would be copied, dropped, replaced and kept, and change nothing")
    wk.add_argument("--force", action="store_true", help="with --delete or --merge: also a wiki that a repo node of the hierarchy names, and that node document")
    wk.add_argument("--url", default=None)
    wk.add_argument("--json", action="store_true")
    sub.add_parser("logout", help="forget the stored login")
    sub.add_parser("mcp", help="the hosted MCP URL when logged in and global_store is hosted (for installers)")
    return p


_COMMANDS = {"login": cmd_login, "sync": cmd_sync, "status": cmd_status, "devices": cmd_devices,
             "logout": cmd_logout, "mcp": cmd_mcp, "reverify": cmd_reverify, "totp": cmd_totp,
             "events": cmd_events, "wikis": cmd_wikis}


def run(argv: list[str]) -> int:
    if "--hook" in argv and argv[:1] == ["sync"]:
        # A hook must never fail the harness - not even on a bad flag.
        try:
            args = build_parser().parse_args(argv)
            return cmd_sync(args)
        except BaseException:
            return 0
    args = build_parser().parse_args(argv)
    try:
        return _COMMANDS[args.cmd](args)
    except (UsageError, RemoteError) as exc:
        print(f"shapa remote: {clean_text(exc, 300)}", file=sys.stderr)
        return 2 if isinstance(exc, NeedInput) else 1
    except KeyboardInterrupt:
        return 130


def main(argv: list[str] | None = None) -> None:
    sys.exit(run(list(sys.argv[1:] if argv is None else argv)))


if __name__ == "__main__":
    main()
