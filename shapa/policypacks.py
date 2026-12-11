"""Rule packs: the one loader, for the guard engine and for the policy compilers. Which ones are loaded, from
where, and what the policy does to their rules.

A pack is one TOML file::

    [pack]
    name = "core"            # the file is core.toml; every rule id starts with "core."
    version = 1
    [[rule]]
    id = "core.example"      # [a-z0-9_.-]
    decision = "deny"        # deny | ask. There is no allow: a pack can only restrict.
    reason = "Shown to the agent. {path} fills in a fact attribute; nothing else is expanded."
    kind = ["write"]         # optional: event kinds (shell write read search web mcp other)
    tool = ["Edit"]          # optional: the harness's tool names, any case
    fact = "file.write"      # optional: a fact kind an analyzer emits; where = {...}, outside_roots = "path"
    [tables.example]         # free-form data (the guard's analyzers and the compilers read it)

A rule matches an event when its ``kind`` and ``tool`` lists (if any) hold the event's, and, when it names a
``fact``, an analyzer emitted that fact with every ``where`` attribute equal to one of its values and, with
``outside_roots``, the named path outside every root of the event. Rules without a fact match on the event
alone. An unknown key, kind, fact or attribute, a duplicate id or table, a version other than 1 or an empty
``reason`` refuses the whole pack (:class:`PackError`), and the engine then denies every call: a typo must not
quietly turn a rule off.

Two tiers, both read only by name. PUBLIC packs ship in ``shapa/assets/policy``. PRIVATE packs live in
``<global wiki>/policy`` (the operator's own machine; a repo wiki's ``policy`` folder is never read, since a
clone can carry anything). Precedence and conflicts:

* A private pack is loaded only when ``guard.packs`` of the effective policy names it. Every public pack is
  loaded whenever the guard is on (``guard.mode`` is not ``off``), named or not: the presets name them all, and a
  list that left one out must not switch its rules off (use ``guard.severity`` for one rule). The order is public
  packs by name, then private packs by name.
* One name is one pack everywhere: a private pack with the name of a public one is refused, whether or not the
  public one is named. A private pack therefore cannot replace or silence a public rule; it can only add rules
  (their ids start with the pack's own name, so ids cannot collide) and tables (a table two packs define is a
  conflict).
* Nothing in a pack can allow. Between rules the verdict is the engine's (deny beats ask, the first rule of the
  winning verdict names the reason, in the order above); the policy's ``guard.severity`` and ``guard.ask`` then
  raise or remove a rule (:func:`apply_severity`).
* A named pack nobody has is *missing*: listed on the result, an error when ``strict`` (the strict preset, or a
  policy that failed closed). A severity naming no rule is listed in ``unknown_severity`` the same way, so a
  typo does not quietly switch nothing off.
"""

from __future__ import annotations

import os
import re
import stat
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Mapping

from shapa import config

PUBLIC_DIR = Path(__file__).resolve().parent / "assets" / "policy"
NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}\Z")
ID_RE = re.compile(r"[a-z0-9_.-]+\Z")
FACT_RE = re.compile(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+\Z")
ATTR_RE = re.compile(r"[a-z][a-z0-9_]*\Z")
KINDS = ("shell", "write", "read", "search", "web", "mcp", "other")
DECISIONS = ("deny", "ask")
RULE_KEYS = {"id", "decision", "reason", "kind", "tool", "fact", "where", "outside_roots"}
TOP_KEYS = {"pack", "rule", "tables"}
MAX_FILE = 256 * 1024
MAX_PRIVATE = 200
TOKEN_RE = re.compile(r"\{(\w+)\}")
ATTR_MAX = 300


class PackError(ValueError):
    pass


@dataclass(frozen=True)
class Rule:
    id: str
    decision: str
    reason: str
    kinds: tuple[str, ...]
    tools: tuple[str, ...]
    fact: str | None
    where: dict
    outside_roots: str | None
    pack: str


@dataclass(frozen=True)
class PackInfo:
    name: str
    tier: str          # public | private
    path: str


@dataclass(frozen=True)
class PackSet:
    rules: tuple[Rule, ...]
    tables: dict
    packs: tuple[PackInfo, ...] = ()
    missing: tuple[str, ...] = ()
    unknown_severity: tuple[str, ...] = ()


PACKS_ENV = "SHAPA_GUARD_PACKS"


def private_dir() -> Path:
    """Where the operator's own packs live: ``$SHAPA_GUARD_PACKS`` when set (the guard engine reads the same
    variable), else ``policy/`` in the global wiki."""
    configured = os.environ.get(PACKS_ENV)
    if configured:
        return Path(configured).expanduser()
    return Path(config.global_root()) / "policy"


# --- reading one pack -----------------------------------------------------------------------------------

def _read(path: Path) -> dict:
    where = path.name
    try:
        if path.is_symlink() or not path.is_file():
            raise PackError(f"{where}: a pack must be a regular file")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise PackError(f"{where}: a pack must be a regular file")
            data = fh.read(MAX_FILE + 1)
        if len(data) > MAX_FILE:
            raise PackError(f"{where}: larger than {MAX_FILE} bytes")
        return tomllib.loads(data.decode("utf-8"))
    except PackError:
        raise
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, RecursionError) as error:
        raise PackError(f"{where}: cannot read toml ({type(error).__name__})") from None


