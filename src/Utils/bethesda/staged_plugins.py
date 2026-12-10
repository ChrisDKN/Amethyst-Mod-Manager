from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from Games.base_game import BaseGame


_PLUGIN_EXTS = (".esp", ".esm", ".esl")


def staged_plugins(game: "BaseGame") -> list[tuple[str, Path]]:
    staging = Path(game.get_effective_mod_staging_path())
    found: list[tuple[str, Path]] = []
    try:
        mod_dirs = sorted(
            (entry for entry in staging.iterdir()
             if entry.is_dir()
             and not entry.name.startswith(".")
             and not entry.name.casefold().endswith("_separator")),
            key=lambda path: path.name.casefold(),
        )
    except OSError:
        return found

    for mod_dir in mod_dirs:
        try:
            for dirpath, dirnames, filenames in os.walk(mod_dir):
                dirnames[:] = [name for name in dirnames
                               if not name.startswith(".")]
                for filename in filenames:
                    if filename.casefold().endswith(_PLUGIN_EXTS):
                        found.append((mod_dir.name, Path(dirpath) / filename))
        except OSError:
            continue
    found.sort(key=lambda item: (
        item[1].name.casefold(), item[0].casefold(), str(item[1]).casefold()))
    return found
