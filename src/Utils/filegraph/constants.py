"""Filegraph status codes and synthetic provider names.

Kept separate from the retired text resolver so UI and install code cannot
accidentally pull legacy map/index machinery into production imports.
"""

CONFLICT_NONE = 0
CONFLICT_WINS = 1
CONFLICT_LOSES = 2
CONFLICT_PARTIAL = 3
CONFLICT_FULL = 4
FLAG_CONFLICT_IGNORED = 1 << 10
FLAG_INTERNAL_RESOURCE_CONFLICT = 1 << 11
FLAG_RESOURCE_SCAN_FAILED = 1 << 12
ARCHIVE_CONFLICT_INTERNAL = 4

OVERWRITE_NAME = "[Overwrite]"
ROOT_FOLDER_NAME = "[Root_Folder]"

__all__ = [
    "CONFLICT_NONE", "CONFLICT_WINS", "CONFLICT_LOSES",
    "CONFLICT_PARTIAL", "CONFLICT_FULL", "OVERWRITE_NAME",
    "ROOT_FOLDER_NAME",
    "FLAG_CONFLICT_IGNORED", "FLAG_INTERNAL_RESOURCE_CONFLICT",
    "FLAG_RESOURCE_SCAN_FAILED",
    "ARCHIVE_CONFLICT_INTERNAL",
]
