from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
CACHE_HELPER = REPO_ROOT / "skills" / "pants" / "scripts" / "pants_cache_maintenance.py"
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "minimal-python-pants"


def configure_relative_caches(buildroot: Path, pantsrc_files: str = "[]") -> tuple[Path, Path]:
    """Point the fixture at repo-relative caches.

    `pantsrc_files` defaults to an empty list so the absolute default
    `/etc/pantsrc` is never read: a machine that happens to have one would
    otherwise redirect the cache under test to a real directory.
    """
    pants_toml = buildroot / "pants.toml"
    text = pants_toml.read_text(encoding="utf-8")
    text = text.replace(
        "[source]",
        'named_caches_dir = "cache/named"\n'
        'local_store_dir = "cache/store"\n'
        f"pantsrc_files = {pantsrc_files}\n\n"
        "[source]",
    )
    pants_toml.write_text(text, encoding="utf-8")
    return buildroot / "cache" / "named", buildroot / "cache" / "store"


def write_pantsrc(buildroot: Path, named_cache: Path, local_store: Path) -> Path:
    """Write an rc file into the isolated home used by run_helper."""
    home = buildroot.parent / "home"
    home.mkdir(exist_ok=True)
    rc_path = home / ".pants.rc"
    rc_path.write_text(
        "[GLOBAL]\n"
        f'named_caches_dir = "{named_cache.as_posix()}"\n'
        f'local_store_dir = "{local_store.as_posix()}"\n',
        encoding="utf-8",
    )
    return rc_path


def run_helper(buildroot: Path, *args: str, env: dict[str, str] | None = None) -> dict[str, object]:
    home = buildroot.parent / "home"
    home.mkdir(exist_ok=True)
    child_env = dict(os.environ)
    # Scrub every Pants/PEX variable. PANTS_NAMED_CACHES_DIR and
    # PANTS_LOCAL_STORE_DIR outrank both the config layers and the --home
    # sandbox, so a developer with one exported would have the destructive
    # --apply tests delete their real cache while still passing.
    for key in [key for key in child_env if key.startswith("PANTS_")]:
        del child_env[key]
    # These steer the default cache locations too, and would otherwise point
    # the helper at directories outside the temporary --home.
    for key in ("PEX_ROOT", "XDG_CACHE_HOME", "LOCALAPPDATA", "SCIE_BASE"):
        child_env.pop(key, None)
    child_env["HOME"] = str(home)
    child_env.update(env or {})
    if "--apply" in args:
        # A broken helper, or a real /etc/pantsrc, must not lead a test out of its fixture.
        dry_run = run_helper(buildroot, *[arg for arg in args if arg != "--apply"], env=env)
        for cache in cache_by_name(dry_run).values():
            assert Path(os.path.realpath(str(cache["path"]))).is_relative_to(buildroot.parent.resolve()), cache
    completed = subprocess.run(
        [sys.executable, str(CACHE_HELPER), "--cwd", str(buildroot), "--home", str(home), *args],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
        env=child_env,
        cwd=buildroot.parent,
    )
    return json.loads(completed.stdout)


def cache_by_name(payload: dict[str, object]) -> dict[str, dict[str, object]]:
    caches = payload["caches"]
    assert isinstance(caches, list)
    return {str(cache["name"]): cache for cache in caches}


def shadowed_paths(payload: dict[str, object]) -> set[str]:
    shadowed = payload["shadowed_caches"]
    assert isinstance(shadowed, list)
    return {str(item["path"]) for item in shadowed}


class PantsCacheMaintenanceTest(unittest.TestCase):
    def test_default_report_does_not_delete_cache_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)
            named_cache, _ = configure_relative_caches(buildroot)
            named_cache.mkdir(parents=True)
            (named_cache / "cache.bin").write_bytes(b"x" * 32)

            payload = run_helper(buildroot)
            caches = cache_by_name(payload)

            self.assertTrue(named_cache.exists())
            self.assertEqual(caches["named_caches"]["path"], str(named_cache))
            self.assertEqual(caches["named_caches"]["action"], "report")
            self.assertGreater(caches["named_caches"]["size_bytes"], 0)
            self.assertFalse(payload["apply"])

    def test_limit_without_apply_reports_would_delete_without_deleting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)
            named_cache, _ = configure_relative_caches(buildroot)
            named_cache.mkdir(parents=True)
            (named_cache / "cache.bin").write_bytes(b"x")

            payload = run_helper(buildroot, "--limit", "named_caches=0")
            caches = cache_by_name(payload)

            self.assertTrue(named_cache.exists())
            self.assertEqual(caches["named_caches"]["action"], "would_delete")
            self.assertTrue(caches["named_caches"]["exists"])

    def test_relative_cache_options_are_resolved_from_buildroot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)
            named_cache, local_store = configure_relative_caches(buildroot)

            payload = run_helper(buildroot / "src" / "example")
            caches = cache_by_name(payload)

            self.assertEqual(caches["named_caches"]["path"], str(named_cache))
            self.assertEqual(caches["local_store"]["path"], str(local_store))

    def test_apply_deletes_only_cache_directories_over_explicit_limits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)
            named_cache, local_store = configure_relative_caches(buildroot)
            named_cache.mkdir(parents=True)
            local_store.mkdir(parents=True)
            (named_cache / "cache.bin").write_bytes(b"x")
            (local_store / "store.bin").write_bytes(b"x")

            payload = run_helper(
                buildroot,
                "--limit",
                "named_caches=0",
                "--limit",
                "local_store=1024",
                "--apply",
            )
            caches = cache_by_name(payload)

            self.assertFalse(named_cache.exists())
            self.assertTrue(local_store.exists())
            self.assertEqual(caches["named_caches"]["action"], "deleted")
            self.assertTrue(caches["named_caches"]["exists_before"])
            self.assertFalse(caches["named_caches"]["exists"])
            self.assertEqual(caches["local_store"]["action"], "report")


class PantsrcResolutionTest(unittest.TestCase):
    def test_pantsrc_overrides_pants_toml_and_old_location_is_reported_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)
            declared_named, _ = configure_relative_caches(buildroot, pantsrc_files='["%(homedir)s/.pants.rc"]')
            declared_named.mkdir(parents=True)
            (declared_named / "stale.bin").write_bytes(b"x" * 64)

            live_named = Path(tmp) / "live" / "named"
            live_store = Path(tmp) / "live" / "store"
            live_named.mkdir(parents=True)
            write_pantsrc(buildroot, live_named, live_store)

            payload = run_helper(buildroot)
            caches = cache_by_name(payload)

            self.assertEqual(caches["named_caches"]["path"], str(live_named))
            self.assertEqual(caches["local_store"]["path"], str(live_store))
            self.assertIn(str(declared_named), shadowed_paths(payload))
            self.assertTrue(declared_named.exists())

    def test_environment_variable_wins_over_every_config_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)
            configure_relative_caches(buildroot, pantsrc_files='["%(homedir)s/.pants.rc"]')
            write_pantsrc(buildroot, Path(tmp) / "rc" / "named", Path(tmp) / "rc" / "store")

            env_named = Path(tmp) / "fromenv" / "named"
            payload = run_helper(buildroot, env={"PANTS_NAMED_CACHES_DIR": str(env_named)})
            caches = cache_by_name(payload)

            self.assertEqual(caches["named_caches"]["path"], str(env_named))
            self.assertEqual(caches["named_caches"]["source"], "env:PANTS_NAMED_CACHES_DIR")

    def test_empty_pantsrc_files_list_disables_rc_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)
            declared_named, _ = configure_relative_caches(buildroot, pantsrc_files="[]")
            write_pantsrc(buildroot, Path(tmp) / "rc" / "named", Path(tmp) / "rc" / "store")

            rc_path = buildroot.parent / "home" / ".pants.rc"
            payload = run_helper(buildroot)

            # The rc file exists but must be neither consulted nor listed.
            self.assertEqual(cache_by_name(payload)["named_caches"]["path"], str(declared_named))
            self.assertNotIn(str(rc_path), payload["config_layers"])

    def test_apply_deletes_the_effective_cache_not_the_shadowed_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)
            declared_named, _ = configure_relative_caches(buildroot, pantsrc_files='["%(homedir)s/.pants.rc"]')
            declared_named.mkdir(parents=True)
            (declared_named / "stale.bin").write_bytes(b"x")

            live_named = Path(tmp) / "live" / "named"
            live_named.mkdir(parents=True)
            (live_named / "live.bin").write_bytes(b"x")
            write_pantsrc(buildroot, live_named, Path(tmp) / "live" / "store")

            run_helper(buildroot, "--limit", "named_caches=0", "--apply")

            self.assertFalse(live_named.exists())
            self.assertTrue(declared_named.exists())


