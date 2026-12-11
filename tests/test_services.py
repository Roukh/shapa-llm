"""The service map (F46, J311): a repo declares its service folders in its shapa.toml or has them derived, `shapa services`
lists them, and every other module that names a service reads the same map."""

import json
import os

import pytest

from shapa import hierarchy, policy, scope, services


def put(root, rel, text="x = 1\n"):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def repo3(wikis):
    """A repo with three service folders (one by manifest, one by size, one by manifest in a container) and the folders that
    must not be services: docs, tests, scripts, a hidden folder, a tiny folder and a symlink."""
    r = wikis.repo
    put(r, "api/package.json", "{}")
    put(r, "api/server.ts")
    for i in range(services.MIN_CODE_FILES):
        put(r, f"worker/jobs/job{i}.py")
    put(r, "apps/web/pyproject.toml", "")
    put(r, "apps/web/app.py")
    for i in range(40):
        put(r, f"docs/page{i}.md", "text")
        put(r, f"tests/test_{i}.py")
        put(r, f"scripts/run{i}.sh")
    for i in range(3):
        put(r, f"tools/t{i}.py")
    for i in range(30):
        put(r, f".hidden/h{i}.py")
    os.symlink(r / "worker", r / "linked")
    return wikis


def names(m):
    return {s.name: s.folder for s in m.services}


def test_services_are_derived_from_manifests_size_and_containers(repo3):
    m = services.service_map(repo3.repo)
    assert m.source == "derived" and names(m) == {"api": "api", "web": "apps/web", "worker": "worker"}
    assert m.problems == []


def test_the_size_threshold_is_exact(wikis):
    for i in range(services.MIN_CODE_FILES - 1):
        put(wikis.repo, f"small/f{i}.py")
    for i in range(services.MIN_CODE_FILES):
        put(wikis.repo, f"exact/f{i}.py")
    assert names(services.service_map(wikis.repo)) == {"exact": "exact"}


def test_the_service_file_marks_a_folder_as_before(wikis):
    put(wikis.repo, "deep/er/svc/.shapa.toml", "")
    put(wikis.repo, ".shapa.toml", "")                       # at the root it is no service
    m = services.service_map(wikis.repo)
    assert names(m) == {"svc": "deep/er/svc"} and m.services[0].source == "marker"


def test_a_declaration_replaces_the_derivation_and_wrong_entries_are_reported(repo3):
    (repo3.wiki / "segments.toml").write_text(
        '[[service]]\nname = "billing"\nfolder = "api"\n\n[[service]]\nname = "Bad Name"\nfolder = "x"\n\n'
        '[[service]]\nname = "esc"\nfolder = "../outside"\n\n[[service]]\nname = "billing"\nfolder = "web"\n', encoding="utf-8")
    m = services.service_map(repo3.repo)
    assert m.source == "declared" and names(m) == {"billing": "api"}           # worker and web are not services any more
    assert len(m.problems) == 3 and any("slug" in p for p in m.problems) and any("relative path" in p for p in m.problems)
    assert any("twice" in p for p in m.problems)


def test_a_path_belongs_to_the_deepest_service_folder(wikis):
    (wikis.wiki / "segments.toml").write_text('[[service]]\nname = "outer"\nfolder = "services"\n\n'
                                              '[[service]]\nname = "inner"\nfolder = "services/inner"\n', encoding="utf-8")
    m = services.service_map(wikis.repo)
    assert m.of_path("services/inner/x/y.py").name == "inner" and m.of_path("services/other.py").name == "outer"
    assert m.of_path("services-extra/x.py") is None and m.of_path("README.md") is None
    assert scope.service_of("services/inner/a.py", wikis.repo) == "inner"


def test_the_segment_data_never_enters_a_shapa_toml_an_older_shapa_reads(wikis):
    """An older policy loader fails the whole policy closed on a key it does not know, so the declared services and the record types
    live in `segments.toml`, and a rewrite of either config leaves them alone."""
    (wikis.wiki / "segments.toml").write_text('[[service]]\nname = "api"\nfolder = "apps/api"\n', encoding="utf-8")
    hierarchy.set_repo(wikis.wiki, "stage", 2)
    assert hierarchy.load_services(wikis.wiki) == [{"name": "api", "folder": "apps/api"}] and hierarchy.load_repo(wikis.wiki)["read_stage"] == 2
    cfg = hierarchy.load_global(wikis.global_wiki)
    cfg["record_types"].append("payments")
    hierarchy.save_global(wikis.global_wiki, cfg)
    assert "payments" in hierarchy.load_global(wikis.global_wiki)["record_types"]
    for path in (wikis.wiki / "shapa.toml", wikis.global_wiki / "shapa.toml"):
        assert "service" not in path.read_text(encoding="utf-8") and "record_types" not in path.read_text(encoding="utf-8")
    assert policy.load(wikis.repo).problems == ()


def test_a_service_table_that_is_not_a_table_is_refused_not_dropped(wikis):
    (wikis.wiki / "segments.toml").write_text('service = "api"\n', encoding="utf-8")
    with pytest.raises(hierarchy.HierarchyError, match="service"):
        hierarchy.load_services(wikis.wiki)
    m = services.service_map(wikis.repo)
    assert m.services == [] and m.problems


def test_the_cli_lists_the_services_as_text_and_json(repo3, capsys):
    with pytest.raises(SystemExit) as e:
        services.main(["--cwd", str(repo3.repo), "--json"])
    data = json.loads(capsys.readouterr().out)
    assert e.value.code == 0 and data["source"] == "derived"
    assert {s["name"] for s in data["services"]} == {"api", "web", "worker"}
    with pytest.raises(SystemExit):
        services.main(["--cwd", str(repo3.repo)])
    out = capsys.readouterr().out
    assert "derived: 3 services" in out and "apps/web" in out


def test_a_checkout_that_cannot_be_read_has_no_services(tmp_path):
    assert services.service_map(tmp_path / "nowhere").services == []
    assert services.service_map(None).services == []
