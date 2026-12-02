from __future__ import annotations

from pathlib import Path
import re
import unittest

try:
    import yaml
except ImportError:  # PyYAML is optional for the rest of the suite
    yaml = None


REPO_ROOT = Path(__file__).resolve().parents[1]
FORM = REPO_ROOT / ".github" / "ISSUE_TEMPLATE" / "agent-friction.yml"
REFERENCE = REPO_ROOT / "skills" / "pants" / "references" / "reporting-friction.md"


@unittest.skipIf(yaml is None, "needs PyYAML")
class IssueFormTest(unittest.TestCase):
    def setUp(self) -> None:
        self.form = yaml.safe_load(FORM.read_text(encoding="utf-8"))

    def test_form_has_the_keys_github_requires(self) -> None:
        self.assertTrue(self.form["name"])
        self.assertTrue(self.form["description"])
        fields = [item for item in self.form["body"] if item["type"] != "markdown"]
        ids = [item["id"] for item in fields]
        self.assertEqual(len(ids), len(set(ids)), ids)
        for item in fields:
            self.assertTrue(item["attributes"]["label"], item)

    def test_privacy_confirmation_is_required(self) -> None:
        privacy = next(item for item in self.form["body"] if item.get("id") == "privacy")
        self.assertTrue(all(option["required"] for option in privacy["attributes"]["options"]))

    def test_no_prefill_or_labels_are_relied_on(self) -> None:
        self.assertNotIn("labels", self.form)


class ReportingReferenceTest(unittest.TestCase):
    def test_every_gh_issue_command_names_the_repository(self) -> None:
        text = REFERENCE.read_text(encoding="utf-8")
        commands = re.findall(r"gh issue \w+[^\n`]*", text)
        self.assertTrue(commands)
        for command in commands:
            self.assertIn("--repo ZdenekM/pants-agent-skills", command)

    def test_reference_points_at_the_form_chooser(self) -> None:
        text = REFERENCE.read_text(encoding="utf-8")
        self.assertIn("https://github.com/ZdenekM/pants-agent-skills/issues/new/choose", text)
        self.assertTrue(FORM.is_file())


if __name__ == "__main__":
    unittest.main()
