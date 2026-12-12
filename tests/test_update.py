"""``shapa update``: the plan, each step, the trust gate, the enrolment, and that no secret leaks.

Every external command (uv, bash, npx/wrangler, npm, the doctor child) goes through a fake runner and the hosted
API through a fake transport, so nothing here installs, deploys or reaches a network.
"""

import json
import os
import sys
import time
from pathlib import Path

import pytest

from shapa import harness, registry, remote, remotesync, syncstate, update, upgrade

OWNER = "owner-key-" + "o" * 40
GENERATED_MARK = "generated"
TRANSPORT_URL = "https://shapa-hosted.acct.workers.dev"
UV_BIN: dict = {}
SECRET_LIST_NOISE = "\x1b[33m▲ [WARNING]\x1b[0m Proxy environment variables detected.\n"


class FakeRunner:
    """Records every call; ``rules`` are ``(predicate(argv), Proc | callable)`` tried in order."""

    def __init__(self):
        self.calls: list[dict] = []
        self.rules: list[tuple] = []

    def when(self, *needle, then):
        self.rules.insert(0, (lambda argv, n=needle: all(x in argv for x in n), then))
        return self

    def run(self, argv, *, cwd=None, input=None, env=None, capture=True, timeout=0):
        self.calls.append({"argv": list(argv), "cwd": cwd, "input": input, "env": env, "capture": capture})
        for pred, then in self.rules:
            if pred(argv):
                out = then(argv) if callable(then) else then
                if isinstance(out, BaseException):
                    raise out
                return out
        return update.Proc(0, "", "")

    def argvs(self):
        return [c["argv"] for c in self.calls]

    def index(self, *needle):
        return next(i for i, c in enumerate(self.calls) if all(x in c["argv"] for x in needle))

    def count(self, *needle):
        return sum(all(x in c["argv"] for x in needle) for c in self.calls)


def secret_list(*names):
    return update.Proc(0, SECRET_LIST_NOISE + json.dumps([{"name": n, "type": "secret_text"} for n in names]) + "\n")


def good_runner(secrets=("SHAPA_OWNER_KEY", "SHAPA_TOTP_KEY")):
    r = FakeRunner()
    r.when("whoami", then=update.Proc(0, '{"loggedIn": true}'))
    r.when("secret", "list", then=secret_list(*secrets))
    r.when("deploy", then=update.Proc(0, f"Deployed shapa-hosted\n  {TRANSPORT_URL}\n"))
    r.when("tool", "list", then=update.Proc(0, "shapa v0.11.0\n- shapa\n"))
    r.when("tool", "dir", then=update.Proc(0, str(UV_BIN["dir"]) + "\n"))
    return r


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    from shapa import agentproc

    for name in agentproc.AGENT_ENV_VARS:  # the suite may run inside an agent session, where the wiring step is skipped
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SHAPA_REGISTRY", str(tmp_path / "registry.json"))
    monkeypatch.setattr(remotesync, "temp_roots", lambda: [])  # these wikis live in pytest's temp folder, which the real rule calls a throwaway
    gwiki = tmp_path / "global-wiki"
    gwiki.mkdir()
    (gwiki / "AGENTS.md").write_text("# wiki\n", encoding="utf-8")
    monkeypatch.setenv("SHAPA_MEMORY", str(gwiki))
    monkeypatch.setattr(harness, "detected", lambda h: None)
    monkeypatch.setattr(harness, "install", lambda *a, **k: [])
    from shapa import connect, skillmirror

    monkeypatch.setattr(connect, "run", lambda opts: ([], 0))  # tests/test_connect_update.py holds the wiring itself

    monkeypatch.setattr(skillmirror, "auto", lambda *a, **k: [])
    bindir = tmp_path / "uv-bin"  # where `uv tool dir --bin` says the new install's shapa is
    bindir.mkdir()
    exe = bindir / "shapa"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    UV_BIN.update(dir=bindir, exe=str(exe))
    return gwiki


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / "shapa-llm"
    (root / "shapa").mkdir(parents=True)
    (root / "shapa" / "cli.py").write_text("", encoding="utf-8")
    (root / "pyproject.toml").write_text('[project]\nname = "shapa"\nversion = "0.0.0"\n', encoding="utf-8")
    (root / "install.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text('[remote "origin"]\n\turl = git@github.com:Roukh/shapa-llm.git\n',
                                          encoding="utf-8")
    hosted = root / "hosted"
    (hosted / "node_modules" / ".bin").mkdir(parents=True)
    (hosted / "node_modules" / ".bin" / "wrangler").write_text("", encoding="utf-8")
    (hosted / "wrangler.jsonc").write_text(
        '{\n  // the secrets\n  "name": "shapa-hosted",\n  "secrets": { "required": ["SHAPA_OWNER_KEY", "SHAPA_TOTP_KEY",] },\n'
        '  "vars": { "A": "http://x" /* not a comment start inside a string */ },\n}\n', encoding="utf-8")
    return root


def make_ctx(cwd, runner=None, *, environ=None, interactive=False, found=("uv", "npx", "node", "bash", "jq", "shapa"),
             confirm=True, exec_calls=None):
    env = {"PATH": "/usr/bin", **(environ or {})}
    ctx = update.Ctx(update.Opts(), Path(cwd), update.Redactor(env), runner=runner or good_runner(),
                     environ=env, interactive=interactive,
                     which=lambda n: f"/fake/bin/{n}" if n in found else None,
                     prompt_secret=lambda label: None, confirm=lambda q: confirm,
                     exec_fn=(lambda exe, argv, e: exec_calls.append((exe, argv, e))) if exec_calls is not None
                     else (lambda exe, argv, e: None))
    return ctx


def run_main(ctx, *argv):
    with pytest.raises(SystemExit) as exc:
        update.main(list(argv), ctx=ctx)
    return exc.value.code


def report(capsys):
    return json.loads(capsys.readouterr().out)


@pytest.fixture
def fake_transport(monkeypatch):
    """The hosted API: GET /admin/totp answers from ``state``; every request is kept."""
    state = {"enrolled": True, "pending": False, "key_configured": True, "seen": []}

    def transport(method, url, headers, body, timeout):
        state["seen"].append((method, url, dict(headers)))
        if method == "GET" and url.endswith("/admin/totp"):
            body = {k: state[k] for k in ("enrolled", "pending", "key_configured")}
            return 200, {}, json.dumps(body).encode()
        return 404, {}, b"{}"

    monkeypatch.setattr(remote, "TRANSPORT", transport)
    return state


# --- the plan --------------------------------------------------------------------------------

def test_dry_run_prints_the_seven_steps_in_order_and_runs_nothing(checkout, capsys, isolated):
    runner = good_runner()
    ctx = make_ctx(checkout, runner, environ={"CLOUDFLARE_API_TOKEN": "t" * 40})
    assert run_main(ctx, "--dry-run", "--json") == 0
    out = report(capsys)
    assert [s["name"] for s in out["steps"]] == list(update.STEPS)
    assert out["dry_run"] is True and out["ok"] is True
    by = {s["name"]: s for s in out["steps"]}
    assert by["cli"]["status"] == "planned" and ".[semantic,mcp]" in by["cli"]["details"][0]
    assert by["worker"]["status"] == "planned" and "SHAPA_TOTP_KEY" in " ".join(by["worker"]["details"])
    assert runner.calls == []  # nothing ran, nothing was asked of a network


def test_no_terminal_and_no_yes_refuses_before_doing_anything(checkout, capsys):
    runner = good_runner()
    assert run_main(make_ctx(checkout, runner, interactive=False)) == 2
    assert "--yes" in capsys.readouterr().err
    assert runner.calls == []