def _strings(value, what: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or not all(isinstance(v, str) and v for v in value):
        raise PackError(f"{what} must be a non-empty list of text")
    return tuple(value)


def _rule(raw, pack: str, source: str, known: Mapping[str, tuple[str, ...]] | None) -> Rule:
    if not isinstance(raw, dict):
        raise PackError(f"{source}: a rule is not a table")
    extra = set(raw) - RULE_KEYS
    if extra:
        raise PackError(f"{source}: unknown key {sorted(extra)[0]!r} in a rule")
    rid = raw.get("id")
    if not isinstance(rid, str) or not ID_RE.match(rid) or not rid.startswith(pack + "."):
        raise PackError(f"{source}: rule id {rid!r} must be [a-z0-9_.-] and start with '{pack}.'")
    if raw.get("decision") not in DECISIONS:
        raise PackError(f"{source}: {rid}: decision must be 'deny' or 'ask', not {raw.get('decision')!r}")
    reason = raw.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise PackError(f"{source}: {rid}: a reason is required")
    kinds = _strings(raw["kind"], f"{rid}: kind") if "kind" in raw else ()
    for kind in kinds:
        if kind not in KINDS:
            raise PackError(f"{source}: {rid}: unknown kind {kind!r}")
    tools = tuple(t.lower() for t in _strings(raw["tool"], f"{rid}: tool")) if "tool" in raw else ()
    fact, where, outside = raw.get("fact"), {}, raw.get("outside_roots")
    if fact is not None:
        attrs = _fact_attrs(fact, rid, source, known)
        raw_where = raw.get("where", {})
        if not isinstance(raw_where, dict):
            raise PackError(f"{source}: {rid}: where must be a table")
        for attr, values in raw_where.items():
            _check_attr(attr, attrs, fact, rid, source)
            values = values if isinstance(values, list) else [values]
            if not values or not all(isinstance(v, (str, bool, int)) for v in values):
                raise PackError(f"{source}: {rid}: where.{attr} must be text, a number, a boolean or a list of them")
            where[attr] = tuple(values)
        if outside is not None:
            _check_attr(outside, attrs, fact, rid, source)
    elif "where" in raw or outside is not None:
        raise PackError(f"{source}: {rid}: where and outside_roots need a fact")
    return Rule(rid, raw["decision"], reason, kinds, tools, fact, where, outside, pack)


def _fact_attrs(fact, rid: str, source: str, known) -> tuple[str, ...] | None:
    if known is not None:
        if fact not in known:
            raise PackError(f"{source}: {rid}: unknown fact {fact!r}")
        return tuple(known[fact])
    if not isinstance(fact, str) or not FACT_RE.match(fact):
        raise PackError(f"{source}: {rid}: fact {fact!r} is not a fact kind (a.b)")
    return None


def _check_attr(attr, attrs, fact: str, rid: str, source: str) -> None:
    ok = attr in attrs if attrs is not None else isinstance(attr, str) and ATTR_RE.match(attr)
    if not ok:
        raise PackError(f"{source}: {rid}: fact {fact} has no attribute {attr!r}")


def read_pack(path, name: str, known_facts=None) -> tuple[list[Rule], dict]:
    """One pack file as ``(rules, tables)``. Raises :class:`PackError` on anything the format does not allow."""
    path = Path(path)
    data = _read(path)
    extra = set(data) - TOP_KEYS
    if extra:
        raise PackError(f"{path.name}: unknown top-level key {sorted(extra)[0]!r}")
    head = data.get("pack")
    if not isinstance(head, dict) or set(head) - {"name", "version"}:
        raise PackError(f"{path.name}: a [pack] table with name and version is required")
    if head.get("name") != name:
        raise PackError(f"{path.name}: the pack name is {head.get('name')!r}, the file is for {name!r}")
    if head.get("version") != 1:
        raise PackError(f"{path.name}: pack version {head.get('version')!r} is not supported (1 only)")
    raw_rules, tables = data.get("rule", []), data.get("tables", {})
    if not isinstance(raw_rules, list) or not isinstance(tables, dict):
        raise PackError(f"{path.name}: rule must be an array of tables and tables a table")
    return [_rule(raw, name, path.name, known_facts) for raw in raw_rules], tables


# --- which packs ----------------------------------------------------------------------------------------

def _private_names(private: Path) -> list[str]:
    if private.is_symlink():
        raise PackError(f"{private}: the private pack folder is a symbolic link, which is not followed")
    if not private.is_dir():
        return []
    files = sorted(private.glob("*.toml"))
    if len(files) > MAX_PRIVATE:
        raise PackError(f"{private}: more than {MAX_PRIVATE} private packs")
    for f in files:
        try:
            mode = f.lstat().st_mode
        except OSError:
            continue
        if stat.S_ISREG(mode) and mode & 0o022:
            raise PackError(f"{f.name}: a private pack must not be writable by others (chmod 600)")
    return [f.stem for f in files]


def load(names, *, public=None, private=None, known_facts=None, strict: bool = False) -> PackSet:
    """The named packs, public first then private, each tier by name. See the module text for the rules.

    *known_facts* maps a fact kind to its attributes (the engine's list) so a pack naming anything else is
    refused (the guard engine passes ``facts.KNOWN``); without it a fact is checked for its shape only."""
    public = Path(public) if public is not None else PUBLIC_DIR
    private = Path(private) if private is not None else private_dir()
    names = list(names)
    for name in names:
        if not isinstance(name, str) or not NAME_RE.match(name):
            raise PackError(f"pack name {name!r} is not a plain name (a-z, 0-9, _ and -)")
    held = _private_names(private)
    for name in held:
        if (public / f"{name}.toml").exists():
            raise PackError(f"{private / (name + '.toml')}: {name!r} is the name of a public pack, "
                            "a private pack cannot take it")
    infos, missing = [], []
    for name in names:
        if (public / f"{name}.toml").exists():
            infos.append(PackInfo(name, "public", str(public / f"{name}.toml")))
        elif name in held:
            infos.append(PackInfo(name, "private", str(private / f"{name}.toml")))
        else:
            missing.append(name)
    if missing and strict:
        raise PackError(f"no pack named {', '.join(missing)}")
    infos.sort(key=lambda i: (i.tier != "public", i.name))
    rules, tables, seen = [], {}, set()
    for info in dict.fromkeys(infos):
        pack_rules, pack_tables = read_pack(info.path, info.name, known_facts)
        for rule in pack_rules:
            if rule.id in seen:
                raise PackError(f"{Path(info.path).name}: duplicate rule id {rule.id}")
            seen.add(rule.id)
            rules.append(rule)
        for key in pack_tables:
            if key in tables:
                raise PackError(f"{Path(info.path).name}: duplicate table {key!r}")
        tables.update(pack_tables)
    return PackSet(tuple(rules), tables, tuple(infos), tuple(missing))


# --- the policy over the rules --------------------------------------------------------------------------

def apply_severity(packs: PackSet, severity: Mapping[str, str], ask: str, strict: bool = False) -> PackSet:
    """The rules after ``guard.severity`` (per rule id: off, ask or deny) and ``guard.ask`` (``deny`` turns
    every remaining ask into a deny). A severity naming no loaded rule is listed, an error when *strict*."""
    ids = {r.id for r in packs.rules}
    unknown = tuple(sorted(set(severity) - ids))
    if unknown and strict:
        raise PackError(f"guard.severity names no rule: {', '.join(unknown)}")
    rules = []
    for rule in packs.rules:
        decision = severity.get(rule.id, rule.decision)
        if decision == "off":
            continue
        if ask == "deny" and decision == "ask":
            decision = "deny"
        rules.append(replace(rule, decision=decision))
    return replace(packs, rules=tuple(rules), unknown_severity=unknown)


def resolve(policy, *, public=None, private=None, known_facts=None) -> PackSet:
    """The packs and rules the effective *policy* asks for. Strict (a missing pack or a stray severity is an
    error) under the strict preset and for a policy that failed closed."""
    strict = policy.preset == "strict" or policy.failed_closed
    names = list(policy.get("guard.packs"))
    if policy.get("guard.mode") != "off":
        shipped = sorted(f.stem for f in Path(public if public is not None else PUBLIC_DIR).glob("*.toml"))
        names = list(dict.fromkeys([*shipped, *names]))
    packs = load(names, public=public, private=private, known_facts=known_facts, strict=strict)
    prefix = "guard.severity."
    severity = {k[len(prefix):]: v for k, v in policy.values.items() if k.startswith(prefix)}
    return apply_severity(packs, severity, policy.get("guard.ask"), strict=strict)


# --- what the guard engine asks ---------------------------------------------------------------------------

def load_default(cwd=None, policy=None) -> PackSet:
    """The packs and rules of the effective policy for a session in *cwd* (or of *policy*), checked against the
    engine's fact list, with ``guard.severity`` and ``guard.ask`` applied. Every preset but ``off`` names every
    shipped pack; a private pack runs only when ``guard.packs`` names it."""
    from shapa import policy as policymod
    from shapa.guard import facts
    effective = policy if policy is not None else policymod.load(cwd)
    return resolve(effective, known_facts=facts.KNOWN)


def render_reason(rule: Rule, attrs: dict) -> str:
    """The rule's reason with ``{name}`` filled from the fact's attributes. Only a bare name is expanded, so a
    reason cannot reach into an object (``{path.__class__}`` stays as written); each value is cut."""
    def fill(match):
        key = match.group(1)
        if key not in attrs:
            return match.group(0)
        value = " ".join(str(attrs[key]).split())
        return value if len(value) <= ATTR_MAX else value[:ATTR_MAX] + "..."
    return TOKEN_RE.sub(fill, rule.reason)
