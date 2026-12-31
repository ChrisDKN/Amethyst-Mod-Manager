"""Focused regression tests for collection binary patch application.

Run from the repository root with::

    PYTHONPATH=src python3 -m Utils.collections._selftest -v
"""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from Utils.collections import patches


def _patch_patcher_deps(stack: ExitStack, fake_bsdiff4: object) -> None:
    stack.enter_context(mock.patch.object(patches, "bsdiff4", fake_bsdiff4))
    stack.enter_context(mock.patch.object(patches, "_BSDIFF_AVAILABLE", True))
    if not hasattr(os, "pathconf"):
        stack.enter_context(mock.patch("Utils.atomic_write.filename_limit", return_value=255))


class CollectionPatchCrcTests(unittest.TestCase):
    def test_crc_matches_zero_byte_representations(self) -> None:
        empty_crc = patches._crc32_hex(b"")
        self.assertEqual(empty_crc, "00000000")
        for expected in ("", "0", "00000000", 0):
            with self.subTest(expected=expected):
                self.assertTrue(patches._crc_matches(b"", empty_crc, expected))

        self.assertFalse(patches._crc_matches(b"", empty_crc, "DEADBEEF"))
        self.assertFalse(patches._crc_matches(b"", empty_crc, None))

    def test_crc_matches_rejects_empty_expected_on_non_empty_file(self) -> None:
        non_empty = b"hello"
        actual_crc = patches._crc32_hex(non_empty)
        self.assertFalse(patches._crc_matches(non_empty, actual_crc, ""))
        self.assertFalse(patches._crc_matches(non_empty, actual_crc, "0"))
        self.assertFalse(patches._crc_matches(non_empty, actual_crc, None))
        self.assertFalse(patches._crc_matches(non_empty, actual_crc, "not-hex"))

    def test_crc_matches_unpadded_hex(self) -> None:
        self.assertTrue(patches._crc_matches(b"x", "00A1B2C3", "a1b2c3"))
        self.assertFalse(patches._crc_matches(b"x", "00A1B2C3", "a1b2c4"))

    def test_apply_collection_patches_allows_zero_byte_empty_and_zero_crc(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive_root = root / "archive"
            staging_path = root / "staging"
            mod_name = "Complex Sorter"
            patch_dir = archive_root / "patches" / mod_name / "Rules (Mods)"
            patch_dir.mkdir(parents=True)
            mod_dir = staging_path / mod_name
            rules_dir = mod_dir / "Rules (Mods)"
            rules_dir.mkdir(parents=True)

            target_a = rules_dir / "GhostWire Masks.ini"
            target_b = rules_dir / "Sten.ini"
            target_a.write_bytes(b"")
            target_b.write_bytes(b"")
            (patch_dir / "GhostWire Masks.ini.diff").write_bytes(b"diff-a")
            (patch_dir / "Sten.ini.diff").write_bytes(b"diff-b")

            schema = {
                "mods": [
                    {
                        "name": mod_name,
                        "patches": {
                            "Rules (Mods)\\GhostWire Masks.ini": "",
                            "Rules (Mods)\\Sten.ini": "0",
                        },
                    }
                ]
            }
            fake_bsdiff4 = SimpleNamespace(
                patch=lambda src, diff: src + b"patched:" + diff
            )
            with ExitStack() as stack:
                _patch_patcher_deps(stack, fake_bsdiff4)
                result = patches.apply_collection_patches(
                    archive_root=archive_root,
                    collection_schema=schema,
                    staging_path=staging_path,
                    mod_folder_for=lambda _entry: mod_name,
                )
                reapplied = patches.apply_collection_patches(
                    archive_root=archive_root,
                    collection_schema=schema,
                    staging_path=staging_path,
                    mod_folder_for=lambda _entry: mod_name,
                )

            self.assertEqual(result.applied, 2)
            self.assertEqual(result.crc_mismatch, 0)
            self.assertEqual(result.failed, 0)
            self.assertEqual(target_a.read_bytes(), b"patched:diff-a")
            self.assertEqual(target_b.read_bytes(), b"patched:diff-b")
            self.assertEqual(reapplied.already_applied, 2)
            self.assertEqual(reapplied.applied, 0)

    def test_apply_collection_patches_rejects_empty_crc_for_non_empty_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive_root = root / "archive"
            staging_path = root / "staging"
            mod_name = "Complex Sorter"
            patch_dir = archive_root / "patches" / mod_name
            patch_dir.mkdir(parents=True)
            mod_dir = staging_path / mod_name
            mod_dir.mkdir(parents=True)

            target = mod_dir / "NonEmpty.ini"
            target.write_bytes(b"existing-content")
            (patch_dir / "NonEmpty.ini.diff").write_bytes(b"diff")

            schema = {
                "mods": [
                    {
                        "name": mod_name,
                        "patches": {"NonEmpty.ini": ""},
                    }
                ]
            }
            logs: list[str] = []
            fake_bsdiff4 = SimpleNamespace(patch=lambda _src, _diff: b"replaced")
            with ExitStack() as stack:
                _patch_patcher_deps(stack, fake_bsdiff4)
                result = patches.apply_collection_patches(
                    archive_root=archive_root,
                    collection_schema=schema,
                    staging_path=staging_path,
                    mod_folder_for=lambda _entry: mod_name,
                    log_fn=logs.append,
                )

            self.assertEqual(result.applied, 0)
            self.assertEqual(result.crc_mismatch, 1)
            self.assertEqual(target.read_bytes(), b"existing-content")
            self.assertTrue(any("CRC mismatch" in line for line in logs))


class CollectionArchiveDownloadTests(unittest.TestCase):
    """The cached archive is complete or absent, and is fetched once at a time."""

    def setUp(self) -> None:
        import py7zr
        import requests
        from Nexus.nexus_api import NexusAPI
        from Utils.collections import manifest

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cached = self.root / "slug_rev1.7z"
        source = self.root / "source.7z"
        with py7zr.SevenZipFile(source, "w") as arc:
            arc.writestr(os.urandom(300_000), "blob.bin")
            arc.writestr('{"info": {"name": "x"}, "mods": [{"name": "m"}]}', "collection.json")
        self.data = source.read_bytes()
        source.unlink()
        self.mirrors = ["good"]
        self.downloads: list[str] = []
        self.started = threading.Event()
        self.release = threading.Event()
        self.release.set()

        def get(url, **_kwargs):
            if url.startswith("https://api.nexusmods.com"):
                links = [{"URI": mirror} for mirror in self.mirrors]
                return SimpleNamespace(
                    raise_for_status=lambda: None,
                    json=lambda: {"download_links": links})
            self.downloads.append(url)
            return self._response(url)

        self.api = NexusAPI.__new__(NexusAPI)
        self.api._session = SimpleNamespace(verify=True, headers={})
        self.api._refresh_oauth_if_needed = lambda: None
        self.manifest = manifest
        for patcher in (
            mock.patch.object(requests, "get", get),
            mock.patch.object(manifest, "get_download_cache_dir_for_game",
                              return_value=self.root),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _response(self, url):
        half = len(self.data) // 2

        def chunks(chunk_size):
            yield self.data[:half]
            self.started.set()
            self.release.wait(10)
            if url != "short":
                yield self.data[half:]

        response = mock.MagicMock(
            iter_content=chunks, headers={"Content-Length": str(len(self.data))})
        response.__enter__.return_value = response
        response.__exit__.return_value = False
        return response

    def _load(self):
        return self.manifest.load_collection_manifest(self.api, "g", "slug", 1, "/link")

    def _files(self):
        return sorted(p.name for p in self.root.iterdir())

    def test_dropped_download_leaves_nothing_behind(self) -> None:
        self.mirrors = ["short"]
        self.assertEqual(self._load(), {})
        self.assertEqual(self._files(), [])

    def test_dropped_download_uses_the_next_mirror(self) -> None:
        self.mirrors = ["short", "good"]
        self.assertTrue(self._load())
        self.assertEqual(self.cached.read_bytes(), self.data)
        self.assertEqual(self._files(), [self.cached.name])

    def test_truncated_cached_archive_is_replaced(self) -> None:
        self.cached.write_bytes(self.data[:1000])
        self.assertTrue(self._load())
        self.assertEqual(self.cached.read_bytes(), self.data)

    def test_reopening_mid_download_waits_for_it(self) -> None:
        self.release.clear()
        results: list[dict] = []
        threads = [threading.Thread(target=lambda: results.append(self._load()))
                   for _ in range(2)]
        threads[0].start()
        self.assertTrue(self.started.wait(10))
        self.assertFalse(self.cached.exists())
        threads[1].start()
        threads[1].join(0.2)
        self.release.set()
        for thread in threads:
            thread.join(10)
        self.assertEqual([bool(r) for r in results], [True, True])
        self.assertEqual(self.downloads, ["good"])


class InstallSchedulerTests(unittest.TestCase):
    """Shared collection/Wabbajack install pipeline and worker controller."""

    def _resources(self, costs=None):
        from Utils.downloads.install import AdjustableWorkerLimit
        from Utils.downloads.resources import InstallResources

        limit = AdjustableWorkerLimit()
        limit.set_limit(8)
        with mock.patch("Utils.downloads.resources._storage", return_value=("disk", False)), \
                mock.patch("os.cpu_count", return_value=8), \
                mock.patch("os.process_cpu_count", return_value=8, create=True):
            resources = InstallResources(limit, "/", "/", lambda: (0, False), 0, costs or {})
        self.addCleanup(resources.close)
        return resources

    def test_cached_archives_do_not_use_the_ready_budget(self) -> None:
        from Utils.downloads.install import InstallControl, consume_pipeline

        cached = [SimpleNamespace(name=f"c{i}", size=300, cached=True) for i in range(4)]
        missing = [SimpleNamespace(name="d", size=100, cached=False)]
        together = threading.Barrier(4, timeout=5)
        queued = []

        def install(item, _result):
            if item.cached:
                together.wait()

        errors = consume_pipeline(
            cached + missing, lambda item: item, install, InstallControl(),
            download_workers=8, install_workers=8, defer_large=False,
            ready_budget_bytes=100, on_queue_changed=lambda size, _waiting: queued.append(size),
            ready_cost=lambda item: 0 if item.cached else item.size)
        self.assertEqual(errors, [])
        self.assertEqual((max(queued), queued[-1]), (100, 0))

    def test_ready_budget_still_limits_downloads(self) -> None:
        from Utils.downloads.install import InstallControl, consume_pipeline

        items = [SimpleNamespace(name=f"d{i}", size=60) for i in range(6)]
        queued = []
        errors = consume_pipeline(
            items, lambda item: item, lambda *_: None, InstallControl(),
            download_workers=6, install_workers=6, defer_large=False,
            ready_budget_bytes=100, on_queue_changed=lambda size, _waiting: queued.append(size))
        self.assertEqual(errors, [])
        self.assertEqual((max(queued), queued[-1]), (60, 0))

    def test_controller_starts_with_several_workers(self) -> None:
        self.assertEqual(self._resources().limit, 3)

    def test_staging_counts_as_install_work(self) -> None:
        from Utils.downloads.resources import EXTRACTION_SHARE

        resources = self._resources({1: 1000})
        resources.progress(1, 10, 10, end=EXTRACTION_SHARE)
        self.assertEqual(resources._completed_work, 500)
        seen = []
        with resources.work(1, None):
            resources.map_files(seen.append, range(1000))
        self.assertEqual(sorted(seen), list(range(1000)))
        self.assertAlmostEqual(resources._completed_work, 1000)

    def test_file_batches_stop_on_errors_and_cancel(self) -> None:
        resources = self._resources()

        def broken(item):
            raise OSError("disk full")

        with self.assertRaisesRegex(OSError, "disk full"):
            resources.map_files(broken, range(1000))
        stop, seen = threading.Event(), []

        def cancelling(item):
            seen.append(item)
            stop.set()

        with self.assertRaises(InterruptedError):
            resources.map_files(cancelling, range(10000), stop)
        self.assertLess(len(seen), 10)


class CollectionLoadOrderTests(unittest.TestCase):
    MODS = [{"name": name, "source": {"fileId": fid, "logicalFilename": name}}
            for fid, name in ((1, "First"), (2, "Second"), (3, "Third"))]
    RULES = [{"type": "after", "source": {"logicalFileName": "First"},
              "reference": {"logicalFileName": "Third"}}]

    def test_plain_name_load_order_uses_the_mod_rules(self) -> None:
        from Utils.collections.install_manifest import CollectionManifestIndex

        schema = {"mods": self.MODS, "modRules": self.RULES}
        expected = CollectionManifestIndex(schema).priorities
        self.assertLess(expected[1], expected[3])
        for load_order in (["First", "Third"], [None, 7], "First", None):
            with self.subTest(load_order=load_order):
                index = CollectionManifestIndex({**schema, "loadOrder": load_order})
                self.assertEqual(index.priorities, expected)

    def test_file_id_load_order_is_kept(self) -> None:
        from Utils.collections.reset import _resolve_collection_priorities

        order = [{"fileId": 2}, "stray", {"fileId": 1}, {"fileId": 3}]
        self.assertEqual(
            _resolve_collection_priorities({"mods": self.MODS, "loadOrder": order}),
            {3: 0, 1: 1, 2: 2})


if __name__ == "__main__":
    unittest.main()
