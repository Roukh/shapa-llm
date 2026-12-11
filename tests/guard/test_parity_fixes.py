"""J217: the cases the side-by-side run against the private engine turned up. Synthetic paths only."""

import subprocess

import pytest

from shapa.guard import engine, event as ev, ignore

DOT_ENV = "." + "env"
AUTH = "auth" + ".json"
SET_MEMORY = "set_memory" + "_dir("


@pytest.fixture
def world(tmp_path, guard_world):
    root, outside = tmp_path / "repo", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "a.txt").write_text("x")
    (root / DOT_ENV).write_text("TOKEN=1")
    return {**guard_world, "root": root, "outside": outside}


def decide(world, tool, tool_input, harness="claude"):
    return engine.decide(ev.normalize(harness, {"tool_name": tool, "tool_input": tool_input, "cwd": str(world["root"])}))


def sh(world, command):
    return decide(world, "Bash", {"command": command})


def check(world, denied=(), allowed=()):
    wrong = [f"allowed: {c}" for c in denied if sh(world, c).verdict != ev.DENY]
    wrong += [f"denied: {c} -> {sh(world, c).reason}" for c in allowed if sh(world, c).verdict != ev.ALLOW]
    assert not wrong, "\n".join(wrong)


def test_an_archive_is_extracted_only_inside_the_workspace(world):
    out = world["outside"]
    check(world,
          denied=[f"tar -xf a.tar -C {out}", "tar -xf a.tar -C ..", f"unzip a.zip -d {out}", "unzip -d /tmp/zz a.zip",
                  f"7z x a.7z -o{out}"],
          allowed=["tar -xf a.tar -C sub", "unzip a.zip -d sub", "tar -cf out.tar a.txt", "zip out.zip a.txt"])


def test_a_secret_runner_keeps_its_directory_in_scope_and_its_wrapped_command_operator_only(world):
    check(world,
          denied=["shapa env run --dir /tmp -- ls", "shapa env run -- gh pr list"],
          allowed=["shapa env run -- ls"])


def test_content_that_redirects_the_memory_directory_is_refused_in_a_written_file(world):
    target = str(world["root"] / "n.py")
    assert decide(world, "Write", {"file_path": target, "content": f"import x; x.{SET_MEMORY}'/x')"}).verdict == ev.DENY
    assert decide(world, "Write", {"file_path": target, "content": "hello"}).verdict == ev.ALLOW


def test_a_secret_name_reached_through_xargs_or_a_shell_wrapper_is_refused(world):
    check(world,
          denied=[f"echo {DOT_ENV} | xargs cat", f"echo {DOT_ENV} | xargs sh -c 'cat $0'", f"cat {DOT_ENV}",
                  f"zip out.zip {DOT_ENV}", f"7z a out.7z {DOT_ENV}", f"tar -cf out.tar {DOT_ENV}"],
          allowed=["echo a.txt | xargs echo"])


def test_the_opencode_secrets_follow_the_xdg_data_directory(world, monkeypatch):
    data = world["home"] / "xdgdata"
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    check(world,
          denied=[f"cat {data}/opencode/{AUTH}", f"cat {world['home']}/.local/share/opencode/{AUTH}",
                  f"cat {data}/opencode/opencode.db"],
          allowed=[f"cat {data}/opencode/log.txt"])


def test_a_function_defined_in_quotes_does_not_lock_the_command_name(world):
    check(world, allowed=["echo 'f() { :; }'; ls", "echo 'cat() { :; }'; cat a.txt"])


@pytest.fixture
def repo(tmp_path):
    top = tmp_path / "co"
    (top / ".git" / "info").mkdir(parents=True)
    (top / "sub").mkdir()
    return top


def test_ignore_reads_plain_patterns_and_never_guesses(repo):
    (repo / ".gitignore").write_text("*.log\nbuild/\n/root-only.txt\n")
    assert ignore.is_ignored(repo / "x.log")
    assert ignore.is_ignored(repo / "sub" / "x.log")
    assert ignore.is_ignored(repo / "build" / "a.txt")
    assert ignore.is_ignored(repo / "root-only.txt")
    assert not ignore.is_ignored(repo / "sub" / "root-only.txt")
    assert not ignore.is_ignored(repo / "keep.txt")


def test_ignore_says_no_whenever_it_is_unsure(repo):
    (repo / ".gitignore").write_text("*.log\n!keep.log\n")
    assert not ignore.is_ignored(repo / "x.log")
    (repo / ".gitignore").write_text("**/deep/*.log\n")
    assert not ignore.is_ignored(repo / "deep" / "x.log")
    assert not ignore.is_ignored(repo.parent / "not-a-checkout" / "x.log")
