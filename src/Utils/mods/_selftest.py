"""Focused self-tests for the neutral mod installation pipeline.

    PYTHONPATH=src python3 -m Utils.mods._selftest
"""

from __future__ import annotations

import tempfile
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from Utils.mods.install import finish_install, install_collection_archive


class _Prepared:
    def __init__(self, root: Path, game):
        self.archive = root / "fixture.zip"
        self.archive.write_bytes(b"archive")
        self.game = game
        self.profile_dir = root / "profile"
        self.profile_dir.mkdir()
        self.mod_name = "Fixture Mod"
        self.extract_dir = root / "extracted"
        self.extract_dir.mkdir()
        (self.extract_dir / "payload.txt").write_text(
            "payload", encoding="utf-8")
        self.src_root = self.extract_dir
        self.fomod_config = None
        self.fomod_config_path = None
        self.fomod_parse_failed = False
        self.scripted_fomod = False
        self.prebuilt_meta = None
        self.version_change = None
        self.on_need_prefix = None
        self.cleanup_called = False
        self.plugin_session = None
        self.plugin_install = None
        self.plugin_source = None
        self.installer_kind = "plain"
        self._preserve_position = False
        self._preserved_endorsed = False
        self._preserved_ignored_reqs = ""

    def has_interactive_installer(self) -> bool:
        return False

    def is_multi_mod(self) -> bool:
        return False

    def is_fomod(self) -> bool:
        return False

    def is_bain(self) -> bool:
        return False

    def is_bundle(self) -> bool:
        return False

    def cleanup(self) -> None:
        self.cleanup_called = True


class _FakeGame:
    supports_bain = False
    plugin_extensions: list[str] = []

    def __init__(self, hook):
        self.additional_install_logic = [hook]


class _InstallCancelled(Exception):
    install_cancelled = True


def _stage_payload(_files, _src, dest: Path, _log, game=None) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "payload.txt").write_text("payload", encoding="utf-8")


def _install_patches(staging: Path, commits: list[str]) -> ExitStack:
    stack = ExitStack()
    stack.enter_context(patch(
        "Utils.mods.copy.resolve_target_staging", return_value=staging))
    stack.enter_context(patch(
        "Utils.mods.install.stage_file_list",
        return_value=[("payload.txt", "payload.txt", False)]))
    stack.enter_context(patch(
        "Utils.mods.install._copy_file_list", side_effect=_stage_payload))
    stack.enter_context(patch("Utils.mods.install._write_install_meta"))
    stack.enter_context(patch(
        "Utils.mods.install._update_indexes",
        side_effect=lambda *_a, **_k: commits.append("index") or True))
    stack.enter_context(patch(
        "Utils.mods.install._add_to_modlist",
        side_effect=lambda *_a, **_k: commits.append("modlist")))
    stack.enter_context(patch(
        "Utils.mods.install._add_plugins",
        side_effect=lambda *_a, **_k: commits.append("plugins")))
    stack.enter_context(patch(
        "Utils.mods.install._check_nexus_flags_after_install"))
    return stack


def test_finish_install_aborts_when_hook_fails() -> None:
    hook_calls: list[Path] = []
    error = RuntimeError("hook failed")

    def failing_hook(dest: Path, _name: str, _log) -> None:
        hook_calls.append(dest)
        raise error

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        game = _FakeGame(failing_hook)
        prepared = _Prepared(root, game)
        commits: list[str] = []
        caught = None
        result = None
        with _install_patches(root / "staging", commits):
            try:
                result = finish_install(prepared, None, log_fn=lambda _m: None)
            except RuntimeError as exc:
                caught = exc
        assert caught is error, (
            "hook failure was suppressed; "
            f"result={result!r}, commits={commits}"
        )
        assert len(hook_calls) == 1
        assert commits == []