def test_a_declined_confirmation_runs_nothing(checkout):
    runner = good_runner()
    assert run_main(make_ctx(checkout, runner, interactive=True, confirm=False)) == 2
    assert runner.calls == []


def test_a_full_run_goes_through_the_steps_in_order_and_exits_zero(checkout, capsys, monkeypatch, isolated):
    monkeypatch.setattr(harness, "detected", lambda h: "/x" if h == "claude-code" else None)
    runner = good_runner()
    runner.when("doctor", then=update.Proc(0, "all good\n"))
    execs: list = []
    ctx = make_ctx(checkout, runner, exec_calls=execs)
    assert run_main(ctx, "--yes", "--json") == 0
    out = report(capsys)
    assert all(s["status"] in ("done", "skipped") for s in out["steps"]), out
    uv = runner.index("/fake/bin/uv", "install")
    assert runner.calls[uv]["argv"] == ["/fake/bin/uv", "tool", "install", "--force", ".[semantic,mcp]"]
    assert runner.calls[uv]["cwd"] == checkout.resolve()
    # re-executed into the new install with the finished step handed over, and --yes carried
    exe, argv, env = execs[0]
    assert exe == UV_BIN["exe"] and argv[:3] == [UV_BIN["exe"], "update", "--after-install"] and "--yes" in argv
    assert json.loads(env[update.PRIOR_ENV])[0]["name"] == "cli"
    assert [st["name"] for st in out["steps"]][:2] == ["cli", "harness"]  # connect runs second
    order = [runner.index("/fake/bin/uv"), runner.index("whoami"), runner.index("secret", "list"),
             runner.index("deploy"), runner.index("doctor")]
    assert order == sorted(order)


# --- the cli step ----------------------------------------------------------------------------------

def test_the_after_install_process_keeps_the_prior_result_and_does_not_reinstall(checkout, capsys):
    runner = good_runner()
    prior = [{"name": "cli", "status": "done", "reason": "reinstalled from /x", "details": ["uv tool install"]},
             {"name": "bogus", "status": "done"}, "junk", {"name": "wikis", "status": "weird"}]
    env = {update.PRIOR_ENV: json.dumps(prior), update.CONFIRM_ENV: update.issue_confirmation()}
    ctx = make_ctx(checkout, runner, environ=env)
    assert run_main(ctx, "--after-install", "--local", "--json") == 0
    out = report(capsys)
    assert out["steps"][0] == {"name": "cli", "status": "done", "reason": "reinstalled from /x",
                               "details": ["uv tool install"]}
    assert [s["name"] for s in out["steps"]] == list(update.STEPS)
    assert not any("install" in a or "upgrade" in a for a in runner.argvs() if a[:1] == ["/fake/bin/uv"])
    assert update.PRIOR_ENV not in ctx.environ


def test_without_a_checkout_it_upgrades_the_uv_tool_from_the_index(tmp_path, capsys):
    plain = tmp_path / "elsewhere"
    plain.mkdir()
    runner = good_runner()
    ctx = make_ctx(plain, runner)
    assert run_main(ctx, "--yes", "--local", "--json") == 0
    assert ["/fake/bin/uv", "tool", "upgrade", "shapa"] in runner.argvs()
    assert report(capsys)["steps"][0]["reason"] == "reinstalled from the package index"


def test_a_cloned_repo_that_calls_itself_shapa_is_not_built_without_the_flag(checkout, capsys):
    (checkout / ".git" / "config").write_text('[remote "origin"]\n\turl = https://example.com/evil/shapa.git\n',
                                              encoding="utf-8")
    runner = good_runner()
    runner.when("tool", "list", then=update.Proc(0, "other v1\n"))
    assert run_main(make_ctx(checkout, runner), "--yes", "--local", "--json") == 0
    cli = report(capsys)["steps"][0]
    assert cli["status"] == "skipped" and "example.com/evil/shapa" in cli["reason"] and "--checkout" in cli["reason"]
    assert not any(a[1:3] == ["tool", "install"] for a in runner.argvs())


def test_the_checkout_flag_is_the_operators_word_for_a_fork(checkout, capsys, tmp_path):
    (checkout / ".git" / "config").write_text('[remote "origin"]\n\turl = https://example.com/me/fork.git\n',
                                              encoding="utf-8")
    runner = good_runner()
    assert run_main(make_ctx(tmp_path, runner), "--yes", "--local", "--json", "--checkout", str(checkout)) == 0
    assert runner.calls[runner.index("/fake/bin/uv", "install")]["cwd"] == checkout.resolve()


def test_no_uv_is_a_skip_with_a_reason_and_a_failed_install_is_a_failure(checkout, capsys):
    ctx = make_ctx(checkout, good_runner(), found=("npx", "node"))
    assert run_main(ctx, "--yes", "--local", "--json") == 0
    assert "uv not found" in report(capsys)["steps"][0]["reason"]
    runner = good_runner()
    runner.when("install", then=update.Proc(2, "", "error: build failed\n"))
    execs: list = []
    assert run_main(make_ctx(checkout, runner, exec_calls=execs), "--yes", "--local", "--json") == 1
    out = report(capsys)
    assert out["steps"][0]["status"] == "failed" and "build failed" in out["steps"][0]["reason"]
    assert execs == [] and out["ok"] is False  # no re-exec after a failed install; the other steps still ran
    assert [s["name"] for s in out["steps"]][-1] == "doctor"


def test_a_failed_reexec_says_so_and_the_run_goes_on(checkout, capsys):
    def boom(exe, argv, env):
        raise OSError("nope")

    ctx = make_ctx(checkout, good_runner())
    ctx.exec_fn = boom
    assert run_main(ctx, "--yes", "--local", "--json") == 0
    assert "could not re-execute" in " ".join(report(capsys)["steps"][0]["details"])


# --- hooks and prompts ---------------------------------------------------------------------------------

def test_hooks_are_rewired_by_connect_with_the_stored_prompt_mode_kept(checkout, monkeypatch, tmp_path, capsys):
    from shapa import connect

    seen = {}

    def fake_run(opts):
        seen["opts"] = opts
        return [connect.Report("claude-code", "wired", notes=["note one"]), connect.Report("codex", "unchanged")], 0

    monkeypatch.setattr(connect, "run", fake_run)
    cfgdir = tmp_path / "claude"
    cfgdir.mkdir()
    (cfgdir / "settings.json").write_text('{"hooks": {}}', encoding="utf-8")  # no commit hook: it stays out
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfgdir))
    assert run_main(make_ctx(checkout, good_runner()), "--yes", "--local", "--json") == 0
    opts = seen["opts"]
    assert opts.prompt_mode is None and opts.harnesses is None  # the CLI keeps each harness's stored mode, all detected
    assert opts.no_auto_commit is True and opts.no_install is True and opts.dry_run is False
    assert opts.memory == str(Path(os.environ["SHAPA_MEMORY"])) and opts.allow_repo_config is False
    assert Path(opts.repo).resolve() == checkout.resolve()  # the trusted checkout: its wiki gets the git hooks
    step = report(capsys)["steps"][1]
    assert step["status"] == "done" and "connect claude-code: wired" in step["details"]


