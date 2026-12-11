"""``shapa services`` - the service folders of a repo: declared by the operator or derived from the checkout.

A service is one folder of a repo that an agent can work in alone (an API, a worker, a site). Rules, skills, memories
and workflows are attributed to one (``service:NAME`` plus ``folder:PATH``), a subagent that works in it loads that set
(``shapa/segment.py``), and the main agent dispatches one subagent per service.

DECLARED: ``<repo wiki>/segments.toml`` (never ``shapa.toml``: a key an older shapa does not know fails its policy closed), one
table per service::

    [[service]]
    name = "api"
    folder = "apps/api"

A repo that declares any is read from the declaration alone (an entry that is wrong is reported and left out, never
guessed at). DERIVED, when the repo declares none, from the checkout, with no file read beyond a name and a size:

* a TOP-LEVEL folder (never hidden, vendored, built, a test, doc or script folder, or a symlink) is a service when it holds a
  manifest of its own (:data:`MANIFESTS`: ``package.json``, ``pyproject.toml``, ``go.mod``, ``wrangler.jsonc`` ...), or at
  least :data:`MIN_CODE_FILES` code files (:data:`CODE_EXT`);
* a top-level folder with neither, whose child folders hold manifests (``apps/``, ``packages/``, ``services/``), is a
  container: each such child is a service, named by its own folder;
* a folder below the root that holds the policy's service file (``.shapa.toml``, ``shapa.policy``) is a service, as before.

:data:`MIN_CODE_FILES` was measured on the operator's repos on 2026-12-11 (``git ls-files``, code files by extension per
top-level folder): the folders that are services held 21 to 128 code files (``lib`` 21, ``components`` 24, ``src`` 30,
``ops`` 38, ``app`` 41, ``db`` 59, ``hosted`` 108, ``shapa`` 128) and the folders that are not held 1 to 9 (``scripts``
3, ``run-data`` 9, ``research`` 8). 20 separates the two with the least slack on the service side; a repo that disagrees
declares its own. Counting stops at the threshold, so the cost of the derivation is bounded by the folders, not by the repo.

CLI::

    shapa services [--json] [--cwd DIR]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from shapa import config, db
from shapa.policy import SERVICE_FILE

MIN_CODE_FILES = 20
MAX_SERVICES = 60
#: Directory entries looked at while counting one folder's code files: a folder that is all subfolders cannot run away.
MAX_VISIT = 4000
MARKER_DEPTH = 4
MANIFESTS = frozenset({"package.json", "pyproject.toml", "setup.py", "Cargo.toml", "go.mod", "pom.xml", "build.gradle",
                       "build.gradle.kts", "Gemfile", "composer.json", "wrangler.toml", "wrangler.jsonc", "wrangler.json",
                       "deno.json", "Package.swift", "mix.exs", "CMakeLists.txt", "requirements.txt"})
CODE_EXT = frozenset({".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".kt", ".swift", ".rb", ".php",
                      ".c", ".cc", ".cpp", ".h", ".cs", ".sh", ".sql", ".vue", ".svelte"})
#: Folders that are never services by name: the ones that hold what is built, vendored, tested, documented or scripted.
SKIP_DIRS = frozenset({".git", ".shapa", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".next", ".cache",
                       "target", "out", "coverage", "vendor", "third_party"})
NOT_SERVICES = SKIP_DIRS | frozenset({"docs", "doc", "tests", "test", "spec", "specs", "examples", "example", "scripts",
                                      "fixtures", "assets", "static"})


@dataclass(frozen=True)
class Service:
    name: str
    folder: str
    source: str        # declared | derived | marker
    why: str = ""


@dataclass
class ServiceMap:
    services: list[Service] = field(default_factory=list)
    source: str = "none"      # declared | derived | none
    problems: list[str] = field(default_factory=list)

    def names(self) -> list[str]:
        return [s.name for s in self.services]

    def by_name(self, name: str) -> Service | None:
        return next((s for s in self.services if s.name == name), None)

    def of_path(self, rel: str) -> Service | None:
        """The service whose folder holds the repo-relative path *rel* (the deepest one wins)."""
        rel = rel.strip("/")
        best = None
        for s in self.services:
            if (rel == s.folder or rel.startswith(s.folder + "/")) and (best is None or len(s.folder) > len(best.folder)):
                best = s
        return best

    def as_dict(self) -> dict:
        return {"source": self.source, "problems": self.problems,
                "services": [{"name": s.name, "folder": s.folder, "source": s.source, "why": s.why} for s in self.services]}


def _wiki_of(checkout: Path) -> Path | None:
    for name in config.WIKI_DIRNAMES:
        if (checkout / name).is_dir() and not (checkout / name).is_symlink():
            return checkout / name
    return None


def _declared(wiki: Path | None) -> tuple[list[Service], list[str], bool]:
    """``(services, problems, any declared)`` from the repo config at *wiki*."""
    if wiki is None:
        return [], [], False
    from shapa import hierarchy

    try:
        entries = hierarchy.load_services(wiki)
    except hierarchy.HierarchyError as exc:
        return [], [f"{wiki / hierarchy.CONFIG_NAME}: {exc}"], False
    out: list[Service] = []
    problems: list[str] = []
    for i, e in enumerate(entries, 1):
        name, folder = e.get("name", ""), e.get("folder", "").strip("/")
        where = f"[[service]] {i}"
        if not db._SERVICE_RE.fullmatch(name):
            problems.append(f"{where}: name {name!r} is not a slug (a-z, 0-9, . _ -, up to 64)")
        elif not (db._FOLDER_RE.fullmatch(folder) and len(db.FOLDER_PREFIX + folder) <= 80
                  and not any(p in (".", "..") for p in folder.split("/"))):
            problems.append(f"{where}: folder {folder!r} is not a repo-relative path (letters, digits . _ - and /, at most 72 characters)")
        elif any(s.name == name for s in out):
            problems.append(f"{where}: the name {name!r} is declared twice")
        elif len(out) >= MAX_SERVICES:
            problems.append(f"{where}: more than {MAX_SERVICES} services")
        else:
            out.append(Service(name, folder, "declared", "declared in segments.toml"))
    return out, problems, bool(entries)


def _plain_dir(path: Path) -> bool:
    try:
        return path.is_dir() and not path.is_symlink()
    except OSError:
        return False


def _has_manifest(folder: Path) -> str:
    try:
        for entry in os.scandir(folder):
            if entry.name in MANIFESTS and entry.is_file(follow_symlinks=False):
                return entry.name
    except OSError:
        pass
    return ""


def _code_files(folder: Path, limit: int = MIN_CODE_FILES) -> int:
    """Code files at any depth under *folder*, counted up to *limit* (never past it), skipping hidden and vendored folders and
    symlinks, looking at most :data:`MAX_VISIT` entries."""
    count = visited = 0
    stack = [folder]
    while stack:
        try:
            entries = sorted(os.scandir(stack.pop()), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            visited += 1
            if visited > MAX_VISIT:
                return count
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name not in SKIP_DIRS and not entry.name.startswith("."):
                        stack.append(Path(entry.path))
                elif os.path.splitext(entry.name)[1] in CODE_EXT:
                    count += 1
                    if count >= limit:
                        return count
            except OSError:
                continue
    return count


def _slug(folder_name: str) -> str | None:
    name = folder_name.strip().lower()
    return name if db._SERVICE_RE.fullmatch(name) else None


def derive(checkout: Path) -> list[Service]:
    """The services of *checkout* by the rules of the module text, in folder order."""
    out: list[Service] = []

    def add(name: str | None, folder: str, why: str) -> None:
        if name and not any(s.name == name or s.folder == folder for s in out) and len(out) < MAX_SERVICES \
                and db._FOLDER_RE.fullmatch(folder) and len(db.FOLDER_PREFIX + folder) <= 80:
            out.append(Service(name, folder, "derived", why))

    try:
        tops = sorted(e.name for e in os.scandir(checkout))
    except OSError:
        return out
    for top in tops:
        path = checkout / top
        if top.startswith(".") or top in NOT_SERVICES or not _plain_dir(path):
            continue
        manifest = _has_manifest(path)
        if manifest:
            add(_slug(top), top, manifest)
            continue
        try:
            kids = sorted(e.name for e in os.scandir(path))
        except OSError:
            kids = []
        children = [k for k in kids if not k.startswith(".") and k not in NOT_SERVICES and _plain_dir(path / k)
                    and _has_manifest(path / k)]
        if children:
            for k in children:
                add(_slug(k), f"{top}/{k}", f"{_has_manifest(path / k)} in a {top}/ container")
            continue
        n = _code_files(path)
        if n >= MIN_CODE_FILES:
            add(_slug(top), top, f"{MIN_CODE_FILES}+ code files")
    return out


def markers(checkout: Path) -> list[Service]:
    """The folders below the root that hold the policy's service file, at most :data:`MARKER_DEPTH` deep: a service by the
    operator's own marker, named by its folder."""
    out: list[Service] = []
    root_depth = len(checkout.parts)
    for dirpath, dirs, files in os.walk(checkout):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith(".") and not Path(dirpath, d).is_symlink())
        depth = len(Path(dirpath).parts) - root_depth
        if depth > MARKER_DEPTH:
            dirs[:] = []
        if SERVICE_FILE in files and depth >= 1 and not (Path(dirpath) / SERVICE_FILE).is_symlink():
            rel = Path(dirpath).relative_to(checkout).as_posix()
            name = _slug(Path(dirpath).name)
            if name and not any(s.name == name for s in out) and db._FOLDER_RE.fullmatch(rel) and len(out) < MAX_SERVICES:
                out.append(Service(name, rel, "marker", f"holds {SERVICE_FILE}"))
    return out


