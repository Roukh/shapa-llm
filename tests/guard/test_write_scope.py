"""J210: where a call may write. The launch directory (narrowed by the policy's sandbox.allow_write), the global
wiki, docker bind mounts and apply_patch envelopes. Synthetic paths only."""

import json
import os
import stat

import pytest

from shapa.guard import engine, event as ev


@pytest.fixture
def world(tmp_path, guard_world):
    root = tmp_path / "repo"
    outside = tmp_path / "outside"
    for d in (root / "out", outside):
        d.mkdir(parents=True)
    (root / "in.txt").write_text("x")
    return {**guard_world, "root": root, "outside": outside}


def call(world, tool, tool_input, harness="claude"):
    payload = {"tool_name": tool, "tool_input": tool_input, "cwd": str(world["root"])}
    return engine.decide(ev.normalize(harness, payload))


def sh(world, command):
    return call(world, "Bash", {"command": command.replace("@O@", str(world["outside"])).replace("@W@", str(world["wiki"]))
                                .replace("@H@", str(world["home"]))})


def cases(world, denied=(), allowed=()):
    wrong = [f"allowed: {c}" for c in denied if sh(world, c).verdict != ev.DENY]
    wrong += [f"denied: {c} -> {sh(world, c).reason}" for c in allowed if sh(world, c).verdict != ev.ALLOW]
    assert not wrong, "\n".join(wrong)


def write_policy(world, text, mode=0o600):
    path = world["policy"]
    path.write_text(text)
    path.chmod(mode)


def test_the_launch_directory_and_the_global_wiki_are_writable_and_nothing_else(world):
    root, wiki, outside = world["root"], world["wiki"], world["outside"]
    assert call(world, "Write", {"file_path": str(root / "new" / "a.txt")}).verdict == ev.ALLOW
    assert call(world, "Write", {"file_path": str(wiki / "note.md")}).verdict == ev.ALLOW
    assert call(world, "Write", {"file_path": str(outside / "a.txt")}).verdict == ev.DENY
    cases(world, allowed=["echo x > @W@/note.md", "cp in.txt @W@/in.txt", "mkdir -p @W@/a/b"],
          denied=["echo x > @O@/note.md", "echo x > @H@/.bashrc", "cp in.txt @H@/.ssh/x"])


def test_the_reason_names_every_writable_root(world):
    got = call(world, "Write", {"file_path": str(world["outside"] / "a")})
    assert str(world["root"]) in got.reason and str(world["wiki"]) in got.reason


def test_a_call_made_from_inside_the_wiki_does_not_widen_the_boundary_to_its_parent(world):
    payload = {"tool_name": "Write", "tool_input": {"file_path": str(world["wiki"].parent / "x")}, "cwd": str(world["wiki"])}
    assert engine.decide(ev.normalize("claude", payload)).verdict == ev.DENY


def test_allow_write_of_the_one_policy_narrows_the_launch_directory(world):
    write_policy(world, '[sandbox]\nallow_write = ["out"]\n')
    assert call(world, "Write", {"file_path": str(world["root"] / "out" / "a.txt")}).verdict == ev.ALLOW
    assert call(world, "Write", {"file_path": str(world["root"] / "in.txt")}).verdict == ev.DENY
    assert call(world, "Write", {"file_path": str(world["wiki"] / "note.md")}).verdict == ev.ALLOW
    cases(world, allowed=["echo x > out/note.md", "echo x > @W@/note.md"], denied=["echo x > in.txt", "echo x > @O@/note.md"])
    assert ev.normalize("claude", {"tool_name": "Read", "tool_input": {"file_path": "x"}, "cwd": str(world["root"])}) \
        .roots == (str(world["root"] / "out"), str(world["wiki"]))


