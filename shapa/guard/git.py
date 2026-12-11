"""Git and GitHub CLI rules: what a ``git`` or ``gh`` command line would do, read without running either.

``check`` is called by the shell analyzer for a ``git`` command and ``check_gh`` for a ``gh`` command. They report
``git.op`` facts (verb, kind, detail), ``shell.write`` facts for the places a verb writes outside the repository
(archive and patch output, clone and worktree targets, the global config), ``secret.walk`` for a bulk ``git add``
or ``git commit -a`` in a tree that holds a secret file, and ``secret.access`` for git pointed at the device
token. The rules that decide are in ``assets/policy/git.toml``; the verb and key lists are data there too.

Git is never run (see :mod:`shapa.guard.gitstate`): the current branch, the default branch and "has uncommitted
changes" come from the checkout's own files.
"""

from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path

from shapa.guard import gitstate
from shapa.guard.args import has_long, has_short, is_short, operands_of, option_values
from shapa.guard.facts import Fact
from shapa.policypacks import PackError
from shapa.guard.secrets import expand_braces

RUNNING_ENV = {"GIT_EXEC_PATH", "GIT_SSH_COMMAND", "GIT_SSH", "GIT_EXTERNAL_DIFF", "GIT_PAGER", "GIT_EDITOR",
               "GIT_ASKPASS", "GIT_PROXY_COMMAND", "GIT_TRACE2_EVENT", "GIT_SEQUENCE_EDITOR", "SSH_ASKPASS"}
UNKNOWN = object()   # the branch after a checkout whose target was built by expansion
BRANCH_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]*")
#: Verbs that can move or publish the default branch: with arguments from standard input (xargs, parallel) the refs
#: they act on cannot be read.
FED_VERBS = {"push", "send-pack", "merge", "pull", "rebase", "update-ref", "reset", "cherry-pick", "revert", "branch",
             "checkout", "switch", "commit", "am", "apply", "fast-import", "subtree", "filter-branch", "replace"}
GLOBAL_OPTIONS_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env",
                             "--attr-source", "--list-cmds"}
PATH_OPTIONS = ("add-file", "file", "output", "orderfile", "pathspec-from-file")
WRITE_OPTIONS = ("output", "output-directory", "export-marks", "export-pack-edges", "separate-git-dir", "prefix")
PUSH_VALUE_OPTIONS = {"--repo", "--receive-pack", "--exec", "--push-option", "--signed", "--force-with-lease",
                      "--force-if-includes", "--recurse-submodules"}  # only the first four take a separate value
PUSH_SEPARATE_VALUE = {"--repo", "--receive-pack", "--exec", "--push-option"}
MERGE_VALUE_OPTIONS = {"-m", "-F", "-s", "-X", "-S", "--message", "--file", "--strategy", "--strategy-option", "--into-name",
                       "--cleanup", "--gpg-sign"}
CLONE_VALUE_OPTIONS = {"-b", "--branch", "--depth", "-o", "--origin", "-c", "--config", "--reference", "--reference-if-able",
                       "--separate-git-dir", "--template", "-j", "--jobs", "--filter", "--shallow-since", "--shallow-exclude",
                       "-u", "--upload-pack", "--server-option", "--bundle-uri", "--ref-format"}
WORKTREE_VALUE_OPTIONS = {"-b", "-B", "--reason", "--orphan"}


def _dynamic(value) -> bool:
    return "$" in str(value) or "`" in str(value)


def _table(tables: dict) -> dict:
    table = tables.get("git")
    if not isinstance(table, dict):
        raise PackError("git table is missing from the policy packs")
    return table


def _operands(args, with_value=()) -> list:
    """Non-option words of a git verb's arguments; an option listed in ``with_value`` takes the next word."""
    result, index, done = [], 0, False
    while index < len(args):
        arg = args[index]
        index += 1
        if done or arg == "-" or not arg.startswith("-"):
            result.append(arg)
        elif arg == "--":
            done = True
        elif arg in with_value:
            index += 1
    return result