def service_map(checkout, wiki=None) -> ServiceMap:
    """The service map of a checkout: its declaration when it has one, else what the checkout shows. Never raises."""
    if checkout is None:
        return ServiceMap()
    root = Path(checkout)
    try:
        wiki = Path(wiki) if wiki is not None else _wiki_of(root)
        declared, problems, any_declared = _declared(wiki)
        if any_declared:
            return ServiceMap(declared, "declared", problems)
        found = derive(root)
        for m in markers(root):
            if not any(s.name == m.name or s.folder == m.folder for s in found) and len(found) < MAX_SERVICES:
                found.append(m)
        return ServiceMap(found, "derived" if found else "none", problems)
    except Exception as exc:  # noqa: BLE001 - a hook asks; an unreadable checkout has no services
        return ServiceMap(problems=[f"the services could not be read ({type(exc).__name__})"])


def run_services(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="shapa services", description="The service folders of this repo: declared in the repo's "
                                "segments.toml ([[service]] name, folder) or derived from the checkout.")
    p.add_argument("--cwd", default=None)
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    root = next((wr for wr in config.wiki_roots(args.cwd) if wr.kind == "repo"), None)
    checkout = Path(root.path).parent if root is not None else None
    smap = service_map(checkout, root.path if root is not None else None)
    if args.json:
        print(json.dumps(smap.as_dict(), indent=2))
        return 0
    if checkout is None:
        print("not inside a repo with a wiki")
        return 0
    print(f"{smap.source}: {len(smap.services)} service{'s' if len(smap.services) != 1 else ''}")
    for s in smap.services:
        print(f"  {s.name:<20} {s.folder:<30} {s.source} ({s.why})")
    for problem in smap.problems:
        print(f"  problem: {problem}")
    return 0


def main(argv: list[str] | None = None) -> None:
    sys.exit(run_services(list(sys.argv[1:] if argv is None else argv)))


if __name__ == "__main__":
    main()