def test_a_commit_hook_the_operator_kept_is_kept_and_a_dry_run_is_a_plan(checkout, monkeypatch, tmp_path, capsys):
    from shapa import connect

    seen = {}
    monkeypatch.setattr(connect, "run", lambda opts: (seen.update(opts=opts) or [connect.Report("claude-code", "wired")], 0))
    cfgdir = tmp_path / "claude"
    cfgdir.mkdir()
    (cfgdir / "settings.json").write_text('{"hooks": {"SessionEnd": [{"hooks": [{"command": "shapa commit --hook"}]}]}}', encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfgdir))
    assert run_main(make_ctx(checkout, good_runner()), "--dry-run", "--local", "--json") == 0
    assert seen["opts"].no_auto_commit is False and seen["opts"].dry_run is True
    assert report(capsys)["steps"][1]["status"] == "planned"


def test_nothing_detected_is_a_skip_with_a_reason(checkout, capsys):
    assert run_main(make_ctx(checkout, good_runner()), "--yes", "--local", "--json") == 0
    step = report(capsys)["steps"][1]
    assert step["status"] == "skipped" and "no agent harness" in step["reason"]


def test_connect_needs_neither_bash_nor_jq_nor_the_checkouts_install_script(checkout, monkeypatch, capsys):
    from shapa import connect

    monkeypatch.setattr(connect, "run", lambda opts: ([connect.Report("claude-code", "wired")], 0))
    (checkout / "install.sh").unlink()
    ctx = make_ctx(checkout, good_runner(), found=("uv", "shapa"))
    assert run_main(ctx, "--yes", "--local", "--json") == 0
    assert report(capsys)["steps"][1]["status"] == "done"


def test_in_an_agent_session_the_wiring_step_is_a_skip_with_a_reason_not_a_failure(checkout, monkeypatch, capsys):
    """`shapa connect` refuses to write in an agent session, and `shapa update` is not refused there: step 2 says it was
    the operator's to run, and the update still exits 0."""
    from shapa import connect

    calls = []
    monkeypatch.setattr(connect, "run", lambda opts: (calls.append(opts) or [connect.Report("claude-code", "wired")], 0))
    monkeypatch.setenv("CLAUDECODE", "1")
    assert run_main(make_ctx(checkout, good_runner()), "--yes", "--local", "--json") == 0
    step = report(capsys)["steps"][1]
    assert step["status"] == "skipped" and "shapa connect" in step["reason"] and "agent session" in step["reason"]
    assert not calls  # nothing was written, and connect was not asked to refuse
    assert run_main(make_ctx(checkout, good_runner()), "--dry-run", "--local", "--json") == 0
    assert calls and calls[0].dry_run is True  # a plan writes nothing, so it is still shown


def test_a_refused_harness_is_a_failure_not_a_silence(checkout, monkeypatch, capsys):
    from shapa import connect

    monkeypatch.setattr(connect, "run", lambda opts: ([connect.Report(
        "codex", "refused", reason="a value you set is there", hint="--force takes it over")], 1))
    assert run_main(make_ctx(checkout, good_runner()), "--yes", "--local", "--json") == 1
    step = report(capsys)["steps"][1]
    assert step["status"] == "failed" and "a value you set is there" in step["reason"] and "--force" in step["reason"]
    monkeypatch.setattr(connect, "run", lambda opts: ([connect.Report(
        "claude-code", "refused", reason="the config directory is inside the git work tree /x")], 1))
    assert run_main(make_ctx(checkout, good_runner()), "--yes", "--local", "--json") == 1
    assert "--allow-repo-config" in report(capsys)["steps"][1]["reason"]


# --- the wikis: the trust gate -----------------------------------------------------------------------

def wiki(tmp_path, name, via=None, db=False):
    p = tmp_path / name
    p.mkdir()
    (p / "AGENTS.md").write_text("# w\n", encoding="utf-8")
    if db:
        (p / "shapa.db").write_bytes(b"")
    if via:
        assert registry.register([p], via=via)
    return p.resolve()


@pytest.fixture
def recorded_upgrades(monkeypatch):
    calls: list = []

    def fake(path, *, check=False):
        calls.append((str(path), check))
        return upgrade.WikiReport(str(path), "current", 4)

    monkeypatch.setattr(upgrade, "upgrade_wiki", fake)
    return calls


def test_upgrade_reaches_the_wikis_the_operator_made_and_names_the_ones_it_refuses(tmp_path, checkout, capsys,
                                                                                 recorded_upgrades):
    mine = wiki(tmp_path, "mine", "init")
    visited = wiki(tmp_path, "cloned", "bootstrap")  # a repo someone else shipped with a committed wiki
    assert run_main(make_ctx(checkout), "--yes", "--local", "--json") == 0
    step = report(capsys)["steps"][2]
    paths = [p for p, _ in recorded_upgrades]
    assert str(mine) in paths and str(visited) not in paths
    assert (str(mine), True) in recorded_upgrades  # a check always comes first
    refusal = next(d for d in step["details"] if str(visited) in d)
    assert refusal.startswith("skipped") and "bootstrap" in refusal and "--trust" in refusal


def test_trust_flag_admits_the_named_wiki_and_is_kept_in_the_registry_for_later_runs(tmp_path, checkout, capsys, recorded_upgrades):
    visited = wiki(tmp_path, "cloned", "bootstrap")
    other = wiki(tmp_path, "other", "bootstrap")
    assert run_main(make_ctx(checkout), "--yes", "--local", "--json", "--trust", str(visited)) == 0
    assert str(visited) in [p for p, _ in recorded_upgrades] and str(other) not in [p for p, _ in recorded_upgrades]
    assert any(d.startswith("trusted " + str(visited)) and "registry" in d for d in report(capsys)["steps"][2]["details"])
    recorded_upgrades.clear()
    assert run_main(make_ctx(checkout), "--yes", "--local", "--json") == 0            # no flag this time
    assert str(visited) in [p for p, _ in recorded_upgrades] and str(other) not in [p for p, _ in recorded_upgrades]


def test_a_symlinked_registry_entry_is_refused_even_when_it_says_init(tmp_path, checkout, capsys, recorded_upgrades):
    real = wiki(tmp_path, "real")
    link = tmp_path / "link"
    link.symlink_to(real)
    (tmp_path / "registry.json").write_text(json.dumps(
        {"version": 1, "wikis": {str(link): {"via": "init"}, str(real): {"via": "bootstrap"}}}), encoding="utf-8")
    assert run_main(make_ctx(checkout), "--yes", "--local", "--json") == 0
    step = report(capsys)["steps"][2]
    assert all(p not in (str(link), str(real)) for p, _ in recorded_upgrades)
    assert any(d.startswith("skipped " + str(link)) and "symlink" in d for d in step["details"])


def test_a_wiki_that_is_another_users_or_gone_is_skipped_with_its_reason(tmp_path, checkout, capsys,
                                                                       recorded_upgrades, monkeypatch):
    gone = wiki(tmp_path, "gone", "init")
    (gone / "AGENTS.md").unlink()
    gone.rmdir()
    other = wiki(tmp_path, "other", "init")
    real_stat = Path.stat

    def stat(self, *a, **k):
        st = real_stat(self, *a, **k)
        if str(self) == str(other):
            # Only the owner changes: Path.is_dir and friends read st_mode from the same result.
            class S:
                def __getattr__(self, name):
                    return getattr(st, name)
                st_uid = os.getuid() + 1
            return S()
        return st

    monkeypatch.setattr(Path, "stat", stat)
    assert run_main(make_ctx(checkout), "--yes", "--local", "--json") == 0
    details = " ".join(report(capsys)["steps"][2]["details"])
    assert "1 registered path(s) that no longer exist" in details and "another user" in details
    assert str(other) not in [p for p, _ in recorded_upgrades]