class Git:
    def __init__(self, scan):
        self.scan = scan
        self.table = _table(scan.budget.tables)
        self.defaults = {name.lower() for name in self.table["default_branches"]}
        self.exec_keys = tuple(key.lower() for key in self.table["exec_config"])
        self.branches: dict = {}   # gitdir -> the branch a checkout earlier in the command moved to

    # -- facts -------------------------------------------------------------------------------------------------

    def op(self, verb: str, kind: str, detail: str) -> None:
        self.scan.facts.append(Fact("git.op", {"verb": verb, "kind": kind, "detail": detail}))

    # -- the command line --------------------------------------------------------------------------------------

    def check(self, args: list, cwd, fed: bool = False) -> None:
        scan = self.scan
        args = list(args)
        assigned = scan.assigned
        git_dir = (assigned.get("GIT_DIR") or [None])[-1]
        work_tree = (assigned.get("GIT_WORK_TREE") or [None])[-1]
        for variable in assigned:
            if variable in RUNNING_ENV or variable.startswith("GIT_CONFIG"):
                self.op("git", "exec_config", f"{variable} is set for this command and changes what git runs")
        while args and args[0].startswith("-"):
            flag = args.pop(0)
            option, equals, value = flag.partition("=")
            if option in GLOBAL_OPTIONS_WITH_VALUE and not equals and args:
                value = args.pop(0)
            if option == "-C":
                cwd = scan.chdir(value, cwd) if cwd is not None else None
            elif option == "-c":
                self.config_assignment(value)
            elif option == "--git-dir":
                git_dir = value
            elif option == "--work-tree":
                work_tree = value
            elif option == "--exec-path" and value:
                self.op("git", "exec_config", "--exec-path points git at a directory of programs it will run")
            elif option == "--config-env":
                self.config_assignment(value.partition("=")[0] + "=x")
        if not args:
            return
        verb, flags = args[0], args[1:]
        if _dynamic(verb):
            return self.op(verb[:40], "dynamic", "the git verb is built by shell expansion")
        if fed and verb in FED_VERBS:
            return self.op(verb, "unknown_ref", "xargs or parallel adds arguments from its input, so the refs git acts on are not known")
        if "--help" in flags:
            return  # git prints its manual page and does nothing else
        if cwd is None:
            return self.op(verb, "dynamic", "the working directory is not known here")
        if git_dir is not None and _dynamic(git_dir) or work_tree is not None and _dynamic(work_tree):
            return self.op(verb, "dynamic", "the repository location is built by shell expansion")
        git_dirs = []
        if git_dir:
            git_dirs.append(self.resolve(git_dir, cwd))
        if work_tree:
            cwd = self.resolve(work_tree, cwd)
        self.token_directory(verb, flags, cwd)
        self.path_options(verb, flags, cwd)
        if verb in self.table["mutating"] and not self.read_only(verb, flags):
            scan.write(str(cwd), cwd, f"git {verb} (the checkout)", create=False)
            for directory in git_dirs:
                scan.write(str(directory), cwd, f"git {verb} (the checkout)", create=False)
        if self.is_alias(verb, cwd, git_dir, work_tree):
            return self.op(verb, "alias", f"'{verb}' is an alias in a git configuration file, and an alias can stand for any command")
        getattr(self, "verb_" + verb.replace("-", "_"), self.verb_other)(verb, flags, cwd, git_dir, work_tree)
        self.writes(verb, flags, cwd)
        scan.repo_write(f"git {verb} {_operands(flags)[0]}" if verb == "stash" and _operands(flags) else f"git {verb}", flags)
        if verb in ("checkout", "switch"):
            self.follow_checkout(verb, flags, cwd, git_dir, work_tree)

    def is_alias(self, verb: str, cwd, git_dir, work_tree) -> bool:
        """``verb`` is a key of an ``[alias]`` section of the checkout's, the user's or the system's configuration.
        A built-in verb is never an alias (git ignores one that shadows it)."""
        if verb in self.table["verbs"]:
            return False
        checkout = self.checkout_of(cwd, git_dir, work_tree)
        files = [Path(self.global_config()), Path.home() / ".gitconfig", Path("/etc/gitconfig")]
        if checkout is not None:
            files += [checkout.common / "config", checkout.gitdir / "config.worktree", checkout.gitdir / "config"]
        for path in files:
            text = gitstate._read(path, 1 << 18) or ""
            section = ""
            for line in text.split("\n"):
                line = line.strip()
                if line.startswith("["):
                    section = line.strip("[] \t").lower()
                elif section == "alias" and line.partition("=")[0].strip().lower() == verb.lower():
                    return True
        return False

    @staticmethod
    def read_only(verb: str, flags: list) -> bool:
        """The listing forms of a verb that is otherwise a change: ``git branch -a``, ``git worktree list``,
        ``git stash list``."""
        if verb == "branch":
            listing = {"--list", "--show-current", "--contains", "--no-contains", "--merged", "--no-merged"}
            return not flags or any(f in listing for f in flags) or all(
                f in {"-a", "-r", "-v", "-vv", "--all", "--remotes", "--verbose"} for f in flags)
        if verb == "clean":
            return has_long(flags, "dry-run", 3) or has_short(flags, "n", "e")
        return (verb == "worktree" and flags[:1] == ["list"]) or (verb == "stash" and flags[:1] in (["list"], ["show"]))

    def resolve(self, value: str, cwd) -> Path:
        text = os.path.expanduser(value)
        return (Path(text) if os.path.isabs(text) else Path(cwd) / text).resolve()

    def checkout_of(self, cwd, git_dir, work_tree):
        return gitstate.find(cwd, git_dir and str(self.resolve(git_dir, cwd)), work_tree and str(self.resolve(work_tree, cwd)))

    def branch_of(self, checkout):
        if checkout is None:
            return None
        remembered = self.branches.get(checkout.gitdir, "")
        return remembered if remembered != "" else gitstate.current_branch(checkout)

    def is_default(self, name, checkout) -> bool:
        if not isinstance(name, str):
            return False
        name = name[len("refs/heads/"):] if name.startswith("refs/heads/") else name
        names = self.defaults | ({n.lower() for n in gitstate.remote_defaults(checkout)} if checkout else set())
        return name.lower() in names

    # -- configuration that runs programs ----------------------------------------------------------------------

    def runs_program(self, key: str) -> bool:
        key = key.strip().lower()
        return any(fnmatch.fnmatchcase(key, pattern) for pattern in self.exec_keys)

    def config_assignment(self, assignment: str) -> None:
        key = assignment.partition("=")[0]
        if _dynamic(key):
            self.op("git", "dynamic", "a configuration key built by shell expansion")
        elif self.runs_program(key):
            self.op("git", "exec_config", f"-c {key} makes git run a program of the command's choosing")
        elif self.sends_branches(key):
            self.op("git", "default_branch", f"-c {key} changes which branches a push sends")

    def sends_branches(self, key: str) -> bool:
        key = key.strip().lower()
        return any(fnmatch.fnmatchcase(key, pattern) for pattern in self.table["push_config"])

    def verb_config(self, verb, flags, cwd, git_dir, work_tree) -> None:
        scan = self.scan
        values = "fF"
        reading = has_long(flags, "get") or has_long(flags, "get-all") or has_long(flags, "get-regexp", 6) \
            or has_long(flags, "list") or has_short(flags, "l", values) or has_long(flags, "get-urlmatch", 6) \
            or has_long(flags, "show-origin", 6) or has_long(flags, "get-color", 6)
        positional = _operands(flags, {"-f", "--file", "--blob", "--type", "-t", "--default", "--comment"})
        writing = not reading and (len(positional) >= 2 or any(
            has_long(flags, name) for name in ("add", "replace-all", "unset", "unset-all", "rename-section", "remove-section",
                                               "edit")) or has_short(flags, "e", values))
        if not writing:
            return
        for key in positional[:1]:
            if _dynamic(key):
                self.op(verb, "dynamic", "a configuration key built by shell expansion")
            elif self.runs_program(key):
                self.op(verb, "exec_config", f"{key} makes git run a program when it is set")
            elif self.sends_branches(key):
                self.op(verb, "default_branch", f"{key} changes which branches a push sends")
        if has_long(flags, "global") or has_long(flags, "system"):
            target = "/etc/gitconfig" if has_long(flags, "system") else self.global_config()
            scan.write(target, cwd, "git config", create=True)
        for target in option_values(flags, "f", ("file",), "f"):
            scan.write(target, cwd, "git config --file", create=True)

    @staticmethod
    def global_config() -> str:
        home = os.path.expanduser("~")
        return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"), "git", "config") \
            if not os.path.exists(os.path.join(home, ".gitconfig")) else os.path.join(home, ".gitconfig")

    # -- secrets -----------------------------------------------------------------------------------------------

    def token_directory(self, verb: str, flags: list, cwd) -> None:
        """git reads what it is pointed at (``git grep --no-index``, ``git diff --no-index``), so standing in or
        searching from shapa's token directory, or from a directory above it, can print the device token."""
        sec = self.scan.sec
        here = Path(cwd).resolve()
        inside = any(d == here or d in here.parents for d in sec.token_dirs)
        no_index = any(f in ("--no-index", "--untracked", "--no-exclude-standard") for f in flags)
        if inside or (no_index and sec.is_secret_dir_reference(here)):
            self.scan.facts.append(Fact("secret.access", {
                "via": f"git {verb}", "arg": str(here)[:120],
                "why": "git here could read the device token or another secret file"}))
        if no_index:
            for word in _operands(flags):
                self.scan.path_secrets(word, cwd, f"git {verb}", directories=True)

    def path_options(self, verb: str, flags: list, cwd) -> None:
        """The paths and pathspecs of a verb that reads or stages files are checked for secret files by name and
        by where they point (``HEAD:.env`` included), and an option whose value is a file git opens is refused
        when a ``$`` there cannot be resolved."""
        if verb not in self.table["path_verbs"]:
            return
        scan = self.scan
        for word in flags:
            if word == "--":
                continue
            if not word.startswith("-"):
                scan.secret(word, cwd, f"git {verb}")
            elif word.startswith("--") and "=" in word:
                scan.secret(word.partition("=")[2], cwd, f"git {verb}")
            elif not word.startswith("--") and len(word) > 2 and word[1] in "fFO":
                scan.secret(word[2:], cwd, f"git {verb}", forbid_dynamic=True)
        for value in option_values(flags, "fFO", PATH_OPTIONS, "fFO"):
            scan.secret(value, cwd, f"git {verb}", forbid_dynamic=True)

    def bulk(self, verb: str, targets: list, cwd) -> None:
        for target in targets:
            found, unknown = self.scan.walk.tree(target)
            self.scan.walk.report(f"git {verb}", target, found, unknown)

    # -- the verbs ---------------------------------------------------------------------------------------------

    def verb_grep(self, verb, flags, cwd, git_dir, work_tree) -> None:
        """``git grep`` reads tracked files; ``--untracked`` and ``--no-index`` make it read whatever is on disk."""
        if any(f in ("--untracked", "--no-index", "--no-exclude-standard") for f in flags):
            after = flags[flags.index("--") + 1:] if "--" in flags else []
            targets = [self.resolve(p, cwd) for p in after if not _dynamic(p)] or [Path(cwd)]
            self.bulk(verb, targets, cwd)

    def verb_diff(self, verb, flags, cwd, git_dir, work_tree) -> None:
        """``git diff --no-index A B`` reads two paths of any kind."""
        if "--no-index" in flags:
            self.bulk(verb, [self.resolve(p, cwd) for p in _operands(flags) if not _dynamic(p)], cwd)

    def verb_other(self, verb, flags, cwd, git_dir, work_tree) -> None:
        if verb in self.table["merge_like"]:
            self.merge_like(verb, flags, cwd, git_dir, work_tree)

    def merge_like(self, verb, flags, cwd, git_dir, work_tree) -> None:
        resume = tuple(self.table["resume_flags"])
        if any(f in resume for f in flags):
            return
        checkout = self.checkout_of(cwd, git_dir, work_tree)
        if checkout is None:
            return
        state = gitstate.dirty(checkout, self.scan.budget)
        if state != "clean":
            what = "has uncommitted changes to tracked files" if state == "dirty" else "cannot be checked for uncommitted changes"
            self.op(verb, "dirty_tree", f"the checkout {what}")
        self.merge_target(verb, flags, checkout)

    def merge_target(self, verb, flags, checkout) -> None:
        branch = self.branch_of(checkout)
        if branch is UNKNOWN:
            return self.op(verb, "unknown_ref", "the current branch is not known after a checkout built by shell expansion")
        if not self.is_default(branch, checkout):
            return
        if verb != "pull":  # merge, rebase, cherry-pick, revert and am all move the branch they run on
            if not has_long(flags, "abort") and not has_long(flags, "quit") and not has_long(flags, "continue"):
                self.op(verb, "default_branch", f"{verb} on the default branch ({branch}) moves it")
            return
        operands = _operands(flags, MERGE_VALUE_OPTIONS | {"--upload-pack", "--depth", "--deepen", "-o", "--recurse-submodules",
                                                            "--negotiation-tip", "--shallow-since", "--shallow-exclude"})
        for refspec in operands[1:]:
            if _dynamic(refspec):
                return self.op(verb, "unknown_ref", "a pulled branch built by shell expansion")
            source = refspec.lstrip("+").partition(":")[0]
            if not self.is_default(source, checkout):
                return self.op(verb, "default_branch", f"a pull of {source} into the default branch ({branch})")
        if operands[:1] in (["."],):
            self.op(verb, "default_branch", f"a pull from this repository into the default branch ({branch})")

    def verb_merge(self, verb, flags, cwd, git_dir, work_tree) -> None:
        self.merge_like(verb, flags, cwd, git_dir, work_tree)

    def verb_pull(self, verb, flags, cwd, git_dir, work_tree) -> None:
        self.merge_like(verb, flags, cwd, git_dir, work_tree)

    def verb_reset(self, verb, flags, cwd, git_dir, work_tree) -> None:
        if has_long(flags, "hard", 2):
            self.op(verb, "discard", "git reset --hard throws away every uncommitted change")
        checkout = self.checkout_of(cwd, git_dir, work_tree)
        # HEAD, HEAD~2, @^: undoing one's own last commits stays on the branch's own line
        targets = [o for o in _operands(flags, {"--pathspec-from-file"}) if not re.fullmatch(r"(HEAD|@)([~^]\d*)*", o)]
        if checkout is not None and targets and "--" not in flags and any(has_long(flags, w, 3) for w in ("soft", "mixed", "hard", "merge", "keep")):
            branch = self.branch_of(checkout)
            if branch is UNKNOWN or self.is_default(branch, checkout):
                self.op(verb, "default_branch", "git reset to another commit moves the default branch")

    def verb_subtree(self, verb, flags, cwd, git_dir, work_tree) -> None:
        if flags[:1] == ["push"]:
            checkout = self.checkout_of(cwd, git_dir, work_tree)
            operands = _operands(flags[1:], {"--prefix", "-P", "-m", "--message", "--onto"})
            if len(operands) < 2 or any(_dynamic(o) for o in operands):
                return self.op(verb, "unknown_ref", "git subtree push without an explicit remote and branch")
            self.push_refspec(verb, operands[1], self.branch_of(checkout), checkout, False)
        elif flags[:1] in (["merge"], ["pull"]):
            self.merge_like(verb, flags[1:], cwd, git_dir, work_tree)

    def verb_filter_branch(self, verb, flags, cwd, git_dir, work_tree) -> None:
        self.op(verb, "discard", "git filter-branch rewrites the history of the branches it is given, the default branch included")

    def verb_clean(self, verb, flags, cwd, git_dir, work_tree) -> None:
        if not (has_long(flags, "dry-run", 3) or has_short(flags, "n", "e")):
            self.op(verb, "discard", "git clean deletes untracked files; inspect with --dry-run first")

    def verb_checkout(self, verb, flags, cwd, git_dir, work_tree) -> None:
        self.discard_paths(verb, flags, cwd)

    verb_switch = verb_checkout

    def verb_restore(self, verb, flags, cwd, git_dir, work_tree) -> None:
        staged_only = (has_long(flags, "staged") or has_short(flags, "S")) and not (has_long(flags, "worktree") or has_short(flags, "W"))
        if not staged_only:
            self.discard_paths(verb, flags, cwd)

    def discard_paths(self, verb, flags, cwd) -> None:
        if has_long(flags, "force") or has_long(flags, "discard-changes", 3) or (verb != "restore" and has_short(flags, "f", "bBc")):
            self.op(verb, "discard", f"git {verb} --force throws away uncommitted changes")
        for word in _operands(flags, {"-b", "-B", "-c", "-C", "--source", "-s", "--orphan", "--pathspec-from-file", "--conflict"}):
            if word in (".", "./", ":/", ":", "*", "./*", ":(top)", ":(top).", ":/.") or re.fullmatch(r"\.{1}/?", word):
                self.op(verb, "discard", f"git {verb} {word} throws away every uncommitted change in the tree")
                return

    def verb_branch(self, verb, flags, cwd, git_dir, work_tree) -> None:
        values = "u"
        if has_short(flags, "D", values) or ((has_short(flags, "d", values) or has_long(flags, "delete", 3))
                                             and (has_short(flags, "f", values) or has_long(flags, "force", 3))):
            self.op(verb, "discard", "force-deleting a branch loses its unmerged commits")
        checkout = self.checkout_of(cwd, git_dir, work_tree)
        operands = _operands(flags, {"-u", "--set-upstream-to", "--track", "-t"})
        renaming = has_short(flags, "mM", values) or has_long(flags, "move", 3)
        forcing = has_short(flags, "f", values) or has_long(flags, "force", 3) or has_short(flags, "M", values)
        if forcing or renaming:
            for name in (operands[:2] if renaming else operands[:1]):
                if self.is_default(name, checkout):
                    self.op(verb, "default_branch", f"{name} is the default branch")

    def verb_update_ref(self, verb, flags, cwd, git_dir, work_tree) -> None:
        checkout = self.checkout_of(cwd, git_dir, work_tree)
        for word in _operands(flags, {"-m", "--create-reflog"})[:1]:
            if self.is_default(word, checkout):
                self.op(verb, "default_branch", f"{word} is the default branch")

    def verb_credential(self, verb, flags, cwd, git_dir, work_tree) -> None:
        if flags[:1] in (["fill"], ["get"]):
            self.op(verb, "credential", "git credential fill prints a stored password or token")

    def verb_add(self, verb, flags, cwd, git_dir, work_tree) -> None:
        paths = _operands(flags, {"--pathspec-from-file", "--chmod"})
        bulk = has_short(flags, "Au", "") or has_long(flags, "all") or has_long(flags, "update") or not paths \
            or any(p in (".", ":/", "*") for p in paths)
        if bulk:
            self.bulk(verb, [self.resolve(p, cwd) for p in paths if p not in (".", ":/", "*")] or [Path(cwd)], cwd)

    def verb_commit(self, verb, flags, cwd, git_dir, work_tree) -> None:
        if has_short(flags, "a", "mFcCtu") or has_long(flags, "all"):
            self.bulk(verb, [Path(cwd)], cwd)

    def verb_stash(self, verb, flags, cwd, git_dir, work_tree) -> None:
        return

    # -- pushing -----------------------------------------------------------------------------------------------

    def verb_push(self, verb, flags, cwd, git_dir, work_tree) -> None:
        if has_short(flags, "f", "o") or any(f == "--force" or f.startswith(("--force-with-lease", "--force-if-includes"))
                                             or f == "--mirror" for f in flags) or has_long(flags, "force", 3):
            self.op(verb, "force_push", "a forced push rewrites a remote branch")
        if self.scan.indirect_defs:
            return self.op(verb, "unknown_ref", "a function, alias, eval or source in this command line could change what the push sends")
        if any(_dynamic(f) for f in flags):
            return self.op(verb, "unknown_ref", "an argument of the push is built by shell expansion")
        if any(f.startswith(("--receive-pack", "--exec")) for f in flags):
            self.op(verb, "exec_config", "--receive-pack makes git run a program of the command's choosing")
        checkout = self.checkout_of(cwd, git_dir, work_tree)
        branch = self.branch_of(checkout)
        if branch is UNKNOWN:
            return self.op(verb, "unknown_ref", "the current branch is not known after a checkout built by shell expansion")
        if has_long(flags, "all", 3) or has_long(flags, "mirror", 3) or has_long(flags, "branches", 3):
            return self.op(verb, "default_branch", "a push of every branch includes the default branch")
        operands, index, deleting = [], 0, has_long(flags, "delete", 3) or has_short(flags, "d", "o")
        while index < len(flags):
            arg = flags[index]
            index += 1
            if arg == "--":
                operands.extend(flags[index:])
                break
            if arg.startswith("--"):
                if arg in PUSH_SEPARATE_VALUE:
                    index += 1
            elif is_short(arg):
                if arg.endswith("o") and arg[1:].isalpha():
                    index += 1
            else:
                operands.append(arg)
        refspecs = operands[1:]
        if not refspecs:
            if has_long(flags, "tags", 3):
                return  # only tags are sent
            if self.is_default(branch, checkout) and not deleting:
                self.op(verb, "default_branch", f"a push of the current branch, the default branch ({branch})")
            return
        for refspec in refspecs:
            if _dynamic(refspec):
                return self.op(verb, "unknown_ref", "a pushed branch built by shell expansion")
            variants = expand_braces(refspec) if "{" in refspec else [refspec]
            for variant in variants:
                if self.push_refspec(verb, variant, branch, checkout, deleting):
                    return

    def push_refspec(self, verb, refspec, branch, checkout, deleting) -> bool:
        """One refspec. A push is allowed only when it names an explicit branch (or tag) that is not the default: a
        name that is not one (``@``, ``HEAD~1``, ``@{u}``, braces, a pattern) cannot be shown to miss the default
        branch. True when a refusal was recorded."""
        forced = refspec.startswith("+")
        spec = refspec.lstrip("+")
        source, colon, destination = spec.partition(":")
        if forced:
            self.op(verb, "force_push", "a +refspec forces the push")
        target = destination if colon else source
        if deleting and not colon:
            target = source
        if not target and colon:  # ``:name`` is a deletion handled below, ``name:`` is the same name
            target = source
        if target in ("HEAD", "@"):
            target = branch if isinstance(branch, str) else ""
        if "*" in target or "?" in target or "[" in target:
            self.op(verb, "default_branch", "a pattern refspec can include the default branch")
            return True
        if self.is_default(target, checkout) or (colon and not source and self.is_default(destination, checkout)):
            self.op(verb, "default_branch", f"a push to the default branch ({target})")
            return True
        name = target[len("refs/heads/"):] if target.startswith("refs/heads/") else target
        if not BRANCH_NAME_RE.fullmatch(name):
            self.op(verb, "unknown_ref", f"the pushed name {target[:40]!r} is not an explicit branch name")
            return True
        return False

    verb_send_pack = verb_push

    # -- writes ------------------------------------------------------------------------------------------------

    def apply_targets(self, flags: list, cwd) -> None:
        """``git apply FILE...``: the files the diffs name are written, so each is checked as a write target. A diff read
        from standard input, or one this check cannot read, is refused."""
        from shapa.guard.files import diff_paths
        scan, strip, skip, operands, prefix = self.scan, 1, False, [], ""
        for arg in flags:
            if skip:
                skip = False
                prefix = arg if skip_key == "--directory" else prefix
            elif arg in ("--directory", "--exclude", "--include", "--whitespace", "-C", "-p"):
                skip, skip_key = True, arg
                if arg == "-p":
                    skip = True
            elif arg.startswith("-p") and arg[2:].isdigit():
                strip = int(arg[2:])
            elif arg.startswith("--directory="):
                prefix = arg.partition("=")[2]
            elif not arg.startswith("-") or arg == "-":
                operands.append(arg)
        if not operands or "-" in operands:
            return self.op("apply", "dynamic", "the diff comes from standard input, so the files it changes cannot be read")
        for operand in operands:
            if _dynamic(operand) or cwd is None:
                return self.op("apply", "dynamic", "the diff file is named by shell expansion")
            path = Path(os.path.expanduser(operand))
            full = path if path.is_absolute() else Path(cwd) / path
            try:
                with open(full, encoding="utf-8", errors="replace") as handle:
                    text = handle.read(1024 * 1024)
            except FileNotFoundError:
                if scan.written_here(str(full)):
                    return self.op("apply", "dynamic", "the diff is written in this command line, so it cannot be read here")
                continue  # git apply fails on a file that is not there and changes nothing
            except OSError:
                return self.op("apply", "dynamic", "the diff file cannot be read here")
            for name in diff_paths(text, strip):
                scan.write(os.path.join(prefix, name) if prefix else name, cwd, "git apply (a file the diff names)", create=True)

    def writes(self, verb: str, flags: list, cwd) -> None:
        scan = self.scan
        values = "o" if verb in ("archive", "format-patch") else ""
        if verb in ("archive", "diff", "log", "show", "format-patch", "fast-export", "checkout-index", "fast-import",
                    "init", "clone"):
            for target in option_values(flags, values, WRITE_OPTIONS, values or "o"):
                scan.write(target, cwd, f"git {verb}", create=True)
        if verb == "apply":
            for directory in option_values(flags, "", ("directory",), ""):
                scan.write(directory, cwd, "git apply --directory", create=True)
            self.apply_targets(flags, cwd)
        if verb == "am" and not any(f in ("--continue", "-r", "--resolved", "--skip", "--abort", "--quit", "--show-current-patch")
                                    for f in flags):
            self.apply_targets(flags, cwd)
        if verb == "bundle" and flags[:1] == ["create"] and len(flags) > 1:
            scan.write(flags[1], cwd, "git bundle create", create=True)
        if verb == "clone":
            positional = _operands(flags, CLONE_VALUE_OPTIONS)
            if len(positional) >= 2:
                scan.write(positional[1], cwd, "git clone", create=True)
        if verb == "init":
            positional = _operands(flags, {"--separate-git-dir", "--template", "-b", "--initial-branch", "--shared", "--object-format"})
            if positional:
                scan.write(positional[0], cwd, "git init", create=True)
        if verb in ("checkout", "restore"):
            if verb == "checkout" and "--" in flags:
                pathspecs = flags[flags.index("--") + 1:]
            elif verb == "restore" and not (has_long(flags, "staged") and not has_long(flags, "worktree")):
                pathspecs = _operands(flags, {"-s", "--source", "-p", "--patch"})
            else:
                pathspecs = []
            for target in pathspecs:
                scan.write(target, cwd, f"git {verb}", create=False)
        if verb == "rm" and not has_long(flags, "cached") and not has_long(flags, "dry-run", 3) and not has_short(flags, "n"):
            recursive = has_short(flags, "r", "") or has_long(flags, "recursive")
            for target in _operands(flags):
                scan.write(target, cwd, "git rm", create=False, recursive=recursive, removal=True)
        if verb == "mv":
            for target in _operands(flags, {"-k"}):
                scan.write(target, cwd, "git mv", create=True)
        if verb == "worktree" and flags and flags[0] in ("add", "move", "remove"):
            positional = _operands(flags[1:], WORKTREE_VALUE_OPTIONS)
            targets = positional[:2 if flags[0] == "move" else 1]
            for index, target in enumerate(targets):
                scan.write(target, cwd, f"git worktree {flags[0]}", create=flags[0] == "add" or (flags[0] == "move" and index == 1))
        if verb == "submodule" and flags[:1] == ["add"]:
            positional = _operands(flags[1:], {"-b", "--branch", "--name", "--reference", "--depth"})
            if len(positional) >= 2:
                scan.write(positional[1], cwd, "git submodule add", create=True)

    def branch_exists(self, checkout, name: str) -> bool:
        if (checkout.common / "refs" / "heads" / name).is_file():
            return True
        packed = gitstate._read(checkout.common / "packed-refs", 1 << 20) or ""
        return any(line.endswith(f" refs/heads/{name}") for line in packed.split("\n"))

    def follow_checkout(self, verb, flags, cwd, git_dir, work_tree) -> None:
        """What a ``checkout`` or ``switch`` leaves HEAD on, so a ``git merge`` or ``git push`` later in the same
        command line is judged on that branch."""
        checkout = self.checkout_of(cwd, git_dir, work_tree)
        if checkout is None or "--" in flags:
            return
        name = None
        for index, arg in enumerate(flags):
            if arg in ("-b", "-B", "-c", "-C", "--orphan", "--create", "--force-create") and index + 1 < len(flags):
                name = flags[index + 1]
                break
            if arg[:2] in ("-b", "-B", "-c", "-C") and len(arg) > 2 and not arg.startswith("--"):
                name = arg[2:]
                break
        if name is None:
            positional = _operands(flags, {"--source", "-s", "--conflict", "--pathspec-from-file"})
            if len(positional) != 1 or positional[0] == ".":
                return
            name = positional[0]
            if name == "-":                      # the branch before this one
                self.branches[checkout.gitdir] = UNKNOWN
                return
            if not self.branch_exists(checkout, name) and (Path(cwd) / name).exists():
                return                           # a file is restored, HEAD stays
        self.branches[checkout.gitdir] = UNKNOWN if _dynamic(name) else name


