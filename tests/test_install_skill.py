from __future__ import annotations

import importlib.util
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALLER = REPO_ROOT / "scripts" / "install_skill.py"


class InstallSkillTest(unittest.TestCase):
    def run_installer(
        self,
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(INSTALLER), *args],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            check=check,
        )

    def test_dry_run_does_not_create_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_root = Path(tmp) / "skills"
            completed = self.run_installer(
                [
                    "--target-root",
                    str(target_root),
                    "--dry-run",
                ],
            )

            self.assertIn("Install skill:", completed.stdout)
            self.assertFalse((target_root / "pants").exists())

    def test_install_copies_skill_and_refuses_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_root = Path(tmp) / "skills"
            install_cmd = [
                "--target-root",
                str(target_root),
            ]

            self.run_installer(install_cmd)
            installed = target_root / "pants"
            self.assertTrue((installed / "SKILL.md").is_file())
            self.assertTrue((installed / "scripts" / "pants_repo_probe.py").is_file())

            completed = self.run_installer(
                install_cmd,
                check=False,
            )
            self.assertNotEqual(completed.returncode, 0)
            self.assertIn("Target already exists:", completed.stderr)

    def test_force_replaces_existing_skill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_root = Path(tmp) / "skills"
            installed = target_root / "pants"

            self.run_installer(["--target-root", str(target_root)])
            marker = installed / "local-only.txt"
            marker.write_text("old install", encoding="utf-8")

            self.run_installer(["--target-root", str(target_root), "--force"])

            self.assertTrue((installed / "SKILL.md").is_file())
            self.assertFalse(marker.exists())

    def test_backup_preserves_existing_skill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_root = Path(tmp) / "skills"
            installed = target_root / "pants"

            self.run_installer(["--target-root", str(target_root)])
            marker = installed / "local-only.txt"
            marker.write_text("old install", encoding="utf-8")

            self.run_installer(["--target-root", str(target_root), "--backup"])

            # Never inside the skills root, where the runtime would load it as a second copy.
            self.assertEqual(sorted(target_root.glob("pants.backup.*")), [])
            backups = sorted((target_root.parent / "skills-backups").glob("pants.backup.*"))
            self.assertEqual(len(backups), 1)
            self.assertTrue((backups[0] / "local-only.txt").is_file())
            self.assertTrue((installed / "SKILL.md").is_file())
            self.assertFalse(marker.exists())

    def test_runtime_defaults_use_environment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            generic_root = Path(tmp) / "generic-skills"
            codex_home = Path(tmp) / "codex-home"
            base_env = {key: value for key, value in os.environ.items() if key not in {"AGENT_SKILLS_DIR", "CODEX_HOME"}}

            env = {**base_env, "AGENT_SKILLS_DIR": str(generic_root)}
            self.run_installer([], env=env)
            self.assertTrue((generic_root / "pants" / "SKILL.md").is_file())

            env = {**base_env, "CODEX_HOME": str(codex_home)}
            self.run_installer(["--runtime", "codex"], env=env)
            self.assertTrue((codex_home / "skills" / "pants" / "SKILL.md").is_file())

    def test_claude_runtime_uses_claude_config_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            claude_home = Path(tmp) / "claude-home"
            env = {key: value for key, value in os.environ.items() if key != "CLAUDE_CONFIG_DIR"}
            env["CLAUDE_CONFIG_DIR"] = str(claude_home)

            self.run_installer(["--runtime", "claude"], env=env)

            self.assertTrue((claude_home / "skills" / "pants" / "SKILL.md").is_file())

    def test_check_passes_on_a_fresh_install_and_ignores_bytecode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_root = Path(tmp) / "skills"
            self.run_installer(["--target-root", str(target_root)])
            cache = target_root / "pants" / "scripts" / "__pycache__"
            cache.mkdir(exist_ok=True)
            (cache / "helper.cpython-312.pyc").write_bytes(b"cached")

            completed = self.run_installer(["--target-root", str(target_root), "--check"])

            self.assertIn("Up to date", completed.stdout)

    def test_check_reports_stale_missing_and_extra_files_without_changing_them(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_root = Path(tmp) / "skills"
            self.run_installer(["--target-root", str(target_root)])
            installed = target_root / "pants"
            (installed / "SKILL.md").write_text("old\n", encoding="utf-8")
            (installed / "references" / "sources.md").unlink()
            (installed / "local-only.txt").write_text("x", encoding="utf-8")

            completed = self.run_installer(["--target-root", str(target_root), "--check"], check=False)

            self.assertEqual(completed.returncode, 1)
            self.assertIn("differs: SKILL.md", completed.stdout)
            self.assertIn("missing: references/sources.md", completed.stdout)
            self.assertIn("extra: local-only.txt", completed.stdout)
            self.assertEqual((installed / "SKILL.md").read_text(encoding="utf-8"), "old\n")

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_check_follows_file_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = REPO_ROOT / "skills" / "pants"
            installed = Path(tmp) / "skills" / "pants"
            for path in source.rglob("*"):
                if path.is_file() and "__pycache__" not in path.parts and path.parent.name != "references":
                    link = installed / path.relative_to(source)
                    link.parent.mkdir(parents=True, exist_ok=True)
                    link.symlink_to(path)
            # A linked directory as well as linked files; and a loop that must not hang the walk.
            (installed / "references").symlink_to(source / "references", target_is_directory=True)
            (installed / "scripts" / "loop").symlink_to(installed / "scripts", target_is_directory=True)

            completed = self.run_installer(["--target-root", str(installed.parent), "--check"])

            self.assertIn("Up to date", completed.stdout)

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_check_reports_dangling_links_and_backup_copies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_root = Path(tmp) / "skills"
            self.run_installer(["--target-root", str(target_root)])
            installed = target_root / "pants"
            (installed / "SKILL.md").unlink()
            (installed / "SKILL.md").symlink_to(Path(tmp) / "gone.md")
            shutil.copytree(installed / "references", target_root / "pants.backup.20260101T000000Z")
            (target_root / "pants.backup.20260101T000000Z" / "SKILL.md").write_text("old", encoding="utf-8")

            completed = self.run_installer(["--target-root", str(target_root), "--check"], check=False)

            self.assertEqual(completed.returncode, 1, completed.stderr)
            self.assertIn("unreadable: SKILL.md", completed.stdout)
            self.assertIn("duplicate copy the runtime also loads", completed.stdout)

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_check_lists_both_spellings_of_an_aliased_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_root = Path(tmp) / "skills"
            self.run_installer(["--target-root", str(target_root)])
            installed = target_root / "pants"
            (installed / "alias").symlink_to(installed / "references", target_is_directory=True)

            completed = self.run_installer(["--target-root", str(target_root), "--check"], check=False)

            self.assertEqual(completed.returncode, 1)
            self.assertIn("extra: alias/sources.md", completed.stdout)
            # A global visited set would skip whichever spelling comes second.
            self.assertNotIn("missing:", completed.stdout)

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs POSIX permissions")
    def test_unreadable_directory_fails_the_check_instead_of_passing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_root = Path(tmp) / "skills"
            self.run_installer(["--target-root", str(target_root)])
            hidden = target_root / "pants" / "local-extra"
            hidden.mkdir()
            hidden.chmod(0)
            try:
                completed = self.run_installer(["--target-root", str(target_root), "--check"], check=False)
            finally:
                hidden.chmod(0o755)

            self.assertEqual(completed.returncode, 2, completed.stdout)

    def test_check_with_force_is_a_usage_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for flags in (["--force"], ["--force", "--backup"], ["--dry-run"]):
                with self.subTest(flags=flags):
                    completed = self.run_installer(
                        ["--target-root", str(Path(tmp) / "skills"), "--check", *flags], check=False
                    )

                    self.assertEqual(completed.returncode, 2)

    def test_empty_codex_home_means_the_default_not_the_current_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "HOME": tmp, "CODEX_HOME": ""}
            completed = subprocess.run(
                [sys.executable, str(INSTALLER), "--runtime", "codex", "--skill-dir", "skills/pants", "--check"],
                cwd=REPO_ROOT,
                text=True,
                stdout=subprocess.PIPE,
                env=env,
                check=False,
            )

            self.assertEqual(completed.returncode, 1, completed.stdout)
            self.assertIn(str(Path(tmp) / ".codex" / "skills" / "pants"), completed.stdout)

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs POSIX permissions")
    def test_unlistable_skills_root_fails_the_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_root = Path(tmp) / "skills"
            self.run_installer(["--target-root", str(target_root)])
            target_root.chmod(0o111)  # the install can be reached, its siblings cannot be listed
            try:
                completed = self.run_installer(["--target-root", str(target_root), "--check"], check=False)
            finally:
                target_root.chmod(0o755)

            self.assertEqual(completed.returncode, 2, completed.stdout)

    def test_backup_with_relative_root_lands_outside_it_and_never_collides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_root = Path(tmp) / "skills"
            self.run_installer(["--target-root", str(target_root)])
            env = dict(os.environ)
            for _ in range(2):
                subprocess.run(
                    [sys.executable, str(INSTALLER), "--target-root", ".", "--backup"],
                    cwd=target_root,
                    check=True,
                    stdout=subprocess.PIPE,
                    env=env,
                )

            backups = sorted((Path(tmp) / "skills-backups").iterdir())
            self.assertEqual(len(backups), 2)
            for backup in backups:
                self.assertTrue((backup / "SKILL.md").is_file(), backup)

    def test_check_with_missing_source_is_an_error_not_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            completed = self.run_installer(
                ["--skill-dir", str(Path(tmp) / "nosuch"), "--target-root", str(Path(tmp) / "skills"), "--check"],
                check=False,
            )

            self.assertEqual(completed.returncode, 2)
            self.assertIn("Skill source does not exist", completed.stderr)

    def test_check_reports_a_missing_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            completed = self.run_installer(["--target-root", str(Path(tmp) / "skills"), "--check"], check=False)

            self.assertEqual(completed.returncode, 1)
            self.assertIn("not installed", completed.stdout)

    def test_copy_ignores_generated_python_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "custom-skill"
            target_root = Path(tmp) / "skills"
            (source / "scripts" / "__pycache__").mkdir(parents=True)
            (source / "SKILL.md").write_text(
                textwrap.dedent(
                    """\
                    ---
                    name: custom-skill
                    description: fixture
                    ---
                    """
                ),
                encoding="utf-8",
            )
            (source / "scripts" / "helper.py").write_text("print('ok')\n", encoding="utf-8")
            (source / "scripts" / "__pycache__" / "helper.pyc").write_bytes(b"cached")

            self.run_installer(["--skill-dir", str(source), "--target-root", str(target_root)])

            installed = target_root / "custom-skill"
            self.assertTrue((installed / "scripts" / "helper.py").is_file())
            self.assertFalse((installed / "scripts" / "__pycache__").exists())


