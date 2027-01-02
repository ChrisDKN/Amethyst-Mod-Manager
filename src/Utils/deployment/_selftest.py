"""Focused regression tests for physical deployment transfer failures.

Run from the source tree with::

    PYTHONPATH=src python3 -m Utils.deployment._selftest -v
"""

from __future__ import annotations

import ctypes
import errno
import os
import tempfile
import threading
import types
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from Games.Bethesda.skyrim_se import SkyrimSE
from Utils.atomic_write import rename_new
from Utils.bethesda import skygen
from Utils.deployment import (
    CustomRule,
    LinkMode,
    deploy_core,
    deploy_custom_rules,
    deploy_filemap,
    deploy_root_folder,
    deploy_root_flagged_mods,
    move_to_core,
    restore_data_core,
    restore_custom_rules,
    restore_root_folder,
)
from Utils.deployment import shared
from Utils.deployment.game_root import (
    deploy_filemap_to_root,
    restore_filemap_from_root,
)
from Utils.deployment.shared import _do_link_ex
from Utils.deployment.pipeline import run_deploy_pipeline
from Utils.filegraph.deploy import begin, current, finish
from Utils.filegraph.models import DeployEntry, DeploymentPlan
from Utils.plugins import PluginEntry, audit, write_loadorder, write_plugins


def _entry(source_root: Path, filename: str = "failed.txt") -> DeployEntry:
    encoded = os.fsencode(filename)
    return DeployEntry(
        candidate_id=1,
        mod_name="Test Mod",
        mod_key="test mod",
        provider_kind="mod",
        target="data",
        destination_key=encoded,
        destination_display=filename,
        source_rel=encoded,
        source_display=filename,
        source_fingerprint=b"fingerprint",
        legacy_root=False,
        legacy_rel=filename,
        source_root=source_root,
    )


class _ProfileSession:
    def __init__(self, plan: DeploymentPlan):
        self.plan = plan
        self.phases: list[str] = []
        self.commits: list[str] = []

    def ensure_reconciled(self, **_kwargs) -> None:
        return None

    def snapshot(self):
        return types.SimpleNamespace(generation=self.plan.generation)

    def incomplete_operations(self):
        return ()

    def build_deployment_plan(self, _generation: int):
        return self.plan

    def begin_deployment(self, _generation: int, _mode: str):
        return "test-transaction", self.plan

    def update_deployment_phase(self, transaction_id: str, phase: str) -> None:
        assert transaction_id == "test-transaction"
        self.phases.append(phase)

    def commit_deployment(self, transaction_id: str) -> None:
        self.commits.append(transaction_id)


class _Library:
    def __init__(self, session: _ProfileSession):
        self.session = session

    def ensure_ready(self, _profile_dir: Path) -> None:
        return None

    def open_profile(self, _profile_dir: Path) -> _ProfileSession:
        return self.session


class _PipelineGame:
    name = "Transfer Failure Test"
    game_id = "transfer_failure_test"
    restore_before_deploy = False
    root_folder_deploy_enabled = True
    wine_dll_overrides: dict[str, str] = {}
    mod_folder_strip_prefixes: set[str] = set()

    def __init__(self, root: Path, plan: DeploymentPlan):
        self.root = root
        self.game = root / "game"
        self.profiles = root / "profiles-root"
        self.profile = self.profiles / "profiles" / "default"
        self.staging = self.profiles / "mods"
        self.data = self.game / "Data"
        self.filemap = self.profiles / "filemap.txt"
        self.root_folder = root / "missing-root-folder"
        self.plan = plan
        self.saved_profile = None
        self._active_profile_dir = self.profile
        for directory in (self.game, self.profile, self.staging, self.data):
            directory.mkdir(parents=True, exist_ok=True)
        (self.game / "Game.exe").write_text("launcher", encoding="utf-8")
        self.filemap.write_text("", encoding="utf-8")

    def get_game_path(self) -> Path:
        return self.game

    def get_profile_root(self) -> Path:
        return self.profiles

    def get_last_deployed_profile(self):
        return None

    def set_active_profile_dir(self, path: Path | None) -> None:
        self._active_profile_dir = Path(path) if path is not None else None

    def load_paths(self, **_kwargs) -> None:
        return None

    def get_effective_root_folder_path(self) -> Path:
        return self.root_folder

    def get_effective_mod_staging_path(self) -> Path:
        return self.staging

    def get_mod_staging_path(self) -> Path:
        return self.staging

    def get_effective_filemap_path(self) -> Path:
        return self.filemap

    def get_mod_data_path(self) -> Path:
        return self.data

    def get_prefix_path(self):
        return None

    def get_deploy_mode(self) -> LinkMode:
        return LinkMode.HARDLINK

    def get_deploy_active(self) -> bool:
        return False

    def begin_deferred_runtime_snapshot(self) -> None:
        return None

    def end_deferred_runtime_snapshot(self):
        return False, []

    def deploy(self, **kwargs) -> None:
        deploy_filemap(
            self.filemap,
            self.data,
            self.staging,
            mode=kwargs["mode"],
            log_fn=kwargs["log_fn"],
        )

    def save_last_deployed_profile(
        self, profile: str, *, deploy_mode: str,
    ) -> None:
        self.saved_profile = profile, deploy_mode

    def post_deploy(self, **_kwargs) -> None:
        return None