# -- gh --------------------------------------------------------------------------------------------------------

GH_VALUE_OPTIONS = {"-R", "--repo", "-X", "--method", "-H", "--header", "-f", "--raw-field", "-F", "--field", "--jq", "-q",
                    "-t", "--template", "--hostname", "--input", "--cache", "-b", "--body", "-t", "--title", "-B", "--base"}
MERGE_API_RE = re.compile(r"/pulls?/[^/\s]+/merge\b|/merges?\b|mergePullRequest|enablePullRequestAutoMerge|mergeBranch|"
                          r"updateRef\b|createRef\b|deleteRef\b|createCommitOnBranch|updateBranchProtectionRule|"
                          r"createBranchProtectionRule|deleteBranchProtectionRule|updateRepositoryRuleset", re.I)
#: A write to these paths of the GitHub REST API moves a branch, a tag, the branch's protection or its files.
REF_API_RE = re.compile(r"/git/(refs|commits|trees|tags)\b|/branches/[^/\s]+/(protection|rename)\b|/rulesets?\b|/contents/|"
                        r"/merge-upstream\b|/pulls?/[^/\s]+/(merge|update-branch)\b|/repos/[^/\s]+/[^/\s]+/(hooks|keys|actions/secrets)\b",
                        re.I)


def _method_of(args, options) -> str:
    """The HTTP method an option names (``-X PUT``, ``--method=PUT``, ``-XPUT``), upper case, or ''."""
    for index, arg in enumerate(args):
        for option in options:
            if arg == option and index + 1 < len(args):
                return args[index + 1].upper()
            if arg.startswith(option + "="):
                return arg.partition("=")[2].upper()
            if len(option) == 2 and arg.startswith(option) and len(arg) > 2 and not arg.startswith("--"):
                return arg[2:].upper()
    return ""


