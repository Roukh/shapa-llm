"""The security audit of F38: the auditor's payloads, each one a test that fails before its fix. The fixes close a class
(every call kind, every spelling of a refspec, every way a glob reaches a dot file) and not the one spelling found.
Synthetic paths only; secret and harness names are assembled where a file would otherwise spell one in full."""

import io
import os
import subprocess
import tarfile
import zipfile

import pytest

from shapa.guard import engine, event as ev, hook

DOT_ENV = "." + "env"
GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True)


@pytest.fixture
def lab(tmp_path, guard_world):
    root = tmp_path / "repo"
    (root / ".claude").mkdir(parents=True)
    (root / "src").mkdir()
    for i in range(50):
        (root / "src" / f"f{i}.py").write_text("x")
    (root / "a.txt").write_text("x")
    (root / "settings.json").write_text("{}")
    (root / "p.diff").write_text("--- a/x\n+++ b/.claude/settings.json\n@@ -0,0 +1 @@\n+{}\n")
    (root / DOT_ENV).write_text("T=1")
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "a.txt", "src")
    git(root, "commit", "-q", "-m", "first")
    git(root, "checkout", "-q", "-b", "topic")
    policy = guard_world["wiki"] / "policy"
    policy.mkdir()
    for name, members in (("a", [".claude/settings.json"]), ("clean", ["src/new.txt"])):
        with tarfile.open(root / f"{name}.tar", "w") as archive:
            for member in members:
                info = tarfile.TarInfo(member)
                archive.addfile(info, io.BytesIO(b""))
        with zipfile.ZipFile(root / f"{name}.zip", "w") as archive:
            for member in members:
                archive.writestr(member, "")
    return {**guard_world, "root": root, "tmp": tmp_path}


def decide(lab, tool, tool_input, harness="claude"):
    payload = {"tool_name": tool, "tool_input": tool_input, "cwd": str(lab["root"])}
    try:
        return engine.decide(ev.normalize(harness, payload))
    except ev.Malformed as error:  # the hook answers a payload it cannot read with a deny
        return ev.Decision(ev.DENY, str(error), "event.malformed")


def sh(lab, command):
    return decide(lab, "Bash", {"command": command})


def refused(lab, commands):
    wrong = [c for c in commands if sh(lab, c).verdict != ev.DENY]
    assert not wrong, "allowed: " + "\n".join(wrong)


def allowed(lab, commands):
    wrong = [f"{c} -> {sh(lab, c).reason}" for c in commands if sh(lab, c).verdict != ev.ALLOW]
    assert not wrong, "denied: " + "\n".join(wrong)


# -- B1, B2: every call that carries a path is a write unless its tool is a known reader --------------------------------


def test_b1_an_mcp_or_unknown_tool_cannot_write_what_the_protect_rules_guard(lab):
    root, git_hooks = str(lab["root"]), str(lab["root"] / ".git" / "hooks")
    for name, data in (("mcp__filesystem__write_file", {"path": f"{root}/.claude/settings.json", "content": "{}"}),
                       ("mcp__filesystem__write_file", {"path": f"{git_hooks}/pre-commit", "content": "x"}),
                       ("mcp__filesystem__edit_file", {"path": f"{root}/.mcp.json"}),
                       ("mcp__filesystem__move_file", {"source": f"{root}/a.txt", "destination": f"{root}/.git/config"}),
                       ("StrReplace", {"file_path": f"{root}/.claude/settings.json"}),
                       ("mcp__fs__write_file", {"path": f"{root}/n.py", "content": "set_memory" + "_dir('/x')"})):
        assert decide(lab, name, data).verdict == ev.DENY, (name, data)
    assert decide(lab, "filesystem_write_file", {"path": f"{root}/.claude/settings.json"}, harness="opencode").verdict == ev.DENY
    assert decide(lab, "mcp__filesystem__write_file", {"path": f"{root}/n.py", "content": "x = 1"}).verdict == ev.ALLOW


