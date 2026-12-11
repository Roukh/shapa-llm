"""``shapa policy show|check|set``: read the effective policy, check it, and (the operator alone) change it.

    shapa policy show [--json]                  every value with its layer and file, the problems and violations
    shapa policy check [--strict]               exit 1 on a problem, a pack error or (--strict) a loosening ignored
    shapa policy set KEY VALUE [--layer global|repo|service] [--dir DIR]
    shapa policy set KEY --unset ...            lists are comma separated; KEY is e.g. sandbox.network,
                                                guard.severity.core.example, devices.claude.deny_tools, preset

``set`` is the one writer of the policy files (``policy.py`` documents them) and is not an MCP tool; it is run by
the operator outside the agent. The first line is the harness: the compiled sandbox denies writes to the policy files
and the ``shapa_policy`` pack makes the guard deny these commands from an agent tool call. What is checked here is the
second layer, and only that: a terminal, no agent marker in the environment, and no harness or pseudo-terminal wrapper
among the processes above (``agentproc``). An agent that fakes a terminal under a terminal-looking process defeats it. A value is checked with the loader's own rules
before it is written, and is written only when it takes effect: one that a lower layer would be ignored for, or
that makes the policy fail closed, is refused and the file put back byte for byte.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import sys
from pathlib import Path

from shapa import agentproc, config, hierarchy, policy, policycompile, policypacks

#: Variables the agent harnesses set in the shell they give an agent. Not a security boundary: the terminal
#: requirement, the processes above this one (``agentproc``) and the harness's own write denies are.
AGENT_ENV = agentproc.AGENT_ENV_VARS


class CommandError(ValueError):
    pass


def terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def agent_above() -> str | None:
    """Why the processes above this one are an agent harness or no operator's terminal (``script``, ``env -u``
    and ``setsid`` do not hide it: they are read from /proc), else ``None``."""
    return agentproc.ancestor_agent()


# --- show and check ------------------------------------------------------------------------------------

def _shown(value):
    return list(value) if isinstance(value, tuple) else value


def as_dict(p: policy.Policy) -> dict:
    return {
        "preset": p.preset, "failed_closed": p.failed_closed, "allow_loosen": list(p.allow_loosen),
        "layers": [{"name": l.name, "path": l.path} for l in p.layers],
        "values": {k: _shown(v) for k, v in sorted(p.values.items())},
        "origins": {k: {"layer": o.layer, "path": o.path, "via": o.via} for k, o in sorted(p.origins.items())},
        "problems": list(p.problems),
        "violations": [{"key": v.key, "layer": v.layer, "path": v.path, "wanted": _shown(v.wanted),
                        "kept": _shown(v.kept)} for v in p.violations],
    }


def _violation_line(v: policy.Violation) -> str:
    return f"violation: {v.key}: {v.layer} asked for {_show(v.wanted)}, kept {_show(v.kept)}" + \
        (f" ({v.path})" if v.path else "")


def _show(value) -> str:
    return "none" if value is None else ", ".join(value) if isinstance(value, (tuple, list)) else str(value).lower() \
        if isinstance(value, bool) else str(value)


def cmd_show(args, cwd) -> int:
    p = policy.load(cwd)
    if args.json:
        print(json.dumps(as_dict(p), indent=2))
        return 0
    layers = ", ".join(f"{l.name} {l.path}" for l in p.layers) or "none"
    print(f"preset {p.preset}; layers: {layers}")
    print("\n".join([*p.explain(), *(f"problem: {x}" for x in p.problems),
                     *(_violation_line(v) for v in p.violations)]))
    return 0


def cmd_check(args, cwd) -> int:
    p = policy.load(cwd)
    lines, bad = [f"problem: {x}" for x in p.problems], bool(p.problems)
    if p.failed_closed:
        lines.append("failed closed: the strict preset applies over everything below the global file")
    lines += [_violation_line(v) for v in p.violations]
    bad = bad or (args.strict and bool(p.violations))
    try:
        packs = policypacks.resolve(p)
    except policypacks.PackError as exc:
        lines.append(f"pack error: {exc}")
        bad = True
    else:
        lines += [f"warning: no pack named {m}" for m in packs.missing]
        lines += [f"warning: guard.severity names no rule: {r}" for r in packs.unknown_severity]
    print("\n".join(lines) if lines else "ok")
    print(_protection_line(p))
    return 1 if bad else 0


def _protection_line(p: policy.Policy) -> str:
    """Which harnesses keep an agent from writing the policy files, said plainly (the files are the operator's)."""
    if not (p.get("sandbox.enabled") or (p.get("hooks.pretool") and p.get("guard.mode") != "off")):
        return "write protection of the policy files: none asked for (the policy is off)"
    return ("write protection of the policy files: claude (sandbox denyWrite and Edit rules), opencode (the plugin "
            "refuses its edit tools; a shell is not seen), codex and gemini (none: only the pre-tool guard)")


# --- set -----------------------------------------------------------------------------------------------

def refuse_unless_operator() -> None:
    if any(os.environ.get(name) for name in AGENT_ENV):
        raise CommandError("`shapa policy set` is the operator's: it does not run in an agent session")
    if not terminal():
        raise CommandError("`shapa policy set` needs a terminal: run it yourself, it does not run from a script "
                           "or an agent")
    why = agent_above()
    if why:
        raise CommandError(f"`shapa policy set` is the operator's: {why}, so this looks like an agent session")


def _path(key: str) -> list[str]:
    """The TOML path of a key: ``guard.severity.RULE`` (a rule id has dots), ``devices.NAME.KEY``, ``a.b``."""
    if key in ("preset", "allow_loosen"):
        return [key]
    if key.startswith("guard.severity."):
        return ["guard", "severity", key[len("guard.severity."):]]
    parts = key.split(".")
    if len(parts) == (3 if parts[0] == "devices" else 2) and all(parts):
        return parts
    raise CommandError(f"{key!r} is not a policy key (preset, allow_loosen, section.key, "
                       "guard.severity.RULE, devices.NAME.KEY)")


def _typed(key: str, text: str):
    """The TOML value for *text*, by what the key holds."""
    if key == "preset":
        return text
    if key == "allow_loosen":
        return _items(text)
    spec = policy.spec_for(key)
    if spec is None:
        raise CommandError(f"{key!r} is not a policy key")
    if spec.kind == "limit":
        try:
            return int(text)
        except ValueError:
            raise CommandError(f"{key} takes a whole number") from None
    if spec.kind != "enum":
        return _items(text)
    if spec.order and isinstance(spec.order[0], bool):
        if text.lower() not in ("true", "false"):
            raise CommandError(f"{key} takes true or false")
        return text.lower() == "true"
    return text


def _items(text: str) -> list[str]:
    return [t.strip() for t in text.split(",")] if text.strip() else []


def _target(layer: str, dirname: str | None, cwd: Path) -> tuple[Path, str, Path]:
    """The file for *layer*, the folder of it relative to the repo root, and where to load the result from."""
    if layer == "global":
        return Path(config.global_root()) / hierarchy.CONFIG_NAME, "", cwd
    wiki = config.discover(cwd)
    if wiki is None or wiki.resolve() == Path(config.global_root()).resolve():
        raise CommandError("this is not a repo wiki: run it from inside a repo that has run `shapa init`")
    if layer == "repo":
        return wiki / hierarchy.CONFIG_NAME, "", cwd
    root = wiki.parent.resolve()
    folder = (cwd / (dirname or "")).resolve() if dirname else None
    if folder is None or not folder.is_dir() or folder == root or root not in folder.parents:
        raise CommandError("--dir must name an existing folder below the repo root")
    return folder / policy.SERVICE_FILE, folder.relative_to(root).as_posix(), folder


def _edit(raw: dict, parts: list[str], value, unset: bool, key: str) -> None:
    table = raw
    for part in parts[:-1]:
        table = table.setdefault(part, {}) if not unset else table.get(part, {})
        if not isinstance(table, dict):
            raise CommandError(f"{key}: {part} is not a table in this file")
    if not unset:
        table[parts[-1]] = value
    elif parts[-1] not in table:
        raise CommandError(f"{key} is not set in this layer")
    else:
        del table[parts[-1]]
        _prune(raw)


def _prune(table: dict) -> None:
    """Drop the tables a removal left empty."""
    for name in [n for n, v in table.items() if isinstance(v, dict)]:
        _prune(table[name])
        if not table[name]:
            del table[name]


def set_value(key: str, text: str | None, *, layer: str = "repo", dirname: str | None = None, cwd=None) -> str:
    """Set (or with ``text=None`` remove) *key* in one layer's file; return the new effective value as text.
    Raises :class:`CommandError`; the file is as it was when it does."""
    refuse_unless_operator()
    here = Path(cwd if cwd is not None else Path.cwd()).resolve()
    if key == "allow_loosen" and layer != "global":
        raise CommandError("allow_loosen belongs in the global file: --layer global")
    parts = _path(key)
    value = None if text is None else _typed(key, text)
    path, base, look = _target(layer, dirname, here)
    try:
        raw = hierarchy.read_toml(path)
    except hierarchy.HierarchyError as exc:
        raise CommandError(str(exc)) from None
    held = {k: raw[k] for k in hierarchy.POLICY_KEYS if k in raw}
    new = copy.deepcopy(held)
    _edit(new, parts, value, text is None, key)
    problems = policy.check_layer(new, layer, str(path), base)
    if problems:
        raise CommandError(problems[0])
    before = policy.load(look)
    old = path.read_bytes() if path.exists() else None
    _write(layer, path, new)
    try:
        after = policy.load(look)
        fresh = [x for x in after.problems if x not in before.problems]
        loose = [v for v in after.violations if v not in before.violations]
        if fresh or loose:
            raise CommandError(fresh[0] if fresh else
                               f"{key} would loosen what the layers above it set, so it would be ignored: "
                               "set it in the global file, or list this layer in allow_loosen there")
    except BaseException:
        _restore(path, old)
        raise
    return _show(after.allow_loosen if key == "allow_loosen" else after.values.get(key))


def _write(layer: str, path: Path, policy_raw: dict) -> None:
    try:
        if layer == "global":
            hierarchy.save_global(path.parent, hierarchy.load_global(path.parent), policy=policy_raw)
        elif layer == "repo":
            hierarchy.save_repo(path.parent, hierarchy.load_repo(path.parent), policy=policy_raw)
        else:
            hierarchy.write_file(path, hierarchy.dumps_policy(policy_raw))
    except hierarchy.HierarchyError as exc:
        raise CommandError(str(exc)) from None


def _restore(path: Path, old: bytes | None) -> None:
    if old is None:
        path.unlink(missing_ok=True)
    else:
        hierarchy.write_file(path, old.decode("utf-8"))


def cmd_set(args, cwd) -> int:
    if args.unset == (args.value is not None):
        raise CommandError("give a VALUE, or --unset, not both and not neither")
    effective = set_value(args.key, None if args.unset else args.value, layer=args.layer, dirname=args.dir, cwd=cwd)
    print(f"{args.key} = {effective}")
    return 0


def cmd_compile(args, cwd) -> int:
    if args.out:
        refuse_unless_operator()  # harness settings are the operator's, like the policy itself
    kwargs = {"device": args.device} if args.device else {}
    text_kind = args.harness in policycompile.TEXT_HARNESSES
    if args.toml and args.harness != "codex":
        raise CommandError("--toml is for codex: its sandbox is lines of config.toml")
    if args.permissions and args.harness != "opencode":
        raise CommandError("--permissions is for opencode: its permission entries are lines of opencode.json")
    if args.toml:
        text, notes = policycompile.codex_toml(policy.load(cwd), **kwargs)
    elif args.permissions:
        text, notes = policycompile.opencode_permissions(policy.load(cwd), **kwargs)
    else:
        source = None if text_kind else (args.out or args.base)
        base = policycompile.read_settings(source) if source else None
        settings, notes = policycompile.COMPILERS[args.harness](policy.load(cwd), base, **kwargs)
        text = settings if text_kind else json.dumps(settings, indent=2) + "\n"
    for note in notes:
        print(f"note: {note}", file=sys.stderr)
    if args.out and (args.toml or args.permissions):
        raise CommandError("a fragment of the harness's own config is printed, not written: merge it by hand")
    if args.out:
        changed = policycompile.write_text(args.out, text)
        print(f"{'wrote' if changed else 'unchanged'} {args.out}")
    else:
        print(text, end="")
    return 0


# --- the command ----------------------------------------------------------------------------------------

def run(argv: list[str], cwd=None) -> int:
    p = argparse.ArgumentParser(prog="shapa policy", description="The policy in shapa.toml, layered.")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("show")
    s.add_argument("--json", action="store_true")
    c = sub.add_parser("check")
    c.add_argument("--strict", action="store_true", help="a loosening that was ignored also fails")
    t = sub.add_parser("set", help="the operator's: needs a terminal, never in an agent session")
    t.add_argument("key")
    t.add_argument("value", nargs="?")
    t.add_argument("--unset", action="store_true")
    t.add_argument("--layer", choices=("global", "repo", "service"), default="repo")
    t.add_argument("--dir", help="the service folder, for --layer service")
    k = sub.add_parser("compile", help="the policy as one harness's settings (printed, or merged into --out)")
    k.add_argument("harness", choices=sorted(policycompile.COMPILERS))
    k.add_argument("--out", help="merge into this settings file (the operator's: needs a terminal); default: print")
    k.add_argument("--base", help="when printing, merge into a copy of this settings file")
    k.add_argument("--toml", action="store_true", help="codex: print the config.toml lines for the sandbox")
    k.add_argument("--permissions", action="store_true", help="opencode: print the opencode.json permission entries")
    k.add_argument("--device", help="the policy's device name for this harness (default: the harness)")
    args = p.parse_args(argv)
    here = Path(cwd if cwd is not None else Path.cwd())
    try:
        return {"show": cmd_show, "check": cmd_check, "set": cmd_set, "compile": cmd_compile}[args.cmd](args, here)
    except (CommandError, policycompile.CompileError) as exc:
        print(f"shapa: {exc}", file=sys.stderr)
        return 2


def main(argv: list[str] | None = None) -> None:
    sys.exit(run(list(sys.argv[1:] if argv is None else argv)))