def github_write(git: "Git", endpoint: str, method: str) -> None:
    if REF_API_RE.search(endpoint) or MERGE_API_RE.search(endpoint):
        git.op("gh", "merge_pr", f"a {method} to {endpoint[:60]} moves a branch or tag, its protection, its files or merges a pull request")


GITHUB_HTTP_TOOLS = {"curl", "wget", "http", "https", "xh", "httpie"}


def check_github_http(git: "Git", name: str, args: list) -> None:
    """A raw HTTP call to api.github.com: the writes ``gh api`` is refused for are refused here too."""
    urls = [a for a in args if "api.github.com" in a.lower()]
    if not urls:
        return
    method = _method_of(args, ("-X", "--request", "--method"))
    sends = any(a in ("-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "-F", "--form", "-T", "--upload-file", "--json")
                or a.startswith(("--data", "--form", "--json", "-d")) for a in args)
    if name in ("http", "https", "xh", "httpie") and not method:
        first = next((a for a in args if a.upper() in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD")), "")
        method = first.upper()
    if method in ("GET", "HEAD") or (not method and not sends and name in ("curl", "wget")):
        return
    for url in urls:
        github_write(git, url.split("api.github.com", 1)[1], method or "POST")


def check_gh(git: Git, args: list) -> None:
    """``gh pr merge`` and the API routes that merge, and the aliases that could hide them."""
    words = _operands(args, GH_VALUE_OPTIONS)
    path = words[:2]
    if words[:1] == ["pr"] and len(words) > 1 and "merge".startswith(words[1]):
        git.op("gh", "merge_pr", "gh pr merge merges a pull request into its base branch")
    elif path == ["pr", "merge"]:
        git.op("gh", "merge_pr", "gh pr merge merges a pull request into its base branch")
    elif words[:1] == ["alias"] and words[1:2] in (["set"], ["import"]):
        git.op("gh", "alias", "a gh alias can stand for any command, `pr merge` included")
    elif words[:1] == ["api"]:
        if "--input" in args or any(a.startswith(("query=@", "--input=")) for a in args):
            git.op("gh", "dynamic", "the request body is read from a file, so what it does cannot be seen here")
        for arg in args:
            if MERGE_API_RE.search(arg):
                git.op("gh", "merge_pr", "this API call merges a pull request or a branch")
                break
        method = _method_of(args, ("-X", "--method"))
        fields = any(a in ("-f", "-F", "--field", "--raw-field", "--input") or a.startswith(("--field=", "--raw-field="))
                     or re.fullmatch(r"-[fF]\S+", a) for a in args[1:])
        if method not in ("GET", "HEAD") and (method or fields):
            for arg in words[1:2]:
                github_write(git, arg, method or "POST")
    elif words[:2] == ["repo", "edit"] and any(a.startswith("--default-branch") for a in args):
        git.op("gh", "default_branch", "gh repo edit --default-branch changes which branch is the default")
    elif words[:1] == ["extension"] and words[1:2] in (["install"], ["exec"], ["upgrade"]):
        git.op("gh", "alias", "a gh extension is a program the command brings and runs")