class DeploymentTransferFailureTests(unittest.TestCase):
    def _run_pipeline(self, transfer_error: OSError | None):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        mod_root = root / "profiles-root" / "mods" / "Test Mod"
        mod_root.mkdir(parents=True)
        (mod_root / "failed.txt").write_text("payload", encoding="utf-8")
        plan = DeploymentPlan(1, 1, (_entry(mod_root),))
        session = _ProfileSession(plan)
        game = _PipelineGame(root, plan)
        logs: list[str] = []
        finish_results: list[bool] = []

        from Utils.filegraph import deploy as filegraph_deploy
        real_finish = filegraph_deploy.finish

        def recording_finish(*, success: bool) -> None:
            finish_results.append(success)
            real_finish(success=success)

        if transfer_error is None:
            transfer = None
        else:
            transfer = patch(
                "Utils.deployment.standard._do_link_ex",
                return_value=(None, transfer_error),
            )

        mod_files = types.ModuleType("Utils.mods.files")
        mod_files.excluded_raw_by_mod = lambda _profile: {}
        filegraph_service = types.ModuleType("Utils.filegraph.service")
        filegraph_service.FileGraphService = types.SimpleNamespace(
            open_library=lambda *_args, **_kwargs: _Library(session))
        transfer_context = transfer or _NullContext()
        with (
            transfer_context,
            patch.dict("sys.modules", {
                "Utils.mods.files": mod_files,
                "Utils.filegraph.service": filegraph_service,
            }),
            patch("Utils.filegraph.deploy.finish", side_effect=recording_finish),
            patch("Utils.profiles.groups.materialize_if_group"),
            patch("Utils.deployment.pipeline.refresh_filegraph_after_restore"),
            patch("Utils.flatpak.sandbox.ensure_symlink_target_access"),
            patch("Utils.flatpak.sandbox.ensure_launcher_handoff_access"),
            patch("Utils.deployment.pipeline._log_deploy_context"),
            patch("Utils.deployment.pipeline.load_per_mod_strip_prefixes",
                  return_value={}),
            patch("Utils.deployment.pipeline.deploy_root_flagged_mods",
                  return_value=0),
            patch("Utils.launchers.handoff.refresh_launch_handoff_script"),
        ):
            result = run_deploy_pipeline(
                game, "default", log_fn=logs.append, do_backup=False)

        return result, game, session, finish_results, logs

    def test_successful_transfer_commits_filegraph(self) -> None:
        result, game, session, finish_results, logs = self._run_pipeline(None)

        self.assertTrue(result)
        self.assertEqual((game.data / "failed.txt").read_text(), "payload")
        self.assertEqual(finish_results, [True])
        self.assertEqual(session.commits, ["test-transaction"])
        self.assertTrue(any("Deploy finished OK" in line for line in logs))

    def test_missing_previous_prefix_blocks_without_failure_report(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            game = _PipelineGame(root, DeploymentPlan(1, 1, ()))
            prefix = root / "compatdata" / "pfx"
            context = {
                "staging_root": {"path": str(game.profiles)},
                "game_root": {"path": str(game.game)},
                "prefix_root": {"path": str(prefix)},
                "profile_dir": str(game.profile),
                "filemap_path": str(game.filemap),
            }
            game.restore = lambda **_kwargs: self.fail("restore must not run")
            game.get_deploy_active = lambda: True
            game.get_prefix_path = lambda: prefix
            game.get_deployment_context = lambda: context
            logs, errors, blocked = [], [], []
            with patch("Utils.deployment.pipeline.report_failure") as report:
                result = run_deploy_pipeline(
                    game, "default", log_fn=logs.append, do_backup=False,
                    error_fn=errors.append, validation_error_fn=blocked.append)
                self.assertFalse(result)
                self.assertEqual(errors, [])
                self.assertEqual(len(blocked), 1, logs)
                self.assertIn(str(prefix), blocked[0])
                report.assert_not_called()

                prefix.mkdir(parents=True)
                blocked.clear()
                run_deploy_pipeline(
                    game, "default", log_fn=logs.append, do_backup=False,
                    validation_error_fn=blocked.append)
                self.assertEqual(blocked, [])

    def test_standard_transfer_errors_fail_without_success_commit(self) -> None:
        for error_number in (errno.EACCES, errno.EIO, errno.EROFS):
            with self.subTest(errno=error_number):
                result, game, session, finish_results, logs = self._run_pipeline(
                    OSError(error_number, os.strerror(error_number)))

                self.assertFalse(result)
                self.assertFalse((game.data / "failed.txt").exists())
                self.assertEqual(finish_results, [False])
                self.assertEqual(session.commits, [])
                self.assertTrue(any("Deploy FAILED" in line for line in logs))

    def test_enospc_remains_fatal(self) -> None:
        result, game, session, finish_results, _logs = self._run_pipeline(
            OSError(errno.ENOSPC, os.strerror(errno.ENOSPC)))

        self.assertFalse(result)
        self.assertFalse((game.data / "failed.txt").exists())
        self.assertEqual(finish_results, [False])
        self.assertEqual(session.commits, [])

    def test_hardlink_capability_failure_can_fall_back_successfully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            destination = root / "destination"
            source.write_text("payload", encoding="utf-8")
            with patch("Utils.deployment.shared.os.link",
                       side_effect=OSError(errno.EXDEV, "cross-device link")):
                actual, error = _do_link_ex(
                    str(source), str(destination), LinkMode.HARDLINK)

            self.assertIsNone(error)
            self.assertEqual(actual, LinkMode.SYMLINK)
            self.assertTrue(destination.is_symlink())
            self.assertEqual(destination.read_text(), "payload")

    def test_core_transfer_error_is_fatal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deploy_dir = root / "Data"
            core_dir = root / "Data_Core"
            deploy_dir.mkdir()
            core_dir.mkdir()
            (core_dir / "vanilla.txt").write_text("vanilla", encoding="utf-8")
            with patch(
                "Utils.deployment.standard._do_link_ex",
                return_value=(None, OSError(errno.EROFS, os.strerror(errno.EROFS))),
            ):
                with self.assertRaises(OSError) as raised:
                    deploy_core(deploy_dir, set(), core_dir=core_dir)

            self.assertEqual(raised.exception.errno, errno.EROFS)
            self.assertFalse((deploy_dir / "vanilla.txt").exists())

    def test_partial_standard_deploy_remains_restoreable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "profile"
            mod_root = profile / "mods" / "Test Mod"
            deploy_dir = root / "Data"
            mod_root.mkdir(parents=True)
            deploy_dir.mkdir()
            (mod_root / "placed.txt").write_text("placed", encoding="utf-8")
            (mod_root / "failed.txt").write_text("failed", encoding="utf-8")
            (deploy_dir / "vanilla.txt").write_text("vanilla", encoding="utf-8")
            move_to_core(deploy_dir)
            plan = DeploymentPlan(
                1, 1,
                (_entry(mod_root, "placed.txt"), _entry(mod_root)),
            )
            session = _ProfileSession(plan)
            begin(session, 1, "hardlink")
            self.addCleanup(
                lambda: finish(success=False) if current() is not None else None)

            real_transfer = _do_link_ex

            def fail_second(src: str, dst: str, mode: LinkMode):
                if dst.endswith("/failed.txt"):
                    return None, OSError(errno.EIO, os.strerror(errno.EIO))
                return real_transfer(src, dst, mode)

            with (
                patch("Utils.deployment.shared._deploy_workers", return_value=1),
                patch("Utils.deployment.standard._do_link_ex",
                      side_effect=fail_second),
            ):
                with self.assertRaises(OSError):
                    deploy_filemap(
                        profile / "filemap.txt",
                        deploy_dir,
                        profile / "mods",
                    )

            self.assertEqual((deploy_dir / "placed.txt").read_text(), "placed")
            self.assertFalse((deploy_dir / "failed.txt").exists())
            self.assertEqual(session.commits, [])

            restored = restore_data_core(deploy_dir)
            self.assertEqual(restored, 1)
            self.assertEqual((deploy_dir / "vanilla.txt").read_text(), "vanilla")
            self.assertFalse((deploy_dir / "placed.txt").exists())

    def test_game_root_transfer_error_is_fatal_and_keeps_recovery_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_root = root / "game"
            profile = root / "profile"
            mod_root = profile / "mods" / "Test Mod"
            game_root.mkdir()
            mod_root.mkdir(parents=True)
            (mod_root / "failed.txt").write_text("payload", encoding="utf-8")
            (game_root / "failed.txt").write_text("vanilla", encoding="utf-8")
            plan = DeploymentPlan(1, 1, (_entry(mod_root),))
            session = _ProfileSession(plan)
            begin(session, 1, "hardlink")
            self.addCleanup(
                lambda: finish(success=False) if current() is not None else None)

            with patch(
                "Utils.deployment.game_root._do_link",
                return_value=OSError(errno.EIO, os.strerror(errno.EIO)),
            ):
                with self.assertRaises(OSError) as raised:
                    deploy_filemap_to_root(
                        profile / "filemap.txt",
                        game_root,
                        profile / "mods",
                        log_fn=lambda _message: None,
                        write_snapshot=False,
                    )

            self.assertEqual(raised.exception.errno, errno.EIO)
            self.assertFalse((game_root / "failed.txt").exists())
            self.assertEqual(
                (profile / "filemap_deployed.txt").read_text(), "failed.txt")
            self.assertEqual(
                (profile / "filemap_backup" / "failed.txt").read_text(),
                "vanilla",
            )

            restored = restore_filemap_from_root(
                profile / "filemap.txt", game_root, move_runtime_files=False)
            self.assertEqual(restored, 0)
            self.assertEqual(
                (game_root / "failed.txt").read_text(), "vanilla")

    def test_root_folder_transfer_error_is_fatal_and_restoreable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root_folder = root / "profile" / "Root_Folder"
            game_root = root / "game"
            root_folder.mkdir(parents=True)
            game_root.mkdir()
            (root_folder / "failed.txt").write_text("mod", encoding="utf-8")
            (game_root / "failed.txt").write_text("vanilla", encoding="utf-8")

            with patch(
                "Utils.deployment.root._do_link_ex",
                return_value=(None, OSError(errno.EACCES, os.strerror(errno.EACCES))),
            ):
                with self.assertRaises(OSError):
                    deploy_root_folder(root_folder, game_root)

            self.assertFalse((game_root / "failed.txt").exists())
            self.assertEqual(
                (root_folder.parent / "root_folder_deployed.txt").read_text(),
                "failed.txt",
            )
            restore_root_folder(root_folder, game_root)
            self.assertEqual(
                (game_root / "failed.txt").read_text(), "vanilla")

    def test_partial_root_transfers_preserve_restore_identities(self) -> None:
        from Utils.deployment import root as root_deploy
        from Utils.deployment.shared import _iter_map_batched

        for flagged in (False, True):
            for workers in (1, 2):
                with self.subTest(flagged=flagged, workers=workers), \
                        tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    profile = root / "profile"
                    root_folder = profile / "Root_Folder"
                    source = (profile / "mods" / "Test Mod"
                              if flagged else root_folder)
                    game = root / "game"
                    (source / "Data").mkdir(parents=True)
                    (root_folder / "Data").mkdir(parents=True, exist_ok=True)
                    (game / "Data").mkdir(parents=True)
                    (game / "Data" / "vanilla.txt").write_text("vanilla")
                    if flagged:
                        (root_folder / "Data" / "existing.txt").write_text("root")
                        deploy_root_folder(root_folder, game, mode=LinkMode.COPY)
                    names = ["Data/placed.txt", "Data/failed.txt"]
                    for name in names:
                        (source / name).write_text("payload")
                    if flagged:
                        entries = tuple(replace(
                            _entry(source, name), legacy_root=True,
                            target="game") for name in names)
                        begin(_ProfileSession(DeploymentPlan(1, 1, entries)),
                              1, "copy")

                    barrier = threading.Barrier(2, timeout=5)
                    failed = threading.Event()
                    error = PermissionError(errno.EACCES, "injected failure")

                    def transfer(src, dst, mode, **kwargs):
                        if workers == 2:
                            barrier.wait()
                        if dst.endswith("failed.txt"):
                            failed.set()
                            return None, error
                        if workers == 2:
                            assert failed.wait(5)
                        return _do_link_ex(src, dst, mode, **kwargs)

                    def ordered_transfers(fn, tasks, **kwargs):
                        ordered = sorted(tasks, key=lambda item:
                            str(item[1]).endswith("failed.txt"),
                            reverse=workers == 2)
                        return _iter_map_batched(fn, ordered, **kwargs)

                    try:
                        with (
                            patch("Utils.deployment.shared._deploy_workers",
                                  return_value=workers),
                            patch.object(root_deploy, "_do_link_ex",
                                         side_effect=transfer),
                            patch.object(root_deploy, "_iter_map_batched",
                                         side_effect=ordered_transfers),
                            self.assertRaises(PermissionError) as raised,
                        ):
                            if flagged:
                                deploy_root_flagged_mods(
                                    profile / "filemap_root.txt", game,
                                    profile / "mods", mode=LinkMode.COPY)
                            else:
                                deploy_root_folder(root_folder, game,
                                                   mode=LinkMode.COPY)
                        self.assertIs(raised.exception, error)
                    finally:
                        if flagged:
                            finish(success=False)

                    self.assertTrue((game / "Data" / "placed.txt").is_file())
                    journal = profile / "root_folder_deployed.txt"
                    self.assertIn("Data/failed.txt", journal.read_text())
                    restore_root_folder(root_folder, game,
                                        data_deploy_dirs={"Data"})
                    self.assertFalse((game / "Data" / "placed.txt").exists())
                    self.assertFalse((game / "Data" / "existing.txt").exists())
                    self.assertEqual(
                        (game / "Data" / "vanilla.txt").read_text(), "vanilla")
                    self.assertFalse(journal.exists())

    def test_custom_rule_transfer_error_is_fatal_and_restoreable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "profile"
            mod_root = profile / "mods" / "Test Mod"
            game_root = root / "game"
            mod_root.mkdir(parents=True)
            game_root.mkdir()
            (mod_root / "failed.txt").write_text("mod", encoding="utf-8")
            (game_root / "failed.txt").write_text("vanilla", encoding="utf-8")
            session = _ProfileSession(
                DeploymentPlan(1, 1, (_entry(mod_root),)))
            begin(session, 1, "hardlink")
            self.addCleanup(
                lambda: finish(success=False) if current() is not None else None)
            rules = [CustomRule(dest="", filenames=["failed.txt"])]

            with patch(
                "Utils.deployment.custom_rules._do_link",
                return_value=OSError(errno.EIO, os.strerror(errno.EIO)),
            ):
                with self.assertRaises(OSError):
                    deploy_custom_rules(
                        profile / "filemap.txt",
                        game_root,
                        profile / "mods",
                        rules,
                    )

            self.assertFalse((game_root / "failed.txt").exists())
            self.assertEqual(
                (profile / "custom_rules_deployed.txt").read_text(),
                str(game_root / "failed.txt"),
            )
            restore_custom_rules(
                profile / "filemap.txt", game_root, rules)
            self.assertEqual(
                (game_root / "failed.txt").read_text(), "vanilla")

    def test_incremental_transfer_error_is_fatal(self) -> None:
        from Utils.deployment.incremental import IncrementalPlan, apply_incremental

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deploy_dir = root / "Data"
            core_dir = root / "Data_Core"
            overwrite_dir = root / "overwrite"
            mod_root = root / "mods" / "Test Mod"
            for directory in (deploy_dir, core_dir, overwrite_dir, mod_root):
                directory.mkdir(parents=True)
            entries = {
                name: _entry(mod_root, name)
                for name in ("same-a.txt", "same-b.txt", "failed.txt")
            }
            (mod_root / "failed.txt").write_text("mod", encoding="utf-8")
            old_entries = {
                name: entry for name, entry in entries.items()
                if name != "failed.txt"
            }
            plan = IncrementalPlan(
                game=object(),
                deploy_dir_str=str(deploy_dir),
                core_dir=core_dir,
                state_dir=root,
                mode=LinkMode.HARDLINK,
                old_entries=old_entries,
                deploy_stats={},
                new_entries=entries,
            )
            tasks = [
                (str(mod_root / name), str(deploy_dir / name), name,
                 False, False, None)
                for name in entries
            ]

            with patch(
                "Utils.deployment.incremental._do_link_ex",
                return_value=(None, OSError(errno.EROFS, os.strerror(errno.EROFS))),
            ):
                with self.assertRaises(OSError) as raised:
                    apply_incremental(
                        plan,
                        tasks,
                        {name: (name, "Test Mod") for name in entries},
                        deploy_dir=deploy_dir,
                        core_dir=core_dir,
                        overwrite_dir=overwrite_dir,
                        mode=LinkMode.HARDLINK,
                        state_dir=root,
                    )

            self.assertEqual(raised.exception.errno, errno.EROFS)
            self.assertFalse((deploy_dir / "failed.txt").exists())
            self.assertFalse(plan.ran_incremental)


class MissingModsFolderTests(unittest.TestCase):
    def setUp(self):
        from Utils.filegraph.service import LibrarySession
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for folder in ("mods/Test Mod", "overwrite", "Root_Folder"):
            (self.root / folder).mkdir(parents=True)
        (self.root / "mods/Test Mod/file.txt").write_text("content")
        self.used = self._profile("used", "+Test Mod\n")
        self.empty = self._profile("empty", "")
        self.library = LibrarySession(
            _PipelineGame(self.root, DeploymentPlan(1, 1, ())), self.root)
        self.library.ensure_ready(self.used)
        (self.used / "profile_state.json").unlink()
        self.catalog = self.library.manifest_fingerprints()
        (self.root / "mods").rename(self.root / "unplugged")

    def _profile(self, name: str, modlist: str) -> Path:
        profile = self.root / "profiles" / name
        profile.mkdir(parents=True)
        (profile / "modlist.txt").write_text(modlist)
        return profile

    def test_profile_with_mods_reports_the_folder(self):
        from Utils.filegraph.models import FileGraphModsMissing
        for refresh in (self.library.ensure_ready, self.library.refresh):
            with self.assertRaises(FileGraphModsMissing) as caught:
                refresh(self.used)
            self.assertEqual(caught.exception.path, self.root / "mods")
        self.assertEqual(self.library.manifest_fingerprints(), self.catalog)
        (self.root / "unplugged").rename(self.root / "mods")
        self.library.ensure_ready(self.used)
        self.assertEqual(self.library.manifest_fingerprints(), self.catalog)

    def test_profile_without_mods_loads_and_keeps_the_catalog(self):
        from Utils.profiles.state import read_filegraph_version
        self.assertTrue(self.library.ensure_ready(self.empty).ready)
        self.assertEqual(self.library.manifest_fingerprints(), self.catalog)
        self.assertFalse((self.root / "mods").exists())
        self.assertEqual(read_filegraph_version(self.empty), {})


class RestoreWhileToolIsSavingTests(unittest.TestCase):
    """Files another program removes or renames while Restore is running."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "Data"
        self.overwrite = self.root / "profile" / "overwrite"
        self.overwrite.mkdir(parents=True)
        self.data.mkdir()
        (self.data / "vanilla.esm").write_text("vanilla")
        move_to_core(self.data)
        self.data.mkdir(exist_ok=True)

    def restore(self, before_move):
        real = shared._move_unless_vanished

        def move(src, dst):
            before_move(Path(src))
            return real(src, dst)

        with patch("Utils.deployment.standard._move_unless_vanished", move):
            return restore_data_core(self.data, overwrite_dir=self.overwrite)

    def test_removed_temp_file_is_skipped(self) -> None:
        (self.data / ".a.recovery").write_text("temp")
        (self.data / "runtime.log").write_text("log")

        def remove(src):
            if src.name == ".a.recovery":
                src.unlink()

        self.restore(remove)
        self.assertEqual((self.data / "vanilla.esm").read_text(), "vanilla")
        self.assertTrue((self.overwrite / "runtime.log").exists())
        self.assertFalse((self.overwrite / ".a.recovery").exists())

    def test_file_renamed_into_place_is_kept(self) -> None:
        targets = {"new.tmp": "new.esp", "edit.tmp": "vanilla.esm"}
        for name in targets:
            (self.data / name).write_text(f"saved {name}")

        def rename(src):
            if src.name in targets:
                src.rename(src.with_name(targets[src.name]))

        self.restore(rename)
        self.assertEqual((self.overwrite / "new.esp").read_text(), "saved new.tmp")
        self.assertEqual((self.data / "vanilla.esm").read_text(), "saved edit.tmp")

    def test_constant_changes_stop_before_deleting(self) -> None:
        (self.data / "0.tmp").write_text("busy")

        def rename(src):
            src.rename(src.with_name(f"{int(src.stem) + 1}.tmp"))

        with self.assertRaisesRegex(RuntimeError, "still changing files"):
            self.restore(rename)
        self.assertEqual(len(list(self.data.glob("*.tmp"))), 1)

    def test_other_missing_paths_still_fail(self) -> None:
        src = self.data / "kept.txt"
        src.write_text("kept")
        with patch("Utils.deployment.shared._move_crash_safe",
                   side_effect=FileNotFoundError(errno.ENOENT, "destination")):
            with self.assertRaises(FileNotFoundError):
                shared._move_unless_vanished(str(src), str(self.overwrite / "x"))


class RootDeploymentPresenceTests(unittest.TestCase):
    """Root restore must run when only the journal beside Root_Folder exists."""

    def test_presence_follows_directory_or_journal(self) -> None:
        from Utils.deployment import root_deployment_present

        with tempfile.TemporaryDirectory() as tmp:
            root_folder = Path(tmp) / "profile" / "Root_Folder"
            root_folder.parent.mkdir()
            self.assertFalse(root_deployment_present(root_folder))

            journal = root_folder.parent / "root_folder_deployed.txt"
            journal.write_text("d3d11.dll", encoding="utf-8")
            self.assertTrue(root_deployment_present(root_folder))

            journal.unlink()
            root_folder.mkdir()
            self.assertTrue(root_deployment_present(root_folder))

    def test_journal_without_root_folder_restores_placed_file(self) -> None:
        from Utils.deployment import root_deployment_present

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "profile"
            root_folder = profile / "Root_Folder"
            game_root = root / "game"
            profile.mkdir()
            game_root.mkdir()
            (game_root / "d3d11.dll").write_text("mod", encoding="utf-8")
            (profile / "root_folder_deployed.txt").write_text(
                "d3d11.dll", encoding="utf-8")

            self.assertFalse(root_folder.exists())
            self.assertTrue(root_deployment_present(root_folder))
            self.assertEqual(restore_root_folder(root_folder, game_root), 1)
            self.assertFalse((game_root / "d3d11.dll").exists())
            self.assertFalse((profile / "root_folder_deployed.txt").exists())


class NoReplaceRenameFallbackTests(unittest.TestCase):
    """eCryptfs and some FUSE mounts reject RENAME_NOREPLACE with EINVAL."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

        def renameat2(*_args):
            ctypes.set_errno(errno.EINVAL)
            return -1

        libc = patch("ctypes.CDLL", return_value=types.SimpleNamespace(renameat2=renameat2))
        libc.start()
        self.addCleanup(libc.stop)

    def test_moves_files_links_and_folders(self) -> None:
        (self.root / "file").write_text("data")
        (self.root / "link").symlink_to("missing")
        (self.root / "folder").mkdir()
        (self.root / "folder" / "inner").write_text("inner")
        for name in ("file", "link", "folder"):
            rename_new(self.root / name, self.root / f"new-{name}")
            self.assertFalse(os.path.lexists(self.root / name))
        self.assertEqual((self.root / "new-file").read_text(), "data")
        self.assertEqual(os.readlink(self.root / "new-link"), "missing")
        self.assertEqual((self.root / "new-folder" / "inner").read_text(), "inner")

    def test_never_replaces_an_existing_path(self) -> None:
        for hardlinks in (True, False):
            (self.root / "source").write_text("source")
            (self.root / "target").write_text("target")
            (self.root / "source-dir").mkdir(exist_ok=True)
            (self.root / "target-dir").mkdir(exist_ok=True)
            link = patch("os.link", side_effect=PermissionError(errno.EPERM, "no hard links"))
            with (_NullContext() if hardlinks else link):
                for name in ("", "-dir"):
                    with self.assertRaises(FileExistsError):
                        rename_new(self.root / f"source{name}", self.root / f"target{name}")
            self.assertEqual((self.root / "source").read_text(), "source")
            self.assertEqual((self.root / "target").read_text(), "target")

    def test_moves_files_without_hard_links(self) -> None:
        (self.root / "file").write_text("data")
        with patch("os.link", side_effect=PermissionError(errno.EPERM, "no hard links")):
            rename_new(self.root / "file", self.root / "moved")
        self.assertEqual((self.root / "moved").read_text(), "data")
        self.assertFalse((self.root / "file").exists())

    def test_root_folder_restore_puts_the_original_back(self) -> None:
        root_folder = self.root / "profile" / "Root_Folder"
        game_root = self.root / "game"
        root_folder.mkdir(parents=True)
        game_root.mkdir()
        (root_folder / "skse64.dll").write_text("mod")
        (game_root / "skse64.dll").write_text("vanilla")
        deploy_root_folder(root_folder, game_root, mode=LinkMode.HARDLINK)
        self.assertEqual((game_root / "skse64.dll").read_text(), "mod")
        restore_root_folder(root_folder, game_root)
        self.assertEqual((game_root / "skse64.dll").read_text(), "vanilla")


class PluginsTxtEncodingTests(unittest.TestCase):
    """Names with accents are stored in plugins.txt as Windows-1252."""

    NAMES = ["Langsam wirkende Tränke.esp", "Plain.esp"]

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.profile = root / "profiles" / "default"
        self.profile.mkdir(parents=True)
        with patch.object(SkyrimSE, "load_paths"):
            self.game = SkyrimSE()
        self.game._staging_path = root
        self.game._prefix_path = root / "pfx"
        self.game._active_profile_dir = self.profile

    def _write(self, names: list[str]) -> None:
        entries = [PluginEntry(name, True) for name in names]
        write_plugins(self.profile / "plugins.txt", entries)
        write_loadorder(self.profile / "loadorder.txt", entries)

    def _deployed(self) -> bytes:
        self.game._symlink_plugins_txt("default", lambda _message: None)
        return self.game._plugins_txt_target().read_bytes()

    def test_accented_name_is_deployed(self) -> None:
        self._write(self.NAMES)
        self.assertEqual(
            self._deployed(),
            b"*Langsam wirkende Tr\xe4nke.esp\n*Plain.esp\n")

    def test_name_outside_windows_1252_is_deployed(self) -> None:
        self._write(["風景.esp"])
        self.assertEqual(self._deployed(), "*風景.esp\n".encode("utf-8"))

    def test_windows_line_endings_are_normalised(self) -> None:
        (self.profile / "plugins.txt").write_bytes(b"*One.esp\r\n*Tr\xe4nke.esp\r\n")
        self.assertEqual(self._deployed(), b"*One.esp\n*Tr\xe4nke.esp\n")

    def test_load_order_readers_accept_accented_names(self) -> None:
        self._write(self.NAMES)
        self.assertEqual(
            self.game._plugin_load_order(), [name.lower() for name in self.NAMES])
        for module in (audit, skygen):
            with self.subTest(module=module.__name__):
                self.assertEqual(
                    module._read_loadorder(self.game, "default"), self.NAMES)


class _NullContext:
    def __enter__(self):
        return self

    def __exit__(self, _exc_type, _exc, _traceback) -> None:
        return None


if __name__ == "__main__":
    unittest.main()
