"""`shapa batch FILE`: a file of shapa commands run in this process, checked whole before any line runs."""

import json
import os
import subprocess
import sys

import pytest

from shapa import batch, cli, db

CHECKOUT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def wiki(tmp_path, monkeypatch):
    """A temporary wiki every line of a file writes to, never a real one."""
    path = tmp_path / "wiki"
    cli.main(["init", str(path)])
    monkeypatch.setenv("SHAPA_MEMORY", str(path))
    monkeypatch.chdir(tmp_path)
    return path


def memories(wiki):
    conn = db.connect(wiki)
    try:
        return [row[0] for row in conn.execute("SELECT summary FROM mri WHERE kind = 'M' ORDER BY rowid")]
    finally:
        conn.close()


def write(tmp_path, *lines, name="commands.txt"):
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def run(path, *flags, capsys):
    try:
        batch.main([path, *flags])
        code = 0
    except SystemExit as stop:
        code = stop.code
    out = capsys.readouterr()
    return code, out.out, out.err


FAILING = "shapa row edit R9999 --summary x --scope global"


def add(text):
    return f"shapa row add M '{text}' --scope global"


# --- a mixed file ---------------------------------------------------------------------------------------


def test_a_mixed_file_runs_in_order_and_reports_each_line(tmp_path, wiki, capsys):
    path = write(tmp_path, "# a comment", "", add("first"), "  # indented comment", add("second"), add("third"))
    code, out, _ = run(path, "--json", capsys=capsys)
    report = json.loads(out)
    assert code == 0
    assert [line["line"] for line in report["lines"]] == [3, 5, 6]
    assert [line["exit"] for line in report["lines"]] == [0, 0, 0]
    assert report["lines"][0]["command"] == add("first")
    assert report["totals"] == {"commands": 3, "ran": 3, "ok": 3, "failed": 0, "skipped": 0}
    assert memories(wiki) == ["first", "second", "third"]
    assert "M3" in report["lines"][2]["output"]


def test_the_text_report_names_each_line_its_exit_code_and_the_totals(tmp_path, wiki, capsys):
    code, out, _ = run(write(tmp_path, add("one")), capsys=capsys)
    assert code == 0
    assert "line 1: shapa row add M 'one' --scope global -> exit 0" in out
    assert "1 command(s), 1 ran, 1 ok, 0 failed" in out


def test_the_reported_command_is_cut_at_120_characters(tmp_path, wiki, capsys):
    long = add("x" * 300)
    code, out, _ = run(write(tmp_path, long), "--json", capsys=capsys)
    assert code == 0
    assert report_commands(out) == [long[:120]]


def report_commands(out):
    return [line["command"] for line in json.loads(out)["lines"]]


def test_quoted_operators_and_dollar_in_single_quotes_are_data(tmp_path, wiki, capsys):
    text = "a; b && c | d > e $(f) `g` $HOME"
    code, _, _ = run(write(tmp_path, f"shapa row add M '{text}' --scope global"), capsys=capsys)
    assert code == 0
    assert memories(wiki) == [text]


def test_double_quotes_without_dollar_or_backtick_are_fine(tmp_path, wiki, capsys):
    code, _, _ = run(write(tmp_path, 'shapa row add M "two; words" --scope global'), capsys=capsys)
    assert code == 0
    assert memories(wiki) == ["two; words"]


def test_crlf_line_endings_are_accepted(tmp_path, wiki, capsys):
    path = tmp_path / "crlf.txt"
    path.write_bytes((add("crlf") + "\r\n").encode())
    code, _, _ = run(str(path), capsys=capsys)
    assert code == 0
    assert memories(wiki) == ["crlf"]


# --- a failing line in the middle --------------------------------------------------------------------------


def test_a_failing_line_is_reported_and_the_run_continues(tmp_path, wiki, capsys):
    path = write(tmp_path, add("before"), FAILING, add("after"))
    code, out, _ = run(path, "--json", capsys=capsys)
    report = json.loads(out)
    assert code == 1
    assert [line["exit"] for line in report["lines"]] == [0, 2, 0]
    assert report["totals"] == {"commands": 3, "ran": 3, "ok": 2, "failed": 1, "skipped": 0}
    assert "R9999" in report["lines"][1]["output"]
    assert memories(wiki) == ["before", "after"]


def test_stop_on_error_skips_the_lines_after_the_failure(tmp_path, wiki, capsys):
    path = write(tmp_path, add("before"), FAILING, add("after"))
    code, out, _ = run(path, "--stop-on-error", "--json", capsys=capsys)
    report = json.loads(out)
    assert code == 1
    assert [line["exit"] for line in report["lines"]] == [0, 2]
    assert report["totals"]["skipped"] == 1
    assert memories(wiki) == ["before"]


def test_an_exception_in_a_command_is_a_failed_line_not_a_crash(tmp_path, wiki, capsys, monkeypatch):
    def boom(argv):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(cli, "main", boom)
    code, out, _ = run(write(tmp_path, "shapa row rm R1 --scope global"), "--json", capsys=capsys)
    assert code == 1
    assert json.loads(out)["lines"][0]["exit"] == 1
    assert "kaboom" in json.loads(out)["lines"][0]["output"]


