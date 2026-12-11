"""Policy packs: rules as data, read with ``tomllib`` from ``shapa/assets/policy/*.toml``.

A pack file is one TOML document::

    [pack]
    name = "core"            # ids in this file must start with "core."
    version = 1              # the only format version; any other is refused

    [[rule]]
    id = "core.example"      # unique across every loaded pack, [a-z0-9_.-] only
    decision = "deny"        # "deny" or "ask"; there is no "allow" (a rule can only restrict)
    reason = "Why, shown to the agent. {path} fills in a fact attribute; nothing else is expanded."
    kind = ["write"]         # optional: event kinds (shell write read search web mcp other); absent = any
    tool = ["Bash"]          # optional: the harness's tool names, any case; absent = any
    fact = "file.write"      # optional: a fact kind an analyzer emits (see facts.KNOWN); absent = the event alone
    where = { via = ["Write", "Edit"] }   # optional, needs fact: attribute equals one of the listed values
    outside_roots = "path"   # optional, needs fact: the rule matches when that attribute is not under a root

    [tables.example]         # optional free-form data an analyzer reads (shell.toml holds the wrapper tables)

A rule matches an event when its ``kind`` and ``tool`` lists (if any) hold the event's, and, when it names a
``fact``, an analyzer emitted that fact with every ``where`` attribute equal to one of its values and, with
``outside_roots``, the named path outside every root of the event. Rules without a fact match on the event
alone. Every matching rule counts: ``deny`` beats ``ask``, and the first of the winning verdict names the
reason. An unknown key, kind, fact or attribute, a duplicate id, a version other than 1 or a ``reason`` left
empty refuses the whole pack (:class:`PackError`), and the engine then denies every call: a typo must not
quietly turn a rule off.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from shapa.guard import facts
from shapa.guard.event import ASK, DENY, KINDS

ID_RE = re.compile(r"[a-z0-9_.-]+")
RULE_KEYS = {"id", "decision", "reason", "kind", "tool", "fact", "where", "outside_roots"}
TOP_KEYS = {"pack", "rule", "tables"}
MAX_FILE = 256 * 1024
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
class PackSet:
    rules: tuple[Rule, ...]
    tables: dict


def default_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "assets" / "policy"


def _strings(value, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or not all(isinstance(item, str) and item for item in value):
        raise PackError(f"{where} must be a non-empty list of text")
    return tuple(value)


def _rule(raw, pack_name: str, source: str) -> Rule:
    if not isinstance(raw, dict):
        raise PackError(f"{source}: a rule is not a table")
    unknown = set(raw) - RULE_KEYS
    if unknown:
        raise PackError(f"{source}: unknown key {sorted(unknown)[0]!r} in a rule")
    rid = raw.get("id")
    if not isinstance(rid, str) or not ID_RE.fullmatch(rid) or not rid.startswith(pack_name + "."):
        raise PackError(f"{source}: rule id {rid!r} must be [a-z0-9_.-] and start with '{pack_name}.'")
    decision = raw.get("decision")
    if decision not in (DENY, ASK):
        raise PackError(f"{source}: {rid}: decision must be 'deny' or 'ask', not {decision!r}")
    reason = raw.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise PackError(f"{source}: {rid}: a reason is required")
    kinds = _strings(raw["kind"], f"{rid}: kind") if "kind" in raw else ()
    for kind in kinds:
        if kind not in KINDS:
            raise PackError(f"{source}: {rid}: unknown kind {kind!r}")
    tools = tuple(t.lower() for t in _strings(raw["tool"], f"{rid}: tool")) if "tool" in raw else ()
    fact = raw.get("fact")
    where, outside = {}, raw.get("outside_roots")
    if fact is not None:
        if fact not in facts.KNOWN:
            raise PackError(f"{source}: {rid}: unknown fact {fact!r}")
        attrs = facts.KNOWN[fact]
        raw_where = raw.get("where", {})
        if not isinstance(raw_where, dict):
            raise PackError(f"{source}: {rid}: where must be a table")
        for attr, values in raw_where.items():
            if attr not in attrs:
                raise PackError(f"{source}: {rid}: fact {fact} has no attribute {attr!r}")
            values = values if isinstance(values, list) else [values]
            if not values or not all(isinstance(v, (str, bool, int)) for v in values):
                raise PackError(f"{source}: {rid}: where.{attr} must be text, a number, a boolean or a list of them")
            where[attr] = tuple(values)
        if outside is not None and outside not in attrs:
            raise PackError(f"{source}: {rid}: fact {fact} has no attribute {outside!r} for outside_roots")
    elif "where" in raw or outside is not None:
        raise PackError(f"{source}: {rid}: where and outside_roots need a fact")
    return Rule(rid, decision, reason, kinds, tools, fact, where, outside, pack_name)


def _file(path: Path) -> tuple[list[Rule], dict]:
    source = path.name
    try:
        if path.stat().st_size > MAX_FILE:
            raise PackError(f"{source}: larger than {MAX_FILE} bytes")
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except PackError:
        raise
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise PackError(f"{source}: cannot read toml ({type(error).__name__}: {error})") from None
    unknown = set(data) - TOP_KEYS
    if unknown:
        raise PackError(f"{source}: unknown top-level key {sorted(unknown)[0]!r}")
    head = data.get("pack")
    if not isinstance(head, dict) or set(head) - {"name", "version"}:
        raise PackError(f"{source}: a [pack] table with name and version is required")
    name = head.get("name")
    if not isinstance(name, str) or not ID_RE.fullmatch(name):
        raise PackError(f"{source}: pack name {name!r} is not usable")
    if head.get("version") != 1:
        raise PackError(f"{source}: pack version {head.get('version')!r} is not supported (1 only)")
    raw_rules = data.get("rule", [])
    if not isinstance(raw_rules, list):
        raise PackError(f"{source}: rule must be an array of tables")
    tables = data.get("tables", {})
    if not isinstance(tables, dict):
        raise PackError(f"{source}: tables must be a table")
    return [_rule(raw, name, source) for raw in raw_rules], tables


def load(dirs, private=()) -> PackSet:
    """Every ``*.toml`` of the given directories, in name order, then of the ``private`` ones (the operator's own
    packs, which must not be writable by others). Raises :class:`PackError` on anything wrong."""
    rules, tables, seen = [], {}, set()
    found = 0
    for directory in (*map(Path, dirs), *map(Path, private)):
        if not directory.is_dir():
            raise PackError(f"{directory}: not a directory")
        for path in sorted(directory.glob("*.toml")):
            if path.is_symlink() or not path.is_file():
                raise PackError(f"{path.name}: a pack must be a regular file")
            if directory in map(Path, private) and path.stat().st_mode & 0o022:
                raise PackError(f"{path.name}: a private pack must not be writable by others (chmod 600)")
            found += 1
            file_rules, file_tables = _file(path)
            for rule in file_rules:
                if rule.id in seen:
                    raise PackError(f"{path.name}: duplicate rule id {rule.id}")
                seen.add(rule.id)
                rules.append(rule)
            for key in file_tables:
                if key in tables:
                    raise PackError(f"{path.name}: duplicate table {key!r}")
            tables.update(file_tables)
    if not found:
        raise PackError("no policy pack found")
    return PackSet(tuple(rules), tables)


def load_default() -> PackSet:
    """The shipped packs and, when the directory exists, the operator's private ones (see ``scope.private_pack_dir``)."""
    from shapa.guard import scope
    try:
        private = scope.private_pack_dir()
    except OSError:
        private = None
    return load([default_dir()], [private] if private is not None and private.is_dir() else [])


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
