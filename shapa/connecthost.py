"""Host extras: what is not one harness's settings file but a change of the machine around them.

* Output style (Claude Code): the operator's response style note (``response-style.md`` of the global wiki) as
  ``<claude config>/output-styles/shapa.md`` and ``outputStyle`` in ``settings.json``, set only when the operator has
  not chosen another style.
* The ``shapa-upgrade`` skill: written for Claude Code (``<config>/skills/``) and OpenCode (``skills/``), and into the
  shared skills folder below.
* A global git ignore for ``.claude/``: the harness sandbox creates placeholder files at protected names in a working
  directory, and they must never be committed. A block of ``core.excludesfile`` (git's default global ignore file when
  none is configured).
* Relocating ``~/.gitconfig`` to ``~/.config/git/config`` (``--relocate-gitconfig``, never by default): a sandbox that
  may write only ``~/.config/git`` can then run ``git config --global``. Moving the operator's own file is a surprise,
  so it is asked for; an uninstall puts it back byte for byte.
* The shared skills folder: ``~/.agents/skills`` (read by Codex and others) becomes a link to a folder of links,
  ``$SHAPA_HOME/skills-link``, one per skill of the global library (``skills/<category>/<name>/SKILL.md``, the layout the
  skill mirror reads). An existing ``~/.agents/skills`` of the operator's is never replaced: the upgrade skill is written
  into it and the library link is skipped, said.
* The git hooks of the repository connect runs in, when it has a wiki (``shapa/githooks.py``: never into a shared or
  hook-manager-owned folder, never over a hook of someone else's).
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
from pathlib import Path

from shapa import connect, githooks, harness, skillmirror, upgrade
from shapa.connect import Action, ConnectError, Ctx, Report, Wirer

STYLE_NAME = "shapa"
STYLE_MARK = "written by shapa connect"
IGNORE_BEGIN = "# BEGIN shapa-connect"
IGNORE_END = "# END shapa-connect"
IGNORE_LINES = ".claude/"
LINK_NAME = "skills-link"
SKILL_NAME = "shapa-upgrade"
MAX_LINKS = 2000


def _xdg() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))


def _claude() -> Path:
    return harness.config_root("claude-code")


def style_file() -> Path:
    return _claude() / "output-styles" / f"{STYLE_NAME}.md"


def style_text(body: str) -> str:
    return (f"---\nname: {STYLE_NAME}\ndescription: The operator's response style ({STYLE_MARK}: edit response-style.md in "
            f"the global wiki)\nkeep-coding-instructions: true\n---\n{body.rstrip(chr(10))}\n")


def excludes_file(ctx: Ctx) -> Path:
    rc, out, _ = ctx.run(["git", "config", "--global", "--get", "core.excludesfile"], 5)
    value = out.strip() if rc == 0 else ""
    if value:
        return Path(os.path.expanduser(value))
    return _xdg() / "git" / "ignore"


def skill_dirs() -> list[Path]:
    """Where the shapa-upgrade skill goes as a file the FS tracks: Claude Code's and OpenCode's skill folders."""
    return [_claude() / "skills" / SKILL_NAME, _xdg() / "opencode" / "skills" / SKILL_NAME]


def agents_skills() -> Path:
    return Path.home() / ".agents" / "skills"


def link_farm() -> Path:
    return harness.shapa_home() / LINK_NAME


class HostExtras(Wirer):
    id = "host"

    def detected(self, ctx: Ctx) -> str | None:
        return "host"

    def _targets(self, ctx: Ctx) -> list[str]:
        return list(getattr(ctx, "targets", []))

    def paths(self, ctx: Ctx) -> list[Path]:
        out = [excludes_file(ctx)]
        if "claude-code" in self._targets(ctx):
            out += [style_file(), _claude() / "settings.json", skill_dirs()[0] / "SKILL.md"]
        if "opencode" in self._targets(ctx):
            out.append(skill_dirs()[1] / "SKILL.md")
        if ctx.opts.relocate_gitconfig:
            out += [Path.home() / ".gitconfig", _xdg() / "git" / "config"]
        shared = agents_skills()
        if shared.is_dir() and not shared.is_symlink():
            out.append(shared / SKILL_NAME / "SKILL.md")
        return out

    # --- wire -----------------------------------------------------------------------------------------------

    def wire(self, ctx: Ctx, report: Report) -> None:
        targets = self._targets(ctx)
        if "claude-code" in targets:
            self._output_style(ctx, report)
        self._upgrade_skill(ctx, report, targets)
        self._git_ignore(ctx, report)
        if ctx.opts.relocate_gitconfig:
            self._relocate_gitconfig(ctx, report)
        self._skills_link(ctx, report)
        self._git_hooks(ctx, report)

    def _output_style(self, ctx: Ctx, report: Report) -> None:
        body = connect.response_style()
        settings = _claude() / "settings.json"
        data, indent, newline = connect.load_json(ctx, settings)
        before = json.loads(json.dumps(data))
        current = ctx.fs.read_text(style_file())
        if body is None:
            if current is not None and STYLE_MARK in current:
                ctx.stage(style_file(), None)
            if data.get("outputStyle") == STYLE_NAME:
                data.pop("outputStyle")
        else:
            if current is not None and STYLE_MARK not in current:
                report.notes.append(f"{style_file()} is not shapa's: the output style was not written")
                return
            if current != style_text(body):
                ctx.stage(style_file(), style_text(body))
            if "outputStyle" not in data:
                data["outputStyle"] = STYLE_NAME
            elif data["outputStyle"] != STYLE_NAME:
                report.notes.append(f"settings.json already chooses the output style {data['outputStyle']!r}: kept")
        if data != before:
            ctx.stage(settings, connect.dump_json(data, indent, newline))

    def _upgrade_skill(self, ctx: Ctx, report: Report, targets: list[str]) -> None:
        text = upgrade.SKILL_ASSET.read_text(encoding="utf-8")
        files = []
        if "claude-code" in targets:
            files.append(skill_dirs()[0] / "SKILL.md")
        if "opencode" in targets:
            files.append(skill_dirs()[1] / "SKILL.md")
        shared = agents_skills()
        if shared.is_dir() and not shared.is_symlink():
            files.append(shared / SKILL_NAME / "SKILL.md")
        for path in files:
            if ctx.fs.read_text(path) != text:
                ctx.stage(path, text)

    def _git_ignore(self, ctx: Ctx, report: Report) -> None:
        path = excludes_file(ctx)
        text = ctx.fs.read_text(path)
        if text is not None and IGNORE_LINES in [ln.strip() for ln in text.splitlines()] and IGNORE_BEGIN not in text:
            return  # the operator already ignores it
        new = connect.md_set(text, IGNORE_BEGIN, IGNORE_END, IGNORE_LINES)
        if new != (text or ""):
            ctx.stage(path, new)

    def _relocate_gitconfig(self, ctx: Ctx, report: Report) -> None:
        source, target = Path.home() / ".gitconfig", _xdg() / "git" / "config"
        if os.environ.get("GIT_CONFIG_GLOBAL"):
            report.notes.append("GIT_CONFIG_GLOBAL is set: ~/.gitconfig was not moved")
            return
        data = ctx.fs.read(source)
        if data is None:
            return
        if ctx.fs.read(target) is not None:
            report.notes.append(f"{target} exists as well as {source}: git reads both, nothing was moved")
            return
        ctx.stage(target, data)
        ctx.stage(source, None)

    def _skills_link(self, ctx: Ctx, report: Report) -> None:
        library = skillmirror.default_source("global")
        shared = agents_skills()
        farm = link_farm()
        if not library.is_dir():
            return
        if shared.exists() or shared.is_symlink():
            if not (shared.is_symlink() and os.readlink(shared) == str(farm)):
                if not shared.is_symlink():
                    report.notes.append(f"{shared} is yours: the skills library was not linked there")
                else:
                    report.notes.append(f"{shared} links elsewhere: kept, the skills library was not linked there")
                return
        wanted = self._farm_entries(library)
        have = self._farm_now(farm)
        if wanted == have and shared.is_symlink():
            return
        report.changes.append(f"link {shared} to the skills library ({len(wanted)} skills) through {farm}")
        if not ctx.plan:
            ctx.actions.append(Action("skills link", lambda: self._make_links(ctx, shared, farm, wanted)))

    @staticmethod
    def _farm_entries(library: Path) -> dict[str, str]:
        found = skillmirror.scan(library)
        out = {}
        for entry in found.entries[:MAX_LINKS]:
            out[entry.name] = str(Path(entry.path).parent if Path(entry.path).name == skillmirror.FILE_NAME else entry.path)
        return out

    @staticmethod
    def _farm_now(farm: Path) -> dict[str, str]:
        out = {}
        with contextlib.suppress(OSError):
            for child in farm.iterdir():
                if child.is_symlink():
                    out[child.name] = os.readlink(child)
        return out

    @staticmethod
    def _make_links(ctx: Ctx, shared: Path, farm: Path, wanted: dict[str, str]) -> None:
        farm.mkdir(parents=True, exist_ok=True)
        for child in list(farm.iterdir()):
            if child.is_symlink() and child.name not in wanted:
                child.unlink()
        for name, target in wanted.items():
            link = farm / name
            if link.is_symlink() and os.readlink(link) == target:
                continue
            if link.exists() or link.is_symlink():
                continue  # a real file here is not ours
            link.symlink_to(target)
        if not shared.exists() and not shared.is_symlink():
            shared.parent.mkdir(parents=True, exist_ok=True)
            shared.symlink_to(farm)
            ctx.links[str(shared)] = str(farm)

    def _git_hooks(self, ctx: Ctx, report: Report) -> None:
        repo = connect.repo_with_wiki(ctx)
        if repo is None:
            return
        st = githooks.state(repo)
        writable = [n for n, h in st["hooks"].items() if not h["exists"] and not st["shared"] and not st["manager"]]
        if not writable:
            return
        report.changes.append(f"write the git hooks {', '.join(writable)} in {st['hooks_dir']}")
        if not ctx.plan:
            def do() -> None:
                githooks.install(repo)
                ctx.githooks.extend(str(st["hooks"][n]["path"]) for n in writable)
            ctx.actions.append(Action("git hooks", do))

    # --- unwire ---------------------------------------------------------------------------------------------

    def unwire(self, ctx: Ctx, report: Report) -> None:
        settings = _claude() / "settings.json"
        style = ctx.fs.read_text(style_file())
        if style is not None and STYLE_MARK in style:
            ctx.stage(style_file(), None)
        if ctx.fs.read(settings) is not None:
            data, indent, newline = connect.load_json(ctx, settings)
            if data.get("outputStyle") == STYLE_NAME:
                data.pop("outputStyle")
                ctx.stage(settings, connect.dump_json(data, indent, newline))
        text = upgrade.SKILL_ASSET.read_text(encoding="utf-8")
        for path in [*(d / "SKILL.md" for d in skill_dirs()), agents_skills() / SKILL_NAME / "SKILL.md"]:
            with contextlib.suppress(connect.HarnessError):
                if not path.is_symlink() and ctx.fs.read_text(path) == text:
                    ctx.stage(path, None)
        ignore = excludes_file(ctx)
        current = ctx.fs.read_text(ignore)
        if current and IGNORE_BEGIN in current:
            new = connect.md_clear(current, IGNORE_BEGIN, IGNORE_END)
            ctx.stage(ignore, new if new.strip() else None)
        links = {k: v for k, v in dict(((ctx.state or {}).get("links")) or {}).items()
                 if k == str(agents_skills()) and v == str(link_farm())}  # the one link connect makes: no other path is ever unlinked
        for link, target in links.items():
            if not ctx.plan:
                ctx.actions.append(Action("remove skills link", lambda link=link, target=target: _drop_link(Path(link), target)))
            else:
                report.changes.append(f"remove the link {link}")
        for hook in (ctx.state or {}).get("githooks", []):
            path = Path(hook)
            if path.name in githooks.GIT_HOOKS and path.parent.name == "hooks" and path.is_file() and githooks.GIT_HOOK_MARK in path.read_text(encoding="utf-8", errors="replace"):
                if ctx.plan:
                    report.changes.append(f"remove the git hook {path}")
                else:
                    ctx.actions.append(Action("remove git hook", lambda path=path: path.unlink(missing_ok=True)))
        if not ctx.plan and (links or (link_farm().is_dir())):
            ctx.actions.append(Action("remove the link folder", lambda: shutil.rmtree(link_farm(), ignore_errors=True)))


def _drop_link(link: Path, target: str) -> None:
    if link.is_symlink() and os.readlink(link) == target:
        link.unlink()
        with contextlib.suppress(OSError):
            link.parent.rmdir()


connect.register(HostExtras(), extra=True)