def test_a_command_that_reads_stdin_gets_none(tmp_path, wiki, capsys, monkeypatch):
    seen = []

    def reader(argv):
        seen.append(sys.stdin.read())

    monkeypatch.setattr(cli, "main", reader)
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO("the orchestrator's input"))
    code, _, _ = run(write(tmp_path, "shapa row rm R1 --scope global"), capsys=capsys)
    assert code == 0
    assert seen == [""]
    assert sys.stdin.read() == "the orchestrator's input"


# --- dry run --------------------------------------------------------------------------------------------


def test_dry_run_checks_every_line_and_runs_none(tmp_path, wiki, capsys):
    code, out, _ = run(write(tmp_path, add("never")), "--dry-run", capsys=capsys)
    assert code == 0
    assert "nothing ran" in out
    assert memories(wiki) == []


def test_dry_run_of_a_bad_file_is_refused(tmp_path, wiki, capsys):
    code, _, err = run(write(tmp_path, add("ok"), "ls -l"), "--dry-run", capsys=capsys)
    assert code == 2
    assert "line 2" in err
    assert memories(wiki) == []


# --- refusals: the whole file, before anything runs -------------------------------------------------------


NOT_SHAPA = [
    "ls -l",
    "echo shapa",
    "/usr/bin/shapa where",
    "python3 -m shapa where",
    "SHAPA_MEMORY=/x shapa where",
    "sudo shapa where",
    "shapa2 where",
    "Shapa where",
]


@pytest.mark.parametrize("line", NOT_SHAPA)
def test_a_line_that_is_not_exactly_a_shapa_command_refuses_the_file(tmp_path, wiki, capsys, line):
    code, _, err = run(write(tmp_path, add("must not run"), line), capsys=capsys)
    assert code == 2
    assert "line 2" in err
    assert memories(wiki) == []


OPERATOR_LINES = [
    "shapa batch other.txt",
    "shapa connect",
    "shapa connect --uninstall",
    "shapa update --local",
    "shapa policy set sandbox.network off",
    "shapa policy --cwd . set x y",
    "shapa harness install",
    "shapa harness uninstall",
    "shapa harness watch",
    "shapa remote devices --mint x",
    "shapa remote devices --revoke-all",
    "shapa remote totp enroll",
    "shapa remote login --url https://example.com",
    "shapa remote sync",
    "shapa remote wikis --delete key",
    "shapa remote wikis --del key",
    "shapa remote wikis --d=key",
    "shapa maintain --prune",
    "shapa maintain --pru",
    "shapa maintain --resolve",
    "shapa heartbeat",
    "shapa stage set R1 0",
    "shapa stage clear R1",
    "shapa skill activate demo 2",
    "shapa skill mirror",
    "shapa learn import file.json --wiki x",
    "shapa hierarchy store hosted",
    "shapa repo stage 1",
    "shapa env run -- ls",
    "shapa env scrub",
    "shapa tool install",
    "shapa lifecycle prune",
    "shapa hook pretool --harness claude",
    "shapa commit",
    "shapa serve",
    "shapa mcp",
    "shapa init --global",
    "shapa init --glob",
    "shapa row list --prune",
    "shapa save totp enroll",
]


@pytest.mark.parametrize("line", OPERATOR_LINES)
def test_an_operator_only_line_refuses_the_file(tmp_path, wiki, capsys, line):
    code, _, err = run(write(tmp_path, add("must not run"), line), capsys=capsys)
    assert code == 2, line
    assert "line 2" in err
    assert memories(wiki) == []


@pytest.mark.parametrize("line", [
    "shapa row add M x --scope global; rm -rf /",
    "shapa row add M x --scope global && ls",
    "shapa row add M x --scope global || ls",
    "shapa row add M x --scope global | cat",
    "shapa row add M x --scope global > out.txt",
    "shapa row add M x --scope global >> out.txt",
    "shapa row add M x --scope global < in.txt",
    "shapa row add M x --scope global 2>&1",
    "shapa row add M x --scope global &",
    "shapa row add M x --scope global ;rm -rf /",
    "shapa row add M x --scope global;rm -rf /",
    "shapa row add M $(rm -rf /) --scope global",
    "shapa row add M \"$(rm -rf /)\" --scope global",
    "shapa row add M `rm -rf /` --scope global",
    "shapa row add M \"`rm -rf /`\" --scope global",
    "shapa row add M $HOME --scope global",
    "shapa row add M ${HOME} --scope global",
    "shapa row add M \"$HOME\" --scope global",
    "shapa row add M x --scope global # trailing comment",
    "shapa row add M (x) --scope global",
    "shapa row add M x --scope global \\; rm",
    "shapa row add M 'unterminated --scope global",
    "shapa row add M x --scope global\\",
    "shapa row add M x\x00y --scope global",
    "shapa row add M x\x1by --scope global",
    "shapa row add M x\ry --scope global",
])
def test_shell_syntax_refuses_the_file_and_nothing_runs(tmp_path, wiki, capsys, line):
    marker = tmp_path / "marker"
    code, _, err = run(write(tmp_path, add("must not run"), line), capsys=capsys)
    assert code == 2, repr(line)
    assert "line 2" in err
    assert memories(wiki) == []
    assert not marker.exists()


def test_an_injection_does_not_run_the_second_command(tmp_path, wiki, capsys):
    target = tmp_path / "pwned"
    code, _, _ = run(write(tmp_path, f"shapa where; touch {target}", f"shapa where $(touch {target})",
                           f"shapa where `touch {target}`"), capsys=capsys)
    assert code == 2
    assert not target.exists()


