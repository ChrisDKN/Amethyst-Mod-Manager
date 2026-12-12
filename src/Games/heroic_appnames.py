"""
heroic_appnames.py
Central registry of Heroic (Epic/GOG) app names, keyed by internal game_id.

BaseGame.heroic_app_names resolves from here - handlers no longer declare
app names themselves.  Because the key is the game_id, entries work for any
handler class (no inheritance leaks to subclasses) and equally for custom
games, whose definitions carry a game_id of their own.

When a game_id has entries here, Heroic detection matches by app name and
the exe-name scan is skipped entirely: generic launcher names collide
across games (e.g. FalloutLauncher.exe ships with both Fallout 3 GOTY and
classic Fallout on GOG), so an exe match can resolve to the wrong title.

Identifiers per store:
  - Epic (Legendary): the appName string - a codename like 'Jaguar' for
    older catalog entries, a 32-char hex id for newer ones.
  - GOG: the numeric product id as a string.  List the *installable game*
    id; store "pack" products aren't what Heroic installs.

Looking up ids without installing the game - use the helper, which searches
Heroic's local library plus both store catalogues and prints a ready-to-paste
entry for this file:

    tools/heroic_appname_lookup.py "Fallout 3" --game-id Fallout3GOTY

It automates: GOG catalog.gog.com/v1/catalog?query=like:<title> → if the hit
is a pack, api.gog.com/v2/games/<id> _links.includesGames gives the
installable game id; Epic api.egdata.app/autocomplete?query=<title> → the
BASE_GAME offer's namespace → api.egdata.app/sandboxes/<ns>/assets → the
artifactId is the Legendary appName (ignoring Staging/Dummy assets).
"""

from __future__ import annotations

_FALLOUT_NV_EPIC = "5daeb974a22a435988892319b3a4f476"
_FALLOUT_NV_EPIC_DLC = {
    "c8dae1ab0570475a8b38a9041e614840",
    "7dcfb9cd9d134728b2646466c34c7b3b",
    "562d4a2c1b3147b089a7c453e3ddbcbe",
    "ee9a44b4530942499ef1c8c390731fce",
    "4fa3d8d9b2cb4714a19a38d1a598be8f",
    "b290229eb58045cbab9501640f3278f3",
}

# game_id → Heroic app names (any mix of Epic appNames and GOG product ids).
HEROIC_APP_NAMES: dict[str, list[str]] = {
    "Fallout3": [
        "1454315831", "1248282609", "adeae8bbfc94427db57c7dfecce3f1d4"],
    "Fallout3GOTY": [
        "1454315831", "1248282609", "adeae8bbfc94427db57c7dfecce3f1d4"],
    "Subnautica": [
        "Jaguar"],
    "Subnautica_Below_Zero": [
        "Foxglove"],
    "Fallout_London": [
        "1897848199"],
    "FalloutNC": [
        "1168267909"],
    "FalloutNV": [
        "1312824873", "1454587428", _FALLOUT_NV_EPIC],
    # GOG product id, Epic appName.
    "pathfinder_kingmaker": [
        "1982293831", "b21f394024ef4b75afc2f09c04f0b9f1"],
    "pathfinder_wotr": [
        "1207187357", "e8d11bd4cb1f49d0a69a52fc09dbac6f"],
    "rogue_trader": [
        "1347700224", "bd9a502222954e3c9db5050dae41426c"],
}


def heroic_app_names_for(game_id: str) -> list[str]:
    """Registered Heroic app names for game_id (copy; empty if none)."""
    return list(HEROIC_APP_NAMES.get(game_id, ()))


def canonical_heroic_app_name(game_id: str, app_name: str) -> str:
    if game_id == "FalloutNV" and app_name in _FALLOUT_NV_EPIC_DLC:
        return _FALLOUT_NV_EPIC
    return app_name
