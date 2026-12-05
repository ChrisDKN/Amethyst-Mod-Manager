"""Shared fixture for the RE Engine PAK selftests: a DD2 handler in a temp dir.

Not a test module itself.  Import it only AFTER the importing selftest has
pointed XDG_CONFIG_HOME at a temporary directory: importing the game handler
and constructing it may create config folders.
"""

from __future__ import annotations

from pathlib import Path

from Games.RE_Engine_Invalidation.dragons_dogma_2 import DragonsDogma2


class DD2TestHandler(DragonsDogma2):
    def __init__(self, root: Path):
        self._root = root
        super().__init__()            # calls load_paths, overridden below
        self._game_path = root / "game"
        self._staging_path = root / "stage"
        self._prefix_path = None
        self._active_profile_dir = root / "profiles" / "default"

    def load_paths(self, *a, **k):
        return False

    def save_paths(self, *a, **k):
        return None

    def get_profile_root(self):
        return self._root

    def get_effective_mod_staging_path(self):
        return self._root / "stage" / "mods"

    def get_effective_filemap_path(self):
        return self._root / "profiles" / "default" / "filemap.txt"

    @property
    def vfs_launch_enabled(self):
        return False