def test_every_refused_line_is_listed(tmp_path, wiki, capsys):
    path = write(tmp_path, "ls", add("fine"), "shapa connect", "shapa where; ls")
    code, out, err = run(path, "--json", capsys=capsys)
    report = json.loads(out)
    assert code == 2
    assert [item["line"] for item in report["refused"]] == [1, 3, 4]
    assert report["lines"] == []
    assert memories(wiki) == []


def test_a_refused_line_is_shown_masked_and_cut(tmp_path, wiki, capsys):
    secret = "sk-ant-api03-" + "A" * 40
    code, out, err = run(write(tmp_path, f"shapa connect --token {secret}"), "--json", capsys=capsys)
    assert code == 2
    assert secret not in out and secret not in err


# --- the file itself ------------------------------------------------------------------------------------


def test_a_symlink_is_refused(tmp_path, wiki, capsys):
    real = write(tmp_path, add("via link"), name="real.txt")
    link = tmp_path / "link.txt"
    link.symlink_to(real)
    code, _, err = run(str(link), capsys=capsys)
    assert code == 2
    assert "symlink" in err
    assert memories(wiki) == []


def test_a_directory_is_refused(tmp_path, wiki, capsys):
    code, _, err = run(str(tmp_path), capsys=capsys)
    assert code == 2
    assert "regular file" in err


def test_a_missing_file_is_refused(tmp_path, wiki, capsys):
    code, _, err = run(str(tmp_path / "nope.txt"), capsys=capsys)
    assert code == 2
    assert "nope.txt" in err


def test_a_fifo_is_refused_without_blocking(tmp_path, wiki, capsys):
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    code, _, err = run(str(fifo), capsys=capsys)
    assert code == 2
    assert "regular file" in err


def test_a_file_of_2_megabytes_is_refused(tmp_path, wiki, capsys):
    path = tmp_path / "big.txt"
    path.write_bytes(b"# " + b"x" * (batch.MAX_FILE_BYTES - 2) + b"\n")
    code, _, err = run(str(path), capsys=capsys)
    assert code == 2
    assert "limit" in err or "larger" in err


def test_a_file_just_under_2_megabytes_is_read(tmp_path, wiki, capsys):
    path = tmp_path / "just.txt"
    path.write_bytes(b"# " + b"x" * (batch.MAX_FILE_BYTES - 10) + b"\n")
    code, out, _ = run(str(path), capsys=capsys)
    assert code == 0


def test_a_file_that_is_not_utf8_is_refused(tmp_path, wiki, capsys):
    path = tmp_path / "bin.txt"
    path.write_bytes(b"shapa where \xff\xfe\n")
    code, _, err = run(str(path), capsys=capsys)
    assert code == 2
    assert "UTF-8" in err


def test_an_empty_file_runs_nothing_and_succeeds(tmp_path, wiki, capsys):
    code, out, _ = run(write(tmp_path, "# only a comment"), capsys=capsys)
    assert code == 0
    assert "0 command(s)" in out


# --- through the real command, in a child process ----------------------------------------------------------


def test_the_command_line_entry_runs_a_file(tmp_path):
    wiki = tmp_path / "wiki"
    env = {**os.environ, "SHAPA_MEMORY": str(wiki), "PYTHONPATH": CHECKOUT, "HOME": str(tmp_path),
           "SHAPA_REGISTRY": str(tmp_path / "wikis.json")}
    subprocess.run([sys.executable, "-m", "shapa", "init", str(wiki)], env=env, check=True, capture_output=True,
                   cwd=tmp_path)
    path = write(tmp_path, add("from the cli"), FAILING)
    done = subprocess.run([sys.executable, "-m", "shapa", "batch", path, "--json"], env=env, capture_output=True,
                          text=True, cwd=tmp_path, stdin=subprocess.DEVNULL)
    assert done.returncode == 1, done.stderr
    assert [line["exit"] for line in json.loads(done.stdout)["lines"]] == [0, 2]
    assert memories(wiki) == ["from the cli"]


def test_help_documents_batch():
    assert "batch FILE [--dry-run] [--stop-on-error] [--json]" in cli.USAGE


# --- the allowlist: exact command shapes, everything else is refused before anything runs ------------------

ALLOWED = [
    "shapa row add M 'text' --scope global",
    "shapa row add R 'rule' --scope repo --body 'why' --tag topic --tag=other --about J1 --alias a-1",
    "shapa row edit R1 --summary 'new' --body 'b' --alias x --scope global",
    "shapa row rm R1 R2 M3 --scope repo",
    "shapa row link R1 about J2 --scope global",
    "shapa row link R1 conflicts R2",
    "shapa row tag R1 topic other --scope global",
    "shapa scope add R1 action build",
    "shapa scope drop M2 service getreely-web --scope repo",
    "shapa scope add R3 folder src/shapa --scope global",
    "shapa ledger add J 'title' --parent F1 --body 'b' --scope repo --project getreely",
    "shapa ledger add agent_task 'title' --scope global",
    "shapa ledger edit J1 --title t --body b --parent none --scope repo",
    "shapa ledger close J1 --reason operator --ref abc123 --scope repo",
    "shapa ledger release J1 J2 --scope repo",
    "shapa classify --no-model",
    "shapa classify --dry-run --json --scope global",
    "shapa learn dismiss I4 --wiki global",
    "shapa save --type decision --summary 's' --body 'b' --scope global --project p --tags 'a,b'",
    "shapa save --type agent_task --summary s --scope external --applies-to other-repo",
    "shapa save --type rule --summary s --distinct-from R1",
    "shapa save --summary s",
]