class ShadowDetectionTest(unittest.TestCase):
    def test_abandoned_default_location_is_reported(self) -> None:
        """A repo that starts setting the option abandons the built-in default."""
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)
            configure_relative_caches(buildroot)

            home = buildroot.parent / "home"
            abandoned = home / ".cache" / "pants" / "named_caches"
            abandoned.mkdir(parents=True)
            (abandoned / "old.bin").write_bytes(b"x" * 16)

            payload = run_helper(buildroot)

            self.assertIn(str(abandoned), shadowed_paths(payload))
            self.assertTrue(abandoned.exists())

    def test_two_spellings_of_one_directory_are_not_reported_as_stale(self) -> None:
        """A symlinked home must not make the live cache look abandoned."""
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)

            real_cache = Path(tmp) / "real" / "named"
            real_cache.mkdir(parents=True)
            (real_cache / "cache.bin").write_bytes(b"x" * 8)
            link_dir = Path(tmp) / "linked"
            os.symlink(Path(tmp) / "real", link_dir)

            pants_toml = buildroot / "pants.toml"
            text = pants_toml.read_text(encoding="utf-8")
            text = text.replace(
                "[source]",
                f'named_caches_dir = "{(link_dir / "named").as_posix()}"\n'
                'pantsrc_files = ["%(homedir)s/.pants.rc"]\n\n[source]',
            )
            pants_toml.write_text(text, encoding="utf-8")
            write_pantsrc(buildroot, real_cache, Path(tmp) / "real" / "store")

            payload = run_helper(buildroot)

            self.assertEqual(shadowed_paths(payload), set())


class CacheSizingTest(unittest.TestCase):
    def test_hardlinked_content_is_counted_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)
            named_cache, _ = configure_relative_caches(buildroot)
            (named_cache / "wheels").mkdir(parents=True)
            (named_cache / "venv").mkdir(parents=True)

            payload_file = named_cache / "wheels" / "wheel.bin"
            payload_file.write_bytes(b"x" * 4096)
            os.link(payload_file, named_cache / "venv" / "wheel.bin")

            named = cache_by_name(run_helper(buildroot))["named_caches"]

            self.assertEqual(named["file_count"], 2)
            self.assertEqual(named["size_bytes"], 4096)
            self.assertEqual(named["apparent_size_bytes"], 8192)

    def test_symlinked_cache_directory_is_measured(self) -> None:
        """Relocating a cache to another disk and leaving a symlink is normal."""
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)
            named_cache, _ = configure_relative_caches(buildroot)

            target = Path(tmp) / "elsewhere"
            target.mkdir(parents=True)
            (target / "cache.bin").write_bytes(b"x" * 256)
            named_cache.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(target, named_cache)

            named = cache_by_name(run_helper(buildroot))["named_caches"]

            self.assertTrue(named["exists"])
            self.assertEqual(named["size_bytes"], 256)

    def test_symlinked_cache_directory_is_never_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)
            named_cache, _ = configure_relative_caches(buildroot)

            target = Path(tmp) / "elsewhere"
            target.mkdir(parents=True)
            (target / "cache.bin").write_bytes(b"x" * 256)
            named_cache.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(target, named_cache)

            payload = run_helper(buildroot, "--limit", "named_caches=0", "--apply")

            self.assertEqual(cache_by_name(payload)["named_caches"]["action"], "skipped")
            self.assertTrue(target.exists())
            self.assertTrue((target / "cache.bin").exists())


class PexRootReportingTest(unittest.TestCase):
    def test_legacy_user_pex_root_is_reported_and_never_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)
            named_cache, _ = configure_relative_caches(buildroot)
            named_cache.mkdir(parents=True)
            (named_cache / "cache.bin").write_bytes(b"x" * 64)

            home = buildroot.parent / "home"
            legacy_pex = home / ".pex"
            legacy_pex.mkdir(parents=True)
            (legacy_pex / "wheel.bin").write_bytes(b"x" * 128)

            # named_caches really is over its limit here, so --apply deletes it;
            # the legacy pex root lives outside and must survive.
            payload = run_helper(buildroot, "--limit", "named_caches=0", "--apply")

            self.assertEqual(cache_by_name(payload)["named_caches"]["action"], "deleted")
            reported = {str(item["path"]) for item in payload["pex_roots"]}
            self.assertIn(str(legacy_pex), reported)
            self.assertTrue(legacy_pex.exists())

    def test_pex_root_env_var_with_tilde_is_expanded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)
            configure_relative_caches(buildroot)

            home = buildroot.parent / "home"
            env_pex = home / "custom-pex"
            env_pex.mkdir(parents=True)
            (env_pex / "wheel.bin").write_bytes(b"x" * 32)

            payload = run_helper(buildroot, env={"PEX_ROOT": "~/custom-pex"})

            reported = {str(item["path"]) for item in payload["pex_roots"]}
            self.assertIn(str(env_pex), reported)

    def test_nested_pex_root_is_reported_before_its_parent_is_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)
            named_cache, _ = configure_relative_caches(buildroot)
            nested = named_cache / "pex_root"
            nested.mkdir(parents=True)
            (nested / "wheel.bin").write_bytes(b"x" * 512)

            payload = run_helper(buildroot, "--limit", "named_caches=0", "--apply")

            entries = {str(item["path"]): item for item in payload["pex_roots"]}
            self.assertIn(str(nested), entries)
            self.assertTrue(entries[str(nested)]["inside_named_caches"])
            self.assertGreater(entries[str(nested)]["size_bytes"], 0)
            # It goes with its parent; the report must have said so.
            self.assertFalse(nested.exists())
            self.assertIn("note", entries[str(nested)])


FAKE_PEX3 = """\
import sys
from pathlib import Path

args = sys.argv[1:]
assert args[:2] == ["cache", "info"], args
probe = Path(args[args.index("--pex-root") + 1])
# The real cache must never be the one queried: the probe root starts empty.
assert not probe.exists() or not any(probe.iterdir()), probe
print("Path: " + str(probe))
print("")
print("Bootstraps: bootstraps/0")
print("PEX runtime bootstrap code.")
print("Pre-installed Wheels: installed_wheels/{wheels}")
print("Unzipped PEXes: unzipped_pexes/{unzipped}")
print("Virtual Environments: venvs{sep}{venvs}")
"""


def write_fake_pex3(directory: Path, unzipped: str, venvs: str, wheels: str = "3", sep: str = "/") -> str:
    script = directory / "fake_pex3.py"
    script.write_text(
        FAKE_PEX3.format(unzipped=unzipped, venvs=venvs, wheels=wheels, sep=sep.replace("\\", "\\\\")),
        encoding="utf-8",
    )
    return f'"{sys.executable}" "{script}"'


def make_pex_root(root: Path, shards: list[str]) -> None:
    (root / "bootstraps" / "0" / "abc").mkdir(parents=True)
    for shard in shards:
        entry = root / shard / "hash"
        entry.mkdir(parents=True)
        (entry / "__main__.py").write_text("", encoding="utf-8")


class PexRootHazardTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.buildroot = self.tmp / "repo"
        shutil.copytree(FIXTURE, self.buildroot)
        named_cache, _ = configure_relative_caches(self.buildroot)
        self.pex_root = named_cache / "pex_root"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def entry(self, payload: dict[str, object]) -> dict[str, object]:
        entries = {str(item["path"]): item for item in payload["pex_roots"]}
        return entries[str(self.pex_root)]

    def test_layout_shards_are_reported_without_pex3(self) -> None:
        make_pex_root(self.pex_root, ["unzipped_pexes/3", "venvs/1", "venvs/3"])
        (self.pex_root / "venvs" / "4").mkdir()  # empty shard owns no references

        payload = run_helper(self.buildroot)

        entry = self.entry(payload)
        self.assertEqual(entry["layout_shards"], ["unzipped_pexes/3", "venvs/1", "venvs/3"])
        self.assertIsNone(entry["prune_safe"])
        self.assertTrue(any("--pex3" in str(item) for item in payload["warnings"]), payload["warnings"])

    def test_pex3_reading_a_newer_layout_is_reported_unsafe(self) -> None:
        make_pex_root(self.pex_root, ["unzipped_pexes/3", "venvs/3"])
        pex3 = write_fake_pex3(self.tmp, unzipped="5", venvs="5")

        payload = run_helper(self.buildroot, "--pex3", pex3)

        entry = self.entry(payload)
        self.assertIs(entry["prune_safe"], False)
        self.assertEqual(entry["pex3_reads"], ["unzipped_pexes/5", "venvs/5"])
        self.assertEqual(entry["unseen_shards"], ["unzipped_pexes/3", "venvs/3"])
        self.assertTrue(any("No module named 'pex'" in str(item) for item in payload["warnings"]))
        # Report only: nothing in the pex root is touched.
        self.assertTrue((self.pex_root / "bootstraps" / "0" / "abc").is_dir())

    def test_matching_pex3_is_reported_safe(self) -> None:
        make_pex_root(self.pex_root, ["unzipped_pexes/3", "venvs/3"])
        pex3 = write_fake_pex3(self.tmp, unzipped="3", venvs="3")

        entry = self.entry(run_helper(self.buildroot, "--pex3", pex3))

        self.assertIs(entry["prune_safe"], True)
        self.assertEqual(entry["unseen_shards"], [])

    def test_a_legacy_shard_beside_the_current_one_fails_closed(self) -> None:
        make_pex_root(self.pex_root, ["unzipped_pexes/3", "venvs/1", "venvs/3"])
        pex3 = write_fake_pex3(self.tmp, unzipped="3", venvs="3")

        entry = self.entry(run_helper(self.buildroot, "--pex3", pex3))

        self.assertIs(entry["prune_safe"], False)
        self.assertEqual(entry["unseen_shards"], ["venvs/1"])

    def test_unusable_pex3_skips_the_check(self) -> None:
        make_pex_root(self.pex_root, ["venvs/3"])
        failing = f'"{sys.executable}" -c "raise SystemExit(3)"'
        unparseable = f'"{sys.executable}" -c "print(1)"'

        for pex3 in (str(self.tmp / "no-such-pex3"), failing, unparseable, "uvx 'pex"):
            with self.subTest(pex3=pex3):
                payload = run_helper(self.buildroot, "--pex3", pex3)

                self.assertIsNone(self.entry(payload)["prune_safe"])
                self.assertTrue(
                    any("prune check was skipped" in str(item) for item in payload["warnings"]),
                    payload["warnings"],
                )

    def test_windows_formatted_cache_info_is_parsed(self) -> None:
        make_pex_root(self.pex_root, ["unzipped_pexes/3", "venvs/3"])
        pex3 = write_fake_pex3(self.tmp, unzipped="3", venvs="3", sep="\\")

        entry = self.entry(run_helper(self.buildroot, "--pex3", pex3))

        self.assertEqual(entry["pex3_reads"], ["unzipped_pexes/3", "venvs/3"])
        self.assertIs(entry["prune_safe"], True)

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs POSIX permissions")
    def test_unreadable_shard_with_the_read_name_is_not_safe(self) -> None:
        make_pex_root(self.pex_root, ["unzipped_pexes/3", "venvs/3"])
        pex3 = write_fake_pex3(self.tmp, unzipped="3", venvs="3")
        shard = self.pex_root / "venvs" / "3"
        shard.chmod(0)
        try:
            entry = self.entry(run_helper(self.buildroot, "--pex3", pex3))
        finally:
            shard.chmod(0o755)

        self.assertIs(entry["prune_safe"], False)
        self.assertEqual(entry["unseen_shards"], ["venvs/3?"])

    def test_pex3_that_cannot_reach_older_wheels_is_safe_but_says_so(self) -> None:
        make_pex_root(self.pex_root, ["unzipped_pexes/3", "venvs/3", "installed_wheels/2"])
        pex3 = write_fake_pex3(self.tmp, unzipped="3", venvs="3", wheels="3")

        payload = run_helper(self.buildroot, "--pex3", pex3)

        entry = self.entry(payload)
        self.assertIs(entry["prune_safe"], True)
        self.assertEqual(entry["unreached_shards"], ["installed_wheels/2"])
        self.assertTrue(any("leaves them in place" in str(item) for item in payload["warnings"]))

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs POSIX permissions")
    def test_unsearchable_pex_root_fails_closed_without_crashing(self) -> None:
        make_pex_root(self.pex_root, ["venvs/3"])
        pex3 = write_fake_pex3(self.tmp, unzipped="3", venvs="3")
        self.pex_root.chmod(0)
        try:
            payload = run_helper(self.buildroot, "--pex3", pex3)
        finally:
            self.pex_root.chmod(0o755)

        entry = self.entry(payload)
        self.assertIs(entry["prune_safe"], False)
        self.assertFalse(entry["leaked_resolver_staging"]["complete"])

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs POSIX permissions")
    def test_listable_but_unsearchable_shard_is_not_safe(self) -> None:
        make_pex_root(self.pex_root, ["unzipped_pexes/3", "venvs/3"])
        pex3 = write_fake_pex3(self.tmp, unzipped="3", venvs="3")
        shard = self.pex_root / "venvs" / "3"
        shard.chmod(0o444)  # names can be listed, entries cannot be looked up
        try:
            entry = self.entry(run_helper(self.buildroot, "--pex3", pex3))
        finally:
            shard.chmod(0o755)

        self.assertIs(entry["prune_safe"], False)
        self.assertEqual(entry["unseen_shards"], ["venvs/3?"])

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs POSIX permissions")
    def test_pex_root_under_an_unsearchable_parent_is_reported_unsafe(self) -> None:
        make_pex_root(self.pex_root, ["venvs/3"])
        pex3 = write_fake_pex3(self.tmp, unzipped="3", venvs="3")
        self.pex_root.parent.chmod(0)
        try:
            payload = run_helper(self.buildroot, "--pex3", pex3)
        finally:
            self.pex_root.parent.chmod(0o755)

        entry = self.entry(payload)
        self.assertIsNone(entry["exists"])
        self.assertIs(entry["prune_safe"], False)

    @unittest.skipIf(os.name == "nt", "needs symlinks")
    def test_store_shared_through_a_symlink_is_not_safe(self) -> None:
        make_pex_root(self.pex_root, ["unzipped_pexes/3", "venvs/3"])
        pex3 = write_fake_pex3(self.tmp, unzipped="3", venvs="3")
        elsewhere = self.tmp / "other_root_bootstraps"
        shutil.move(str(self.pex_root / "bootstraps"), str(elsewhere))
        (self.pex_root / "bootstraps").symlink_to(elsewhere, target_is_directory=True)

        payload = run_helper(self.buildroot, "--pex3", pex3)

        entry = self.entry(payload)
        self.assertEqual(entry["unseen_shards"], [])
        self.assertIn("bootstraps", entry["shared_shards"])
        self.assertIs(entry["prune_safe"], False)
        self.assertTrue(any("Skip this root" in str(item) for item in payload["warnings"]), payload["warnings"])

    @unittest.skipIf(os.name == "nt" or shutil.which("bash") is None, "the documented recipe is bash")
    def test_pex3_path_with_a_space_is_checked(self) -> None:
        make_pex_root(self.pex_root, ["unzipped_pexes/3", "venvs/3"])
        tools = self.tmp / "Pex Tools"
        tools.mkdir()
        write_fake_pex3(tools, unzipped="3", venvs="3")
        # The troubleshooting recipe: PEX3=(...); --pex3 "$(printf '%q ' "${PEX3[@]}")"
        pex3 = subprocess.run(
            ["bash", "-c", 'printf "%q " "$@"', "_", sys.executable, str(tools / "fake_pex3.py")],
            text=True,
            stdout=subprocess.PIPE,
            check=True,
        ).stdout

        self.assertIs(self.entry(run_helper(self.buildroot, "--pex3", pex3))["prune_safe"], True)

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs POSIX permissions")
    def test_unsearchable_staging_dir_marks_the_count_incomplete(self) -> None:
        make_pex_root(self.pex_root, ["venvs/3"])
        tmp_dir = self.pex_root / "downloads" / "1" / ".tmp"
        (tmp_dir / "resolver_download.abc123").mkdir(parents=True)
        tmp_dir.chmod(0o444)
        try:
            payload = run_helper(self.buildroot)
        finally:
            tmp_dir.chmod(0o755)

        leaked = self.entry(payload)["leaked_resolver_staging"]
        self.assertEqual(leaked["count"], 0)
        self.assertFalse(leaked["complete"])

    def test_leaked_resolver_staging_is_reported_not_deleted(self) -> None:
        make_pex_root(self.pex_root, ["venvs/3"])
        staging = self.pex_root / "downloads" / "1" / ".tmp" / "resolver_download.abc123"
        staging.mkdir(parents=True)
        (staging / "torch.whl").write_bytes(b"x" * 256)
        (self.pex_root / "downloads" / "1" / "kept").mkdir()

        payload = run_helper(self.buildroot)

        leaked = self.entry(payload)["leaked_resolver_staging"]
        self.assertEqual(leaked["count"], 1)
        self.assertEqual(leaked["size_bytes"], 256)
        self.assertEqual(leaked["paths"], [str(staging)])
        self.assertTrue(staging.is_dir())
        self.assertTrue(any("resolver_download" in str(item) for item in payload["warnings"]))


