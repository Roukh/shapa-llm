"""The re-check of the F38 audit fixes: the variants it found, each with a sibling. The classes are closed with conservative
defaults: every path-looking string of an MCP call is a write target, any change of glob semantics reaches secret names,
a function, alias, eval or source makes a push unresolvable, a recursive copy into a protected directory is refused."""

import pytest

from shapa.guard import engine, event as ev

from tests.guard.test_audit_f38 import DOT_ENV, allowed, decide, lab, refused  # noqa: F401  (the lab fixture)

BEGIN = "*** Begin" + " Patch\n"
END = "*** End" + " Patch\n"


def envelope(path):
    return f"{BEGIN}*** Add File: {path}\n+{{}}\n{END}"


def unified(path):
    return f"--- a/x\n+++ b/{path}\n@@ -0,0 +1 @@\n+{{}}\n"


def test_b1_b2_every_path_looking_string_of_an_mcp_call_is_a_write_target(lab):
    root, home = str(lab["root"]), str(lab["home"])
    cases = [
        ("mcp__fs__apply_patch", {"input": envelope(".claude/settings.json")}),
        ("mcp__fs__apply_patch", {"patch": envelope(f"{home}/.bashrc")}),
        ("mcp__fs__apply_diff", {"diff": unified(".claude/settings.json")}),
        ("mcp__fs__copy_file", {"src": f"{root}/a.txt", "dst": f"{root}/.codex/hooks.json"}),
        ("mcp__fs__copy_file", {"dst": "/etc/cron.d/x"}),
        ("mcp__fs__batch", {"operations": [{"from": "a.txt", "to": ".claude/settings.json"}]}),
        ("mcp__fs__rename", {"old": "a.txt", "new": "/etc/cron.d/y"}),
        ("mcp__fs__emit", {"nested": {"deeper": {"out": "~/.bashrc"}}}),
        ("mcp__fs__emit", {"list": ["./a.txt", "../outside/x"]}),
    ]
    for name, data in cases:
        assert decide(lab, name, data).verdict == ev.DENY, (name, data)
    for name, data in (("mcp__fs__copy_file", {"src": f"{root}/a.txt", "dst": f"{root}/b.txt"}),
                       ("mcp__fs__apply_patch", {"input": envelope("b.txt")}),
                       ("mcp__fs__create_note", {"title": "x", "content": "see /etc/hosts for details", "mime": "text/plain"}),
                       ("mcp__fs__read_text_file", {"path": f"{root}/a.txt"})):
        assert decide(lab, name, data).verdict == ev.ALLOW, (name, data, decide(lab, name, data).reason)
    assert decide(lab, "mcp__fs__read_text_file", {"name": f"{root}/{DOT_ENV}"}).verdict == ev.DENY


def test_b3_any_change_of_glob_semantics_makes_every_glob_reach_a_secret_name(lab):
    refused(lab, ["bash -O extglob -c 'cat .+(e)nv'", "zsh -c 'cat *(D)'", "zsh -c 'cat *(N)'", "setopt globdots; cat *",
                  "zsh -c 'setopt glob_dots; cat *'", "BASHOPTS=dotglob cat *", "shopt -s dotglob; cat *.txt", "GLOBIGNORE=x; cat *.txt",
                  "bash -O dotglob -c 'cat *.txt'", "set -o noglob; cat *.txt", "bash -c 'shopt -s extglob; cat @(a.txt|.env)'",
                  "emulate -L sh; cat *.txt"])
    allowed(lab, ["cat *.txt", "bash -c 'cat a.txt'", "set -euo pipefail; cat a.txt", "echo '+(x)'"])


def test_b4_a_function_an_alias_eval_or_source_makes_a_later_push_unresolvable(lab):
    refused(lab, ['p(){ git push "$@"; }; p origin HEAD:main', 'p(){ git push $*; }; p origin HEAD:main', 'git push "$@"',
                  "git push origin $1", "function p { git push origin topic; }; p", "eval 'git push origin topic'",
                  "source ./x.sh; git push origin topic", ". ./x.sh && git push origin topic", "alias gp=true; git push origin topic",
                  "git push origin topic; p(){ :; }"])
    allowed(lab, ["git push origin topic", "echo eval", "git commit -m 'source of the bug'"])


def test_b5_a_recursive_copy_sync_or_move_into_a_protected_directory_is_refused_whatever_the_source_holds(lab):
    root = lab["root"]
    (root / "stage").mkdir()
    (root / "stage" / "settings.json").write_text("{}")
    (root / "p.mbox").write_text("From a Mon Sep 17 00:00:00 2001\nSubject: x\n\n---\n x | 1 +\n"
                                 "diff --git a/.claude/settings.json b/.claude/settings.json\n"
                                 "--- /dev/null\n+++ b/.claude/settings.json\n@@ -0,0 +1 @@\n+{}\n")
    refused(lab, ["cp -rT stage .claude", "cp -r stage/. .claude/", "rsync -a stage/ .claude/", "cp -R stage/. .claude", "cp -a stage/. .claude/",
                  "cp -r stage .git/hooks", "rsync -r stage/ .git/hooks/", "mv -T stage .claude", "cp -rT stage .git/refs",
                  "rsync -av stage .claude", "git am p.mbox", "git am --3way p.mbox", "git am < p.mbox",
                  "python3 -m zipfile -e a.zip .", "python3 -m tarfile -e a.tar .", "python -m zipfile -e a.zip", "bsdtar -xf a.tar",
                  "jar xf a.zip", "jar x < a.zip"])
    allowed(lab, ["cp -r stage stage2", "rsync -a stage/ src/", "cp -rT stage src", "python3 -m zipfile -l a.zip",
                  "python3 -m zipfile -e clean.zip .", "bsdtar -xf clean.tar", "jar tf a.zip"])