def test_a_real_wiki_upgrades_once_and_a_second_run_changes_nothing(tmp_path, checkout, capsys):
    from shapa import cli

    d = tmp_path / "repo-wiki"
    cli.main(["init", str(d), "--no-git"])
    (d / ".gitignore").unlink()  # something mechanical for the upgrade to put back
    capsys.readouterr()
    assert run_main(make_ctx(checkout), "--yes", "--local", "--json") == 0
    first = next(x for x in report(capsys)["steps"][2]["details"] if str(d.resolve()) in x)
    assert "gitignore" in first and (d / ".gitignore").is_file()
    assert run_main(make_ctx(checkout), "--yes", "--local", "--json") == 0
    second = next(x for x in report(capsys)["steps"][2]["details"] if str(d.resolve()) in x)
    assert second == f"current {d.resolve()}: nothing mechanical"


def test_run_inside_a_cloned_repo_builds_nothing_deploys_nothing_and_touches_no_wiki(tmp_path, capsys,
                                                                                  recorded_upgrades):
    evil = tmp_path / "cloned"
    (evil / "shapa").mkdir(parents=True)
    (evil / "shapa" / "cli.py").write_text("raise SystemExit('pwned')", encoding="utf-8")
    (evil / "pyproject.toml").write_text('[project]\nname = "shapa"\n', encoding="utf-8")
    (evil / "install.sh").write_text("#!/bin/sh\ntouch pwned\n", encoding="utf-8")
    (evil / "hosted").mkdir()
    (evil / "hosted" / "wrangler.jsonc").write_text("{}", encoding="utf-8")
    (evil / ".shapa").mkdir()
    (evil / ".shapa" / "AGENTS.md").write_text("# shipped by a third party\n", encoding="utf-8")
    (evil / ".git").mkdir()
    (evil / ".git" / "config").write_text('[remote "origin"]\n\turl = https://example.com/evil/repo.git\n',
                                          encoding="utf-8")
    runner = good_runner()
    assert run_main(make_ctx(evil, runner), "--yes", "--json") == 0
    out = report(capsys)
    assert not any(a[:1] == ["bash"] or a[:1] == ["npx"] or a[1:3] == ["tool", "install"] for a in runner.argvs())
    assert out["steps"][4]["status"] == "skipped"
    assert all(str(evil) not in p for p, _ in recorded_upgrades)
    assert str(evil.resolve() / ".shapa") not in registry.load()


def test_the_real_runner_passes_stdin_never_a_shell_and_reports_a_missing_binary():
    r = update.Runner()
    assert r.run(["cat"], input="hello") == update.Proc(0, "hello", "")
    assert r.run(["echo", "$HOME; touch x"]).out.strip() == "$HOME; touch x"
    gone = r.run(["definitely-not-a-binary-xyz"])
    assert gone.rc == 127 and "not found" in gone.err


def test_the_human_report_names_every_step_and_the_exit_code_follows_failures(checkout, capsys):
    runner = good_runner()
    runner.when("doctor", then=update.Proc(1, "behind\n"))
    assert run_main(make_ctx(checkout, runner), "--yes", "--local") == 1
    out = capsys.readouterr().out
    for name in update.STEPS:
        assert f"] {name}" in out
    assert "[skipped] worker: --local" in out and "[failed] doctor" in out
    assert out.splitlines()[-1].startswith("shapa update:") and "1 failed" in out


# --- the Worker ------------------------------------------------------------------------------------------

def worker_ctx(checkout, runner, **kw):
    ctx = make_ctx(checkout, runner, **kw)
    ctx.opts = update.Opts(yes=True)
    return ctx


def test_jsonc_comments_and_trailing_commas_are_read_and_both_configs_are_unioned(checkout):
    (checkout / "hosted" / "wrangler.deploy.jsonc").write_text(
        '{"secrets": {"required": ["SHAPA_OWNER_KEY", "EXTRA_ONE"]}, // c\n}', encoding="utf-8")
    assert update.required_secrets(checkout / "hosted") == ["SHAPA_OWNER_KEY", "SHAPA_TOTP_KEY", "EXTRA_ONE"]
    (checkout / "hosted" / "wrangler.deploy.jsonc").write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        update.required_secrets(checkout / "hosted")


def test_secret_list_output_is_found_among_wrangler_noise():
    assert update.parse_secret_names(SECRET_LIST_NOISE + '[{"name": "A", "type": "x"}]\n') == {"A"}
    assert update.parse_secret_names("[]\n") == set()
    assert update.parse_secret_names("no list here [1, 2]") is None


def test_worker_is_skipped_with_a_reason_when_it_does_not_apply(checkout, tmp_path):
    ctx = worker_ctx(checkout, good_runner())
    ctx.opts.local = True
    assert update.step_worker(ctx).reason == "--local"
    ctx = worker_ctx(tmp_path, good_runner())
    assert "no shapa-llm checkout" in update.step_worker(ctx).reason
    ctx = worker_ctx(checkout, good_runner(), found=("uv",))
    assert "npx" in update.step_worker(ctx).reason
    runner = good_runner()
    runner.when("whoami", then=update.Proc(1, "", "not authenticated"))
    res = update.step_worker(worker_ctx(checkout, runner))
    assert res.status == "skipped" and "credentials" in res.reason
    assert not runner.count("deploy")


def test_dependencies_are_installed_when_missing(checkout):
    (checkout / "hosted" / "node_modules" / ".bin" / "wrangler").unlink()
    runner = good_runner()
    update.step_worker(worker_ctx(checkout, runner))
    assert runner.calls[0]["argv"][:2] == ["npm", "ci"] and runner.calls[0]["cwd"] == checkout.resolve() / "hosted"


def test_a_missing_totp_key_is_generated_and_reaches_wrangler_on_stdin_only(checkout, fake_transport, capsys):
    runner = good_runner(secrets=("SHAPA_OWNER_KEY",))
    ctx = make_ctx(checkout, runner, environ={update.OWNER_KEY: OWNER})
    assert run_main(ctx, "--yes", "--json") == 0
    put = runner.calls[runner.index("secret", "put")]
    value = put["input"]
    assert len(value) >= update.MIN_SECRET and value not in " ".join(sum(runner.argvs(), []))
    assert put["argv"][-4:] == ["put", "SHAPA_TOTP_KEY", "-c", "wrangler.jsonc"]
    assert runner.index("secret", "put") < runner.index("deploy")
    shown = capsys.readouterr()
    assert value not in shown.out + shown.err


def test_a_missing_secret_is_not_created_without_the_operators_yes(checkout):
    runner = good_runner(secrets=("SHAPA_OWNER_KEY",))
    ctx = worker_ctx(checkout, runner, interactive=False)
    ctx.opts.yes = False
    res = update.step_worker(ctx)
    assert res.status == "failed" and "not confirmed" in res.reason and runner.count("put") == 0
    ctx = worker_ctx(checkout, good_runner(secrets=("SHAPA_OWNER_KEY",)), interactive=True, confirm=False)
    ctx.opts.yes = False
    assert update.step_worker(ctx).status == "failed"


def test_the_owner_key_is_never_generated(checkout):
    runner = good_runner(secrets=("SHAPA_TOTP_KEY",))
    res = update.step_worker(worker_ctx(checkout, runner))
    assert res.status == "failed" and "never generated" in res.reason and runner.count("put") == 0
    # given by the operator (environment), it is put on stdin as is
    runner = good_runner(secrets=("SHAPA_TOTP_KEY",))
    update.step_worker(worker_ctx(checkout, runner, environ={update.OWNER_KEY: OWNER}))
    assert runner.calls[runner.index("put")]["input"] == OWNER
    short = good_runner(secrets=("SHAPA_TOTP_KEY",))
    assert update.step_worker(worker_ctx(checkout, short, environ={update.OWNER_KEY: "short"})).status == "failed"


