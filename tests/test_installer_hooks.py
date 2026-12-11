"""J274: prune is operator-run only, so install.sh never wires `shapa maintain
--prune` as a hook, removes exactly the entries that run it from a settings
file that already holds one, and `shapa doctor` flags one that is still wired.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from shapa import status
from tests.test_doctor import DoctorCase
from tests.test_installer_mcp import InstallShTestCase

# Every form a prune hook has taken: the bare command, an absolute path, the
# `python3 -m shapa` fallback, an env prefix, a quoted path and a compound command.
PRUNE_FORMS = [
    "shapa maintain --prune",
    "/home/u/.local/bin/shapa maintain --prune",
    "/opt/shapa-llm/.venv/bin/shapa maintain --prune",
    "python3 -m shapa maintain --prune",
    "SHAPA_MEMORY=/x/wiki shapa maintain --prune",
    '"/opt/my tools/shapa" maintain --prune',
    "shapa maintain --verbose --prune",
    "shapa capture ; shapa maintain --prune",
]
# Commands that look close but are not a prune: they must survive untouched.
NOT_PRUNE = [
    "shapa maintain --dry-run",
    "shapa maintain --prune --dry-run",
    "shapa maintain --pruned",
    "shapa capture",
    "echo shapa maintain",
    "/opt/other/tool maintain --prune",
]


def entry(command, matcher=""):
    return {"matcher": matcher, "hooks": [{"type": "command", "command": command, "timeout": 60}]}


class PruneHookCase(InstallShTestCase):
    def write_settings(self, hooks):
        self.settings.write_text(json.dumps({"theme": "dark", "hooks": hooks}), encoding="utf-8")

    def commands(self, event):
        return [h["command"] for e in self.settings_hooks().get(event, []) for h in e["hooks"]]

    def all_commands(self):
        return [h["command"] for es in self.settings_hooks().values() for e in es for h in e["hooks"]]


class TestFreshInstall(PruneHookCase):
    def test_a_fresh_install_wires_capture_on_stop_and_no_prune_anywhere(self):
        self.add_stub_harness("claude")
        result = self.run_install(["--no-embeddings"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([c for c in self.commands("Stop") if c.endswith("capture")], [self.commands("Stop")[0]])
        self.assertEqual(len(self.commands("Stop")), 1, self.commands("Stop"))
        self.assertFalse([c for c in self.all_commands() if "--prune" in c], self.all_commands())
        self.assertNotIn("maintain --prune", result.stdout)

    def test_the_installer_has_no_prune_command_to_wire(self):
        text = (Path(__file__).resolve().parent.parent / "install.sh").read_text(encoding="utf-8")
        self.assertNotIn("MAINTAIN_CMD", text)
        self.assertNotIn("Stop             -> $INV capture ;", text)


class TestExistingPruneHook(PruneHookCase):
    def test_every_prune_form_is_removed_and_the_rest_of_the_file_is_kept(self):
        self.add_stub_harness("claude")
        for form in PRUNE_FORMS:
            with self.subTest(form=form):
                other = entry("/usr/local/bin/my-own-stop-hook", "Bash")
                self.write_settings({"Stop": [entry(form), other], "Notification": [entry("notify-send hi")]})
                result = self.run_install(["--no-embeddings"])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn(form, self.all_commands())
                self.assertIn("/usr/local/bin/my-own-stop-hook", self.commands("Stop"))
                self.assertIn("notify-send hi", self.commands("Notification"))
                stop = self.settings_hooks()["Stop"]
                self.assertIn(other, stop)                      # kept byte for byte, matcher and timeout too
                self.assertEqual(json.loads(self.settings.read_text())["theme"], "dark")
                self.assertTrue(any(c.endswith("capture") for c in self.commands("Stop")))

    def test_lookalikes_are_kept(self):
        self.add_stub_harness("claude")
        self.write_settings({"Stop": [entry(c) for c in NOT_PRUNE]})
        self.assertEqual(self.run_install(["--no-embeddings"]).returncode, 0)
        for c in NOT_PRUNE:
            self.assertIn(c, self.commands("Stop"))

    def test_only_the_prune_hook_leaves_a_group_that_holds_other_hooks(self):
        self.add_stub_harness("claude")
        group = {"matcher": "", "hooks": [
            {"type": "command", "command": "shapa maintain --prune", "timeout": 60},
            {"type": "command", "command": "keep-me", "timeout": 5}]}
        self.write_settings({"Stop": [group]})
        self.assertEqual(self.run_install(["--no-embeddings"]).returncode, 0)
        stop = self.settings_hooks()["Stop"]
        self.assertEqual(stop[0]["hooks"], [{"type": "command", "command": "keep-me", "timeout": 5}])

    def test_a_prune_hook_on_another_event_is_removed_too(self):
        self.add_stub_harness("claude")
        self.write_settings({"SessionEnd": [entry("shapa maintain --prune")]})
        self.assertEqual(self.run_install(["--no-embeddings"]).returncode, 0)
        self.assertNotIn("shapa maintain --prune", self.all_commands())

    def test_a_second_run_changes_nothing(self):
        self.add_stub_harness("claude")
        self.write_settings({"Stop": [entry("shapa maintain --prune")]})
        self.assertEqual(self.run_install(["--no-embeddings"]).returncode, 0)
        first = self.settings.read_text()
        self.assertEqual(self.run_install(["--no-embeddings"]).returncode, 0)
        self.assertEqual(self.settings.read_text(), first)

    def test_a_dry_run_reports_the_removal_and_writes_nothing(self):
        self.add_stub_harness("claude")
        self.write_settings({"Stop": [entry("shapa maintain --prune")]})
        before = self.settings.read_text()
        result = self.run_install(["--dry-run", "--no-embeddings"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.settings.read_text(), before)
        self.assertIn("would remove", result.stdout)

    def test_a_settings_path_with_spaces_works(self):
        self.add_stub_harness("claude")
        self.settings = self.tmp / "my config" / "settings.json"
        self.settings.parent.mkdir()
        self.write_settings({"Stop": [entry("shapa maintain --prune")]})
        self.assertEqual(self.run_install(["--no-embeddings"]).returncode, 0)
        self.assertNotIn("shapa maintain --prune", self.all_commands())

    def test_malformed_settings_are_an_error_and_stay_as_they_were(self):
        self.add_stub_harness("claude")
        self.settings.write_text("{ not json", encoding="utf-8")
        result = self.run_install(["--no-embeddings"])
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.settings.read_text(), "{ not json")

    def test_uninstall_removes_a_prune_hook_too(self):
        self.add_stub_harness("claude")
        self.write_settings({"Stop": [entry("shapa maintain --prune"), entry("keep-me")]})
        self.assertEqual(self.run_install(["--uninstall", "--no-embeddings"]).returncode, 0)
        self.assertEqual(self.commands("Stop"), ["keep-me"])


class TestDoctorFlagsPrune(DoctorCase):
    def write_hooks(self, hooks):
        self.claude_config_dir.mkdir(parents=True, exist_ok=True)
        (self.claude_config_dir / "settings.json").write_text(json.dumps({"hooks": hooks}), encoding="utf-8")

    def test_every_prune_form_is_a_problem_and_the_lookalikes_are_not(self):
        for form in PRUNE_FORMS:
            with self.subTest(form=form):
                self.write_hooks({"Stop": [entry(form)]})
                found = status.harness_report(self.repo)["prune_hooks"]
                self.assertEqual(found, [form])
        self.write_hooks({"Stop": [entry(c) for c in NOT_PRUNE]})
        self.assertEqual(status.harness_report(self.repo)["prune_hooks"], [])

    def test_doctor_exits_1_and_says_how_to_fix_it(self):
        self.create_global_wiki()
        self.create_repo_wiki()
        fake = self.fake_shapa()
        self.write_hooks({"SessionStart": [entry(f"{fake} bootstrap")], "Stop": [entry(f"{fake} maintain --prune")]})
        code, out = self.run_doctor()
        self.assertEqual(code, 1, out)
        self.assertIn("prune hook", out)
        self.assertIn("operator-run", out)
        self.assertIn("install.sh", out)

    def test_doctor_is_clean_without_one(self):
        self.create_global_wiki()
        self.create_repo_wiki()
        fake = self.fake_shapa()
        self.write_hooks({"SessionStart": [entry(f"{fake} bootstrap")], "Stop": [entry(f"{fake} capture")]})
        code, out = self.run_doctor()
        self.assertEqual(code, 0, out)

    def test_project_level_settings_are_checked_too(self):
        project = self.repo / ".claude"
        project.mkdir()
        (project / "settings.json").write_text(json.dumps({"hooks": {"Stop": [entry("shapa maintain --prune")]}}))
        self.assertEqual(status.harness_report(self.repo)["prune_hooks"], ["shapa maintain --prune"])


if __name__ == "__main__":
    unittest.main()