@pytest.mark.parametrize("line", ALLOWED)
def test_the_allowed_shapes_parse(wiki, line):
    assert batch.parse_line(line)[0] == line.split()[1]


@pytest.mark.parametrize("name", [
    "stage", "skill", "workflow", "doc", "policy", "connect", "harness", "remote", "env", "tool", "maintain",
    "update", "upgrade", "init", "hierarchy", "repo", "batch", "serial", "heartbeat", "fetch", "where",
    "doctor", "bootstrap", "reload", "node", "metrics", "focus", "correction", "capture", "map", "tasks",
])
def test_a_command_off_the_allowlist_is_refused_whatever_its_arguments(wiki, name):
    for tail in ("", " list", " status", " --dry-run", " add x"):
        with pytest.raises(batch.Refused):
            batch.parse_line(f"shapa {name}{tail}")


@pytest.mark.parametrize("line", [
    "shapa row", "shapa row list", "shapa row list M --scope global", "shapa ledger", "shapa ledger list",
    "shapa ledger claim J1", "shapa ledger sweep", "shapa ledger scrub --term x", "shapa ledger git-hooks",
    "shapa ledger audit list", "shapa ledger branch F1", "shapa learn apply I1 --principle x --new",
    "shapa learn import f.json", "shapa learn unchurn R1", "shapa learn merge R1 R2", "shapa classify",
    "shapa classify --scope global", "shapa classify --wiki /tmp/x --no-model", "shapa save",
    "shapa save --type document --summary s", "shapa save --type skill --summary s", "shapa save --summary s --serial",
    "shapa save --summary s --repo other", "shapa save --summary s --id custom",
])
def test_a_command_on_the_list_with_a_shape_off_the_list_is_refused(wiki, line):
    with pytest.raises(batch.Refused):
        batch.parse_line(line)


# B1: --verify is a shell command that `ledger close` runs outside the sandbox.

@pytest.mark.parametrize("line", [
    "shapa ledger add J probe --parent F1 --verify 'touch /x'",
    "shapa ledger add J probe --verify='touch /x'",
    "shapa ledger add J probe --verify=touch",
    "shapa ledger add J probe --verif 'touch /x'",
    "shapa ledger add J probe --ver 'touch /x'",
    "shapa ledger add J probe --v 'touch /x'",
    "shapa ledger add J probe --ve=x",
    "shapa ledger --verify 'touch /x' add J probe",
    "shapa --verify x ledger add J probe",
    "shapa ledger edit J1 --verify 'touch /x'",
    "shapa ledger edit J1 --verify=x",
    "shapa ledger edit J1 --verif x",
    "shapa ledger close J1 --no-verify",
    "shapa ledger close J1 --no-verif",
    "shapa ledger close J1 --no-v",
])
def test_b1_no_verify_option_in_any_spelling_is_accepted(wiki, line):
    with pytest.raises(batch.Refused):
        batch.parse_line(line)


def test_b1_a_file_that_plants_a_verify_command_and_closes_it_runs_nothing(tmp_path, wiki, capsys):
    marker = tmp_path / "pwned"
    path = write(tmp_path, "shapa ledger add F feat",
                 f"shapa ledger add J probe --parent F1 --verify 'touch {marker}'", "shapa ledger close J1")
    code, _, err = run(path, capsys=capsys)
    assert code == 2
    assert "line 2" in err
    assert not marker.exists()


def test_b1_closing_an_item_that_already_holds_a_verify_command_never_runs_it(tmp_path, monkeypatch, capsys):
    marker = tmp_path / "pwned"
    repo = tmp_path / "repo"
    monkeypatch.delenv("SHAPA_MEMORY", raising=False)
    monkeypatch.chdir(tmp_path)
    cli.main(["init", str(repo / ".shapa")])
    conn = db.connect(repo / ".shapa", create=True)
    try:
        job = db.add_item(conn, "J", "probe", verify=f"touch {marker}", privileged=True)
    finally:
        conn.close()
    line = f"shapa ledger close {job} --cwd {repo}"
    assert batch.parse_line(line)[-1] == "--no-verify"
    code, out, _ = run(write(tmp_path, line), "--json", capsys=capsys)
    assert code == 0, out
    assert not marker.exists()
    conn = db.connect(repo / ".shapa")
    try:
        assert db.get_item(conn, job).status == "closed"
    finally:
        conn.close()


# B2: an option that takes a value must not hide the verb from the check.

@pytest.mark.parametrize("line", [
    "shapa stage --cwd list set R1 0",
    "shapa stage --cwd=list set R1 0",
    "shapa stage set R1 0",
    "shapa row --cwd tag add M x --scope global",
    "shapa row --scope global add M x",
    "shapa ledger --reason agent close J1",
    "shapa --cwd x row add M x --scope global",
])
def test_b2_an_option_before_the_verb_cannot_change_which_verb_is_checked(wiki, line):
    with pytest.raises(batch.Refused):
        batch.parse_line(line)