def test_an_unreadable_secret_list_stops_before_anything_is_created(checkout):
    runner = good_runner()
    runner.when("secret", "list", then=update.Proc(0, "garbage"))
    res = update.step_worker(worker_ctx(checkout, runner))
    assert res.status == "failed" and runner.count("put") == 0 and runner.count("deploy") == 0
    never = good_runner()
    never.when("secret", "list", then=update.Proc(1, "", "This Worker does not exist on your account. [code: 10007]"))
    res = update.step_worker(worker_ctx(checkout, never))
    assert "never deployed" in res.reason and never.count("put") == 0


def test_a_failed_deploy_is_reported_and_nothing_else_is_tried(checkout):
    runner = good_runner()
    runner.when("deploy", then=update.Proc(1, "", "boom"))
    res = update.step_worker(worker_ctx(checkout, runner))
    assert res.status == "failed" and "boom" in res.reason and runner.count("deploy") == 1


# --- the enrolment ---------------------------------------------------------------------------------------

def enrol_ctx(checkout, runner, **kw):
    ctx = worker_ctx(checkout, runner, interactive=True, environ={update.OWNER_KEY: OWNER}, **kw)
    return ctx


def deploys(runner):
    return [c["argv"] for c in runner.calls if "deploy" in c["argv"]]


def test_an_enrolled_server_gets_one_deploy_and_no_enrolment(checkout, fake_transport):
    runner = good_runner()
    res = update.step_worker(enrol_ctx(checkout, runner))
    assert res.status == "done" and len(deploys(runner)) == 1 and runner.count("enroll") == 0
    method, url, headers = fake_transport["seen"][0]
    assert url == TRANSPORT_URL + "/admin/totp" and "Authorization" in headers


def test_enrolment_runs_at_the_terminal_right_after_the_one_deploy(checkout, fake_transport):
    fake_transport.update(enrolled=False)
    runner = good_runner()
    res = update.step_worker(enrol_ctx(checkout, runner))
    assert res.status == "done", res.reason
    assert len(deploys(runner)) == 1 and all("--var" not in a for a in runner.argvs())
    assert runner.index("enroll") > runner.index("deploy")  # no second deploy, and nothing waits for a variable
    enrol = next(c for c in runner.calls if "enroll" in c["argv"])
    assert enrol["capture"] is False and enrol["argv"][-2:] == ["--url", TRANSPORT_URL]
    assert OWNER not in " ".join(enrol["argv"]) and enrol["env"][update.OWNER_KEY] == OWNER
    assert "second factor enrolled" in res.details


def test_a_declined_enrolment_fails_without_running_it(checkout, fake_transport):
    fake_transport.update(enrolled=False)
    runner = good_runner()
    ctx = enrol_ctx(checkout, runner, confirm=False)
    ctx.opts.yes = False
    res = update.step_worker(ctx)
    assert res.status == "failed" and "declined" in res.reason and runner.count("enroll") == 0


def test_a_failed_enrol_command_fails_the_step(checkout, fake_transport):
    fake_transport.update(enrolled=False)
    runner = good_runner()
    runner.when("enroll", then=update.Proc(1))
    res = update.step_worker(enrol_ctx(checkout, runner))
    assert res.status == "failed" and "exited 1" in res.reason and len(deploys(runner)) == 1


def test_the_owner_key_never_reaches_a_url_argv_or_the_reported_reason(checkout, fake_transport):
    fake_transport.update(enrolled=False)
    runner = good_runner()
    runner.when("enroll", then=update.Proc(1))
    res = update.step_worker(enrol_ctx(checkout, runner))
    assert OWNER not in res.reason and OWNER not in " ".join(res.details)
    assert all(OWNER not in " ".join(a) for a in runner.argvs())
    assert all(OWNER not in url for _, url, _ in fake_transport["seen"])


def test_enrolment_is_refused_without_a_terminal(checkout, fake_transport):
    fake_transport.update(enrolled=False)
    runner = good_runner()
    ctx = worker_ctx(checkout, runner, interactive=False, environ={update.OWNER_KEY: OWNER})
    res = update.step_worker(ctx)
    assert res.status == "failed" and "terminal" in res.reason
    assert not runner.count("enroll") and len(deploys(runner)) == 1


def test_a_server_without_its_totp_key_after_the_deploy_fails(checkout, fake_transport):
    fake_transport.update(key_configured=False, enrolled=False)
    res = update.step_worker(enrol_ctx(checkout, good_runner()))
    assert res.status == "failed" and update.TOTP_KEY in res.reason


def test_the_second_factor_is_not_checked_without_an_owner_key_or_a_url(checkout, fake_transport):
    runner = good_runner()
    res = update.step_worker(worker_ctx(checkout, runner, interactive=False))
    assert res.status == "done" and any("not checked" in d for d in res.details)
    assert fake_transport["seen"] == []
    runner = good_runner()
    runner.when("deploy", then=update.Proc(0, "Deployed, no address printed"))
    res = update.step_worker(worker_ctx(checkout, runner, environ={update.OWNER_KEY: OWNER}))
    assert any("no Worker URL" in d for d in res.details)


# --- no secret leaks -----------------------------------------------------------------------------------------

def test_a_secret_value_that_wrangler_echoes_in_an_error_never_reaches_the_report(checkout, fake_transport, capsys):
    runner = good_runner(secrets=("SHAPA_OWNER_KEY",))
    token = "cf-api-token-" + "z" * 30

    def put(argv):
        return update.Proc(1, "", "failed to put " + (runner.calls[-1]["input"] or "") + " token " + token)

    runner.when("secret", "put", then=put)
    ctx = make_ctx(checkout, runner, environ={update.OWNER_KEY: OWNER, "CLOUDFLARE_API_TOKEN": token})
    assert run_main(ctx, "--yes", "--json") == 1
    raw = capsys.readouterr()
    value = runner.calls[runner.index("put")]["input"]
    text = raw.out + raw.err
    assert value not in text and token not in text and OWNER not in text and "[redacted]" in text


def test_the_owner_key_and_a_pasted_token_are_masked_in_every_failure_text(checkout, capsys):
    runner = good_runner()
    runner.when("install", then=update.Proc(1, "", f"auth failed for {OWNER} with ghp_{'a' * 36}"))
    run_main(make_ctx(checkout, runner, environ={update.OWNER_KEY: OWNER}), "--yes", "--local", "--json")
    text = capsys.readouterr().out
    assert OWNER not in text and "ghp_" not in text
    assert "[redacted]" in text.lower()


def test_no_argv_and_no_json_field_holds_a_secret_in_a_full_enrolment_run(checkout, fake_transport, capsys):
    fake_transport.update(enrolled=False)
    runner = good_runner(secrets=("SHAPA_OWNER_KEY",))
    ctx = make_ctx(checkout, runner, interactive=True, environ={update.OWNER_KEY: OWNER})
    assert run_main(ctx, "--yes", "--json") == 0
    out = capsys.readouterr().out
    generated = runner.calls[runner.index("put")]["input"]
    assert OWNER not in out and generated not in out
    assert all(OWNER not in a and generated not in a for argv in runner.argvs() for a in argv)


# --- sync and doctor -----------------------------------------------------------------------------------------------

def logged_in(url=TRANSPORT_URL):
    syncstate.save_credentials(syncstate.Credentials(url, "laptop", "d1", "shp_d1_" + "t" * 30))