def load_cache_helper():
    spec = importlib.util.spec_from_file_location("pants_cache_maintenance", CACHE_HELPER)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.object(sys, "path", [str(CACHE_HELPER.parent), *sys.path]):
        spec.loader.exec_module(module)
    return module


class PexRootInProcessTest(unittest.TestCase):
    def setUp(self) -> None:
        self.helper = load_cache_helper()

    def test_permission_error_is_unknown_even_where_is_dir_says_false(self) -> None:
        # Python 3.14's Path.is_dir() returns False on EACCES instead of raising.
        denied = PermissionError(13, "Permission denied")
        warnings: list[str] = []
        with mock.patch.object(Path, "is_dir", return_value=False), mock.patch.object(
            self.helper.os, "stat", side_effect=denied
        ):
            self.assertIsNone(self.helper._is_dir(Path("/pex_root/venvs"), warnings))
        self.assertTrue(warnings)

    def test_temporary_root_failure_skips_the_check_only(self) -> None:
        warnings: list[str] = []
        with mock.patch.object(self.helper.tempfile, "TemporaryDirectory", side_effect=OSError(28, "No space")):
            self.assertIsNone(self.helper.pex3_layout("pex3", warnings))
        self.assertTrue(any("prune check was skipped" in item for item in warnings), warnings)


class ConfigResolutionEdgeCaseTest(unittest.TestCase):
    def test_xdg_cache_home_moves_the_default_locations(self) -> None:
        """Verified against a live Pants: its engine honors XDG_CACHE_HOME."""
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)
            # No cache options at all, so the defaults are what gets reported.
            pants_toml = buildroot / "pants.toml"
            text = pants_toml.read_text(encoding="utf-8")
            pants_toml.write_text(text.replace("[source]", "pantsrc_files = []\n\n[source]"), encoding="utf-8")

            xdg = Path(tmp) / "xdg"
            payload = run_helper(buildroot, env={"XDG_CACHE_HOME": str(xdg)})
            caches = cache_by_name(payload)

            self.assertEqual(caches["named_caches"]["path"], str(xdg / "pants" / "named_caches"))
            self.assertEqual(caches["local_store"]["path"], str(xdg / "pants" / "lmdb_store"))

    def test_pants_config_files_env_is_honored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)
            configure_relative_caches(buildroot)

            live = Path(tmp) / "fromlocal" / "named"
            (buildroot / "pants.local.toml").write_text(
                f'[GLOBAL]\nnamed_caches_dir = "{live.as_posix()}"\n', encoding="utf-8"
            )

            payload = run_helper(buildroot, env={"PANTS_CONFIG_FILES": "+['pants.local.toml']"})

            self.assertEqual(cache_by_name(payload)["named_caches"]["path"], str(live))

    def test_env_pantsrc_files_append_syntax_keeps_existing_rc(self) -> None:
        """`+[...]` extends; reading it as a replacement drops a live redirect."""
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)
            configure_relative_caches(buildroot, pantsrc_files='["%(homedir)s/.pants.rc"]')
            live_named = Path(tmp) / "rc" / "named"
            write_pantsrc(buildroot, live_named, Path(tmp) / "rc" / "store")

            extra = buildroot.parent / "home" / "extra.rc"
            extra.write_text("[GLOBAL]\n", encoding="utf-8")

            payload = run_helper(buildroot, env={"PANTS_PANTSRC_FILES": f"+['{extra.as_posix()}']"})

            self.assertEqual(cache_by_name(payload)["named_caches"]["path"], str(live_named))
            self.assertIn(str(extra), payload["config_layers"])

    def test_pantsrc_files_remove_disables_that_rc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)
            declared_named, _ = configure_relative_caches(
                buildroot, pantsrc_files='{ remove = ["%(homedir)s/.pants.rc"] }'
            )
            write_pantsrc(buildroot, Path(tmp) / "rc" / "named", Path(tmp) / "rc" / "store")

            payload = run_helper(buildroot)

            self.assertEqual(cache_by_name(payload)["named_caches"]["path"], str(declared_named))


def set_global(buildroot: Path, *lines: str) -> None:
    pants_toml = buildroot / "pants.toml"
    text = pants_toml.read_text(encoding="utf-8")
    pants_toml.write_text(text.replace("[source]", "\n".join(lines) + "\n\n[source]"), encoding="utf-8")


