from __future__ import annotations

from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
IGNORED = shutil.ignore_patterns(".git", ".ai", ".omen", ".serena", ".mypy_cache", ".pytest_cache", "__pycache__")
HEADER = "# Changelog\n\n## [Unreleased]\n\n"


def changelog(*versions: str, extra: str = "") -> str:
    return HEADER + extra + "".join(f"## [{v}] - 2026-12-0{i + 1}\n\n- entry\n\n" for i, v in enumerate(versions))


class VersioningValidationTest(unittest.TestCase):
    def validate(self, version: str | None = None, log: str | None = None, mutate=None) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "repo"
            shutil.copytree(REPO_ROOT, copy, ignore=IGNORED)
            if version is not None:
                (copy / "skills/pants/VERSION").write_text(version + "\n", encoding="utf-8")
            if log is not None:
                (copy / "CHANGELOG.md").write_text(log, encoding="utf-8")
            if mutate:
                mutate(copy)
            return subprocess.run(
                [sys.executable, str(copy / "scripts" / "validate_skill.py")],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )

    def assertFails(self, completed: subprocess.CompletedProcess[str], text: str) -> None:
        self.assertEqual(completed.returncode, 1, completed.stdout)
        self.assertIn(text, completed.stderr)

    def test_the_repository_passes(self) -> None:
        self.assertEqual(self.validate().returncode, 0)

    def test_matching_newest_release_passes_including_prerelease_and_build(self) -> None:
        for version in ("1.4.0", "0.2.0-rc.1", "0.2.0+build.7"):
            with self.subTest(version):
                self.assertEqual(self.validate(version, changelog(version, "0.1.0")).returncode, 0)

    def test_version_matching_an_older_release_fails(self) -> None:
        self.assertFails(self.validate("0.1.0", changelog("0.2.0", "0.1.0")), "newest release heading")

    def test_changelog_without_a_release_fails(self) -> None:
        self.assertFails(self.validate("0.1.0", HEADER), "newest release heading")

    def test_version_that_is_not_semver_fails(self) -> None:
        for version in ("v1", "1.2", "01.2.3", "1.2.3-01"):
            with self.subTest(version):
                self.assertFails(self.validate(version, changelog(version)), "SemVer")

    def test_release_heading_in_a_fenced_example_does_not_count(self) -> None:
        example = "```markdown\n## [0.2.0] - 2026-12-09\n```\n\n"
        self.assertFails(self.validate("0.2.0", changelog("0.1.0", extra=example)), "newest release heading")

    def test_malformed_or_duplicate_headings_fail(self) -> None:
        for heading in ("## 0.1.0", "## [0.1.0]", "## [0.1.0] - 2026-99-99", "## [v1] - 2026-12-01"):
            with self.subTest(heading):
                self.assertFails(self.validate("0.1.0", changelog("0.1.0") + heading + "\n"), "neither")
        self.assertFails(self.validate("0.1.0", changelog("0.1.0", "0.1.0")), "twice")

    def test_unreleased_must_be_single_and_on_top(self) -> None:
        self.assertFails(self.validate("0.1.0", changelog("0.1.0") + "## [Unreleased]\n"), "[Unreleased]")
        self.assertFails(self.validate("0.1.0", HEADER + changelog("0.1.0")), "[Unreleased]")

    def test_missing_version_or_changelog_is_reported(self) -> None:
        for name in ("skills/pants/VERSION", "CHANGELOG.md"):
            with self.subTest(name):
                self.assertFails(self.validate(mutate=lambda copy, name=name: (copy / name).unlink()), "Missing")

    def test_nested_fence_example_does_not_count(self) -> None:
        example = "````markdown\n```\ncode\n```\n## [9.9.9] - 2026-01-01\n````\n\n"
        self.assertFails(self.validate("9.9.9", changelog("0.1.0", extra=example)), "newest release heading")

    def test_bundle_license_must_be_a_regular_byte_copy(self) -> None:
        def edited(copy: Path) -> None:
            with (copy / "skills/pants/LICENSE.txt").open("a", encoding="utf-8") as handle:
                handle.write("\nedited\n")

        def removed(copy: Path) -> None:
            (copy / "skills/pants/LICENSE.txt").unlink()

        def linked(copy: Path) -> None:
            (copy / "skills/pants/LICENSE.txt").unlink()
            os.symlink("../../LICENSE", copy / "skills/pants/LICENSE.txt")

        cases = [edited, removed] + ([linked] if os.name != "nt" else [])
        for mutate in cases:
            with self.subTest(mutate.__name__):
                self.assertFails(self.validate(mutate=mutate), "LICENSE.txt")


if __name__ == "__main__":
    unittest.main()