def test_finish_install_continues_when_hook_succeeds() -> None:
    hook_calls: list[Path] = []

    def successful_hook(dest: Path, _name: str, _log) -> None:
        hook_calls.append(dest)

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        game = _FakeGame(successful_hook)
        prepared = _Prepared(root, game)
        commits: list[str] = []
        with _install_patches(root / "staging", commits):
            result = finish_install(
                prepared, None, log_fn=lambda _m: None)
        assert result == "Fixture Mod"
        assert len(hook_calls) == 1
        assert commits == ["index", "modlist", "plugins"]


def test_finish_install_preserves_hook_cancellation() -> None:
    hook_calls: list[Path] = []

    def cancelling_hook(dest: Path, _name: str, _log) -> None:
        hook_calls.append(dest)
        raise _InstallCancelled("cancelled")

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        staging = root / "staging"
        game = _FakeGame(cancelling_hook)
        prepared = _Prepared(root, game)
        commits: list[str] = []
        with _install_patches(staging, commits):
            result = finish_install(
                prepared, None, log_fn=lambda _m: None)
        assert result is None
        assert len(hook_calls) == 1
        assert commits == []
        assert not (staging / "Fixture Mod").exists()


def _tree(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix()
                  for p in root.rglob("*") if p.is_file())


def test_wrap_dir_name_signal_wraps_a_bare_game_tree() -> None:
    from Utils.mods.install import wrap_flat_mod_dir

    with tempfile.TemporaryDirectory() as tmp:
        mod_dir = Path(tmp) / "Cool HUD"
        (mod_dir / "METADATA" / "UI").mkdir(parents=True)
        (mod_dir / "METADATA" / "UI" / "HUD.MBIN").write_bytes(b"mbin")
        (mod_dir / "TEXTURES").mkdir()
        (mod_dir / "readme.txt").write_text("readme", encoding="utf-8")
        (mod_dir / "meta.ini").write_text("[General]\n", encoding="utf-8")
        wrapped = wrap_flat_mod_dir(
            mod_dir, set(), set(), set(), signal_dirs={"metadata", "textures"})
        assert wrapped is True
        assert _tree(mod_dir) == [
            "Cool HUD/METADATA/UI/HUD.MBIN",
            "Cool HUD/readme.txt",
            "meta.ini",
        ]
        assert not (mod_dir / "METADATA").exists()


def test_wrap_dir_name_signal_leaves_wrapped_mods_alone() -> None:
    from Utils.mods.install import wrap_flat_mod_dir

    with tempfile.TemporaryDirectory() as tmp:
        mod_dir = Path(tmp) / "CoolHUD"
        (mod_dir / "CoolHUD" / "METADATA").mkdir(parents=True)
        (mod_dir / "CoolHUD" / "METADATA" / "HUD.MBIN").write_bytes(b"mbin")
        assert wrap_flat_mod_dir(
            mod_dir, set(), set(), set(),
            signal_dirs={"metadata", "textures"}) is False
        assert _tree(mod_dir) == ["CoolHUD/METADATA/HUD.MBIN"]


class _DirSignalGame:
    mod_staging_requires_subdir = True
    mod_staging_wrap_dir_names = {"metadata"}


def test_wrap_flat_if_needed_reads_game_dir_signals() -> None:
    from Utils.mods.install import _wrap_flat_if_needed

    with tempfile.TemporaryDirectory() as tmp:
        mod_dir = Path(tmp) / "CoolHUD"
        (mod_dir / "METADATA").mkdir(parents=True)
        (mod_dir / "METADATA" / "HUD.MBIN").write_bytes(b"mbin")
        logs: list[str] = []
        _wrap_flat_if_needed(_DirSignalGame(), mod_dir, logs.append)
        assert (mod_dir / "CoolHUD" / "METADATA" / "HUD.MBIN").is_file()
        assert logs and "wrapped" in logs[0]


