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


def add(text):
    return f"shapa row add M '{text}' --scope global"


# --- a mixed file ---------------------------------------------------------------------------------------


def test_a_mixed_file_runs_in_order_and_reports_each_line(tmp_path, wiki, capsys):
    path = write(tmp_path, "# a comment", "", add("first"), "  # indented comment", add("second"), "shapa row list M --scope global")
    code, out, _ = run(path, "--json", capsys=capsys)
    report = json.loads(out)
    assert code == 0
    assert [line["line"] for line in report["lines"]] == [3, 5, 6]
    assert [line["exit"] for line in report["lines"]] == [0, 0, 0]
    assert report["lines"][0]["command"] == add("first")
    assert report["totals"] == {"commands": 3, "ran": 3, "ok": 3, "failed": 0, "skipped": 0}
    assert memories(wiki) == ["first", "second"]
    assert "second" in report["lines"][2]["output"]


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
    path = write(tmp_path, add("before"), "shapa nosuchcommand", add("after"))
    code, out, _ = run(path, "--json", capsys=capsys)
    report = json.loads(out)
    assert code == 1
    assert [line["exit"] for line in report["lines"]] == [0, 2, 0]
    assert report["totals"] == {"commands": 3, "ran": 3, "ok": 2, "failed": 1, "skipped": 0}
    assert "unknown command" in report["lines"][1]["output"]
    assert memories(wiki) == ["before", "after"]


def test_stop_on_error_skips_the_lines_after_the_failure(tmp_path, wiki, capsys):
    path = write(tmp_path, add("before"), "shapa nosuchcommand", add("after"))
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
    code, out, _ = run(write(tmp_path, "shapa where"), "--json", capsys=capsys)
    assert code == 1
    assert json.loads(out)["lines"][0]["exit"] == 1
    assert "kaboom" in json.loads(out)["lines"][0]["output"]


def test_a_command_that_reads_stdin_gets_none(tmp_path, wiki, capsys, monkeypatch):
    seen = []

    def reader(argv):
        seen.append(sys.stdin.read())

    monkeypatch.setattr(cli, "main", reader)
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO("the orchestrator's input"))
    code, _, _ = run(write(tmp_path, "shapa where"), capsys=capsys)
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
    "shapa remote status",
    "shapa remote wikis --json",
    "shapa harness status",
    "shapa policy show",
    "shapa policy check",
    "shapa env keys",
    "shapa stage list",
    "shapa heartbeat --dry-run",
    "shapa maintain --dry-run",
    "shapa init --no-git",
])
def test_the_read_and_dry_forms_of_those_commands_are_allowed(line):
    assert batch.parse_line(line)[0] == line.split()[1]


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
    path = write(tmp_path, add("from the cli"), "shapa nosuchcommand")
    done = subprocess.run([sys.executable, "-m", "shapa", "batch", path, "--json"], env=env, capture_output=True,
                          text=True, cwd=tmp_path, stdin=subprocess.DEVNULL)
    assert done.returncode == 1, done.stderr
    assert [line["exit"] for line in json.loads(done.stdout)["lines"]] == [0, 2]
    assert memories(wiki) == ["from the cli"]


def test_help_documents_batch():
    assert "batch FILE [--dry-run] [--stop-on-error] [--json]" in cli.USAGE
