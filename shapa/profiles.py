"""Device profiles of the hosted store: the Python side of ``hosted/src/profiles.ts``.

A profile only NARROWS a device: a tool allow and deny list, the record kinds it may write, the wikis it may
use (inside the device's own list) and an hourly cap on writes. A device with no profile has everything its
reach and scopes give it. ``shapa/assets/device-profiles.json`` is the canonical table and
``hosted/src/device-profiles.json`` its byte copy (``tests/test_parity.py`` holds the two equal, and the tool
names equal to the tools ``hosted/src/mcp.ts`` registers); this module reads it and validates what the
operator types into ``shapa remote devices --profile`` the way the Worker validates it again.
"""

import json
import re
from pathlib import Path

PATH = Path(__file__).resolve().parent / "assets" / "device-profiles.json"
_TABLE = json.loads(PATH.read_text(encoding="utf-8"))

TOOLS: tuple[str, ...] = tuple(_TABLE["tools"])
WRITE_TOOLS: tuple[str, ...] = tuple(_TABLE["write_tools"])
KINDS: tuple[str, ...] = tuple(_TABLE["kinds"])
MAX_WRITES_PER_HOUR: int = _TABLE["max_writes_per_hour"]
PRESETS: dict[str, dict] = _TABLE["profiles"]
FIELDS = ("tools_allow", "tools_deny", "kinds", "wikis", "writes_per_hour")

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
WIKI_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


class ProfileError(ValueError):
    pass


def _names(field: str, value, known: tuple[str, ...]) -> list[str]:
    if not isinstance(value, list) or len(value) > len(known):
        raise ProfileError(f"{field} must be a list of at most {len(known)} names")
    if len(set(map(str, value))) != len(value):
        raise ProfileError(f"{field} names one entry twice")
    bad = [v for v in value if not isinstance(v, str) or v not in known]
    if bad:
        raise ProfileError(f"{field}: unknown {', '.join(repr(str(b)[:40]) for b in bad)}; known: {', '.join(known)}")
    return list(value)


def validate(profile: dict) -> dict:
    """The profile as the Worker stores it (every field present), or ProfileError."""
    if not isinstance(profile, dict):
        raise ProfileError("a profile is an object")
    extra = [k for k in profile if k not in ("name", *FIELDS)]
    if extra:
        raise ProfileError(f"unknown profile field {extra[0]!r}")
    name = profile.get("name")
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise ProfileError("name must be 1 to 32 lower-case letters, digits, - or _")
    out: dict = {"name": name}
    allow = profile.get("tools_allow")
    out["tools_allow"] = None if allow is None else _names("tools_allow", allow, TOOLS)
    out["tools_deny"] = _names("tools_deny", profile.get("tools_deny", []), TOOLS)
    kinds = profile.get("kinds")
    out["kinds"] = None if kinds is None else _names("kinds", kinds, KINDS)
    wikis = profile.get("wikis")
    if wikis is not None and (not isinstance(wikis, list) or len(wikis) > 100
                              or not all(isinstance(w, str) and WIKI_KEY_RE.match(w) for w in wikis)):
        raise ProfileError("wikis must be null or a list of at most 100 wiki keys")
    out["wikis"] = None if wikis is None else sorted(set(wikis))
    cap = profile.get("writes_per_hour")
    if cap is not None and (isinstance(cap, bool) or not isinstance(cap, int) or not 0 <= cap <= MAX_WRITES_PER_HOUR):
        raise ProfileError(f"writes_per_hour must be null or a whole number from 0 to {MAX_WRITES_PER_HOUR}")
    out["writes_per_hour"] = cap
    return out


def resolve(name: str, overrides: dict | None = None) -> dict:
    """A named preset with the operator's overrides laid over it (an override replaces the field)."""
    if name not in PRESETS:
        raise ProfileError(f"no profile {name!r}; the built-in ones are {', '.join(sorted(PRESETS))}")
    return validate({**PRESETS[name], **(overrides or {}), "name": name})


def tool_allowed(profile: dict | None, tool: str) -> bool:
    if profile is None:
        return True
    if tool in profile["tools_deny"]:
        return False
    return profile["tools_allow"] is None or tool in profile["tools_allow"]