def test_a_root_the_policy_names_cannot_reach_beyond_the_launch_directory(world):
    # allow_write is written relative to the folder of its file and may not climb out or name an absolute path:
    # the policy fails closed (strict), whose write root is the launch directory itself and nothing wider.
    home = str(world["home"])
    for name, text in {
        "absolute": f'[sandbox]\nallow_write = ["{world["outside"]}"]\n',
        "home": f'[sandbox]\nallow_write = ["{home}"]\n',
        "climb": '[sandbox]\nallow_write = ["../outside"]\n',
        "tilde": '[sandbox]\nallow_write = ["~/x"]\n',
        "toml": "this is = not toml [",
    }.items():
        write_policy(world, text)
        got = ev.normalize("claude", {"tool_name": "Read", "tool_input": {"file_path": "x"}, "cwd": str(world["root"])})
        assert got.policy.failed_closed, name
        assert got.roots == (str(world["root"]), str(world["wiki"])), name
        assert call(world, "Write", {"file_path": str(world["outside"] / "a.txt")}).verdict == ev.DENY, name


def test_a_policy_file_that_is_a_link_fails_closed_and_the_guard_still_enforces(world):
    real = world["outside"] / "real.toml"
    real.write_text('[sandbox]\nallow_write = ["out"]\n')
    world["policy"].symlink_to(real)
    got = ev.normalize("claude", {"tool_name": "Read", "tool_input": {"file_path": "x"}, "cwd": str(world["root"])})
    assert got.policy.failed_closed and got.policy.get("guard.mode") == "enforce"
    assert call(world, "Write", {"file_path": str(world["outside"] / "a.txt")}).verdict == ev.DENY
    assert call(world, "Write", {"file_path": str(world["root"] / "in.txt")}).verdict == ev.ALLOW


def test_no_policy_file_is_the_default_scope(world):
    assert not world["policy"].exists()
    got = ev.normalize("claude", {"tool_name": "Read", "tool_input": {"file_path": "x"}, "cwd": str(world["root"])})
    assert got.roots == (str(world["root"]), str(world["wiki"]))
    assert got.policy.preset == "standard" and not got.policy.failed_closed


def test_guard_mode_off_allows_and_warn_allows_with_the_reason(world):
    outside = {"file_path": str(world["outside"] / "a.txt")}
    write_policy(world, '[guard]\nmode = "off"\n[hooks]\npretool = false\n')
    assert call(world, "Write", outside).verdict == ev.ALLOW
    write_policy(world, '[guard]\nmode = "warn"\n')
    got = call(world, "Write", outside)
    assert got.verdict == ev.ALLOW and got.reason.startswith("warn only") and got.rule
    write_policy(world, '[guard]\nmode = "enforce"\n')
    assert call(world, "Write", outside).verdict == ev.DENY


def test_the_policy_files_and_the_pointer_cannot_be_written_even_when_a_root_covers_them(world):
    repo_policy = world["root"] / ".shapa" / "shapa.toml"
    service_policy = world["root"] / "out" / ".shapa.toml"
    paths = (world["policy"], world["home"] / ".shapa" / "config.json", repo_policy, service_policy)
    for path in paths:
        assert call(world, "Write", {"file_path": str(path)}).verdict == ev.DENY, path
        assert sh(world, f"echo x > {path}").verdict == ev.DENY, path
        assert sh(world, f"sed -i s/a/b/ {path}").verdict == ev.DENY, path
        assert sh(world, f"cp in.txt {path}").verdict == ev.DENY, path
    assert call(world, "Write", {"file_path": str(world["wiki"] / "other.json")}).verdict == ev.ALLOW
    link = world["root"] / "link"
    link.symlink_to(world["policy"])
    assert call(world, "Write", {"file_path": "link"}).verdict == ev.DENY


def test_docker_bind_mounts_are_write_checked(world):
    cases(world, denied=[
        "docker run -v @O@:/x img", "docker run -v @O@:/x:ro img", "docker run --volume @O@:/x img", "docker run --volume=@O@:/x img",
        "docker run -v@O@:/x img", "docker run -itv @O@:/x img", "docker run -v /:/host img", "docker run -v /var/run/docker.sock:/s img",
        "docker run -v ~/.ssh:/s img", "docker run --mount type=bind,source=@O@,target=/x img",
        "docker run --mount type=bind,src=@O@,dst=/x img", "docker run --mount=type=bind,source=@O@,target=/x img",
        "podman run -v @O@:/x img", "docker-compose run -v @O@:/x svc", "docker compose run -v @O@:/x svc", "nerdctl run -v @O@:/x img",
        "docker run -v $PWD:/x img", "docker run -v ${HOME}/x:/x img", "docker run --mount type=bind,source=$X,target=/x img",
        "docker run -v ../..:/x img", "sudo docker run -v @O@:/x img", "docker run -d -v out:/a -v @O@:/b img",
        "timeout 5 docker run -v @O@:/x img", "env X=1 docker run -v @O@:/x img",
    ], allowed=[
        "docker run img", "docker run -v out:/x img", "docker run -v ./out:/x img", "docker run -v @W@:/x img", "docker run -v in.txt:/x:ro img",
        "docker run --mount type=volume,source=data,target=/x img", "docker run --mount type=bind,source=./out,target=/x img",
        "docker run -v namedvol:/data img", "docker ps -v", "docker -v", "docker build -t x .", "docker run -e A=B img",
    ])


