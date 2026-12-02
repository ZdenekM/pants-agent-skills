from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
IGNORED = shutil.ignore_patterns(".git", ".ai", ".omen", ".serena", ".mypy_cache", ".pytest_cache", "__pycache__")


class VersioningValidationTest(unittest.TestCase):
    def validate(self, mutate) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "repo"
            shutil.copytree(REPO_ROOT, copy, ignore=IGNORED)
            mutate(copy)
            return subprocess.run(
                [sys.executable, str(copy / "scripts" / "validate_skill.py")],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )

    def test_the_repository_passes(self) -> None:
        self.assertEqual(self.validate(lambda copy: None).returncode, 0)

    def test_version_without_a_changelog_entry_fails(self) -> None:
        completed = self.validate(lambda copy: (copy / "skills/pants/VERSION").write_text("0.2.0\n", encoding="utf-8"))
        self.assertEqual(completed.returncode, 1)
        self.assertIn("CHANGELOG.md", completed.stderr)

    def test_version_that_is_not_semver_fails(self) -> None:
        completed = self.validate(lambda copy: (copy / "skills/pants/VERSION").write_text("v1\n", encoding="utf-8"))
        self.assertEqual(completed.returncode, 1)
        self.assertIn("MAJOR.MINOR.PATCH", completed.stderr)

    def test_bundle_license_must_match_the_root_license(self) -> None:
        def mutate(copy: Path) -> None:
            with (copy / "skills/pants/LICENSE.txt").open("a", encoding="utf-8") as handle:
                handle.write("\nedited\n")

        completed = self.validate(mutate)
        self.assertEqual(completed.returncode, 1)
        self.assertIn("LICENSE.txt", completed.stderr)


if __name__ == "__main__":
    unittest.main()
