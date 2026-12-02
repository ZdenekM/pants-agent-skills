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
README = REPO_ROOT / "README.md"
UPSTREAM = "ZdenekM/pants-agent-skills"
CHOOSER = f"https://github.com/{UPSTREAM}/issues/new/choose"
FIELD_TYPES = {
    "guidance": "input",
    "what-happened": "textarea",
    "expected": "textarea",
    "example": "textarea",
    "pants-version": "input",
    "runtime": "dropdown",
    "skill-version": "input",
    "privacy": "checkboxes",
}


@unittest.skipIf(yaml is None, "needs PyYAML")
class IssueFormTest(unittest.TestCase):
    def setUp(self) -> None:
        self.form = yaml.safe_load(FORM.read_text(encoding="utf-8"))
        self.fields = {item["id"]: item for item in self.form["body"] if item["type"] != "markdown"}

    def test_form_has_the_expected_fields(self) -> None:
        self.assertTrue(self.form["name"])
        self.assertTrue(self.form["description"])
        self.assertTrue(self.form["title"].startswith("[friction]"))
        self.assertEqual({key: item["type"] for key, item in self.fields.items()}, FIELD_TYPES)
        ids = [item["id"] for item in self.form["body"] if item["type"] != "markdown"]
        labels = [item["attributes"]["label"] for item in self.fields.values()]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(labels), len(set(labels)))
        self.assertTrue(all(labels))

    def test_required_fields_and_rendering(self) -> None:
        for key in ("guidance", "what-happened"):
            self.assertIs(self.fields[key]["validations"]["required"], True, key)
        self.assertEqual(self.fields["example"]["attributes"]["render"], "shell")
        self.assertNotIn("labels", self.form)

    def test_privacy_confirmation_is_required(self) -> None:
        options = self.fields["privacy"]["attributes"]["options"]
        self.assertTrue(options)
        for option in options:
            self.assertTrue(option["label"])
            self.assertIs(option["required"], True)

    def test_reference_drafts_under_the_form_labels(self) -> None:
        text = " ".join(REFERENCE.read_text(encoding="utf-8").split())
        for key, item in self.fields.items():
            if key != "privacy":
                self.assertIn(f'"{item["attributes"]["label"]}"', text, key)


class ReportingReferenceTest(unittest.TestCase):
    def test_every_gh_issue_command_names_the_upstream_repository(self) -> None:
        text = REFERENCE.read_text(encoding="utf-8")
        # A backslash-newline continues the command; try it before the single-character branch.
        commands = re.findall(r"gh issue \w+(?:\\\n|[^\n`])*", text)
        verbs = {command.split()[2] for command in commands}
        self.assertTrue({"create", "comment", "list"} <= verbs, verbs)
        for command in commands:
            self.assertRegex(command, rf"--repo {re.escape(UPSTREAM)}(\s|$)")

    def test_links_to_new_issues_are_the_static_chooser(self) -> None:
        for path in (REFERENCE, README):
            links = re.findall(r"https://github\.com/[^\s`)]+/issues/new[^\s`)]*", path.read_text(encoding="utf-8"))
            self.assertTrue(links, path)
            for link in links:
                # A query string here would send draft text to GitHub when the link is opened.
                self.assertEqual(link.rstrip("."), CHOOSER, path)
        self.assertTrue(FORM.is_file())


if __name__ == "__main__":
    unittest.main()
