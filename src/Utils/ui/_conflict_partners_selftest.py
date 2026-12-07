"""Self-test for MO2-style conflict partner lookup (Utils.ui.conflicts).

Run from the source tree with::

    cd src && python3 -m Utils.ui._conflict_partners_selftest -v

Safety: never touches the real config. A temporary directory is created
BEFORE any project import and exported as XDG_CONFIG_HOME so handler
construction cannot reach real config paths.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

# Config dirs are created on import; keep them out of ~/.config. This MUST
# run before any project import.
_CONFIG = tempfile.TemporaryDirectory()
os.environ["XDG_CONFIG_HOME"] = _CONFIG.name

_SRC_ROOT = Path(__file__).resolve().parents[2]
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from Utils.filegraph.constants import FLAG_CONFLICT_IGNORED  # noqa: E402
from Utils.ui.conflicts import (  # noqa: E402
    _compute_snapshot_conflicts,
    all_conflict_partners,
)


def f(key, ns="normal", kind="loose", flags=0, deployable=True):
    return SimpleNamespace(
        namespace=ns,
        target="game",
        destination_key=key,
        provider_kind=kind,
        flags=flags,
        deployable=deployable,
    )


class Snap:
    def __init__(self, stacks, files, loose_beats_archive=False):
        # stacks: dict[(key, ns)] -> list of mod names, lowest priority first
        self.stacks = stacks
        # files: dict[mod] -> list of file objects
        self.files = files
        self.loose_beats_archive = loose_beats_archive

    def mod_files(self, mod):
        return tuple(
            file for file in self.files.get(mod, [])
            if file.provider_kind != "archive_member"
        )

    def archive_files(self, mod):
        return tuple(
            file for file in self.files.get(mod, [])
            if file.provider_kind == "archive_member"
        )

    def providers(self, target, key, namespace="normal"):
        return tuple(
            SimpleNamespace(mod_name=name)
            for name in self.stacks.get((key, namespace), [])
        )


class Snap2:
    """Minimal snapshot for _compute_snapshot_conflicts.

    stacks: dict[(key, ns)] -> list of mod names, lowest priority first.
    File objects are synthesised from the stacks; there is no file list.
    """

    def __init__(self, stacks, loose_beats_archive=False, raw_members=None):
        self.stacks = stacks
        self.loose_beats_archive = loose_beats_archive
        # Optional {destination_key: raw member name}: files for those keys
        # report the raw archive member in legacy_rel/destination while
        # destination_key keeps the resolved name (RE Engine PAK members).
        self.raw_members = dict(raw_members or {})

    def conflict_state(self):
        return SimpleNamespace(edges=())

    def providers(self, target, key, namespace="normal"):
        return tuple(
            SimpleNamespace(
                mod_name=name,
                candidate_id=f"{name}:{key!r}:{namespace}",
            )
            for name in self.stacks.get((key, namespace), [])
        )

    def mod_files(self, mod):
        return self._files_for(mod, archive=False)

    def archive_files(self, mod):
        return self._files_for(mod, archive=True)

    def _files_for(self, mod, *, archive):
        files = []
        for (key, ns), names in self.stacks.items():
            if (ns == "archive") != archive or mod not in names:
                continue
            path = key.decode()
            raw = self.raw_members.get(key)
            files.append(SimpleNamespace(
                legacy_rel=path if raw is None else raw,
                source="mods/" + mod + "/" + path,
                destination=path if raw is None else raw,
                namespace=ns,
                target="game",
                destination_key=key,
                provider_kind=("archive_member" if ns == "archive"
                               else "loose"),
                flags=0,
                deployable=True,
                candidate_id=f"{mod}:{key!r}:{ns}",
                conflict_status=0,
            ))
        return tuple(files)


EMPTY = frozenset()


class ConflictPartnersTest(unittest.TestCase):
    def test_three_way_loose(self):
        s = Snap(
            {(b"k1", "normal"): ["C", "B", "A"]},
            {"A": [f(b"k1")], "B": [f(b"k1")], "C": [f(b"k1")]},
        )
        p_a = all_conflict_partners(s, "A")
        self.assertEqual(p_a.loose_beats, {"B", "C"})
        self.assertEqual(p_a.loose_beaten_by, EMPTY)
        self.assertEqual(p_a.archive_beats, EMPTY)
        self.assertEqual(p_a.archive_beaten_by, EMPTY)

        p_b = all_conflict_partners(s, "B")
        self.assertEqual(p_b.loose_beats, {"C"})
        self.assertEqual(p_b.loose_beaten_by, {"A"})
        self.assertEqual(p_b.archive_beats, EMPTY)
        self.assertEqual(p_b.archive_beaten_by, EMPTY)

        p_c = all_conflict_partners(s, "C")
        self.assertEqual(p_c.loose_beats, EMPTY)
        self.assertEqual(p_c.loose_beaten_by, {"A", "B"})
        self.assertEqual(p_c.archive_beats, EMPTY)
        self.assertEqual(p_c.archive_beaten_by, EMPTY)

    def test_archive_stack(self):
        s = Snap(
            {(b"k2", "archive"): ["C", "B", "A"]},
            {
                "A": [f(b"k2", "archive", "archive_member")],
                "B": [f(b"k2", "archive", "archive_member")],
                "C": [f(b"k2", "archive", "archive_member")],
            },
        )
        p_b = all_conflict_partners(s, "B")
        self.assertEqual(p_b.archive_beats, {"C"})
        self.assertEqual(p_b.archive_beaten_by, {"A"})
        self.assertEqual(p_b.loose_beats, EMPTY)
        self.assertEqual(p_b.loose_beaten_by, EMPTY)

    def test_ignored_and_disabled(self):
        s = Snap(
            {(b"k3", "normal"): ["B", "D"], (b"k4", "normal"): ["B", "E"]},
            {
                "B": [
                    f(b"k3", flags=FLAG_CONFLICT_IGNORED),
                    f(b"k4", deployable=False),
                ],
            },
        )
        p = all_conflict_partners(s, "B")
        self.assertEqual(p.loose_beats, EMPTY)
        self.assertEqual(p.loose_beaten_by, EMPTY)
        self.assertEqual(p.archive_beats, EMPTY)
        self.assertEqual(p.archive_beaten_by, EMPTY)

    def test_root_beats_normal(self):
        s = Snap(
            {(b"k5", "normal"): ["B"], (b"k5", "root"): ["R"]},
            {"B": [f(b"k5")], "R": [f(b"k5", "root")]},
        )
        p_b = all_conflict_partners(s, "B")
        self.assertEqual(p_b.loose_beaten_by, {"R"})
        p_r = all_conflict_partners(s, "R")
        self.assertEqual(p_r.loose_beats, {"B"})

    def test_loose_beats_archive_flag(self):
        stacks = {(b"k6", "archive"): ["F"], (b"k6", "normal"): ["G"]}
        files = {
            "F": [f(b"k6", "archive", "archive_member")],
            "G": [f(b"k6")],
        }
        s_off = Snap(stacks, files, loose_beats_archive=False)
        p_f = all_conflict_partners(s_off, "F")
        self.assertEqual(p_f.loose_beats, EMPTY)
        self.assertEqual(p_f.loose_beaten_by, EMPTY)
        self.assertEqual(p_f.archive_beats, EMPTY)
        self.assertEqual(p_f.archive_beaten_by, EMPTY)
        p_g = all_conflict_partners(s_off, "G")
        self.assertEqual(p_g.loose_beats, EMPTY)
        self.assertEqual(p_g.loose_beaten_by, EMPTY)
        self.assertEqual(p_g.archive_beats, EMPTY)
        self.assertEqual(p_g.archive_beaten_by, EMPTY)

        s_on = Snap(stacks, files, loose_beats_archive=True)
        p_f = all_conflict_partners(s_on, "F")
        self.assertEqual(p_f.archive_beaten_by, {"G"})
        p_g = all_conflict_partners(s_on, "G")
        self.assertEqual(p_g.archive_beats, {"F"})

    def test_mod_without_files(self):
        s = Snap({}, {})
        p = all_conflict_partners(s, "Z")
        self.assertEqual(p.loose_beats, EMPTY)
        self.assertEqual(p.loose_beaten_by, EMPTY)
        self.assertEqual(p.archive_beats, EMPTY)
        self.assertEqual(p.archive_beaten_by, EMPTY)


class ShowConflictsTests(unittest.TestCase):
    """_compute_snapshot_conflicts lists every mod a file beats (MO2)."""

    def test_winner_lists_all_losers(self):
        snap = Snap2({(b"a.txt", "normal"): ["C", "B", "A"]})
        expected = {
            "A": [("a.txt", "B, C")],
            "B": [("a.txt", "C")],
            "C": [],
        }
        lose_expected = {
            "A": [],
            "B": [("a.txt", "A")],
            "C": [("a.txt", "A")],
        }
        for mod in ("A", "B", "C"):
            win, lose, _none, _archive_only = _compute_snapshot_conflicts(
                mod, snap)
            self.assertEqual(win, expected[mod], mod)
            self.assertEqual(lose, lose_expected[mod], mod)

    def test_repeated_provider_uses_highest_position(self):
        # Stack A < B < A (lowest first): A's own position is its highest
        # occurrence, so A beats B and B never beats A (MO2).
        snap = Snap2({(b"a.txt", "normal"): ["A", "B", "A"]})
        win, lose, _none, _archive_only = _compute_snapshot_conflicts("A", snap)
        self.assertEqual(win, [("a.txt", "B")])
        self.assertEqual(lose, [])
        win, lose, _none, _archive_only = _compute_snapshot_conflicts("B", snap)
        self.assertEqual(win, [])
        self.assertEqual(lose, [("a.txt", "A")])
        s = Snap({(b"k1", "normal"): ["A", "B", "A"]},
                 {"A": [f(b"k1")], "B": [f(b"k1")]})
        b = all_conflict_partners(s, "B")
        self.assertEqual(b.loose_beats, EMPTY)
        self.assertEqual(b.loose_beaten_by, {"A"})
        a = all_conflict_partners(s, "A")
        self.assertEqual(a.loose_beats, {"B"})
        self.assertEqual(a.loose_beaten_by, EMPTY)

    def test_two_providers_unchanged(self):
        snap = Snap2({(b"b.txt", "normal"): ["Y", "X"]})
        win, _lose, _none, _archive_only = _compute_snapshot_conflicts("X", snap)
        self.assertEqual(win, [("b.txt", "Y")])
        _win, lose, _none, _archive_only = _compute_snapshot_conflicts("Y", snap)
        self.assertEqual(lose, [("b.txt", "X")])

    def test_archive_rows(self):
        snap = Snap2({(b"t.tex", "archive"): ["C", "B", "A"]})
        win, lose, _none, _archive_only = _compute_snapshot_conflicts("A", snap)
        rows = [row for row in win
                if row[1] == "B, C" and row[0].endswith("t.tex")]
        self.assertEqual(len(rows), 1)
        self.assertEqual(lose, [])

    def test_pak_member_shows_resolved_name(self):
        """RE Engine PAK members show the resolved pak:<real path> name in
        the conflict list, not the raw hash member."""
        snap = Snap2(
            {(b"pak:natives/stm/t.tex", "archive"): ["B", "A"]},
            raw_members={b"pak:natives/stm/t.tex": "pak:0123456789abcdef"},
        )
        win, lose, none, archive_only = _compute_snapshot_conflicts(
            "A", snap)
        self.assertEqual(len(win), 1)
        display = win[0][0]
        self.assertTrue(display.endswith("pak:natives/stm/t.tex"), display)
        self.assertNotIn("0123456789abcdef", display)


if __name__ == "__main__":
    unittest.main()