def test_fix_flat_staging_folders_accepts_dir_signals() -> None:
    from Utils.mods.install import fix_flat_staging_folders

    with tempfile.TemporaryDirectory() as tmp:
        staging = Path(tmp) / "staging"
        flat = staging / "Flat"
        (flat / "TEXTURES").mkdir(parents=True)
        fine = staging / "Fine"
        (fine / "Fine" / "TEXTURES").mkdir(parents=True)
        fixed = fix_flat_staging_folders(
            staging, None, None, None, None, signal_dirs={"textures"})
        assert fixed == ["Flat"]
        assert (flat / "Flat" / "TEXTURES").is_dir()
        assert (fine / "Fine" / "TEXTURES").is_dir()
        assert not (fine / "Fine" / "Fine").exists()


def test_collection_install_aborts_when_hook_fails() -> None:
    hook_calls: list[Path] = []
    error = RuntimeError("collection hook failed")

    def failing_hook(dest: Path, _name: str, _log) -> None:
        hook_calls.append(dest)
        raise error

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        game = _FakeGame(failing_hook)
        prepared = _Prepared(root, game)
        commits: list[str] = []
        caught = None
        with _install_patches(root / "staging", commits), patch(
            "Utils.mods.install.prepare_archive", return_value=prepared,
        ):
            try:
                install_collection_archive(
                    str(prepared.archive), game, prepared.profile_dir,
                    log_fn=lambda _m: None, skip_index_update=False)
            except RuntimeError as exc:
                caught = exc
        assert caught is error
        assert len(hook_calls) == 1
        assert commits == []


def _rerun_fixture(root: Path) -> Path:
    meta = root / "Mod" / "meta.ini"
    meta.parent.mkdir()
    meta.write_text("[General]\nmodid=1\nfomodPendingDeps=Had.esp;Later.esp\n"
                    "fomodActiveDeps=Base.esp\n", encoding="utf-8")
    return meta


def test_rerun_flags_follow_the_load_order() -> None:
    from Nexus import nexus_meta
    from Utils.fomod.rerun import find_rerun_mods

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        meta = _rerun_fixture(root)
        first = {"had.esp", "base.esp"}
        with patch.object(nexus_meta, "set_meta_keys", wraps=nexus_meta.set_meta_keys) as save:
            assert find_rerun_mods(root, ["Mod", "Gone"], first, first) == {}
            assert save.call_count == 1
            assert find_rerun_mods(root, ["Mod"], first, first) == {}
            assert save.call_count == 1
        assert nexus_meta.read_meta(meta).fomod_pending_deps == "Later.esp"
        later = first | {"later.esp"}
        assert find_rerun_mods(root, ["Mod"], later, later) == {"Mod": ("pending", ["Later.esp"])}
        assert find_rerun_mods(root, ["Mod"], set(), set()) == {"Mod": ("active", ["Base.esp"])}


def test_rerun_check_does_not_overwrite_a_reinstall() -> None:
    from Nexus import nexus_meta
    from Utils.fomod import rerun

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        meta = _rerun_fixture(root)
        reinstalled = "[General]\nmodid=1\nfomodPendingDeps=New.esp\n"
        prune = rerun.prune_satisfied_conditions

        def reinstall_meanwhile(*args):
            meta.write_text(reinstalled, encoding="utf-8")
            return prune(*args)

        with patch.object(rerun, "prune_satisfied_conditions", reinstall_meanwhile):
            rerun.find_rerun_mods(root, ["Mod"], {"had.esp"}, {"had.esp"})
        assert meta.read_text(encoding="utf-8") == reinstalled


