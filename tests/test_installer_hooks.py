"""J274: prune is operator-run only, so `shapa doctor` flags a hook that runs `shapa maintain --prune` and says how to
remove it (`shapa connect` removes it: tests/test_connect_claude.py)."""

from __future__ import annotations

import json
import unittest

from shapa import status
from tests.test_doctor import DoctorCase

# Every form a prune hook has taken: the bare command, an absolute path, the `python3 -m shapa` fallback, an env
# prefix, a quoted path and a compound command.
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
        self.assertIn("shapa connect", out)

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