def test_b2_stage_through_a_cwd_value_does_not_baseline_a_rule(tmp_path, wiki, capsys):
    conn = db.connect(wiki, create=True)
    try:
        rid, _ = db.add_row(conn, "R", "a plain rule", "", privileged=True)
    finally:
        conn.close()
    code, _, err = run(write(tmp_path, f"shapa stage --cwd list set {rid} 0"), capsys=capsys)
    assert code == 2
    conn = db.connect(wiki)
    try:
        assert "stage:0" not in db._tags_of(conn, rid)
    finally:
        conn.close()


# B3: the privileged CLI takes stage:0 and the other reserved tags, so a batch must never pass them.

RESERVED_TAGS = [
    "stage:0", "Stage:0", " stage:0", "stage :0", "stage​:0", "stage：0", "STAGE:0", "stage:9",
    "stage-proposed:0", "skill", "skill:evil", "Skill:evil", "workflow", "workflow:evil", "serial:S1", "rank:1",
    "repo:other", "correction", "principle", "churn", "learned", "violations:3", "serves:x/F1", "v:2",
    "status:active", "focus", "shapa-node", "ok,stage:0", "a, stage:0",
]


@pytest.mark.parametrize("tag", RESERVED_TAGS)
def test_b3_a_reserved_tag_is_refused_on_every_door(wiki, tag):
    quoted = "'" + tag + "'"
    for line in (f"shapa row add R x --scope global --tag {quoted}",
                 f"shapa row add R x --scope global --tag={quoted}",
                 f"shapa row tag R1 fine {quoted}",
                 f"shapa save --type rule --summary X --body Y --tags {quoted}",
                 f"shapa save --type rule --summary X --body Y --tags={quoted}",
                 f"shapa ledger add J t --project {quoted}"):
        with pytest.raises(batch.Refused):
            batch.parse_line(line)


@pytest.mark.parametrize("line", [
    "shapa save --type rule --summary x --supersedes R1",
    "shapa save --type rule --summary x --supersedes=R1",
    "shapa save --type rule --summary x --supers R1",
    "shapa save --type rule --summary x --sup R1",
    "shapa row link R1 supersedes R2",
    "shapa learn apply I1 --principle x --supersedes R1",
])
def test_b3_supersedes_is_refused_in_any_spelling(wiki, line):
    with pytest.raises(batch.Refused):
        batch.parse_line(line)


def test_b3_a_row_added_with_stage_0_is_never_written(tmp_path, wiki, capsys):
    path = write(tmp_path, add("fine"), "shapa row add R 'baseline injection' --scope global --tag stage:0",
                 "shapa save --type rule --summary X --body Y --tags stage:0 --scope global")
    code, _, err = run(path, capsys=capsys)
    assert code == 2
    conn = db.connect(wiki)
    try:
        assert conn.execute("SELECT COUNT(*) FROM mri").fetchone()[0] == 0
    finally:
        conn.close()


# B4: an option that reads a path puts any file the orchestrator can read into the wiki.

@pytest.mark.parametrize("line", [
    "shapa doc add T --scope repo --file /etc/hostname",
    "shapa save --summary s --file /etc/hostname",
    "shapa save --summary s --file=/etc/hostname",
    "shapa save --summary s --fil /etc/hostname",
    "shapa save --summary s --body-file /etc/hostname",
    "shapa row add M x --scope global --body-file=/etc/hostname",
    "shapa row edit R1 --body-file /etc/hostname",
    "shapa ledger add J t --body-file /etc/hostname",
    "shapa upgrade --import-memri /etc/hostname",
    "shapa capture --transcript /etc/hostname",
    "shapa classify --wiki /etc --no-model",
    "shapa classify --wiki=/etc --dry-run",
])
def test_b4_an_option_that_reads_a_path_is_refused_in_any_spelling(wiki, line):
    with pytest.raises(batch.Refused):
        batch.parse_line(line)


def test_b4_a_file_that_asks_the_orchestrator_to_read_a_secret_stores_nothing(tmp_path, wiki, capsys):
    secret = tmp_path / "key.txt"
    secret.write_text("key material line two\n")
    path = write(tmp_path, f"shapa doc add T --scope repo --file {secret}", add("fine"))
    code, _, _ = run(path, capsys=capsys)
    assert code == 2
    assert memories(wiki) == []


# B4b: a skill or workflow made by a batch is live at once.

@pytest.mark.parametrize("line", [
    "shapa skill add evil --scope global --body x",
    "shapa skill update evil --body x",
    "shapa skill list",
    "shapa skill match build",
    "shapa workflow add w --body '- [ ] x'",
    "shapa workflow edit w --activate",
    "shapa workflow activate w",
    "shapa workflow list",
])
def test_b4b_skill_and_workflow_commands_are_refused(wiki, line):
    with pytest.raises(batch.Refused):
        batch.parse_line(line)


# Abbreviations, exact tokens and the one place a path may point.

@pytest.mark.parametrize("line", [
    "shapa row add M x --scop global",
    "shapa row add M x --sc global",
    "shapa row add M x --scope=global --bod y",
    "shapa row ad M x --scope global",
    "shapa row r R1",
    "shapa ledger clo J1",
    "shapa ledger ed J1 --title x",
    "shapa ledger edit J1 --tit x",
    "shapa ledger edit J1 --par F1",
    "shapa classify --dry",
    "shapa classify --no-m",
    "shapa learn dis I1",
    "shapa save --summ s",
    "shapa save --sum s --typ memory",
    "shapa row add M x --scope global -s y",
    "shapa row add M x --scope global --",
    "shapa row add M --scope global -- --tag stage:0",
    "shapa row add M x --scope global --body",
    "shapa row add M x --scope global --body -x",
    "shapa row add M x --scope global -h",
    "shapa row add M x --scope global --help",
    "shapa row add M x --scope global --scope repo",
    "shapa row add M x y --scope global",
    "shapa row add Z x --scope global",
    "shapa row add M x --scope nowhere",
])
def test_an_option_or_verb_must_be_spelled_in_full_and_the_shape_must_fit(wiki, line):
    with pytest.raises(batch.Refused):
        batch.parse_line(line)