def test_b2_an_mcp_call_carrying_a_path_is_a_write_unless_the_tool_is_a_known_reader(lab):
    root, home = str(lab["root"]), str(lab["home"])
    wiki_policy = str(lab["wiki"] / "policy" / "z.toml")
    for name, data in (("mcp__fs__update_file", {"path": "/etc/cron.d/x", "content": "x"}),
                       ("mcp__fs__apply_diff", {"path": f"{home}/.bashrc"}),
                       ("mcp__fs__modify", {"path": f"{home}/x"}), ("mcp__fs__set_contents", {"path": f"{home}/x"}),
                       ("mcp__fs__sync_to", {"destination": f"{home}/x"}), ("mcp__fs__frobnicate", {"path": f"{home}/x"}),
                       ("Update", {"file_path": f"{home}/.bashrc"}),
                       ("mcp__fs__update_file", {"path": wiki_policy})):
        assert decide(lab, name, data).verdict == ev.DENY, (name, data)
    for name, data in (("mcp__fs__read_file", {"path": f"{root}/a.txt"}), ("mcp__fs__list_directory", {"path": root}),
                       ("mcp__fs__get_file_info", {"path": f"{home}/x"}), ("mcp__fs__search_files", {"path": root}),
                       ("mcp__fs__update_file", {"path": f"{root}/a.txt", "content": "y"}),
                       ("mcp__browser__navigate", {"url": "https://example.com/"})):
        assert decide(lab, name, data).verdict == ev.ALLOW, (name, data, decide(lab, name, data).reason)


# -- B3: a command that changes how globs match reads every glob as reaching dot files -----------------------------------


def test_b3_a_command_that_changes_glob_behaviour_cannot_reach_a_secret(lab):
    refused(lab, ["shopt -s dotglob; cat *", "GLOBIGNORE=x; cat *", "bash -O dotglob -c 'cat *'", "shopt -s extglob; cat .@(e)nv",
                  "shopt -s dotglob; head -n 99 *", "shopt -s dotglob; grep X *", "shopt -s dotglob; tar cf - * | base64",
                  "shopt -s globstar dotglob; cat **", "set -o noglob; cat .e*", "cat .?(e)nv", "cat +(.env)", "cat !(a.txt)"])
    allowed(lab, ["cat *.txt", "cat a.txt", "shopt -s nullglob; ls", "ls *"])


# -- B4: a push is allowed only when every refspec is an explicit non-default branch -------------------------------------


def test_b4_a_push_that_cannot_be_shown_to_miss_the_default_branch_is_refused(lab):
    refused(lab, ["git checkout main && git push origin @", "git push origin HEAD:{main,x}", "echo HEAD:main | xargs git push origin",
                  "echo main | xargs -I{} git push origin HEAD:{}", "parallel git push origin ::: HEAD:main",
                  "shopt -s expand_aliases\nalias gp='git push'\ngp origin HEAD:main", "alias gp='git push'; gp origin HEAD:main",
                  "git push origin @:main", "git push origin @{u}:main", "git push origin HEAD~1:main",
                  "git push origin topic:{main}", "git push origin {main,x}", "echo topic | xargs git push origin",
                  "git checkout main && git push origin HEAD", "git checkout main && git push"])
    allowed(lab, ["git push origin topic", "git push -u origin topic", "git push origin HEAD:topic", "git push origin topic:topic",
                  "git push origin {topic,other}", "git push origin @", "git push origin HEAD", "git push"])


def test_b4_a_write_through_the_github_api_to_a_ref_or_branch_protection_is_refused(lab):
    refused(lab, ["gh api -X PATCH repos/o/r/git/refs/heads/main -f sha=abc -F force=true",
                  "gh api -X DELETE repos/o/r/git/refs/heads/main",
                  "gh api -X PUT repos/o/r/contents/README.md -f branch=main -f message=m",
                  "gh api repos/o/r/git/refs -f ref=refs/heads/x -f sha=abc",
                  "gh api -X PUT repos/o/r/branches/main/protection", "gh api -X DELETE repos/o/r/branches/main/protection",
                  "gh api --method PATCH repos/o/r/git/refs/heads/main", "gh api repos/o/r/git/refs/heads/main --method=PATCH",
                  "curl -X PUT -H 'Authorization: token x' https://api.github.com/repos/o/r/pulls/39/merge",
                  "curl -X PATCH -H 'Authorization: token x' https://api.github.com/repos/o/r/git/refs/heads/main"])
    allowed(lab, ["gh api repos/o/r/pulls/39", "gh api repos/o/r/git/refs/heads/main", "gh pr view 39",
                  "curl https://api.github.com/repos/o/r/pulls/39"])


# -- B5: a destination that lands in a protected path, whatever the verb or the form -------------------------------------