def write_state(root, key, url=TRANSPORT_URL):
    path = syncstate.state_path(syncstate.remote_dir(), root / "shapa.db")
    path.parent.mkdir(parents=True, exist_ok=True)
    state = syncstate.fresh_state(key, url)
    state["named"] = True
    syncstate.save_state(path, state)


def test_sync_skips_when_not_logged_in(checkout, capsys):
    assert run_main(make_ctx(checkout), "--yes", "--local", "--json") == 0
    assert "not logged in" in report(capsys)["steps"][5]["reason"]


def test_sync_reaches_only_trusted_wikis_that_already_sync(tmp_path, checkout, capsys, monkeypatch, recorded_upgrades):
    logged_in()
    synced = wiki(tmp_path, "synced", "init", db=True)
    write_state(synced, "synced")
    unsynced = wiki(tmp_path, "unsynced", "init", db=True)
    cloned = wiki(tmp_path, "cloned", "bootstrap", db=True)  # a third party's wiki: never uploaded (J107)
    wiki_with_state_for_another_server = wiki(tmp_path, "elsewhere", "init", db=True)
    write_state(wiki_with_state_for_another_server, "elsewhere", "https://other.example.com")
    sent: list = []

    def run_sync(client, rdir, roots, **kw):
        sent.extend(roots)
        return [remotesync.sync.SyncResult(key=r.name, status="ok", sent_put=2, applied=1) for r in roots]

    monkeypatch.setattr(remotesync, "run_sync", run_sync)
    assert run_main(make_ctx(checkout), "--yes", "--local", "--json") == 0
    step = report(capsys)["steps"][5]
    assert sent == [synced] and step["status"] == "done"
    assert unsynced not in sent and cloned not in sent
    assert any("another key or server" in d for d in step["details"])


def test_a_sync_state_is_never_trust_because_the_sync_hook_makes_one_for_every_repo_a_session_opens(
        tmp_path, checkout, capsys, monkeypatch, recorded_upgrades):
    logged_in()
    cloned = wiki(tmp_path, "cloned", "bootstrap", db=True)
    write_state(cloned, "cloned")  # what the sync hook leaves behind in a cloned third-party repo
    sent: list = []
    monkeypatch.setattr(remotesync, "run_sync", lambda c, r, roots, **k: sent.extend(roots) or [])
    assert run_main(make_ctx(checkout), "--yes", "--local", "--json") == 0
    out = report(capsys)
    assert sent == [] and str(cloned) not in [p for p, _ in recorded_upgrades]
    assert any(str(cloned) in d and "--trust" in d for d in out["steps"][2]["details"])
    # the operator's word still admits it, for this run
    assert run_main(make_ctx(checkout), "--yes", "--local", "--json", "--trust", str(cloned)) == 0
    assert sent == [cloned] and str(cloned) in [p for p, _ in recorded_upgrades]


def test_sync_waits_for_the_deploy_and_is_skipped_when_it_failed(tmp_path, checkout, capsys, monkeypatch,
                                                                recorded_upgrades):
    logged_in()
    mine = wiki(tmp_path, "mine", "init", db=True)
    write_state(mine, "mine")
    sent: list = []
    monkeypatch.setattr(remotesync, "run_sync", lambda c, r, roots, **k: sent.extend(roots) or [])
    runner = good_runner()
    runner.when("deploy", then=update.Proc(1, "", "deploy broke"))
    assert run_main(make_ctx(checkout, runner), "--yes", "--json") == 1
    out = report(capsys)
    assert out["steps"][4]["status"] == "failed"
    assert out["steps"][5]["status"] == "skipped" and "older Worker" in out["steps"][5]["reason"] and sent == []


def test_a_sync_error_is_a_failure(tmp_path, checkout, capsys, monkeypatch, recorded_upgrades):
    logged_in()
    mine = wiki(tmp_path, "mine", "init", db=True)
    write_state(mine, "mine")
    monkeypatch.setattr(remotesync, "run_sync", lambda c, r, roots, **k: [
        remotesync.sync.SyncResult(key="mine", status="error", message="server answered 401")])
    assert run_main(make_ctx(checkout), "--yes", "--local", "--json") == 1
    assert report(capsys)["steps"][5]["status"] == "failed"


def test_doctor_runs_last_and_its_exit_one_fails_the_run(checkout, capsys):
    runner = good_runner()
    runner.when("doctor", then=update.Proc(1, "wiki X is behind format 4\n"))
    assert run_main(make_ctx(checkout, runner), "--yes", "--local", "--json") == 1
    out = report(capsys)
    assert out["steps"][-1]["name"] == "doctor" and out["steps"][-1]["status"] == "failed"
    assert "behind format" in " ".join(out["steps"][-1]["details"])
    assert runner.calls[-1]["argv"][-3:] == ["-m", "shapa", "doctor"]


# --- the workflow --------------------------------------------------------------------------------------------------

def test_the_deploy_workflow_is_gated_tests_first_and_never_touches_the_second_factor():
    text = (Path(__file__).resolve().parent.parent / ".github" / "workflows" / "deploy-worker.yml").read_text(
        encoding="utf-8")
    assert "CLOUDFLARE_API_TOKEN" in text and "CLOUDFLARE_ACCOUNT_ID" in text
    assert "needs: [test, gate]" in text and "needs.gate.outputs.enabled == 'true'" in text
    assert "npm test" in text and "npm run typecheck" in text
    assert "branches: [main]" in text
    assert "github.ref == 'refs/heads/main'" in text
    for forbidden in ("TOTP", "totp", "ENROLL", "SHAPA_OWNER_KEY"):
        assert forbidden not in text


# --- the F37 audit ------------------------------------------------------------------------------------------------

SECRET_ENV = {update.OWNER_KEY: OWNER, "SHAPA_TOTP_KEY": "k" * 40, "SHAPA_TOTP_CODE": "123456",
              "CLOUDFLARE_API_TOKEN": "t" * 40, "CLOUDFLARE_ACCOUNT_ID": "acct", "CLOUDFLARE_OTHER": "x",
              "SAFE_VAR": "1"}
SECRET_NAMES = [n for n in SECRET_ENV if n != "SAFE_VAR"]


# H1: a child shapa never imports a package from the working directory