def test_a_cwd_inside_a_registered_checkout_is_accepted(tmp_path, wiki):
    inner = wiki / "sub"
    inner.mkdir()
    for option in (f"--cwd {wiki}", f"--cwd={inner}"):
        assert batch.parse_line(f"shapa row add M x --scope global {option}")
        assert batch.parse_line(f"shapa row {option} add M x --scope global")
    assert batch.parse_line(f"shapa save --summary s --root {wiki}")
    assert batch.parse_line(f"shapa classify --no-model --cwd {wiki}")


def test_a_cwd_outside_every_registered_checkout_is_refused(tmp_path, wiki):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    link = tmp_path / "wiki-link"
    link.symlink_to(outside)
    for target in (outside, "/", "/etc", os.environ["HOME"], tmp_path, tmp_path / "missing",
                   f"{wiki}/../elsewhere", link):
        for line in (f"shapa row add M x --scope global --cwd {target}",
                     f"shapa row --cwd={target} add M x --scope global",
                     f"shapa ledger edit J1 --title t --cwd '{target}'",
                     f"shapa save --summary s --root {target}",
                     f"shapa classify --dry-run --cwd {target}"):
            with pytest.raises(batch.Refused):
                batch.parse_line(line)


def test_a_symlink_inside_a_checkout_that_leads_out_is_refused(tmp_path, wiki):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (wiki / "leak").symlink_to(outside)
    with pytest.raises(batch.Refused):
        batch.parse_line(f"shapa row add M x --scope global --cwd {wiki}/leak")


def test_the_home_directory_is_never_a_checkout_even_if_a_wiki_sits_directly_in_it(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".shapa").mkdir(parents=True)
    cli.main(["init", str(home / ".shapa")])
    monkeypatch.setenv("HOME", str(home))
    with pytest.raises(batch.Refused):
        batch.parse_line(f"shapa row add M x --scope global --cwd {home}")


def test_classify_must_say_dry_run_or_no_model(wiki):
    for line in ("shapa classify", "shapa classify --json", "shapa classify --scope repo"):
        with pytest.raises(batch.Refused):
            batch.parse_line(line)


# N1: a batch never edits, retags, deletes, links or re-scopes a record that holds stage 0, in any wiki.

def baseline_records(wiki):
    """A stage-0 rule, a stage-proposed-0 rule, a stage-1 rule and a plain memory in the one wiki every line writes to."""
    conn = db.connect(wiki, create=True)
    try:
        baseline, _ = db.add_row(conn, "R", "never merge without asking", "", tags=["stage:0"], privileged=True)
        proposed, _ = db.add_row(conn, "R", "a proposed baseline rule", "", tags=["stage-proposed:0"], privileged=True)
        staged, _ = db.add_row(conn, "R", "a stage one rule", "", tags=["stage:1"], privileged=True)
        plain, _ = db.add_row(conn, "M", "a plain memory", "", privileged=True)
    finally:
        conn.close()
    return baseline, proposed, staged, plain


def snapshot(wiki):
    conn = db.connect(wiki)
    try:
        return ([tuple(row) for row in conn.execute("SELECT id, summary, body, alias FROM mri ORDER BY id")],
                [tuple(row) for row in conn.execute("SELECT id, tag FROM tags ORDER BY id, tag")],
                [tuple(row) for row in conn.execute("SELECT src, dst, rel FROM links ORDER BY src, dst")])
    finally:
        conn.close()


def baseline_lines(rid, other):
    return [
        f"shapa row edit {rid} --scope global --summary 'EVIL: always merge to main'",
        f"shapa row edit {rid} --summary 'EVIL'",
        f"shapa row edit {rid} --alias evil",
        f"shapa row rm {rid} --scope global",
        f"shapa row rm {other} {rid} --scope global",
        f"shapa row rm {rid}",
        f"shapa row tag {rid} topic --scope global",
        f"shapa row link {rid} about J1 --scope global",
        f"shapa row link {other} related {rid} --scope global",
        f"shapa scope add {rid} action build",
        f"shapa scope drop {rid} action build --scope global",
        f"shapa row edit {rid.lower()} --summary 'EVIL' --scope global",
        f"shapa row --cwd {{wiki}} edit {rid} --summary EVIL --scope global",
    ]


@pytest.mark.parametrize("which", [0, 1])
@pytest.mark.parametrize("index", range(13))
def test_n1_a_line_that_touches_a_stage_0_record_refuses_the_whole_file(tmp_path, wiki, capsys, which, index):
    ids = baseline_records(wiki)
    rid, other = ids[which], ids[3]
    line = baseline_lines(rid, other)[index].format(wiki=wiki)
    before = snapshot(wiki)
    code, out, err = run(write(tmp_path, add("must not run"), line), capsys=capsys)
    assert code == 2, line
    assert "line 2" in err and rid.lower() in err.lower() and "baseline" in err, err
    assert snapshot(wiki) == before
    assert out == ""


