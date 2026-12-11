"""The policy: what the guard, the sandbox, the hooks, the MCP servers and each device may do, read from
``shapa.toml`` in three layers and merged so that a lower layer can only tighten.

Where it lives (the same files ``hierarchy.py`` reads and writes; it carries these keys through its rewrites):

* **global** ``<global wiki>/shapa.toml``: the operator's base. It is the only layer that sets values freely.
* **repo** ``<repo wiki>/shapa.toml``. The repo root is the git top level (a wiki marker anywhere below it is a
  problem, not a new root), and a write root that is a symbolic link or leaves the repo is a problem too.
* **service folder** ``<folder>/.shapa.toml`` for any folder below the repo root that holds one, from the root
  down to the folder the session works in (outermost first). A ``.shapa.toml`` at the repo root is no layer:
  the repo's own policy is the wiki file, so it is a problem and the policy fails closed.

What it holds (every key optional)::

    preset = "standard"             # strict | standard | off: the starting values, see PRESETS
    allow_loosen = ["repo"]         # global file only: layers ("repo", "service") that may loosen the layers above

    [guard]
    mode = "enforce"                # off | warn | enforce
    ask = "ask"                     # ask | deny: what an "ask" rule becomes (deny when nobody can be asked)
    packs = ["core", "shell"]       # rule packs to load besides the preset's (private ones: <global wiki>/policy)
    [guard.severity]                # per rule id: off | ask | deny
    "core.example" = "deny"

    [sandbox]
    enabled = true                  # the harness sandbox is wanted
    required = false                # and the session must not start without it (fail closed)
    network = "filtered"            # open | filtered | none
    allow_write = ["."]             # write roots, relative to the folder of the file ("." = that folder)
    deny_read = [".env"]            # globs the sandbox hides; layers add to it
    excluded_commands = []          # commands allowed to run outside the sandbox

    [hooks]
    pretool = true                  # the pre-tool guard hook is installed
    fail = "closed"                 # open | closed: what a failing hook means

    [mcp]
    unlisted = "ask"                # allow | ask | deny, for a server not in ``allow``
    allow = ["shapa"]               # servers that run without asking
    deny_tools = []                 # tool name globs that never run; layers add to it

    [devices.claude]                # per device (an app or harness), same rule: tighten only
    enabled = true
    preset = "strict"
    deny_tools = ["Bash"]
    max_writes_per_hour = 30

The rule of layers. A value has a direction: a stricter one is "more" for a deny list, "less" for an allow list,
"higher" on a ladder (open < filtered < none). The global layer sets values as it likes. Below it a value may
only move toward strict: a deny list is added to, an allow list or a set of write roots is narrowed (an entry the
layer above does not have is dropped), a ladder is climbed, a limit is lowered, a severity is raised. A value
that would loosen is ignored, kept as the value above it and reported in ``Policy.violations``; the one way
round is ``allow_loosen`` in the global file, which hands a layer the same freedom the global layer has. A
preset is a bundle of values given as the file's starting values: a looser preset in a lower layer changes
nothing (one violation, on ``preset``), and a value written in the file beats the preset of the same file.

Whatever cannot be trusted fails closed. A layer file that is malformed, a symbolic link, not a regular file,
too large, not UTF-8, holds an unknown key or section or a value of the wrong type or outside its choices, or a
combination that cannot work (``sandbox.required`` without ``sandbox.enabled``, an enforced guard without its
hook) is a *problem*: the file is not trusted, and the strict preset is then applied over everything that did
read, for every key, so the result is never looser than strict (and never looser than what the readable layers
asked for). ``load`` never raises; ``Policy.failed_closed`` says it happened and ``Policy.problems`` says why.

Every value keeps its origin (layer, file, and whether it came from the preset or was written), see
``Policy.origin`` and ``Policy.explain``. This module reads and merges; it does not enforce anything, and it
does not import the guard engine: ``[guard]`` names packs and rule ids by their text, which the engine checks.
Who may edit these files is not decided here (the guard denies an agent's writes to them).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Mapping

from shapa import config, hierarchy, registry

SERVICE_FILE = ".shapa.toml"
PRESET_NAMES = ("off", "standard", "strict")
#: Folders below the repo root that are searched for a service file, and the most entries one list may hold.
MAX_DEPTH = 64
MAX_ENTRIES = 200
MAX_SEVERITIES = 500
MAX_DEVICES = 50
MAX_TEXT = 200

PACK_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}\Z")
RULE_RE = re.compile(r"[a-z0-9_.-]{1,80}\Z")
WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}\Z")
SEVERITIES = ("off", "ask", "deny")

#: Top-level keys each kind of file may hold besides the policy's own (the hierarchy's keys, see hierarchy.py).
POLICY_TOP = frozenset(hierarchy.POLICY_KEYS)
FILE_TOP = {
    "global": POLICY_TOP | {"global_store", "levels", "types", "record_types", "max_depth", "max_children", "tree"},
    "repo": POLICY_TOP | {"type", "global_access", "read_stage", "service"},
    "service": POLICY_TOP,
}
SECTIONS = {
    "guard": ("mode", "ask", "packs", "severity"),
    "sandbox": ("enabled", "required", "network", "allow_write", "deny_read", "excluded_commands"),
    "hooks": ("pretool", "fail"),
    "mcp": ("unlisted", "allow", "deny_tools"),
    "gates": ("skills", "always_skills", "learn", "reply", "reply_max_chars", "reply_paragraphs"),
}
DEVICE_KEYS = ("enabled", "preset", "deny_tools", "max_writes_per_hour")


class PolicyError(ValueError):
    """A value that does not fit its key; ``load`` turns it into a problem and never lets it escape."""


# --- what a value is -----------------------------------------------------------------------------------

def _plain_text(entry) -> str:
    if not isinstance(entry, str) or not entry or len(entry) > MAX_TEXT or entry != entry.strip() \
            or any(ord(c) < 32 or ord(c) == 127 for c in entry):
        raise PolicyError(f"{entry!r} is not usable text (1 to {MAX_TEXT} characters, no spaces around it, "
                          "no control characters)")
    return entry


def _matching(pattern: re.Pattern, what: str) -> Callable[[object], str]:
    def check(entry) -> str:
        if not isinstance(entry, str) or not pattern.match(entry):
            raise PolicyError(f"{entry!r} is not {what}")
        return entry
    return check


def _root(entry, base: str) -> str:
    """A write root as a path relative to the repo root: the entry is written relative to its own file's folder
    (*base*), may not be absolute, ``~``-based or climb out with ``..``."""
    _plain_text(entry)
    if entry.startswith(("/", "~")) or "\\" in entry or re.match(r"[A-Za-z]:", entry):
        raise PolicyError(f"{entry!r} must be a path inside the folder, written with / and no drive or ~")
    parts = [p for p in entry.split("/") if p not in ("", ".")]
    if ".." in parts:
        raise PolicyError(f"{entry!r} must not contain ..")
    joined = "/".join([*[p for p in base.split("/") if p], *parts])
    return joined or "."


def _inside(path: str, root: str) -> bool:
    return root == "." or path == root or path.startswith(root + "/")


@dataclass(frozen=True)
class Spec:
    """One key: how a value is read, what is stricter, and how a lower layer may change it.

    kind ``enum`` (``order`` lists the choices, loosest first), ``union`` (a deny list: layers add to it),
    ``subset`` (an allow list: layers narrow it), ``roots`` (write roots: narrowed, a root must lie inside one
    above it) or ``limit`` (a number: lower is stricter, absent means no limit).
    """

    key: str
    kind: str
    order: tuple = ()
    entry: Callable[[object], str] = _plain_text
    default: object = None

    def parse(self, raw, base: str = ""):
        if self.kind == "enum":
            ok = (type(raw) is bool) if self.order and isinstance(self.order[0], bool) else isinstance(raw, str)
            if not ok or raw not in self.order:
                shown = ", ".join(str(o).lower() if isinstance(o, bool) else o for o in self.order)
                raise PolicyError(f"must be one of {shown}, not {raw!r}")
            return raw
        if self.kind == "limit":
            if type(raw) is not int or not 1 <= raw <= 1_000_000:
                raise PolicyError("must be a whole number from 1 to 1000000 (use enabled = false to allow none)")
            return raw
        if not isinstance(raw, list) or len(raw) > MAX_ENTRIES:
            raise PolicyError(f"must be a list of at most {MAX_ENTRIES} entries")
        entries = [self.entry(e, base) if self.kind == "roots" else self.entry(e) for e in raw]
        return tuple(sorted(set(entries)))

    def narrow(self, old: tuple, new: tuple) -> tuple[tuple, list]:
        """What an allow list (``subset``, ``roots``) becomes when a layer names *new* below *old*: the entries
        both agree on (a root is kept at its narrower end), and the entries of *new* that were refused."""
        if self.kind == "subset":
            return tuple(e for e in new if e in old), [e for e in new if e not in old]
        inside = [n for n in new if any(_inside(n, o) for o in old)]
        above = [o for o in old if any(_inside(o, n) for n in new)]
        return tuple(sorted(set(inside) | set(above))), [n for n in new if n not in inside]

    def tighter_or_equal(self, old, new) -> bool:
        """Is *new* at least as strict as *old*?"""
        if self.kind == "enum":
            return self.order.index(new) >= self.order.index(old)
        if self.kind == "union":
            return set(old) <= set(new)
        if self.kind == "limit":
            return new is not None and (old is None or new <= old)
        if self.kind == "roots":
            return all(any(_inside(n, o) for o in old) for n in new)
        return set(new) <= set(old)


_BOOL = (False, True)
SPECS: dict[str, Spec] = {s.key: s for s in (
    Spec("guard.mode", "enum", ("off", "warn", "enforce")),
    Spec("guard.ask", "enum", ("ask", "deny")),
    Spec("guard.packs", "union", entry=_matching(PACK_RE, "a pack name (a-z, 0-9, _ and -)")),
    Spec("sandbox.enabled", "enum", _BOOL),
    Spec("sandbox.required", "enum", _BOOL),
    Spec("sandbox.network", "enum", ("open", "filtered", "none")),
    Spec("sandbox.allow_write", "roots", entry=_root),
    Spec("sandbox.deny_read", "union"),
    Spec("sandbox.excluded_commands", "subset", entry=_matching(WORD_RE, "a command name")),
    Spec("hooks.pretool", "enum", _BOOL),
    Spec("hooks.fail", "enum", ("open", "closed")),
    Spec("mcp.unlisted", "enum", ("allow", "ask", "deny")),
    Spec("mcp.allow", "subset", entry=_matching(WORD_RE, "a server name")),
    Spec("mcp.deny_tools", "union"),
    Spec("gates.skills", "enum", ("off", "on")),
    Spec("gates.always_skills", "union", entry=_matching(WORD_RE, "a skill name")),
    Spec("gates.learn", "enum", ("off", "on")),
    Spec("gates.reply", "enum", ("off", "on")),
)}

_SEVERITY = Spec("guard.severity", "enum", SEVERITIES)
_DEVICE = {
    "enabled": Spec("devices.enabled", "enum", (True, False), default=True),
    "preset": Spec("devices.preset", "enum", PRESET_NAMES, default="off"),
    "deny_tools": Spec("devices.deny_tools", "union", default=()),
    "max_writes_per_hour": Spec("devices.max_writes_per_hour", "limit"),
}
_PRESET = Spec("preset", "enum", PRESET_NAMES)
#: Limits no preset sets (absent means the gate's own default); a lower layer may only lower them.
_LIMITS = {s.key: s for s in (Spec("gates.reply_max_chars", "limit"), Spec("gates.reply_paragraphs", "limit"))}


def spec_for(key: str) -> Spec | None:
    if key in SPECS:
        return SPECS[key]
    if key in _LIMITS:
        return _LIMITS[key]
    if key == "preset":
        return _PRESET
    if key.startswith("guard.severity."):
        return _SEVERITY
    if key.startswith("devices."):
        return _DEVICE.get(key.rsplit(".", 1)[-1])
    return None


_SECRETS = (".env", ".env.*", "**/.env", "**/.env.*", ".dev.vars", "~/.aws", "~/.ssh", "~/.shapa/remote.token*")
#: Every pack shipped in ``shapa/assets/policy`` (a test holds this list equal to the folder): the guard loads only
#: the packs the policy names, so a preset that left one out would switch its rules off.
_PACKS = ("cli", "core", "git", "orchestrator", "protect", "secrets", "shapa_policy", "shell", "web")
#: The session gates (shapa/gates) are the operator's choice, not a preset's: every preset leaves them off, and
#: ``[gates]`` in the global file turns them on (a lower layer may only turn one on, never off).
_GATES_OFF = {"gates.skills": "off", "gates.always_skills": (), "gates.learn": "off", "gates.reply": "off"}
#: The three presets. For every key a preset is at least as strict as the one before it (a test holds that).
PRESETS: dict[str, dict] = {
    "off": {
        "guard.mode": "off", "guard.ask": "ask", "guard.packs": (),
        "sandbox.enabled": False, "sandbox.required": False, "sandbox.network": "open",
        "sandbox.allow_write": (".",), "sandbox.deny_read": (), "sandbox.excluded_commands": (),
        "hooks.pretool": False, "hooks.fail": "open",
        "mcp.unlisted": "allow", "mcp.allow": ("shapa",), "mcp.deny_tools": (), **_GATES_OFF,
    },
    "standard": {
        "guard.mode": "enforce", "guard.ask": "ask", "guard.packs": _PACKS,
        "sandbox.enabled": True, "sandbox.required": False, "sandbox.network": "filtered",
        "sandbox.allow_write": (".",), "sandbox.deny_read": tuple(sorted(_SECRETS)), "sandbox.excluded_commands": (),
        "hooks.pretool": True, "hooks.fail": "closed",
        "mcp.unlisted": "ask", "mcp.allow": ("shapa",), "mcp.deny_tools": (), **_GATES_OFF,
    },
    "strict": {
        "guard.mode": "enforce", "guard.ask": "deny", "guard.packs": _PACKS,
        "sandbox.enabled": True, "sandbox.required": True, "sandbox.network": "filtered",
        "sandbox.allow_write": (".",), "sandbox.deny_read": tuple(sorted(_SECRETS)), "sandbox.excluded_commands": (),
        "hooks.pretool": True, "hooks.fail": "closed",
        "mcp.unlisted": "deny", "mcp.allow": ("shapa",), "mcp.deny_tools": (), **_GATES_OFF,
    },
}


# --- the result ---------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Layer:
    name: str            # global | repo | service
    path: str            # the file read
    base: str = ""       # the folder of the file relative to the repo root ("" for global and repo)


@dataclass(frozen=True)
class Origin:
    layer: str           # default | global | repo | service | fail-closed
    path: str | None
    via: str             # "preset NAME" or "explicit"


@dataclass(frozen=True)
class Violation:
    """A value a layer asked for that would have loosened the layers above it. It was not applied."""

    key: str
    layer: str
    path: str | None
    wanted: object
    kept: object


@dataclass(frozen=True)
class Policy:
    values: Mapping[str, object]
    origins: Mapping[str, Origin]
    layers: tuple[Layer, ...]
    problems: tuple[str, ...]
    violations: tuple[Violation, ...]
    allow_loosen: tuple[str, ...] = ()
    configured: bool = False  # some layer file holds policy keys: the operator has opted in
    root: str = ""            # the repo root the write roots are relative to

    @property
    def preset(self) -> str:
        return self.values["preset"]

    @property
    def failed_closed(self) -> bool:
        """A layer could not be trusted, so the strict preset was applied over the result."""
        return bool(self.problems)

    def get(self, key: str):
        """The effective value of *key*; an unknown key is a ``KeyError`` (never a silent default)."""
        return self.values[key]

    def origin(self, key: str) -> Origin:
        return self.origins[key]

    def keys(self):
        return self.values.keys()

    def device(self, name: str) -> dict:
        """What the policy says about one device: only the values that were set for it."""
        prefix = f"devices.{name}."
        return {k[len(prefix):]: v for k, v in self.values.items() if k.startswith(prefix)}

    def explain(self) -> list[str]:
        """One line per value: ``key = value  (layer, via)``."""
        lines = []
        for key in sorted(self.values):
            o = self.origins[key]
            lines.append(f"{key} = {_show(self.values[key])}  ({o.layer}, {o.via})")
        return lines


def _show(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, tuple):
        return "[" + ", ".join(value) + "]"
    return str(value)


# --- reading one layer ---------------------------------------------------------------------------------

@dataclass
class _Read:
    layer: Layer
    preset: str | None
    explicit: dict
    allow_loosen: tuple[str, ...]
    stray_allow_loosen: tuple[str, ...]


def _where(layer: Layer) -> str:
    return f"{layer.name} policy {layer.path}"


def _table(raw, what: str) -> dict:
    if not isinstance(raw, dict):
        raise PolicyError(f"{what} must be a table")
    return raw


def _read_values(raw: dict, layer: Layer, problems: list[str]) -> _Read:
    where = _where(layer)
    allowed = FILE_TOP[layer.name]
    for key in raw:
        if key not in allowed:
            problems.append(f"{where}: unknown key or section {key!r}")
    explicit: dict[str, object] = {}

    def put(key: str, raw_value, spec: Spec | None = None) -> None:
        spec = spec or spec_for(key)
        try:
            explicit[key] = spec.parse(raw_value, layer.base)
        except PolicyError as exc:
            problems.append(f"{where}: {key} {exc}")

    preset = raw.get("preset")
    if "preset" in raw and (not isinstance(preset, str) or preset not in PRESET_NAMES):
        problems.append(f"{where}: preset must be one of {', '.join(PRESET_NAMES)}, not {preset!r}")
        preset = None
    loosen: tuple[str, ...] = ()
    if "allow_loosen" in raw:
        names = raw["allow_loosen"]
        if not isinstance(names, list) or any(n not in ("repo", "service") for n in names):
            problems.append(f"{where}: allow_loosen must be a list of \"repo\" and \"service\"")
        else:
            loosen = tuple(sorted(set(names)))
    for section, keys in SECTIONS.items():
        if section not in raw:
            continue
        try:
            table = _table(raw[section], f"[{section}]")
        except PolicyError as exc:
            problems.append(f"{where}: {exc}")
            continue
        for key, value in table.items():
            if key == "severity" and section == "guard":
                _read_severities(value, put, problems, where)
            elif key in keys:
                put(f"{section}.{key}", value)
            else:
                problems.append(f"{where}: unknown key {key!r} in [{section}]")
    if "devices" in raw:
        _read_devices(raw["devices"], put, problems, where)
    _read_contradictions(explicit, problems, where)
    stray = loosen if layer.name != "global" else ()
    return _Read(layer, preset, explicit, loosen if layer.name == "global" else (), stray)


def _read_severities(table, put, problems: list[str], where: str) -> None:
    if not isinstance(table, dict) or len(table) > MAX_SEVERITIES:
        problems.append(f"{where}: [guard.severity] must be a table of at most {MAX_SEVERITIES} rule ids")
        return
    for rule, value in table.items():
        if not RULE_RE.match(rule):
            problems.append(f"{where}: {rule!r} is not a rule id (a-z, 0-9, _, . and -)")
        else:
            put(f"guard.severity.{rule}", value, _SEVERITY)


def _read_devices(table, put, problems: list[str], where: str) -> None:
    if not isinstance(table, dict) or len(table) > MAX_DEVICES:
        problems.append(f"{where}: [devices] must be a table of at most {MAX_DEVICES} devices")
        return
    for name, body in table.items():
        if not hierarchy.NAME_RE.match(name):
            problems.append(f"{where}: {name!r} is not a device name ({hierarchy.NAME_RE.pattern})")
        elif not isinstance(body, dict):
            problems.append(f"{where}: [devices.{name}] must be a table")
        else:
            for key, value in body.items():
                if key in DEVICE_KEYS:
                    put(f"devices.{name}.{key}", value)
                else:
                    problems.append(f"{where}: unknown key {key!r} in [devices.{name}]")


def _contradiction(values: Mapping, who: str) -> str | None:
    if values.get("sandbox.required") is True and values.get("sandbox.enabled") is False:
        return f"{who}: sandbox.required = true needs sandbox.enabled = true"
    if values.get("hooks.pretool") is False and values.get("guard.mode", "off") != "off":
        return f"{who}: hooks.pretool = false leaves the guard (guard.mode = {values.get('guard.mode')}) with no hook"
    return None


def _read_contradictions(explicit: dict, problems: list[str], where: str) -> None:
    text = _contradiction(explicit, where)
    if text:
        problems.append(text)


def check_layer(raw: dict, layer: str, path: str, base: str = "") -> list[str]:
    """The problems the loader would find in *raw* as the file of *layer* (``shapa policy set`` asks before it
    writes)."""
    problems: list[str] = []
    _read_values(raw, Layer(layer, path, base), problems)
    return problems


# --- merging -------------------------------------------------------------------------------------------

class _State:
    def __init__(self) -> None:
        self.values: dict[str, object] = {"preset": "standard"}
        self.origins: dict[str, Origin] = {"preset": Origin("default", None, "preset standard")}
        for key, value in PRESETS["standard"].items():
            self.values[key] = value
            self.origins[key] = Origin("default", None, "preset standard")
        self.violations: list[Violation] = []

    def set(self, key: str, value, origin: Origin) -> None:
        if self.values.get(key, _MISSING) != value:
            self.values[key] = value
            self.origins[key] = origin

    def violate(self, key: str, layer: Layer | None, name: str, wanted) -> None:
        self.violations.append(Violation(key, name, layer.path if layer else None, wanted, self.values.get(key)))


_MISSING = object()


def _apply(state: _State, key: str, new, layer: Layer | None, name: str, via: str, loosen: bool) -> None:
    spec = spec_for(key)
    origin = Origin(name, layer.path if layer else None, via)
    loud = via == "explicit"
    if key not in state.values and spec.default is not None:
        old = spec.default
    else:
        old = state.values.get(key, _MISSING)
    if old is _MISSING:
        # A value nothing above set: a severity (the pack's own default is unknown here, only "deny" is surely
        # not looser), a device's limit (no limit yet), a device's preset.
        if loosen or spec.kind == "limit" or key.startswith("devices.") or new == "deny":
            state.set(key, new, origin)
        elif loud:
            state.violate(key, layer, name, new)
        return
    if loosen:
        state.set(key, new, origin)
    elif spec.kind == "union":
        state.set(key, tuple(sorted(set(old) | set(new))), origin)
    elif spec.kind in ("subset", "roots"):
        if via.startswith("preset") and name != "fail-closed":
            return  # a preset's allow list is a default, not a limit a lower layer has to meet
        kept, dropped = spec.narrow(old, new)
        state.set(key, kept, origin)
        if loud:
            for entry in dropped:
                state.violate(key, layer, name, entry)
    elif spec.tighter_or_equal(old, new):
        state.set(key, new, origin)
    elif loud:
        state.violate(key, layer, name, new)


def _merge(state: _State, read: _Read, loosen: bool) -> None:
    layer, name = read.layer, read.layer.name
    if read.preset is not None:
        old = state.values["preset"]
        if loosen or PRESET_NAMES.index(read.preset) >= PRESET_NAMES.index(old):
            state.set("preset", read.preset, Origin(name, layer.path, "explicit"))
        else:
            state.violate("preset", layer, name, read.preset)
        for key, value in PRESETS[read.preset].items():
            _apply(state, key, value, layer, name, f"preset {read.preset}", loosen)
    for key, value in read.explicit.items():
        _apply(state, key, value, layer, name, "explicit", loosen)
    for rule in read.stray_allow_loosen:
        state.violate("allow_loosen", layer, name, rule)


def _fail_closed(state: _State) -> None:
    origin = Origin("fail-closed", None, "preset strict")
    state.set("preset", "strict", origin)
    for key, value in PRESETS["strict"].items():
        _apply(state, key, value, None, "fail-closed", "preset strict", False)


def _floor_device_presets(state: _State) -> None:
    floor = PRESET_NAMES.index(state.values["preset"])
    for key in [k for k in state.values if k.startswith("devices.") and k.endswith(".preset")]:
        if PRESET_NAMES.index(state.values[key]) < floor:
            origin = state.origins[key]
            state.violations.append(Violation(key, origin.layer, origin.path, state.values[key], state.values["preset"]))
            del state.values[key], state.origins[key]


# --- finding the layers ----------------------------------------------------------------------------------

def _wiki_at(folder: Path) -> Path | None:
    """The wiki folder directly in *folder* (``.shapa`` before the legacy ``shapa``), marker file present."""
    for dirname in config.WIKI_DIRNAMES:
        try:
            if (folder / dirname / config.WIKI_MARKER).is_file():
                return folder / dirname
        except OSError:
            continue
    return None


def _registered_wikis(here: Path, global_root: Path) -> list[Path]:
    """The registered repo wikis (``~/.shapa/wikis.json``: what ``shapa init`` and ``upgrade`` recorded) whose
    checkout holds *here*. The global wiki is no repo."""
    found = []
    for key in registry.load():
        wiki = Path(key)
        try:
            root = wiki.parent
            if wiki != global_root and (wiki / config.WIKI_MARKER).is_file() and (here == root or root in here.parents):
                found.append(wiki)
        except OSError:
            continue
    return found


def _repo_wiki(here: Path, problems: list[str]) -> tuple[Path | None, Path]:
    """The repo's wiki and the repo root for a session in *here*.

    Never the nearest ``.git`` or wiki marker: each is one entry an agent can create anywhere below the repo, and
    the nearest one would take the repo layer (and the service layers above it) out of the policy without a word.
    The root is the OUTERMOST registered repo wiki that holds the folder (the registry is what ``shapa init`` and
    ``upgrade`` recorded; a wiki a session merely opened is in it too, which is why the outermost one wins), and
    without a registered one the outermost wiki marker above the folder. Inside the root, a ``.git`` or a wiki
    folder on the way down to *here* is ignored for layering and is a problem (the policy fails closed), as is a
    wiki folder that is a symbolic link."""
    try:
        global_root = Path(config.global_root()).resolve()
    except OSError:
        global_root = Path(config.global_root())
    registered = _registered_wikis(here, global_root)
    wiki: Path | None = None
    if registered:
        wiki = min(registered, key=lambda w: len(w.parts))
    else:
        for folder in (*reversed(here.parents), here):  # outermost first
            found = _wiki_at(folder)
            if found is None:
                continue
            if found.is_symlink():
                problems.append(f"{found} is a symbolic link, which is not followed: the repo wiki must be a folder "
                                "in the checkout")
            try:
                if found.resolve() != global_root:
                    wiki = found.resolve()
                    break
            except OSError:
                continue
    if wiki is None:
        return None, here
    root = wiki.parent
    for dirname in config.WIKI_DIRNAMES:
        if (root / dirname).is_symlink():
            problems.append(f"{root / dirname} is a symbolic link, which is not followed: the repo wiki must be a "
                            "folder in the checkout")
    below = [d for d in (here, *here.parents) if d != root and root in d.parents]
    for folder in below:
        nested = [name for name in (".git", *config.WIKI_DIRNAMES) if os.path.lexists(folder / name)
                  and (name == ".git" or _wiki_at(folder) is not None or (folder / name).is_symlink())]
        if nested:
            problems.append(f"{folder}: a nested {', '.join(nested)} inside the repo root {root}: it is ignored for "
                            "layering (the root is the registered checkout) and the policy cannot be trusted")
    return wiki, root


def _layers(cwd: Path, problems: list[str]) -> tuple[list[Layer], Path]:
    """The layer files for a session in *cwd* and the repo root they are relative to."""
    found: list[Layer] = []
    global_file = Path(config.global_root()) / hierarchy.CONFIG_NAME
    if os.path.lexists(global_file):
        found.append(Layer("global", str(global_file)))
    wiki, root = _repo_wiki(cwd, problems)
    try:
        in_global = wiki is not None and wiki.resolve() == Path(config.global_root()).resolve()
    except OSError:
        in_global = True
    if wiki is None or in_global:
        return found, cwd
    repo_file = wiki / hierarchy.CONFIG_NAME
    if os.path.lexists(repo_file):
        found.append(Layer("repo", str(repo_file)))
    if os.path.lexists(root / SERVICE_FILE):
        problems.append(f"{root / SERVICE_FILE}: the repo's policy is {repo_file}; a {SERVICE_FILE} "
                        "belongs in a folder below the repo root")
    try:
        parts = cwd.relative_to(root).parts
    except ValueError:
        return found, root
    if len(parts) > MAX_DEPTH:
        problems.append(f"{cwd}: more than {MAX_DEPTH} folders below the repo root, so the service files "
                        "on the way cannot be read")
        parts = parts[:MAX_DEPTH]
    for i in range(1, len(parts) + 1):
        folder = root.joinpath(*parts[:i])
        if os.path.lexists(folder / SERVICE_FILE):
            found.append(Layer("service", str(folder / SERVICE_FILE), "/".join(parts[:i])))
    return found, root


def _root_problem(root: Path, rel: str) -> str | None:
    """Why the write root *rel* (relative to the repo root) cannot be trusted: a symbolic link anywhere on the
    way, or a real path that leaves the repo. The sandbox binds what a path points to, so a root that is a link
    to a credential folder would be a narrowing in name only."""
    if rel in ("", "."):
        return None
    current = root
    for part in rel.split("/"):
        current = current / part
        if os.path.islink(current):
            return f"sandbox.allow_write {rel!r}: {part} is a symbolic link, which is not followed"
    try:
        real, base = os.path.realpath(root / rel), os.path.realpath(root)
    except (OSError, ValueError):
        return f"sandbox.allow_write {rel!r} cannot be resolved"
    if real != base and not real.startswith(base + os.sep):
        return f"sandbox.allow_write {rel!r} resolves outside the repo ({real})"
    return None


def _drop_unsafe_roots(read: _Read, root: Path, problems: list[str]) -> None:
    """Take the write roots a layer names that cannot be trusted out of what is merged, and say why."""
    roots = read.explicit.get("sandbox.allow_write")
    if not roots:
        return
    kept = []
    for rel in roots:
        why = _root_problem(root, rel)
        if why:
            problems.append(f"{_where(read.layer)}: {why}")
        else:
            kept.append(rel)
    read.explicit["sandbox.allow_write"] = tuple(kept)


def load(cwd=None) -> Policy:
    """The effective policy for a session working in *cwd* (default: the current directory).

    Never raises. See the module text for the layers, the merge and what fails closed."""
    problems: list[str] = []
    try:
        here = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
        layers, root = _layers(here, problems)
    except (OSError, RuntimeError, ValueError) as exc:
        layers, root = [], Path.cwd()
        problems.append(f"policy folders cannot be read ({type(exc).__name__})")
    state = _State()
    read_layers: list[Layer] = []
    allow: tuple[str, ...] = ()
    configured = False
    for layer in layers:
        try:
            raw = hierarchy.read_toml(Path(layer.path))
        except hierarchy.HierarchyError as exc:
            problems.append(f"{layer.name} policy: {exc}")
            read_layers.append(layer)
            continue
        read = _read_values(raw, layer, problems)
        _drop_unsafe_roots(read, root, problems)
        configured = configured or any(k in raw for k in hierarchy.POLICY_KEYS)
        read_layers.append(layer)
        if layer.name == "global":
            allow = read.allow_loosen
        _merge(state, read, loosen=layer.name == "global" or layer.name in allow)
    _floor_device_presets(state)
    text = _contradiction(state.values, "the merged policy")
    if text:
        problems.append(text)
    if problems:
        _fail_closed(state)
    return Policy(
        values=MappingProxyType(dict(state.values)), origins=MappingProxyType(dict(state.origins)),
        layers=tuple(read_layers), problems=tuple(problems), violations=tuple(state.violations),
        allow_loosen=allow, configured=configured, root=str(root))
