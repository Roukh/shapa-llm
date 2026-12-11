"""J210: where a call may write. The launch directory, the global wiki, roots the operator's policy file adds,
docker bind mounts and apply_patch envelopes. Synthetic paths only."""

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


def test_extra_roots_come_from_the_policy_file(world):
    write_policy(world, f'[write]\nextra_roots = ["{world["outside"]}"]\n')
    assert call(world, "Write", {"file_path": str(world["outside"] / "a.txt")}).verdict == ev.ALLOW
    cases(world, allowed=["echo x > @O@/note.md", "cp in.txt @O@/in.txt"], denied=["echo x > @H@/.bashrc"])
    assert ev.normalize("claude", {"tool_name": "Read", "tool_input": {"file_path": "x"}, "cwd": str(world["root"])}) \
        .roots[-1] == str(world["outside"])


def test_a_policy_file_that_is_wrong_refuses_every_call_instead_of_widening_nothing(world):
    home = str(world["home"])
    bad = {
        "root": '[write]\nextra_roots = ["/"]\n',
        "home": f'[write]\nextra_roots = ["{home}"]\n',
        "above home": f'[write]\nextra_roots = ["{world["home"].parent}"]\n',
        "relative": '[write]\nextra_roots = ["out"]\n',
        "tilde": '[write]\nextra_roots = ["~/x"]\n',
        "not a list": '[write]\nextra_roots = "/x"\n',
        "an item that is not text": "[write]\nextra_roots = [5]\n",
        "unknown key": '[write]\nextra_root = ["/x"]\n',
        "unknown table": '[wirte]\nextra_roots = ["/x"]\n',
        "toml": "this is = not toml [",
        "too many": "[write]\nextra_roots = [%s]\n" % ", ".join(f'"/opt/r{i}"' for i in range(21)),
    }
    for name, text in bad.items():
        write_policy(world, text)
        with pytest.raises(ev.Malformed) as err:
            ev.normalize("claude", {"tool_name": "Read", "tool_input": {"file_path": "x"}, "cwd": str(world["root"])})
        assert "policy" in str(err.value), name


def test_a_policy_file_others_can_write_or_a_link_is_refused(world):
    write_policy(world, '[write]\nextra_roots = ["/opt/x"]\n', mode=0o666)
    with pytest.raises(ev.Malformed):
        ev.normalize("claude", {"tool_name": "Read", "tool_input": {"file_path": "x"}, "cwd": str(world["root"])})
    world["policy"].unlink()
    real = world["outside"] / "real.toml"
    real.write_text('[write]\nextra_roots = ["/opt/x"]\n')
    real.chmod(0o600)
    world["policy"].symlink_to(real)
    with pytest.raises(ev.Malformed):
        ev.normalize("claude", {"tool_name": "Read", "tool_input": {"file_path": "x"}, "cwd": str(world["root"])})


def test_no_policy_file_is_the_default_scope(world):
    assert not world["policy"].exists()
    got = ev.normalize("claude", {"tool_name": "Read", "tool_input": {"file_path": "x"}, "cwd": str(world["root"])})
    assert got.roots == (str(world["root"]), str(world["wiki"]))


def test_the_policy_file_and_the_pointer_cannot_be_written_even_when_a_root_covers_them(world):
    write_policy(world, f'[write]\nextra_roots = ["{world["home"] / ".shapa"}"]\n')
    for path in (world["policy"], world["home"] / ".shapa" / "config.json"):
        assert call(world, "Write", {"file_path": str(path)}).verdict == ev.DENY, path
        assert sh(world, f"echo x > {path}").verdict == ev.DENY, path
        assert sh(world, f"sed -i s/a/b/ {path}").verdict == ev.DENY, path
        assert sh(world, f"cp in.txt {path}").verdict == ev.DENY, path
    assert call(world, "Write", {"file_path": str(world["home"] / ".shapa" / "other.json")}).verdict == ev.ALLOW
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
