"""Selftest for the MO2-style conflict partner merge in the mod list view.

Run from the source tree with::

    cd src && python3 -m gui_qt.modlist._partners_selftest -v

Safety: never touches the real config or shows a window. A temporary
directory is created BEFORE any project import and exported as
XDG_CONFIG_HOME, and Qt runs on the offscreen platform.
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
os.environ["QT_QPA_PLATFORM"] = "offscreen"

_SRC_ROOT = Path(__file__).resolve().parents[2]
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from gui_qt.modlist.view import ModListView, merge_partners  # noqa: E402
from Utils.ui.conflicts import ConflictPartners  # noqa: E402


class MergePartnersTests(unittest.TestCase):
    def test_exact_adds_non_adjacent(self):
        """Chain A > B > C: the map only links neighbours, but the exact
        partners must add the non-adjacent pair for A."""
        maps = ({"A": {"B"}}, {"B": {"A"}, "C": {"B"}}, {}, {})
        exact = {
            "A": ConflictPartners(
                frozenset({"B", "C"}), frozenset(), frozenset(), frozenset())
        }
        higher, lower, bsa_higher, bsa_lower = merge_partners(
            {"A"}, maps, exact.get)
        self.assertEqual(higher, {"B", "C"})
        self.assertEqual(lower, set())
        self.assertEqual(bsa_higher, set())
        self.assertEqual(bsa_lower, set())

    def test_fallback_without_exact(self):
        """No snapshot (exact_for returns None): only the chain-edge maps
        contribute, so C reports B and nothing else."""
        maps = ({"A": {"B"}}, {"B": {"A"}, "C": {"B"}}, {}, {})
        higher, lower, bsa_higher, bsa_lower = merge_partners(
            {"C"}, maps, lambda n: None)
        self.assertEqual(higher, set())
        self.assertEqual(lower, {"B"})
        self.assertEqual(bsa_higher, set())
        self.assertEqual(bsa_lower, set())

    def test_archive_sets(self):
        """Archive-only exact partners land in the bsa_* results too."""
        maps = ({}, {}, {}, {})
        exact = {
            "X": ConflictPartners(
                frozenset(), frozenset(), frozenset({"Y"}), frozenset({"Z"}))
        }
        higher, lower, bsa_higher, bsa_lower = merge_partners(
            {"X"}, maps, exact.get)
        self.assertEqual(higher, {"Y"})
        self.assertEqual(lower, {"Z"})
        self.assertEqual(bsa_higher, {"Y"})
        self.assertEqual(bsa_lower, {"Z"})

    def test_view_methods_exist(self):
        self.assertTrue(hasattr(ModListView, "set_conflict_snapshot"))
        self.assertTrue(hasattr(ModListView, "_exact_partners"))


if __name__ == "__main__":
    unittest.main()