def load_installer():
    spec = importlib.util.spec_from_file_location("install_skill", INSTALLER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BackupPathTest(unittest.TestCase):
    def setUp(self) -> None:
        self.installer = load_installer()

    def test_existing_backup_name_gets_a_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "skills" / "pants"
            first = self.installer.backup_path_for(target, "T")
            first.mkdir(parents=True)

            second = self.installer.backup_path_for(target, "T")

            self.assertEqual(first, Path(tmp) / "skills-backups" / "pants.backup.T")
            self.assertEqual(second, first.with_name("pants.backup.T.1"))

    def test_filesystem_root_is_refused(self) -> None:
        with self.assertRaises(SystemExit):
            self.installer.backup_path_for(Path(os.path.abspath(os.sep)) / "pants", "T")

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_skills_root_that_is_physically_the_filesystem_root_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            link = Path(tmp) / "skills"
            link.symlink_to(os.path.abspath(os.sep), target_is_directory=True)

            # Lexically <tmp>/skills; physically /, like /var/run/.. on a host where /var/run links to /run.
            with self.assertRaises(SystemExit):
                self.installer.backup_path_for(link / "pants", "T")

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_dotdot_after_a_symlink_cannot_put_backups_inside_the_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            skills = Path(tmp) / "skills"
            (skills / "sub").mkdir(parents=True)
            (skills / "child").mkdir()
            (skills / "child" / "link").symlink_to(skills / "sub", target_is_directory=True)

            # Lexically skills/child, physically skills: skills/child-backups would be inside it.
            with self.assertRaises(SystemExit):
                self.installer.backup_path_for(skills / "child" / "link" / ".." / "pants", "T")


if __name__ == "__main__":
    unittest.main()