PATCH = "*** Begin Patch\n*** Add File: {path}\n+hi\n*** End Patch"


def test_a_patch_envelope_is_scope_checked_wherever_it_travels(world):
    outside = str(world["outside"])
    inside = PATCH.format(path="notes.txt")
    outer = PATCH.format(path=f"{outside}/pwned.txt")
    assert call(world, "apply_patch", {"command": inside}, "codex").verdict == ev.ALLOW
    assert call(world, "apply_patch", {"command": outer}, "codex").verdict == ev.DENY
    assert call(world, "apply_patch", {"patch": outer}, "opencode").verdict == ev.DENY
    assert call(world, "patch", {"patchText": outer}, "opencode").verdict == ev.DENY
    cases(world, denied=[
        f"apply_patch <<'EOF'\n{outer}\nEOF", f"apply_patch <<EOF\n{outer}\nEOF", f"cat <<'EOF' | apply_patch\n{outer}\nEOF",
        f"apply_patch <<< '{outer}'", f"apply_patch '{outer}'", f"echo done; apply_patch <<'EOF'\n{outer}\nEOF",
        f"apply_patch <<'EOF'\n{inside}\n{outer}\nEOF", "apply_patch <<'EOF'\n*** Begin Patch\n*** Update File: a\n*** Move to: ../../x\n*** End Patch\nEOF",
        "apply_patch <<'EOF'\n*** Begin Patch\n*** Delete File: ../x\n*** End Patch\nEOF",
        "apply_patch <<'EOF'\n*** Begin Patch\n*** Add File:   ../x  \r\n+x\n*** End Patch\nEOF",
        "apply_patch <<'EOF'\n*** Begin Patch\n\ufeff*** Add File: ../x\n*** End Patch\nEOF",
        "apply_patch <<'EOF'\n*** Begin Patch\n*** Add File: ok\n+*** End Patch\n*** Add File: ../x\n*** End Patch\nEOF",
        "apply_patch <<'EOF'\n*** Begin Patch\n*** Surprise: x\n*** End Patch\nEOF", "apply_patch <<'EOF'\n*** Begin Patch\n*** End Patch\nEOF",
    ], allowed=[f"apply_patch <<'EOF'\n{inside}\nEOF", f"cat <<'EOF' | apply_patch\n{inside}\nEOF", "echo no patch here"])


def test_a_patch_to_a_shell_tool_is_a_write_in_the_directory_the_tool_names(world):
    payload = {"tool_name": "shell_command", "cwd": str(world["root"]),
               "tool_input": {"command": PATCH.format(path="a.txt"), "workdir": str(world["outside"])}}
    event = ev.normalize("codex", payload)
    assert event.kind == "write" and event.cwd == str(world["outside"]) and engine.decide(event).verdict == ev.DENY


def test_the_edit_tools_of_every_harness_are_scope_checked(world):
    out = str(world["outside"] / "a")
    for harness, tool, key in (("claude", "Edit", "file_path"), ("claude", "MultiEdit", "file_path"), ("claude", "NotebookEdit", "notebook_path"),
                               ("gemini", "write_file", "file_path"), ("gemini", "replace", "file_path"),
                               ("opencode", "edit", "filePath"), ("opencode", "write", "filePath"), ("codex", "Write", "file_path")):
        assert call(world, tool, {key: out}, harness).verdict == ev.DENY, (harness, tool)
        assert call(world, tool, {key: "in-scope.txt"}, harness).verdict == ev.ALLOW, (harness, tool)