class UnexpandedPathTest(unittest.TestCase):
    """Pants expands neither "~" nor "$VAR" in its options (checked on 2.32.1)."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.buildroot = Path(tmp.name) / "repo"
        shutil.copytree(FIXTURE, self.buildroot)
        self.home = Path(tmp.name) / "home"
        self.home.mkdir()

    def store_path(self, **env: str) -> str:
        return str(cache_by_name(run_helper(self.buildroot, env=env))["local_store"]["path"])

    def test_tilde_cache_is_the_literal_directory_and_home_is_never_deleted(self) -> None:
        set_global(self.buildroot, 'local_store_dir = "~/store"', "pantsrc_files = []")
        in_home = self.home / "store"
        literal = self.buildroot / "~" / "store"
        for path in (in_home, literal):
            path.mkdir(parents=True)
            (path / "data").write_bytes(b"x")

        payload = run_helper(self.buildroot)
        self.assertEqual(cache_by_name(payload)["local_store"]["path"], str(literal))
        self.assertEqual(payload["literal_tilde_dir"]["path"], str(self.buildroot / "~"))
        self.assertEqual(payload["literal_tilde_dir"]["live_caches"], ["local_store"])
        self.assertTrue(any("%(homedir)s" in item for item in payload["warnings"]), payload["warnings"])
        self.assertTrue(payload["config_trusted"])

        run_helper(self.buildroot, "--limit", "local_store=0", "--apply")
        self.assertFalse(literal.exists())
        self.assertTrue(in_home.exists())

    def test_leftover_literal_tilde_is_reported_after_the_option_is_fixed(self) -> None:
        set_global(self.buildroot, 'local_store_dir = "%(homedir)s/store"', "pantsrc_files = []")
        leftover = self.buildroot / "~" / "store"
        leftover.mkdir(parents=True)

        payload = run_helper(self.buildroot, "--limit", "local_store=0", "--apply")
        self.assertEqual(cache_by_name(payload)["local_store"]["path"], str(self.home / "store"))
        self.assertEqual(payload["literal_tilde_dir"]["live_caches"], [])
        self.assertTrue(leftover.exists())

    def test_no_literal_tilde_is_reported_as_null(self) -> None:
        self.assertIsNone(run_helper(self.buildroot)["literal_tilde_dir"])

    def test_environment_variables_are_not_expanded_in_config(self) -> None:
        set_global(self.buildroot, 'local_store_dir = "$HOME/store"', "pantsrc_files = []")
        self.assertEqual(self.store_path(), str(self.buildroot / "$HOME" / "store"))

    def test_environment_values_are_literal(self) -> None:
        set_global(self.buildroot, "pantsrc_files = []")
        for value in ("~/store", "$HOME/store", "%(homedir)s/store"):
            with self.subTest(value):
                self.assertEqual(self.store_path(PANTS_LOCAL_STORE_DIR=value), str(self.buildroot / value))

    def test_default_pantsrc_in_home_is_read(self) -> None:
        rc_path = write_pantsrc(self.buildroot, self.home / "named", self.home / "store")
        self.assertIn(str(rc_path), run_helper(self.buildroot)["config_layers"])

    def test_configured_tilde_pantsrc_is_ignored_and_disables_apply(self) -> None:
        rc_path = write_pantsrc(self.buildroot, self.home / "named", self.home / "store")
        set_global(self.buildroot, 'local_store_dir = "store"', 'pantsrc_files = ["~/.pants.rc"]')
        store = self.buildroot / "store"
        store.mkdir()
        (store / "data").write_bytes(b"x")

        payload = run_helper(self.buildroot, "--limit", "local_store=0", "--apply")
        self.assertNotIn(str(rc_path), payload["config_layers"])
        self.assertEqual(cache_by_name(payload)["local_store"]["path"], str(store))
        self.assertFalse(payload["apply"])
        self.assertTrue(store.exists())

    def test_removing_the_home_rc_depends_on_the_version_and_disables_apply(self) -> None:
        """Pants up to 2.24 matched "~/.pants.rc" literally, newer ones the expanded path."""
        rc_path = write_pantsrc(self.buildroot, self.home / "named", self.home / "store")
        original = (self.buildroot / "pants.toml").read_text(encoding="utf-8")
        for spelling, still_read in (("~/.pants.rc", True), ("%(homedir)s/.pants.rc", False)):
            with self.subTest(spelling):
                (self.buildroot / "pants.toml").write_text(original, encoding="utf-8")
                set_global(self.buildroot, f'pantsrc_files.remove = ["{spelling}"]')
                payload = run_helper(self.buildroot, "--apply")
                self.assertEqual(str(rc_path) in payload["config_layers"], still_read)
                self.assertFalse(payload["apply"])

    def test_adding_the_default_rc_again_keeps_apply(self) -> None:
        write_pantsrc(self.buildroot, self.home / "named", self.home / "store")
        set_global(self.buildroot, 'pantsrc_files.add = ["~/.pants.rc"]')
        self.assertTrue(run_helper(self.buildroot, "--apply")["config_trusted"])

    def test_unknown_placeholder_in_pantsrc_files_disables_apply(self) -> None:
        set_global(self.buildroot, 'pantsrc_files = ["%(custom)s/.pants.rc"]')
        self.assertFalse(run_helper(self.buildroot, "--apply")["apply"])

    def test_unset_env_placeholder_never_deletes_the_build_root(self) -> None:
        set_global(self.buildroot, 'local_store_dir = "%(env.NO_SUCH_VARIABLE)s"', "pantsrc_files = []")
        payload = run_helper(self.buildroot, "--limit", "local_store=0", "--apply")
        self.assertFalse(payload["apply"])
        self.assertTrue((self.buildroot / "pants.toml").exists())

    def test_unset_env_placeholder_is_noticed_even_when_it_has_no_effect(self) -> None:
        original = (self.buildroot / "pants.toml").read_text(encoding="utf-8")
        for line in (
            'pantsrc_files.remove = ["%(env.NO_SUCH_VARIABLE)s/.pants.rc"]',
            'pants_distdir = "%(env.NO_SUCH_VARIABLE)s"',
        ):
            with self.subTest(line):
                (self.buildroot / "pants.toml").write_text(original, encoding="utf-8")
                set_global(self.buildroot, line)
                self.assertFalse(run_helper(self.buildroot, "--apply")["config_trusted"])

    def test_directory_in_place_of_a_config_file_disables_apply(self) -> None:
        set_global(self.buildroot, 'pantsrc_files = ["extra"]')
        (self.buildroot / "extra").mkdir()
        self.assertFalse(run_helper(self.buildroot, "--apply")["apply"])
        env = {"PANTS_CONFIG_FILES": "+['extra']", "PANTS_PANTSRC": "false"}
        self.assertFalse(run_helper(self.buildroot, "--apply", env=env)["apply"])

    def test_limit_on_one_cache_never_deletes_another_nested_in_it(self) -> None:
        set_global(
            self.buildroot, 'local_store_dir = "c"', 'named_caches_dir = "c/named"', "pantsrc_files = []"
        )
        named = self.buildroot / "c" / "named"
        named.mkdir(parents=True)
        (named / "data").write_bytes(b"x")
        payload = run_helper(self.buildroot, "--limit", "local_store=0", "--apply")
        self.assertFalse(payload["apply"])
        self.assertTrue(named.exists())

    def test_cache_option_containing_the_build_root_or_home_is_never_deleted(self) -> None:
        set_global(self.buildroot, "pantsrc_files = []")
        (self.home / "keep").write_bytes(b"x")
        for value in (".", "..", str(self.home)):
            with self.subTest(value):
                payload = run_helper(
                    self.buildroot, "--limit", "local_store=0", "--apply", env={"PANTS_LOCAL_STORE_DIR": value}
                )
                self.assertFalse(payload["apply"])
                self.assertTrue((self.buildroot / "pants.toml").exists())
                self.assertTrue((self.home / "keep").exists())

    def test_default_caches_under_a_literal_tilde_are_reported(self) -> None:
        # Pants takes "~" in XDG_CACHE_HOME literally, the launcher expands it.
        cache_home = self.buildroot / "~" / "cache"
        (cache_home / "nce").mkdir(parents=True)
        payload = run_helper(self.buildroot, env={"XDG_CACHE_HOME": str(cache_home)})
        self.assertEqual(payload["literal_tilde_dir"]["live_caches"], ["local_store", "named_caches"])

    @unittest.skipIf(os.name == "nt", "needs symlinks")
    def test_symlink_named_tilde_is_not_walked(self) -> None:
        os.symlink(self.home, self.buildroot / "~")
        self.assertIsNone(run_helper(self.buildroot)["literal_tilde_dir"])

    def test_missing_config_file_disables_apply(self) -> None:
        (self.home / "extra.toml").write_text("[GLOBAL]\n", encoding="utf-8")
        payload = run_helper(
            self.buildroot, "--apply", env={"PANTS_CONFIG_FILES": "+['~/extra.toml']"}
        )
        self.assertFalse(payload["config_trusted"])
        self.assertFalse(payload["apply"])


class PantsParserFormsTest(unittest.TestCase):
    """Config forms resolved as Pants 2.32.1's option parser resolves them, or refused."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Resolved: macOS temporary directories lie behind a symlink.
        self.buildroot = Path(tmp.name).resolve() / "repo"
        self.buildroot.mkdir()
        self.home = self.buildroot.parent / "home"
        self.home.mkdir()

    def write(self, name: str, *lines: str) -> None:
        (self.buildroot / name).write_text("\n".join(lines) + "\n", encoding="utf-8")

    def write_rc(self, name: str, store: str) -> None:
        self.write(name, "[GLOBAL]", f'local_store_dir = "{store}"')

    def assert_store(self, expected: str, **env: str) -> None:
        payload = run_helper(self.buildroot, env=env)
        self.assertEqual(
            cache_by_name(payload)["local_store"]["path"], str(self.buildroot / expected), payload["warnings"]
        )
        self.assertTrue(payload["config_trusted"], payload["warnings"])

    def assert_refused(self, *kept: str, **env: str) -> None:
        """--apply with a zero limit on every cache is refused and deletes nothing."""
        limits = [arg for name in ("local_store", "named_caches", "launcher") for arg in ("--limit", f"{name}=0")]
        for name in kept:
            (self.buildroot / name).mkdir(parents=True, exist_ok=True)
            (self.buildroot / name / "data").write_bytes(b"x")
        payload = run_helper(self.buildroot, *limits, env=env)
        self.assertFalse(payload["config_trusted"], payload["warnings"])
        self.assertNotIn("would_delete", [cache["action"] for cache in payload["caches"]])
        payload = run_helper(self.buildroot, *limits, "--apply", env=env)
        self.assertFalse(payload["apply"])
        for name in kept:
            self.assertTrue((self.buildroot / name / "data").exists(), name)

    def test_list_strings_in_the_environment(self) -> None:
        self.write("pants.toml", "[GLOBAL]", 'local_store_dir = "toml"', 'pantsrc_files = ["a.rc"]')
        self.write_rc("a.rc", "a")
        self.write_rc("b.rc", "b")
        self.write_rc("+b.rc", "plus")
        for value, expected in (
            ("b.rc", "b"),  # bare text appends
            ("missing.rc", "a"),
            ("+b.rc", "plus"),  # without brackets "+" is part of the name
            ("['missing.rc']", "toml"),  # brackets replace
            ("+ ['b.rc']", "a"),  # a space after the sign: one literal name
            ("[]", "toml"),
            ("+['b.rc']", "b"),
            (' +["b.rc"] ', "b"),
            (" + ['b.rc']", "b"),
            ("b.rc/", "a"),  # not a directory
            ("-['a.rc']", "toml"),
            ("", "a"),  # one empty name, which never exists
        ):
            with self.subTest(value):
                self.assert_store(expected, PANTS_PANTSRC_FILES=value)

    def test_unreadable_list_strings_are_refused(self) -> None:
        self.write("pants.toml", "[GLOBAL]", 'local_store_dir = "toml"')
        for value in (
            "[b.rc]", " b.rc", "+['b.rc'],", "+['b.rc'] x", "@list.txt", "@@b.rc",
            # Pants reads these; they are rare enough to refuse.
            "['b\\x2erc']", "a\\tb", "('b.rc',)", "+('b.rc',)", "+['b.rc'],-['a.rc']",
        ):
            with self.subTest(value):
                self.assert_refused("toml", PANTS_PANTSRC_FILES=value)

    def test_bare_config_file_in_the_environment_is_added(self) -> None:
        self.write("pants.toml", "[GLOBAL]", 'local_store_dir = "toml"', 'named_caches_dir = "named"')
        self.write_rc("ci.toml", "ci")
        for name in ("PANTS_CONFIG_FILES", "PANTS_PANTS_CONFIG_FILES", "PANTS_GLOBAL_PANTS_CONFIG_FILES"):
            with self.subTest(name):
                self.assert_store("ci", **{name: "ci.toml"})
                payload = run_helper(self.buildroot, env={name: "ci.toml"})
                self.assertEqual(
                    cache_by_name(payload)["named_caches"]["path"], str(self.buildroot / "named")
                )
        # The default entry is an absolute path, and removal compares spellings.
        self.assert_store("toml", PANTS_CONFIG_FILES="-['pants.toml']")
        env = {"PANTS_CONFIG_FILES": f"-['{self.buildroot / 'pants.toml'}']"}
        self.assert_store(str(self.home / ".cache" / "pants" / "lmdb_store"), **env)
        self.assertEqual(run_helper(self.buildroot, env={**env, "PANTS_PANTSRC": "false"})["config_layers"], [])
        # Pants fails on an empty file name.
        self.assert_refused("toml", PANTS_CONFIG_FILES="")

    def test_long_environment_names_win(self) -> None:
        self.write("pants.toml", "[GLOBAL]", 'local_store_dir = "toml"')
        self.write_rc(".pants.rc", "rc")
        self.assert_store("long", PANTS_GLOBAL_LOCAL_STORE_DIR="long", PANTS_LOCAL_STORE_DIR="short")
        self.assert_store("toml", PANTS_GLOBAL_PANTSRC="false", PANTS_PANTSRC="true")
        self.assert_store("toml", PANTS_GLOBAL_PANTSRC_FILES="[]", PANTS_PANTSRC_FILES="+['.pants.rc']")
        payload = run_helper(self.buildroot, env={"PANTS_GLOBAL_NAMED_CACHES_DIR": "n"})
        named = cache_by_name(payload)["named_caches"]
        self.assertEqual(named["path"], str(self.buildroot / "n"))
        self.assertEqual(named["source"], "env:PANTS_GLOBAL_NAMED_CACHES_DIR")

    def test_empty_cache_option_is_the_build_root_and_never_deleted(self) -> None:
        self.write("pants.toml", "[GLOBAL]", 'local_store_dir = "toml"')
        for env in ({"PANTS_LOCAL_STORE_DIR": ""}, {"PANTS_GLOBAL_LOCAL_STORE_DIR": "", "PANTS_LOCAL_STORE_DIR": "x"}):
            with self.subTest(env):
                payload = run_helper(self.buildroot, "--limit", "local_store=0", "--apply", env=env)
                self.assertEqual(cache_by_name(payload)["local_store"]["path"], str(self.buildroot))
                self.assertFalse(payload["apply"])
                self.assertTrue((self.buildroot / "pants.toml").exists())

    def test_list_strings_and_edits_in_config_files(self) -> None:
        self.write_rc("a.rc", "a")
        self.write_rc("b.rc", "b")
        self.write_rc(".pants.rc", "default")
        for lines, expected in (
            (["pantsrc_files = \"+['a.rc']\""], "a"),
            (["pantsrc_files = \"['a.rc']\""], "a"),
            (['pantsrc_files = "a.rc"'], "a"),
            (['pantsrc_files = { add = ["a.rc", "b.rc"], remove = ["b.rc"] }'], "a"),
        ):
            with self.subTest(lines):
                self.write("pants.toml", "[GLOBAL]", 'local_store_dir = "toml"', *lines)
                self.assert_store(expected)

    def test_list_edits_accumulate_over_config_files(self) -> None:
        self.write("pants.toml", "[GLOBAL]", 'local_store_dir = "toml"', 'pantsrc_files.add = ["a.rc"]')
        self.write("ci.toml", "[GLOBAL]", 'pantsrc_files.remove = [".pants.rc"]')
        self.write_rc("a.rc", "a")
        self.write_rc(".pants.rc", "default")
        self.assert_store("a", PANTS_CONFIG_FILES="ci.toml")
        payload = run_helper(self.buildroot, env={"PANTS_CONFIG_FILES": "ci.toml"})
        self.assertNotIn(str(self.buildroot / ".pants.rc"), payload["config_layers"])
        # A removal in a file also beats an addition in the environment.
        self.assert_store("a", PANTS_CONFIG_FILES="ci.toml", PANTS_PANTSRC_FILES=".pants.rc")

    def test_default_section_supplies_options_and_placeholders(self) -> None:
        for lines, expected in (
            (["[DEFAULT]", 'local_store_dir = "d"'], "d"),
            (["[DEFAULT]", 'local_store_dir = "d"', "[GLOBAL]", 'local_store_dir = "g"'], "g"),
            (["[DEFAULT]", 'base = "%(buildroot)s/b"', "[GLOBAL]", 'local_store_dir = "%(base)s/s"'], "b/s"),
            (["[GLOBAL]", 'base = "b"', 'local_store_dir = "%(base)s/s"'], "b/s"),
            (["[DEFAULT]", 'base = "d"', "[GLOBAL]", 'base = "g"', 'local_store_dir = "%(base)s/s"'], "g/s"),
            # A [DEFAULT] option sees only the [DEFAULT] names.
            (["[DEFAULT]", 'base = "d"', 'local_store_dir = "%(base)s/s"', "[GLOBAL]", 'base = "g"'], "d/s"),
            (["[DEFAULT]", 'homedir = "h"', "[GLOBAL]", 'local_store_dir = "%(homedir)s/s"'], "h/s"),
            (["[GLOBAL]", 'local_store_dir = "%(env.OUTER)s/s"'], "inner/s"),
        ):
            with self.subTest(lines):
                self.write("pants.toml", *lines)
                self.assert_store(expected, OUTER="%(env.INNER)s", INNER="inner")

    def test_default_section_list_comes_before_the_global_one(self) -> None:
        self.write(
            "pants.toml", "[DEFAULT]", 'pantsrc_files = ["a.rc"]', "[GLOBAL]", 'pantsrc_files.add = ["b.rc"]'
        )
        self.write_rc("a.rc", "a")
        self.assert_store("a")
        self.write_rc("b.rc", "b")
        self.assert_store("b")

    def test_config_values_pants_rejects_or_the_helper_cannot_read_are_refused(self) -> None:
        for lines in (
            ['local_store_dir = "@where.txt"'],
            ['local_store_dir = "@@literal"'],
            ["local_store_dir = 5"],
            ['local_store_dir = { add = "x" }'],
            ['local_store_dir = "%(user)s"'],
            ['local_store_dir = "%(local_store_dir)s/x"'],
            ['local_store_dir = "%(number)s"', "number = 5"],
            ['pantsrc_files = "@files.txt"'],
            ['pantsrc_files.append = ["x"]'],
            ["pantsrc_files = [1]"],
            ["pantsrc_files.add = 'x'"],
            ["pantsrc_files = {}"],
            ['pantsrc = "no"'],
            ["pantsrc = 0"],
        ):
            with self.subTest(lines):
                self.write("pants.toml", "[GLOBAL]", 'named_caches_dir = "named"', *lines)
                self.assert_refused("named", "x")
        for lines in (
            ["[DEFAULT]", 'local_store_dir = "@where.txt"'],
            ["[DEFAULT]", 'at = "@"', "[GLOBAL]", 'local_store_dir = "%(at)swhere.txt"'],
            # Pants rejects the whole file, wherever the undefined name is.
            ["[DEFAULT]", 'unused = "%(missing)s"'],
            ["[test]", 'args = ["%(missing)s"]'],
            ["[GLOBAL]", 'local_store_dir = "a\\u0000b"'],
            ["[GLOBAL]", 'pantsrc_files = ["a\\u0000b"]'],
            ["GLOBAL = 1"],
            ["[GLOBAL]", 'local_store_dir = "x%(env.PANTS_VERSION)s"'],
        ):
            with self.subTest(lines):
                self.write("pants.toml", *lines)
                self.assert_refused("x", PANTS_VERSION="")

    def test_builtin_placeholders_outside_the_cache_options_are_fine(self) -> None:
        self.write("pants.toml", "[GLOBAL]", 'local_store_dir = "s"', "[test]", 'x = "%(user)s %(pants_workdir)s"')
        self.assert_store("s")

    def test_launcher_files_that_may_move_a_cache_are_refused(self) -> None:
        address = 'remote_store_address = "%(env.SERVER)s"'
        self.write("pants.toml", "[GLOBAL]", 'local_store_dir = "%(env.CACHE_ROOT)s"', address)
        env = {"CACHE_ROOT": "%(env.INNER)s", "INNER": "toml", "SERVER": "grpc://localhost"}
        parent = self.buildroot.parent
        for path, text in (
            (self.buildroot / ".pants.bootstrap", "export PANTS_LOCAL_STORE_DIR=/elsewhere"),
            (self.buildroot / ".pants.bootstrap", "export PANTS_CONFIG_FILES=pants.ci.toml"),
            (self.buildroot / ".pants.bootstrap", "if true; then export HOME=/elsewhere; fi"),
            (self.buildroot / ".pants.bootstrap", "export CACHE_ROOT=/elsewhere"),
            (self.buildroot / ".pants.bootstrap", "export CACHE_ROOT+=/pants"),
            (self.buildroot / ".pants.bootstrap", "unset CACHE_ROOT"),
            (self.buildroot / ".pants.bootstrap", ': "${CACHE_ROOT:=/elsewhere}"'),
            (self.buildroot / ".pants.bootstrap", "export INNER=/elsewhere"),
            (self.buildroot / ".env", "XDG_CACHE_HOME=/elsewhere"),
            (parent / ".env", "PANTS_GLOBAL_NAMED_CACHES_DIR=/elsewhere"),
        ):
            with self.subTest(text):
                path.write_text(text + "\n", encoding="utf-8")
                self.assert_refused("toml", **env)
                path.unlink()
        harmless = "TOKEN=secret\nMY_PANTS_LOCAL_STORE_DIRS=x\nPATH=$HOME/bin:${CACHE_ROOT}\nSERVER=x\n # PANTS_CONFIG_FILES=x\n"
        for name in (".env", ".pants.bootstrap"):
            (self.buildroot / name).write_text(harmless, encoding="utf-8")
        self.assert_store("toml", **env)
        # The launcher stops at the nearest file, and passes over a directory of that name.
        (parent / ".env").write_text("SCIE_BASE=/elsewhere\n", encoding="utf-8")
        self.assert_store("toml", **env)
        for name in (".env", ".pants.bootstrap"):
            (self.buildroot / name).unlink()
            (self.buildroot / name).mkdir()
        self.assert_refused("toml", **env)
        (parent / ".env").unlink()
        self.assert_store("toml", **env)

    @unittest.skipIf(os.name == "nt", "needs byte environment values")
    def test_environment_values_that_are_not_utf8_count_as_unset(self) -> None:
        self.write("pants.toml", "[GLOBAL]", "pantsrc_files = []")
        bad = os.fsdecode(b"bad\xff")
        default = str(self.home / ".cache" / "pants" / "lmdb_store")
        for env, expected in (
            ({"PANTS_LOCAL_STORE_DIR": bad}, default),
            ({"PANTS_GLOBAL_LOCAL_STORE_DIR": bad, "PANTS_LOCAL_STORE_DIR": "ok"}, str(self.buildroot / "ok")),
            ({"XDG_CACHE_HOME": bad}, default),
        ):
            with self.subTest(sorted(env)):
                self.assert_store(expected, **env)
        self.write("pants.toml", "[GLOBAL]", 'local_store_dir = "%(env.BAD)s"')
        self.assert_refused("x", BAD=bad)

    def test_one_fault_gives_one_warning(self) -> None:
        for value in ("%(env.NO_SUCH_VARIABLE)s/x", "%(missing)s/x", "%(user)s/x"):
            for option in (f'pantsrc_files = ["{value}"]', f'local_store_dir = "{value}"'):
                with self.subTest(option):
                    self.write("pants.toml", "[GLOBAL]", option)
                    warnings = run_helper(self.buildroot)["warnings"]
                    self.assertEqual(sum("pants.toml" in item for item in warnings), 1, warnings)

    def test_deeply_nested_tables_do_not_crash_the_report(self) -> None:
        # Whether this exceeds the recursion limit, and is refused, depends on the Python version.
        self.write("pants.toml", "[GLOBAL]", 'local_store_dir = "s"', "[test]", "a." * 600 + "x = 1")
        self.assertIn("local_store", cache_by_name(run_helper(self.buildroot)))

    def test_a_long_environment_value_is_substituted(self) -> None:
        self.write("pants.toml", "[GLOBAL]", 'local_store_dir = "s"', "[test]", 'x = "PATH=%(env.LONG)s"')
        self.assert_store("s", LONG="x" * 100_000)

    def test_an_uncertain_report_does_not_call_a_cache_unused(self) -> None:
        self.write("pants.toml", "[GLOBAL]", 'local_store_dir = "old"')
        (self.buildroot / "old").mkdir()
        neither = "Pants neither reads nor writes them"
        for env, stated in (({}, True), ({"PANTS_NAMED_CACHES_DIR": "@where.txt"}, False)):
            with self.subTest(env):
                payload = run_helper(self.buildroot, env={"PANTS_LOCAL_STORE_DIR": "new", **env})
                self.assertIn(str(self.buildroot / "old"), shadowed_paths(payload))
                self.assertEqual(any(neither in item for item in payload["warnings"]), stated)

    def test_an_overridden_build_root_is_not_a_shadowed_cache(self) -> None:
        # The live caches lie elsewhere, so only the guard itself can leave these out.
        away = self.buildroot.parent / "away"
        env = {"PANTS_LOCAL_STORE_DIR": str(away / "s"), "PANTS_NAMED_CACHES_DIR": str(away / "n")}
        env["SCIE_BASE"] = str(away / "nce")
        for value in ("", ".", "%(homedir)s"):
            with self.subTest(value):
                self.write("pants.toml", "[GLOBAL]", f'local_store_dir = "{value}"')
                payload = run_helper(self.buildroot, env=env)
                self.assertEqual(shadowed_paths(payload), set())

    def test_environment_values_pants_rejects_or_the_helper_cannot_read_are_refused(self) -> None:
        self.write("pants.toml", "[GLOBAL]", 'local_store_dir = "toml"')
        for env in (
            {"PANTS_LOCAL_STORE_DIR": "@where.txt"},
            {"PANTS_NAMED_CACHES_DIR": "@?missing.txt"},
            {"PANTS_PANTSRC": "0"},
            {"PANTS_PANTSRC": ""},
            {"PANTS_CONFIG_FILES": "@files.txt"},
            {"SCIE_BASE": "{scie.env.HOME}/nce"},
            {"SCIE_BASE": os.fsdecode(b"bad\xff")},
            {"PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0", "LC_ALL": "C"},
        ):
            with self.subTest(env):
                self.assert_refused("toml", **env)

    def test_string_pantsrc_disables_rc_files(self) -> None:
        self.write_rc(".pants.rc", "rc")
        self.write("pants.toml", "[GLOBAL]", 'local_store_dir = "toml"', 'pantsrc = "False"')
        self.assert_store("toml")