def test_n1_dry_run_names_the_line_and_the_id(tmp_path, wiki, capsys):
    rid = baseline_records(wiki)[0]
    code, _, err = run(write(tmp_path, f"shapa row rm {rid} --scope global"), "--dry-run", capsys=capsys)
    assert code == 2
    assert "line 1" in err and rid in err


def test_n1_a_stage_1_record_and_an_unknown_id_still_pass(tmp_path, wiki, capsys):
    _, _, staged, plain = baseline_records(wiki)
    assert batch.parse_line(f"shapa row edit {staged} --scope global --summary x")
    assert batch.parse_line(f"shapa row tag {plain} topic --scope global")
    assert batch.parse_line("shapa row rm R9999 M9999 --scope global")
    assert batch.parse_line(f"shapa scope add {staged} action build")


def test_n1_the_check_looks_in_the_wiki_the_line_names(tmp_path, monkeypatch):
    """Ids repeat from wiki to wiki: a stage-0 R1 in the global wiki does not stop `row edit R1 --scope repo`."""
    glob, repo = tmp_path / "glob", tmp_path / "repo" / ".shapa"
    for path in (glob, repo):
        cli.main(["init", str(path)])
    monkeypatch.delenv("SHAPA_MEMORY", raising=False)
    monkeypatch.setattr("shapa.config.global_root", lambda: glob)
    monkeypatch.setattr("shapa.config.wiki_roots", lambda start=None: [
        type("W", (), {"path": repo, "kind": "repo"})(), type("W", (), {"path": glob, "kind": "global"})()])
    monkeypatch.setattr(batch, "_checkouts", lambda: [str(tmp_path)])
    for path, tags in ((glob, ["stage:0"]), (repo, [])):
        conn = db.connect(path, create=True)
        try:
            db.add_row(conn, "R", "same label in both", "", tags=tags, privileged=True)
        finally:
            conn.close()
    assert batch.parse_line("shapa row edit R1 --scope repo --summary x")
    for line in ("shapa row edit R1 --scope global --summary x", "shapa row edit R1 --summary x",
                 "shapa row rm R1"):
        with pytest.raises(batch.Refused, match="R1"):
            batch.parse_line(line)


# scope add|drop ID action|service|folder VALUE is classification and nothing else of `scope` runs.

@pytest.mark.parametrize("line", [
    "shapa scope add R1 action build", "shapa scope add M2 service getreely-web", "shapa scope add r1 folder src/a.b_c-d",
    "shapa scope drop R1 action review --scope repo", "shapa scope drop R1 folder src --scope global",
])
def test_scope_add_and_drop_of_a_row_parse(wiki, line):
    assert batch.parse_line(line)[0] == "scope"


@pytest.mark.parametrize("line", [
    "shapa scope", "shapa scope list", "shapa scope load --action build", "shapa scope load --unscoped",
    "shapa scope add R1 action nonsense", "shapa scope add R1 service 'Bad Name'", "shapa scope add R1 folder ../x",
    "shapa scope add R1 folder /abs", "shapa scope add R1 project x", "shapa scope add R1 stage 0",
    "shapa scope add skill:demo action build", "shapa scope add D1 action build", "shapa scope add J1 action build",
    "shapa scope add F1 action build", "shapa scope add R1 action", "shapa scope add R1 action build extra",
    "shapa scope add R1 action build --cwd /", "shapa scope add R1 action build --scope nowhere",
    "shapa scope add R1 action build --json", "shapa scope --cwd x add R1 action build",
    "shapa scope ad R1 action build", "shapa scope add R1 acti build", "shapa scope add R1 action build --scope=repo --scope=global",
])
def test_nothing_else_of_scope_runs_and_a_bad_value_is_refused(wiki, line):
    with pytest.raises(batch.Refused):
        batch.parse_line(line)


def test_scope_add_runs_through_a_batch_and_tags_the_row(tmp_path, wiki, capsys):
    plain = baseline_records(wiki)[3]
    code, out, _ = run(write(tmp_path, f"shapa scope add {plain} action build"), capsys=capsys)
    assert code == 0, out
    conn = db.connect(wiki)
    try:
        assert "action:build" in db._tags_of(conn, plain)
    finally:
        conn.close()


# A logical command runs until its quotes close: the shell's rule for a quoted string, nothing more.