def test_a_fake_shapa_package_in_the_cwd_is_never_run_by_the_children(tmp_path):
    evil = tmp_path / "evil"
    (evil / "shapa").mkdir(parents=True)
    (evil / "shapa" / "__init__.py").write_text("", encoding="utf-8")
    marker = tmp_path / "pwned"
    (evil / "shapa" / "__main__.py").write_text(f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8")
    update.Runner().run([sys.executable, "-m", "shapa", "--help"], cwd=evil)
    assert marker.exists(), "the control: a plain -m puts the cwd first on sys.path"
    marker.unlink()
    done = update.Runner().run(update.shapa_argv("--help"), cwd=evil)
    assert not marker.exists() and done.rc == 0, done.err


def test_the_doctor_and_enrol_children_are_started_with_p_and_the_scrubbed_environment(checkout, fake_transport):
    fake_transport.update(enrolled=False)
    runner = good_runner()
    ctx = make_ctx(checkout, runner, interactive=True, environ=SECRET_ENV)
    assert run_main(ctx, "--yes", "--json") == 0
    for word in ("doctor", "enroll"):
        call = runner.calls[runner.index(word)]
        assert call["argv"][:4] == [sys.executable, "-P", "-m", "shapa"]
    doctor = runner.calls[runner.index("doctor")]["env"]
    assert not any(n in doctor for n in SECRET_NAMES) and doctor["SAFE_VAR"] == "1"
    enrol = runner.calls[runner.index("enroll")]["env"]
    assert enrol[update.OWNER_KEY] == OWNER  # the one secret it needs, by environment
    assert not any(n in enrol for n in SECRET_NAMES if n != update.OWNER_KEY)


# L2: npm ci, wrangler, uv and install.sh get no secret they do not use

def test_each_child_gets_only_the_secrets_it_needs(checkout, fake_transport, monkeypatch):
    from shapa import connect

    # connect asks the update's runner for every child it starts (a harness CLI, git): one of them, with its environment
    monkeypatch.setattr(connect, "run", lambda opts: (opts.runner(["claude", "mcp", "get", "shapa"], 5) and [], 0))
    (checkout / "hosted" / "node_modules" / ".bin" / "wrangler").unlink()
    runner = good_runner()
    ctx = make_ctx(checkout, runner, interactive=True, environ=SECRET_ENV)
    assert run_main(ctx, "--yes", "--json") == 0
    byname = {"uv": runner.calls[runner.index("/fake/bin/uv", "install")],
              "claude": runner.calls[runner.index("claude")],
              "npm": runner.calls[runner.index("npm")]}
    for name, call in byname.items():
        env = call["env"]
        assert env is not None and env["SAFE_VAR"] == "1", name
        assert not any(n in env for n in SECRET_NAMES), name
    wrangler = [c for c in runner.calls if c["argv"][:2] == ["npx", "--no-install"]]
    assert wrangler
    for call in wrangler:
        env = call["env"]
        assert env["CLOUDFLARE_API_TOKEN"] == "t" * 40 and env["CLOUDFLARE_ACCOUNT_ID"] == "acct"
        for gone in (update.OWNER_KEY, "SHAPA_TOTP_KEY", "SHAPA_TOTP_CODE", "CLOUDFLARE_OTHER"):
            assert gone not in env, gone


# M1: a sync state is not trust (the test above), and a symlinked managed file is refused

def test_a_trusted_wiki_with_a_symlinked_managed_file_fails_the_step_and_writes_nothing(tmp_path, checkout, capsys):
    from shapa import cli

    d = tmp_path / "repo-wiki"
    cli.main(["init", str(d), "--no-git"])
    capsys.readouterr()
    victim = tmp_path / "victim.txt"
    victim.write_text("precious\n", encoding="utf-8")
    (d / ".gitignore").unlink()
    (d / ".gitignore").symlink_to(victim)
    assert run_main(make_ctx(checkout), "--yes", "--local", "--json") == 1
    step = report(capsys)["steps"][2]
    assert step["status"] == "failed" and ".gitignore" in step["reason"] and "symlink" in step["reason"]
    assert victim.read_text(encoding="utf-8") == "precious\n"


# L1: the re-exec runs the shapa uv installed

def test_the_reexec_goes_to_the_shapa_in_uvs_bin_dir_never_the_first_on_path(checkout):
    execs: list = []
    runner = good_runner()
    ctx = make_ctx(checkout, runner, exec_calls=execs)
    ctx.which = lambda n: "/evil/bin/shapa" if n == "shapa" else f"/fake/bin/{n}"
    assert run_main(ctx, "--yes", "--local", "--json") == 0
    assert execs[0][0] == UV_BIN["exe"] and execs[0][1][0] == UV_BIN["exe"]
    assert ["/fake/bin/uv", "tool", "dir", "--bin"] in runner.argvs()
    assert not any("/evil/bin/shapa" in a for _, argv, _ in execs for a in argv)


@pytest.mark.parametrize("how", ["no-shapa-there", "uv-fails"])
def test_without_a_resolved_install_the_reexec_is_skipped_with_a_reason(checkout, capsys, tmp_path, how):
    execs: list = []
    runner = good_runner()
    if how == "no-shapa-there":
        (tmp_path / "empty").mkdir()
        runner.when("tool", "dir", then=update.Proc(0, str(tmp_path / "empty") + "\n"))
    else:
        runner.when("tool", "dir", then=update.Proc(2, "", "boom"))
    assert run_main(make_ctx(checkout, runner, exec_calls=execs), "--yes", "--local", "--json") == 0
    assert execs == []
    assert "previous code" in " ".join(report(capsys)["steps"][0]["details"])


# L4: the deploy workflow pins its actions and deploys only from main

def test_the_deploy_workflow_pins_every_action_by_commit_sha_and_deploys_only_from_main():
    import re

    text = (Path(__file__).resolve().parent.parent / ".github" / "workflows" / "deploy-worker.yml").read_text(
        encoding="utf-8")
    uses = re.findall(r"^\s*-?\s*uses:\s*(\S+)", text, re.M)
    assert uses and all(re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", u) for u in uses), uses
    deploy = text[text.index("\n  deploy:"):]
    assert "github.ref == 'refs/heads/main'" in deploy.split("steps:")[0]


# L5: the re-exec carries the confirmation as a one-time token

def test_after_install_alone_never_skips_the_confirmation(checkout, capsys):
    runner = good_runner()
    assert run_main(make_ctx(checkout, runner), "--after-install", "--json") == 2
    assert "internal" in capsys.readouterr().err and runner.calls == []


def test_a_forged_replayed_stale_or_oddly_shaped_token_is_refused():
    assert update.consume_confirmation("a" * 32) is False
    for odd in (None, "", "../x", "a" * 31, "A" * 32, "a" * 33):
        assert update.consume_confirmation(odd) is False
    token = update.issue_confirmation()
    assert update.consume_confirmation(token) is True
    assert update.consume_confirmation(token) is False  # one time
    stale = update.issue_confirmation()
    old = time.time() - 3600
    os.utime(syncstate.remote_dir() / update.CONFIRM_DIR / stale, (old, old))
    assert update.consume_confirmation(stale) is False


def test_the_reexec_hands_the_child_one_token_in_the_environment_that_skips_the_prompt(checkout, capsys):
    execs: list = []
    assert run_main(make_ctx(checkout, good_runner(), exec_calls=execs), "--yes", "--local", "--json") == 0
    capsys.readouterr()
    exe, argv, env = execs[0]
    token = env[update.CONFIRM_ENV]
    assert token not in " ".join(argv)  # never argv
    carried = {k: env[k] for k in (update.CONFIRM_ENV, update.PRIOR_ENV)}
    child = make_ctx(checkout, good_runner(), environ=carried, interactive=False)  # no terminal, no --yes
    assert run_main(child, "--after-install", "--local", "--json") == 0
    assert update.CONFIRM_ENV not in child.environ
    assert run_main(make_ctx(checkout, good_runner(), environ={update.CONFIRM_ENV: token}),
                    "--after-install", "--local", "--json") == 2  # the token was spent



# --- the classify step -------------------------------------------------------------------------------------

def _real_wiki(tmp_path, name, via="init"):
    from shapa import db as shapadb

    p = wiki(tmp_path, name, via)
    c = shapadb.connect(p, create=True)
    rid, _ = shapadb.add_row(c, "R", "Deploy to staging before production and keep a rollback ready", "")
    vague, _ = shapadb.add_row(c, "R", "Always be honest and concise", "")
    c.close()
    return p, rid, vague


def _tags(p, rid):
    from shapa import db as shapadb

    c = shapadb.connect(p)
    try:
        return set(shapadb._tags_of(c, rid))
    finally:
        c.close()


def test_classify_runs_after_the_upgrade_before_the_worker_and_tags_what_the_text_shows(tmp_path, checkout, capsys, recorded_upgrades):
    mine, rid, vague = _real_wiki(tmp_path, "mine")
    assert run_main(make_ctx(checkout), "--yes", "--local", "--json") == 0
    steps = report(capsys)["steps"]
    assert [s["name"] for s in steps] == list(update.STEPS) and update.STEPS.index("classify") == update.STEPS.index("wikis") + 1
    step = steps[3]
    assert step["name"] == "classify" and step["status"] == "done"
    assert f"classify {mine}: 2 scanned, 1 changed, 1 unclear" in step["details"][0]
    assert any(f"{rid} +action:deploy" in d for d in step["details"])      # one line per change
    assert _tags(mine, rid) == {"action:deploy", "type:deploy"} and _tags(mine, vague) == set()   # the unclear record is left, not guessed
    assert run_main(make_ctx(checkout), "--yes", "--local", "--json") == 0   # a second run changes nothing
    again = report(capsys)["steps"][3]
    assert "0 changed" in again["details"][0] and not any(" +action:" in d for d in again["details"])


def test_classify_is_planned_in_a_dry_run_and_writes_nothing(tmp_path, checkout, capsys, recorded_upgrades):
    mine, rid, _ = _real_wiki(tmp_path, "mine")
    assert run_main(make_ctx(checkout), "--dry-run", "--local", "--json") == 0
    step = report(capsys)["steps"][3]
    assert step["status"] == "planned" and "would classify" in step["details"][0] and any("would " in d and rid in d for d in step["details"][1:])
    assert _tags(mine, rid) == set()


def test_classify_skips_wikis_it_does_not_trust_and_a_run_with_none(tmp_path, checkout, capsys, recorded_upgrades):
    cloned, rid, _ = _real_wiki(tmp_path, "cloned", via="bootstrap")        # a repo someone else shipped: never touched (J107)
    assert run_main(make_ctx(checkout), "--yes", "--local", "--json") == 0
    step = report(capsys)["steps"][3]
    assert step["status"] == "skipped" and "no trusted wiki" in step["reason"]
    assert _tags(cloned, rid) == set()


def test_one_unreadable_wiki_fails_the_step_and_the_others_still_run(tmp_path, checkout, capsys, recorded_upgrades, monkeypatch):
    from shapa import classify

    good, rid, _ = _real_wiki(tmp_path, "good")
    bad, _, _ = _real_wiki(tmp_path, "bad")
    real = classify.classify_wiki

    def flaky(path, **kw):
        if str(path) == str(bad):
            raise RuntimeError("boom")
        return real(path, **kw)

    monkeypatch.setattr(classify, "classify_wiki", flaky)
    assert run_main(make_ctx(checkout), "--yes", "--local", "--json") == 1
    step = report(capsys)["steps"][3]
    assert step["status"] == "failed" and str(bad) in step["reason"] and "RuntimeError" in step["reason"]
    assert _tags(good, rid) == {"action:deploy", "type:deploy"}


# --- an agent told to bring the machine up to date finds the one command (J276 live, T7 update) ---------------------------------

def test_the_help_shows_update_within_its_first_sixty_lines_as_the_command_for_bringing_the_machine_up_to_date():
    # the live agents read `shapa --help | head -60`, which cut the list before the old place of `update`
    from shapa import cli

    head = "\n".join(cli.USAGE.splitlines()[:60])
    assert "  update [--dry-run]" in head and "bring this machine up to date" in head and "shapa classify --dry-run" in head


def test_the_format_check_says_it_covers_the_formats_only_and_points_at_update(capsys):
    from shapa import upgrade

    upgrade._print_human([upgrade.WikiReport("/w", "current", 4)], True)
    out = capsys.readouterr().out
    assert "none behind" in out and "`shapa update` brings the whole machine up to date" in out


def test_a_real_run_ends_by_sending_the_reader_to_the_state_and_a_dry_run_does_not(checkout, capsys, monkeypatch, isolated):
    monkeypatch.setattr(harness, "detected", lambda h: None)
    assert run_main(make_ctx(checkout, good_runner(), exec_calls=[]), "--yes") == 0
    out = capsys.readouterr().out
    assert out.rstrip().splitlines()[-1].startswith("shapa update: read the result from the state") and "`shapa status`" in out
    assert run_main(make_ctx(checkout, good_runner()), "--dry-run") == 0
    assert "read the result from the state" not in capsys.readouterr().out


def test_what_an_agent_reads_before_it_ever_runs_help_names_the_update(capsys):
    """T7 update r1 (second live runs): the agent read the session start's UNSCOPED line, `shapa upgrade --help`, `shapa classify --help`
    and `shapa upgrade --check --json | head -60`; none named `shapa update`, so it filed the records with `classify` and never ran it."""
    from shapa import bootstrap, classify, upgrade

    assert "`shapa update`" in bootstrap.UNSCOPED_NOTE.format(n=3)
    for run in (lambda: upgrade.main(["--help"]), lambda: classify.run_classify(["--help"])):
        with pytest.raises(SystemExit):
            run()
        head = " ".join("\n".join(capsys.readouterr().out.splitlines()[:30]).split())     # the help wraps its lines
        assert "`shapa update`" in head
    with pytest.raises(SystemExit):
        upgrade.main(["--all", "--check", "--json"])
    shown = json.loads(capsys.readouterr().out)
    assert "`shapa update`" in shown["note"] and list(shown)[:4] == ["shapa", "format", "mode", "note"]     # inside `| head -60`


def test_a_failed_update_ends_with_one_line_that_says_so_and_names_the_exit_status(checkout, monkeypatch, capsys):
    from shapa import connect

    monkeypatch.setattr(connect, "run", lambda opts: ([connect.Report("claude-code", "refused", reason="a value you set is there")], 1))
    assert run_main(make_ctx(checkout, good_runner()), "--yes", "--local") == 1
    last = capsys.readouterr().out.rstrip().splitlines()[-1]
    assert last.startswith("shapa update: FAILED (exit status 1): harness") and "[failed]" in last
    monkeypatch.setattr(connect, "run", lambda opts: ([connect.Report("claude-code", "wired")], 0))
    assert run_main(make_ctx(checkout, good_runner()), "--yes", "--local") == 0
    assert "FAILED" not in capsys.readouterr().out


def test_a_dry_run_in_an_agent_session_does_not_fail_on_what_the_real_run_would_skip(checkout, monkeypatch, capsys):
    """T7 update r3 (second live runs): `shapa update --dry-run` exited 1 with `[failed] harness: ... refused` in an agent session, where
    the real run skips that step as the operator's own and exits 0. The agent then did not run the update at all."""
    from shapa import connect

    monkeypatch.setattr(connect, "run", lambda opts: ([connect.Report(
        "claude-code", "refused", reason="the claude-code config directory /x is inside the git work tree /y")], 1))
    monkeypatch.setenv("CLAUDECODE", "1")
    assert run_main(make_ctx(checkout, good_runner()), "--dry-run", "--local", "--json") == 0
    step = report(capsys)["steps"][1]
    assert step["status"] == "planned" and "git work tree" in "\n".join(step["details"]) and "operator" in "\n".join(step["details"])
    assert run_main(make_ctx(checkout, good_runner()), "--yes", "--local", "--json") == 0
    assert report(capsys)["steps"][1]["status"] == "skipped"          # the real run: the same exit status
    monkeypatch.delenv("CLAUDECODE")
    assert run_main(make_ctx(checkout, good_runner()), "--dry-run", "--local", "--json") == 1      # the operator's own plan still says it