class DefaultCacheLocationTest(unittest.TestCase):
    """Only the launcher and pex follow the OS cache directory; Pants itself never does."""

    def paths(self, platform: str, **env: str) -> dict[str, str]:
        helper = load_cache_helper()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "repo").mkdir()
            (root / "home").mkdir()
            (root / "repo" / "pants.toml").write_text("[GLOBAL]\npantsrc_files = []\n", encoding="utf-8")
            env = {key: value.replace("$ROOT", str(root)) for key, value in env.items()}
            with mock.patch.object(helper.sys, "platform", platform), mock.patch.dict(os.environ, env, clear=True):
                payload, _ = helper.build_report(root / "repo", root / "home", {}, False)
                pex = str(helper.user_pex_roots(root / "home")[0])
            paths = {name: str(cache["path"]) for name, cache in cache_by_name(payload).items()}
            return {name: path.replace(str(root), "$ROOT") for name, path in (paths | {"pex": pex}).items()}

    def test_another_spelling_of_the_build_root_is_protected(self) -> None:
        """A bind mount or a case-insensitive file system: one directory, two real paths."""
        helper = load_cache_helper()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for name in ("repo", "REPO2"):
                (root / name).mkdir()
            samefile = lambda one, two: {Path(one).name, Path(two).name} == {"repo", "REPO2"}  # noqa: E731
            with mock.patch.object(helper.os.path, "samefile", samefile):
                self.assertTrue(helper._contains(root / "REPO2", root / "repo" / "src"))
                self.assertFalse(helper._contains(root / "other", root / "repo" / "src"))

    def test_macos(self) -> None:
        self.assertEqual(
            self.paths("darwin"),
            {
                "launcher": "$ROOT/home/Library/Caches/nce",
                "named_caches": "$ROOT/home/.cache/pants/named_caches",
                "local_store": "$ROOT/home/.cache/pants/lmdb_store",
                "pex": "$ROOT/home/Library/Caches/pex",
            },
        )
        moved = self.paths("darwin", XDG_CACHE_HOME="$ROOT/xdg")
        self.assertEqual(moved["local_store"], "$ROOT/xdg/pants/lmdb_store")
        self.assertEqual(moved["launcher"], "$ROOT/home/Library/Caches/nce")

    def test_relative_xdg_cache_home_moves_only_pants(self) -> None:
        paths = self.paths("linux", XDG_CACHE_HOME="xdg")
        self.assertEqual(paths["local_store"], "$ROOT/repo/xdg/pants/lmdb_store")
        self.assertEqual(paths["launcher"], "$ROOT/home/.cache/nce")

    def test_scie_base_expands_a_tilde_component(self) -> None:
        self.assertEqual(self.paths("linux", SCIE_BASE="~/scie")["launcher"], "$ROOT/home/scie")
        self.assertEqual(self.paths("linux", SCIE_BASE="$ROOT/~/x/~/scie")["launcher"], "$ROOT/home/scie")