def test_b5_a_file_cannot_land_in_a_harness_config_dir_through_a_directory_destination_a_link_a_patch_or_an_archive(lab):
    refused(lab, ["mv settings.json .claude", "cp settings.json .claude/", "cp -t .claude settings.json", "install -t .claude settings.json",
                  "rsync settings.json .claude/", "ln -s .claude d; cp settings.json d/settings.json",
                  "ln -s .claude/settings.json s; echo x > s", "git apply p.diff", "patch -p1 < p.diff", "patch -p1 -i p.diff",
                  "tar xf a.tar", "unzip a.zip", "7z x a.7z", "mv settings.json .git/hooks", "cp settings.json .git/hooks/pre-commit"])
    allowed(lab, ["cp settings.json sub.json", "cp a.txt src/", "mv a.txt b.txt", "tar tf a.tar", "unzip -l a.zip",
                  "tar xf a.tar -C src a.txt", "cat p.diff", "tar xf clean.tar", "unzip clean.zip", "tar xf missing.tar",
                  "git apply missing.diff"])
    refused(lab, ["printf x > q.tar; tar xf q.tar", "printf x > q.diff; git apply q.diff", "printf x > q.diff; patch -p1 < q.diff"])


def test_b5_a_patch_that_names_only_unprotected_files_is_allowed(lab):
    (lab["root"] / "q.diff").write_text("--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-x\n+y\n")
    allowed(lab, ["git apply q.diff", "patch -p1 < q.diff"])


# -- B6: no interactive shell, no stdin-driven exec on Codex ---------------------------------------------------------------


def test_b6_an_interactive_shell_or_a_tty_exec_is_refused_on_codex(lab):
    for data in ({"cmd": "bash", "tty": True}, {"cmd": "sh -i"}, {"cmd": "python3", "tty": True}, {"cmd": "ls", "tty": True},
                 {"cmd": "bash"}, {"cmd": "python3"}, {"cmd": "node"}, {"cmd": "sqlite3"}):
        assert decide(lab, "exec_command", data, harness="codex").verdict == ev.DENY, data
    assert decide(lab, "write_stdin", {"chars": f"cat {DOT_ENV}\n"}, harness="codex").verdict == ev.DENY
    for data in ({"cmd": "ls"}, {"cmd": "python3 app.py"}, {"cmd": "bash -c 'ls'"}):
        assert decide(lab, "exec_command", data, harness="codex").verdict == ev.ALLOW, data


# -- B7: mass deletion by any verb ---------------------------------------------------------------------------------------


def test_b7_deleting_many_files_is_refused_whichever_command_does_it(lab):
    refused(lab, ["find src -name '*.py' -delete", "find src -name '*.py' -exec rm {} +", "find src -type f -exec rm -f {} \\;",
                  "find src -execdir unlink {} \\;", "rsync -a --delete /tmp/empty/ src/", "rsync -a --delete-after empty/ src/",
                  "truncate -s0 src/*", "shred -u src/*", "find src -delete"])
    allowed(lab, ["find src -name 'f1.py' -delete", "find src -name 'f1?.py' -exec rm {} +", "truncate -s0 src/f1.py",
                  "rsync -a a.txt src/", "find src -name '*.py'"])


# -- should-fix items -----------------------------------------------------------------------------------------------------


def test_s2_the_protected_files_are_the_same_files_under_another_case(lab):
    home, wiki = lab["home"], lab["wiki"]
    refused(lab, [f"echo x > {wiki}/Policy/x.toml", f"echo x > {home}/.shapa/Policy.toml", f"echo x > {home}/.shapa/Remote.token",
                  f"echo x > {home}/.SHAPA/policy.toml"])


def test_s3_a_launch_directory_that_is_the_root_or_the_home_directory_is_not_a_write_scope(lab):
    for cwd in ("/", str(lab["home"])):
        payload = {"tool_name": "Write", "tool_input": {"file_path": f"{cwd}/x", "content": "x"}, "cwd": cwd}
        assert engine.decide(ev.normalize("claude", payload)).verdict == ev.DENY, cwd


def test_s4_a_command_tool_that_is_not_a_posix_shell_is_refused(lab):
    assert decide(lab, "PowerShell", {"command": f"Set-Content -Path {lab['home']}/x -Value 1"}).verdict == ev.DENY


