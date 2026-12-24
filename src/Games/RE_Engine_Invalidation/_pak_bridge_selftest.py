"""Selftest for Utils.re_engine.pak_bridge cleanup of DD2 Pak Bridge output.

Run from the source tree with::

    cd src && python3 -m Games.RE_Engine_Invalidation._pak_bridge_selftest -v

Safety: never touches the real game library or ~/.config/AmethystModManager.
A temporary directory is created BEFORE any project import and exported as
XDG_CONFIG_HOME so handler construction cannot reach real config paths.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

# Handlers create their config dirs on import and construction; keep them out
# of ~/.config. This MUST run before any project import.
_CONFIG = tempfile.TemporaryDirectory()
os.environ["XDG_CONFIG_HOME"] = _CONFIG.name

_SRC_ROOT = Path(__file__).resolve().parents[2]
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from Utils.re_engine import pak_bridge  # noqa: E402


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


class PakBridgeCleanupTest(unittest.TestCase):

    @staticmethod
    def link(src: Path, dst: Path) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.link(src, dst)

    def setUp(self) -> None:
        _tmp = tempfile.TemporaryDirectory()
        self.addCleanup(_tmp.cleanup)
        self.T = Path(_tmp.name)
        self.G = self.T / "game"
        self.S = self.T / "stage"

        # Deployed mod file (hardlink to staging): must survive.
        _write(self.S / "dll", b"dll")
        self.link(self.S / "dll",
                  self.G / "reframework" / "plugins" / "DD2PakBridge.dll")

        # Plugin runtime files under reframework/plugins.
        _write(self.G / "reframework" / "plugins" / "DD2PakBridge.log", b"log")
        _write(self.G / "reframework" / "plugins" / "DD2PakBridge.inventory",
               b"inv")
        _write(self.G / "reframework" / "plugins" / "DD2PakBridge.manifest",
              b"natives/STM/AppSystem/x.user.3\tm1\tm2\n"
              b"natives/STM/PakBridge/Prefab/a.pfb.user.3\t\t\n"
              b"../evil.txt\t\t\n"
              b"\n")

        # Manifest-listed generated file.
        _write(self.G / "natives" / "STM" / "AppSystem" / "x.user.3", b"gen")
        # Deployed mod file under natives (hardlink): must survive.
        _write(self.S / "linked", b"mod")
        self.link(self.S / "linked",
                  self.G / "natives" / "STM" / "AppSystem" / "linked.user.3")

        # Generated prefabs (a.pfb is also listed in the manifest).
        _write(self.G / "natives" / "STM" / "PakBridge" / "Prefab"
               / "a.pfb.user.3", b"p")
        _write(self.G / "natives" / "STM" / "PakBridge" / "Prefab"
               / "b.pfb.user.3", b"p")

        # Repaired file: the backup is our deployed hardlink, X is the
        # plugin's repaired copy.
        _write(self.S / "mme.lua", b"original")
        self.link(self.S / "mme.lua",
                  self.G / "reframework" / "autorun"
                  / "MeshModEnabler.lua.pakbridge-original")
        _write(self.G / "reframework" / "autorun" / "MeshModEnabler.lua",
               b"repaired")

        # Runtime-rebuilt loose textures pak plus a deployed mod pak.
        _write(self.G / "pak_mods"
               / "zz-DD2PakBridge-loose-textures.pak", b"big")
        _write(self.S / "a.pak", b"pak")
        self.link(self.S / "a.pak", self.G / "pak_mods" / "x0000-a.pak")

        # Outside the game root: the manifest's "../evil.txt" must not touch it.
        _write(self.T / "evil.txt", b"keep")

    def test_cleanup(self) -> None:
        n = pak_bridge.cleanup_runtime(self.G)
        self.assertEqual(n, 9)

        # Deployed mod files survive.
        self.assertTrue((self.G / "reframework" / "plugins"
                         / "DD2PakBridge.dll").exists())
        self.assertTrue((self.G / "natives" / "STM" / "AppSystem"
                         / "linked.user.3").exists())
        self.assertTrue((self.G / "pak_mods" / "x0000-a.pak").exists())
        self.assertEqual((self.T / "evil.txt").read_bytes(), b"keep")

        # Generated output is gone.
        self.assertFalse((self.G / "natives" / "STM" / "PakBridge").exists())
        self.assertFalse((self.G / "natives" / "STM" / "AppSystem"
                         / "x.user.3").exists())

        # The repaired file was replaced by the restored backup hardlink.
        mme = self.G / "reframework" / "autorun" / "MeshModEnabler.lua"
        self.assertEqual(mme.read_bytes(), b"original")
        self.assertEqual(mme.stat().st_ino, (self.S / "mme.lua").stat().st_ino)
        self.assertFalse(list(self.G.rglob("*.pakbridge-original")))

        # Runtime plugin files are gone.
        self.assertFalse((self.G / "pak_mods"
                          / "zz-DD2PakBridge-loose-textures.pak").exists())
        plugins = self.G / "reframework" / "plugins"
        for name in ("DD2PakBridge.log", "DD2PakBridge.inventory",
                     "DD2PakBridge.manifest"):
            self.assertFalse((plugins / name).exists())

    def test_idempotent(self) -> None:
        first = pak_bridge.cleanup_runtime(self.G)
        second = pak_bridge.cleanup_runtime(self.G)
        self.assertEqual(first, 9)
        self.assertEqual(second, 0)

    def test_noop_without_plugin(self) -> None:
        empty_game = self.T / "empty_game"
        empty_game.mkdir()
        self.assertEqual(pak_bridge.cleanup_runtime(empty_game), 0)


if __name__ == "__main__":
    unittest.main()