class ApplySafetyTest(unittest.TestCase):
    def test_directory_containing_the_live_cache_is_not_called_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)
            parent = Path(tmp) / "cache"
            live = parent / "live"
            live.mkdir(parents=True)
            (live / "cache.bin").write_bytes(b"x" * 16)

            pants_toml = buildroot / "pants.toml"
            text = pants_toml.read_text(encoding="utf-8")
            pants_toml.write_text(
                text.replace(
                    "[source]",
                    f'named_caches_dir = "{parent.as_posix()}"\n'
                    'pantsrc_files = ["%(homedir)s/.pants.rc"]\n\n[source]',
                ),
                encoding="utf-8",
            )
            write_pantsrc(buildroot, live, Path(tmp) / "cache" / "store")

            payload = run_helper(buildroot)

            self.assertEqual(cache_by_name(payload)["named_caches"]["path"], str(live))
            self.assertNotIn(str(parent), shadowed_paths(payload))

    def test_unparseable_config_disables_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)
            named_cache, _ = configure_relative_caches(buildroot)
            named_cache.mkdir(parents=True)
            (named_cache / "cache.bin").write_bytes(b"x")
            (buildroot / "pants.toml").write_text("[GLOBAL\nbroken = ", encoding="utf-8")

            payload = run_helper(buildroot, "--limit", "named_caches=0", "--apply")

            self.assertFalse(payload["config_trusted"])
            self.assertFalse(payload["apply"])
            self.assertTrue(named_cache.exists())

    def test_unsupported_interpolation_disables_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            buildroot = Path(tmp) / "repo"
            shutil.copytree(FIXTURE, buildroot)
            pants_toml = buildroot / "pants.toml"
            text = pants_toml.read_text(encoding="utf-8")
            pants_toml.write_text(
                text.replace(
                    "[source]",
                    'named_caches_dir = "%(pants_distdir)s/named"\npantsrc_files = []\n\n[source]',
                ),
                encoding="utf-8",
            )

            payload = run_helper(buildroot, "--limit", "named_caches=0", "--apply")

            self.assertFalse(payload["apply"])
            self.assertTrue(
                any("interpolation" in str(item) for item in payload["warnings"]),
                payload["warnings"],
            )


if __name__ == "__main__":
    unittest.main()