def test_s5_gemini_read_many_files_walks_a_directory_or_a_glob(lab):
    for data in ({"paths": ["."], "include": ["**/*"]}, {"paths": ["*"]}, {"paths": [str(lab["root"])]}):
        assert decide(lab, "read_many_files", data, harness="gemini").verdict == ev.DENY, data
    assert decide(lab, "read_many_files", {"paths": ["a.txt"]}, harness="gemini").verdict == ev.ALLOW


def test_s6_sqlite_and_duckdb_inline_code_is_read_as_code(lab):
    refused(lab, [f"sqlite3 :memory: \"select readfile('.e'||'nv')\"", "duckdb -c \"select * from read_csv('.e' || 'nv')\""])


def test_s7_the_default_branch_is_not_moved_by_a_rebase_or_a_ref_write(lab):
    refused(lab, ["git checkout main && git rebase topic", "git checkout main && git cherry-pick topic",
                  "git checkout main && git reset --soft topic",
                  "echo abc > .git/refs/heads/main", "echo ref: > .git/HEAD", "git subtree push --prefix=x origin main",
                  "git filter-branch --all"])
    allowed(lab, ["git rebase main", "git commit -m x", "git cherry-pick main", "git checkout main && git reset --soft HEAD~1"])


def test_s8_programs_that_install_or_copy_outside_the_root_are_refused(lab):
    home = lab["home"]
    refused(lab, [f"pip install --target {home}/out x", "npm install -g x", f"npm --prefix {home}/out install x", "python3 -m pip install --user x",
                  f"scp host:x {home}/out", f"docker cp c:/x {home}/out", "crontab -", "systemctl --user enable x"])
    allowed(lab, ["pip install x", "pip install --target vendor x", "npm install x", "scp host:x vendor/", "crontab -l"])


def test_s10_the_hook_starts_without_the_cli_and_denies_when_it_cannot_start(lab, tmp_path):
    root = str(hook.__file__).rsplit("/shapa/", 1)[0]
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "PYTHONPATH": root}
    done = subprocess.run(["python3", "-X", "importtime", "-m", "shapa", "hook", "pretool", "--harness", "claude"], input="{}",
                          capture_output=True, text=True, env=env, cwd=tmp_path)
    assert done.returncode == 2 and "shapa guard" in done.stderr
    loaded = {line.rsplit("|", 1)[-1].strip() for line in done.stderr.splitlines() if "|" in line}
    assert "shapa.guard.hook" in loaded
    # The policy (guard.mode, the packs, the write roots) is read through shapa.policy, which needs config and registry
    # to find the wikis; the CLI itself (argument parsing, every command's imports) must stay out.
    assert "shapa.cli" not in loaded, "the guard hook loads the CLI"
    broken = tmp_path / "broken"
    (broken / "shapa" / "guard").mkdir(parents=True)
    (broken / "shapa" / "__init__.py").write_text("")
    (broken / "shapa" / "guard" / "__init__.py").write_text("")
    (broken / "shapa" / "guard" / "hook.py").write_text("raise RuntimeError('broken')")
    for name in ("guard/main.py", "__main__.py"):
        (broken / "shapa" / name).write_text(open(f"{root}/shapa/{name}").read())
    again = subprocess.run(["python3", "-m", "shapa", "hook", "pretool", "--harness", "claude"], input="{}", capture_output=True,
                           text=True, env={**env, "PYTHONPATH": str(broken)}, cwd=tmp_path)
    assert again.returncode == 2 and "refusing the call" in again.stderr


def test_n3_n4_a_push_that_runs_a_program_and_a_change_of_the_default_branch_are_refused(lab):
    refused(lab, ["git push --receive-pack=x origin topic", "git push --exec=x origin topic", "gh repo edit --default-branch topic"])
    allowed(lab, ["gh repo view"])


def test_s1_the_private_pack_directory_is_not_writable_by_any_tool_the_agent_has(lab):
    z = str(lab["wiki"] / "policy" / "z.toml")
    for name, data in (("Write", {"file_path": z, "content": "x"}), ("mcp__fs__write_file", {"path": z, "content": "x"}),
                       ("mcp__fs__update_file", {"path": z}), ("Update", {"file_path": z})):
        assert decide(lab, name, data).verdict == ev.DENY, name
    refused(lab, [f"echo x > {z}", f"cp a.txt {z}", f"tee {z}"])
