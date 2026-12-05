"""Self-test for the on-demand file-name list download in RePakMethodView.

Run with::

    cd src && python3 -m wizards_qt._pak_names_download_selftest -v

Safety: no network.  The "download" URLs are ``file://`` URIs of files inside
a temporary directory, and a temporary directory is created BEFORE any project
import and exported as ``XDG_CONFIG_HOME`` so the view cannot reach the real
``~/.config/AmethystModManager`` list path.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

# Both MUST be set before any project import: handler/theme construction reads
# config paths, and Qt must not try to reach a display server.
_CONFIG = tempfile.TemporaryDirectory()
os.environ["XDG_CONFIG_HOME"] = _CONFIG.name
os.environ["QT_QPA_PLATFORM"] = "offscreen"

_SRC_ROOT = Path(__file__).resolve().parents[1]
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from PySide6.QtWidgets import QApplication  # noqa: E402

from Utils.re_engine import pak_names  # noqa: E402
from wizards_qt.re_pak_method_view import RePakMethodView  # noqa: E402

_APP = QApplication.instance() or QApplication([])

# A minimal but valid PAK header so pak_mods.mod_paks always sees the file.
_PAK_BYTES = b"KPKA" + bytes(12)


class FakeGame:
    """The only game attributes RePakMethodView reads."""

    name = "Fake"
    game_id = "fake_game"
    pak_names_list_url = ""

    def __init__(self, staging):
        self._s = staging

    def get_effective_mod_staging_path(self):
        return str(self._s)


class PakNamesDownloadTest(unittest.TestCase):

    def setUp(self):
        # Never read or write the real list file.
        try:
            pak_names.list_path("fake_game").unlink()
        except OSError:
            pass

        staging = Path(tempfile.mkdtemp(prefix="amm-paknames-"))
        self.addCleanup(self._rmtree, staging)
        mod = staging / "M"
        mod.mkdir()
        (mod / "x.pak").write_bytes(_PAK_BYTES)
        self._staging = staging

        tmp = Path(tempfile.mkdtemp(prefix="amm-paknames-src-"))
        self.addCleanup(self._rmtree, tmp)
        self._tmp = tmp

    @staticmethod
    def _rmtree(path: Path):
        import shutil
        shutil.rmtree(path, ignore_errors=True)

    def _view(self, url: str) -> RePakMethodView:
        FakeGame.pak_names_list_url = url
        return RePakMethodView(FakeGame(self._staging))

    # ---- tests ------------------------------------------------------------
    def test_no_button_without_url(self):
        view = self._view("")
        self.assertIsNone(view._dl_btn)
        self.assertEqual(view._dl_url, "")

    def test_button_label(self):
        view = self._view("https://example.invalid/fake_game.list")
        self.assertIsNotNone(view._dl_btn)
        self.assertFalse(pak_names.list_path("fake_game").exists())
        self.assertEqual(view._dl_btn.text(), "Download file names")
        self.assertIn("example.invalid", view._dl_btn.toolTip())

    def test_button_without_pak_mods(self):
        # No installed mod has PAK files: the download is still offered.
        (self._staging / "M" / "x.pak").unlink()
        view = self._view("https://example.invalid/fake_game.list")
        self.assertIsNotNone(view._dl_btn)
        self.assertEqual(view._dl_btn.text(), "Download file names")
        view._dl_finish("done")
        self.assertIn("done", view._log_text.toPlainText())

    def test_worker_downloads(self):
        src = self._tmp / "fake_game.list"
        src.write_text("natives/STM/a.tex.1\nnatives/STM/b.tex.1\n",
                       encoding="utf-8")
        view = self._view(src.as_uri())

        msg = view._download_worker()
        self.assertTrue(msg.startswith("Downloaded 2 file names"), msg)
        self.assertNotIn("Restart", msg)
        dest = pak_names.list_path("fake_game")
        self.assertTrue(dest.is_file())
        self.assertEqual(dest.read_text(encoding="utf-8"),
                         "natives/STM/a.tex.1\nnatives/STM/b.tex.1\n")

        view._dl_finish(msg)
        self.assertFalse(view._dl_running)
        self.assertEqual(view._dl_btn.text(), "Update file names")
        self.assertTrue(view._dl_btn.isEnabled())

    def test_worker_failure(self):
        view = self._view((self._tmp / "missing.list").as_uri())

        msg = view._download_worker()
        self.assertTrue(msg.startswith("Download failed"), msg)
        self.assertFalse(pak_names.list_path("fake_game").exists())


if __name__ == "__main__":
    unittest.main()