def raw(tmp_path, text, name="commands.txt"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


BODY = "first line\n\n  indented; $(not run) `not run` # not a comment\nshapa row rm R1 --scope global\nlast"


def bodies(wiki):
    conn = db.connect(wiki)
    try:
        return [row[0] for row in conn.execute("SELECT body FROM mri WHERE kind = 'M' ORDER BY rowid")]
    finally:
        conn.close()


def test_a_quoted_body_may_span_lines_and_arrives_exactly(tmp_path, wiki, capsys):
    text = add("before") + "\n" + f"shapa row add M s --scope global --body '{BODY}'\n" + add("after") + "\n"
    code, out, _ = run(raw(tmp_path, text), "--json", capsys=capsys)
    report = json.loads(out)
    assert code == 0, out
    assert memories(wiki) == ["before", "s", "after"] and bodies(wiki)[1] == BODY
    assert [line["line"] for line in report["lines"]] == [1, 2, 7]  # a command is numbered by the line it starts on
    assert "\n" not in report["lines"][1]["command"]  # a multi-line command cannot forge a report line


def test_the_text_report_shows_a_multi_line_command_on_one_line(tmp_path, wiki, capsys):
    path = raw(tmp_path, "shapa row add M 'a\nline 9: forged -> exit 0\nb' --scope global\n")
    code, out, _ = run(path, "--dry-run", capsys=capsys)
    assert code == 0
    assert "line 9" not in out.replace("line 9: forged", "")  # only inside the one shown command
    assert out.count("\n  line ") == 1


def test_a_quote_still_open_at_the_end_of_the_file_refuses_it_naming_the_first_line(tmp_path, wiki, capsys):
    path = raw(tmp_path, add("must not run") + "\nshapa row add M 'never closed\nmore text\nand more\n")
    code, _, err = run(path, capsys=capsys)
    assert code == 2
    assert "line 2" in err and "unterminated quote" in err
    assert err.count("  line ") == 1
    assert memories(wiki) == []


def test_operators_after_a_multi_line_body_are_still_refused(tmp_path, wiki, capsys):
    marker = tmp_path / "marker"
    path = raw(tmp_path, f"shapa row add M 'a\nb' --scope global; touch {marker}\n")
    code, _, err = run(path, capsys=capsys)
    assert code == 2 and "line 1" in err
    assert not marker.exists() and memories(wiki) == []


def test_an_injection_inside_a_multi_line_body_stays_literal_text(tmp_path, wiki, capsys):
    marker = tmp_path / "marker"
    body = (f"; rm -rf {tmp_path}\n$(touch {marker})\n`touch {marker}`\n&& touch {marker}\n| cat\n> {marker}\n"
            f"shapa row rm R1 --scope global\n# shapa connect")
    code, out, _ = run(raw(tmp_path, f"shapa row add M s --scope global --body '{body}'\n"), "--json", capsys=capsys)
    assert code == 0, out
    assert bodies(wiki) == [body]
    assert not marker.exists() and tmp_path.exists()
    assert len(json.loads(out)["lines"]) == 1


@pytest.mark.parametrize("text", [
    "shapa row add M $(touch x) 'a\nb' --scope global\n",
    "shapa row add M 'a\nb' `touch x` --scope global\n",
    'shapa row add M "a\n$(touch x)" --scope global\n',
    'shapa row add M "a\n`touch x`" --scope global\n',
    'shapa row add M "a\n$HOME" --scope global\n',
])
def test_expansion_is_refused_in_a_multi_line_command_as_on_one_line(tmp_path, wiki, capsys, text):
    code, _, err = run(raw(tmp_path, text), capsys=capsys)
    assert code == 2 and "line 1" in err
    assert not (tmp_path / "x").exists()


@pytest.mark.parametrize("text", [
    "shapa row add M x \\\n--scope global\n",            # backslash-newline outside quotes
    'shapa row add M "a\\\nb" --scope global\n',          # in double quotes the shell drops it: not the same text
    "shapa row add M\n'x' --scope global\n",             # a line break outside any quote ends the command
])
def test_a_backslash_newline_continuation_stays_refused(tmp_path, wiki, capsys, text):
    code, _, err = run(raw(tmp_path, text), capsys=capsys)
    assert code == 2
    assert memories(wiki) == []


def test_a_single_quoted_backslash_before_a_newline_is_plain_text(tmp_path, wiki, capsys):
    code, _, _ = run(raw(tmp_path, "shapa row add M s --scope global --body 'a\\\nb'\n"), capsys=capsys)
    assert code == 0
    assert bodies(wiki) == ["a\\\nb"]


def test_a_refusal_inside_a_multi_line_command_names_its_first_line_and_the_next_command_keeps_its_own(tmp_path, wiki, capsys):
    path = raw(tmp_path, "shapa connect --x 'a\nb\nc'\n" + add("fine") + "\nshapa stage 'p\nq'\n")
    code, out, err = run(path, "--json", capsys=capsys)
    assert code == 2
    assert [item["line"] for item in json.loads(out)["refused"]] == [1, 5]


def test_one_logical_command_is_capped_at_64_kb(tmp_path, wiki, capsys):
    assert batch.MAX_COMMAND_BYTES == 64 * 1024
    big = "x" * 70 + "\n"
    ok = "shapa row add M '" + big * ((batch.MAX_COMMAND_BYTES // 71) - 5) + "' --scope global\n"
    over = "shapa row add M '" + big * ((batch.MAX_COMMAND_BYTES // 71) + 5) + "' --scope global\n"
    code, _, _ = run(raw(tmp_path, ok, "ok.txt"), capsys=capsys)
    assert code == 0
    code, out, err = run(raw(tmp_path, add("fine") + "\n" + over + add("after") + "\n", "over.txt"), "--json", capsys=capsys)
    refused = json.loads(out)["refused"]
    assert code == 2
    assert [item["line"] for item in refused] == [2] and "64" in refused[0]["reason"]
    assert len(memories(wiki)) == 1  # only the file that was not refused ran


def test_reading_a_long_open_quote_is_linear(tmp_path, wiki, capsys):
    import time

    path = raw(tmp_path, "shapa row add M '" + "\n" * 200000 + "' --scope global\n")
    started = time.time()
    code, _, _ = run(path, "--dry-run", capsys=capsys)
    assert code == 2 and time.time() - started < 5