def test_link_relationships_follow_links_and_groups() -> None:
    from Utils.mods.links import relationships
    from Utils.profiles.state import merge_profile_settings

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        source, linked, group = (root / "profiles" / name for name in ("Source", "Linked", "Group"))
        for profile in (source, linked, group):
            (profile / "mods").mkdir(parents=True)
            merge_profile_settings(profile, {"profile_specific_mods": True,
                                             "is_group": profile is group})
        original = source / "mods" / "Mod"
        original.mkdir()
        (source / "mods" / "Local").mkdir()
        (linked / "mods" / "Alias").symlink_to(original)
        (linked / "mods" / "Broken").symlink_to(root / "gone")
        (group / "mods" / "Mod").symlink_to("../../Source/mods/Mod")
        (group / "mods" / "Alias").symlink_to("../../Linked/mods/Alias")
        game = SimpleNamespace(get_profile_root=lambda: root,
                               get_mod_staging_path=lambda: root / "mods")

        def links(profile, *names):
            return relationships(game, profile, profile / "mods", names)

        found = links(source, "Mod", "Local", "Missing")
        assert set(found) == {"Mod"}
        assert found["Mod"].targets == ("Linked",) and found["Mod"].path == original
        found = links(linked, "Alias", "Broken")
        assert found["Alias"].source == original and found["Alias"].source_profile == "Source"
        assert found["Alias"].available and not found["Broken"].available
        found = links(group, "Mod", "Alias")
        assert found["Mod"].source is None and found["Mod"].targets == ("Linked",)
        assert found["Alias"].source == original


def test_contained_paths_match_the_full_check() -> None:
    import os
    from Utils.mods.install import (
        UnsafeInstallPath, _ContainedPaths, _require_path_within)

    def allowed(check) -> bool:
        try:
            check()
            return True
        except UnsafeInstallPath:
            return False

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        root = base / "root"
        (root / "real").mkdir(parents=True)
        (root / "real/file").touch()
        (base / "root-sibling").mkdir()
        (base / "root-sibling/file").touch()
        for name, target in (("inside", root / "real"), ("outside", base / "root-sibling"),
                             ("file_in", root / "real/file"),
                             ("file_out", base / "root-sibling/file"),
                             ("loop", root / "loop"), ("dangling", base / "gone")):
            os.symlink(target, root / name)
        os.symlink(root, base / "alias")
        relatives = ("", "real", "real/file", "real/new/deep", "inside/file", "outside/file",
                     "file_in", "file_out", "loop", "loop/x", "dangling", "dangling/x", "..",
                     "../root-sibling/file", "real/../../root-sibling", "real/..")
        for top in (root, base / "alias"):
            paths = _ContainedPaths(top)
            for relative in relatives * 2:
                candidate = top / relative
                full = allowed(lambda: _require_path_within(top, candidate, label="x"))
                fast = allowed(lambda: paths.require(candidate, label="x"))
                assert fast == full, (str(candidate), fast, full)
        assert not allowed(lambda: _ContainedPaths(root).require(root / "outside/file", label="x"))
        assert allowed(lambda: _ContainedPaths(root).require(root / "real/file", label="x"))


if __name__ == "__main__":
    test_finish_install_aborts_when_hook_fails()
    print("✓ ordinary hook failure aborts before install commit")
    test_finish_install_continues_when_hook_succeeds()
    print("✓ successful hook continues through install commit")
    test_finish_install_preserves_hook_cancellation()
    print("✓ hook cancellation remains a clean cancellation")
    test_collection_install_aborts_when_hook_fails()
    print("✓ collection hook failure aborts before install commit")
    test_wrap_dir_name_signal_wraps_a_bare_game_tree()
    print("✓ directory-name wrap signal wraps a bare game tree")
    test_wrap_dir_name_signal_leaves_wrapped_mods_alone()
    print("✓ already wrapped mod folders are left alone")
    test_wrap_flat_if_needed_reads_game_dir_signals()
    print("✓ game directory wrap signals reach the install wrap")
    test_fix_flat_staging_folders_accepts_dir_signals()
    print("✓ refresh heal honours directory wrap signals")
    test_rerun_flags_follow_the_load_order()
    print("✓ rerun-FOMOD flags follow the load order")
    test_rerun_check_does_not_overwrite_a_reinstall()
    print("✓ rerun-FOMOD check keeps a reinstalled mod's metadata")
    test_link_relationships_follow_links_and_groups()
    print("✓ mod links are found across profiles and groups")
    test_contained_paths_match_the_full_check()
    print("✓ cached path containment matches the full check")
