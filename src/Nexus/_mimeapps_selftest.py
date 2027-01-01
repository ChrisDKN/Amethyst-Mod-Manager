"""Focused regression tests for mimeapps.list handling.

Run from the source tree with::

    PYTHONPATH=src python3 -m Nexus._mimeapps_selftest -v
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from Nexus.nxm_handler import NxmHandler
from Thunderstore.ror2mm_handler import Ror2mmHandler
from Utils.wabbajack.protocol import WabbajackHandler

_NXM = "x-scheme-handler/nxm=amethystmodmanager-nxm.desktop"
_ROR2MM = "x-scheme-handler/ror2mm=amethystmodmanager-ror2mm.desktop"


class MimeappsPathTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.config = self.home / ".config"
        self.config.mkdir()
        self.legacy = self.home / ".local/share/applications/mimeapps.list"
        self.legacy.parent.mkdir(parents=True)
        env = patch.dict(os.environ, {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.config),
            "XDG_CURRENT_DESKTOP": "XFCE",
        })
        env.start()
        self.addCleanup(env.stop)
        log = patch("Nexus.nxm_handler.nxm_log")
        log.start()
        self.addCleanup(log.stop)

    def test_write_does_not_create_legacy_or_desktop_file(self) -> None:
        for handler in (NxmHandler, Ror2mmHandler):
            with self.subTest(handler=handler.__name__):
                handler._write_mimeapps_association()
                self.assertTrue((self.config / "mimeapps.list").is_file())
                self.assertFalse(self.legacy.exists())
                self.assertFalse((self.config / "xfce-mimeapps.list").exists())

    def test_flatpak_writes_host_config_not_sandbox_config(self) -> None:
        sandbox = self.home / ".var/app/test/config"
        sandbox.mkdir(parents=True)
        real_exists = Path.exists

        def fake_exists(path, *args, **kwargs):
            return (str(path) == "/.flatpak-info"
                    or real_exists(path, *args, **kwargs))

        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(sandbox)}), \
                patch.object(Path, "exists", fake_exists):
            NxmHandler._write_mimeapps_association()
            Ror2mmHandler._write_mimeapps_association()
        content = (self.config / "mimeapps.list").read_text(encoding="utf-8")
        self.assertIn(_NXM, content)
        self.assertIn(_ROR2MM, content)
        self.assertFalse((sandbox / "mimeapps.list").exists())
        self.assertFalse(self.legacy.exists())

    def test_write_updates_existing_legacy_file(self) -> None:
        self.legacy.write_text("[Default Applications]\n", encoding="utf-8")
        NxmHandler._write_mimeapps_association()
        Ror2mmHandler._write_mimeapps_association()
        content = self.legacy.read_text(encoding="utf-8")
        self.assertIn(_NXM, content)
        self.assertIn(_ROR2MM, content)

    def test_bom_file_is_parsed_and_rewritten_without_bom(self) -> None:
        self.legacy.write_text(
            "\ufeff[Added Associations]\n"
            "x-scheme-handler/ckan=ckan-handler.desktop\n",
            encoding="utf-8")
        NxmHandler._write_mimeapps_association()
        Ror2mmHandler._write_mimeapps_association()
        content = self.legacy.read_text(encoding="utf-8")
        self.assertEqual(content, (
            "[Added Associations]\n"
            "x-scheme-handler/ckan=ckan-handler.desktop\n"
            f"{_NXM}\n"
            f"{_ROR2MM}\n"
            "\n"
            "[Default Applications]\n"
            f"{_NXM}\n"
            f"{_ROR2MM}\n"
        ))
        for patcher in (NxmHandler._patch_mimeapps_content,
                        Ror2mmHandler._patch_mimeapps_content):
            self.assertEqual(patcher(content), content)

    def test_remove_handles_bom_file(self) -> None:
        self.legacy.write_text(
            f"\ufeff[Added Associations]\n{_NXM}\n", encoding="utf-8")
        NxmHandler._remove_mimeapps_association()
        self.assertEqual(self.legacy.read_text(encoding="utf-8"),
                         "[Added Associations]\n")


class PatchContentTests(unittest.TestCase):
    def test_key_is_added_before_blank_line_ending_section(self) -> None:
        content = ("[Default Applications]\n"
                   "text/plain=editor.desktop\n"
                   "\n"
                   "[Added Associations]\n"
                   "text/plain=editor.desktop\n")
        expected = ("[Default Applications]\n"
                    "text/plain=editor.desktop\n"
                    "{key}\n"
                    "\n"
                    "[Added Associations]\n"
                    "text/plain=editor.desktop\n"
                    "{key}\n")
        wabbajack = ("x-scheme-handler/wabbajack="
                     "amethystmodmanager-wabbajack.desktop")
        for patcher, key in ((NxmHandler._patch_mimeapps_content, _NXM),
                             (Ror2mmHandler._patch_mimeapps_content, _ROR2MM),
                             (WabbajackHandler._patch_mimeapps_content, wabbajack)):
            with self.subTest(key=key):
                self.assertEqual(patcher(content),
                                 expected.format(key=key))


if __name__ == "__main__":
    unittest.main()
