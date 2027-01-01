"""Game and profile registry helpers.
Used by TopBar, ModListPanel, PluginPanel, and App. No dependency on other gui modules.
"""

import json
import shutil
import tempfile
import time
from pathlib import Path

from Games.base_game import BaseGame
from Utils.config_paths import get_config_dir, get_profiles_dir, get_last_game_path, get_loot_game_dir
from Utils.games.discovery import discover_games
from Utils.wizards.plugins import discover_plugins
from Utils.profiles.state import (
    merge_profile_settings,
    profile_uses_specific_mods,  # re-exported: backend now imports from Utils
    read_profile_settings,
    write_profile_settings,
)

# Game handlers - populated by _load_games() when first called
_GAMES: dict[str, BaseGame] = {}


def foreign_deployed_plugin_basenames(game) -> set[str]:
    """Return lowercase plugin filenames currently deployed by a *different*
    profile than the one the UI has active.

    When profile A is deployed and the user switches to profile B, the live
    Data/ folder still contains A's mod plugin files. Callers that scan Data/
    (vanilla detection, orphan detection) use this to exclude those files so
    they don't bleed across profiles. Returns an empty set when the active
    profile is the deployed one, or when no deploy is active.
    """
    try:
        if not getattr(game, "get_deploy_active", lambda: False)():
            return set()
        deployed_name = game.get_last_deployed_profile()
        active_dir = getattr(game, "_active_profile_dir", None)
        if active_dir is not None and active_dir.name == deployed_name:
            return set()
        deployed_dir = game.get_profile_root() / "profiles" / deployed_name
        names: set[str] = set()
        for fname in ("plugins.txt", "loadorder.txt"):
            p = deployed_dir / fname
            if not p.is_file():
                continue
            try:
                for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                    n = line.strip()
                    if not n or n.startswith("#"):
                        continue
                    if n.startswith("*"):
                        n = n[1:]
                    if n:
                        names.add(n.lower())
            except OSError:
                continue
        return names
    except (OSError, AttributeError):
        return set()


def game_data_subpath(game) -> str:
    """Relative path of the mod-deploy dir under the game root (posix
    separators), or "" when they are the same directory, unconfigured, or the
    deploy dir is not under the root.

    Root-flagged mods deploy VERBATIM to the game root, so on a subfolder-deploy
    game a root entry '<subpath>/foo.esp' (Morrowind: 'Data Files/foo.esp')
    lands at exactly the same place as a normal top-level filemap entry
    'foo.esp'. Consumers of filemap_root.txt (Data tab merge, plugins panel
    recovery/resolver, plugins.txt sync) use this prefix to recognise those
    entries instead of hiding them as game-root files.

    Handlers whose deploy dir sits OUTSIDE the game root (OpenMW deploys into
    the profile folder and points openmw.cfg at it) declare the subpath their
    root-flagged entries still use via game_data_subpath_override.
    """
    override = str(getattr(game, "game_data_subpath_override", "") or "").strip()
    if override:
        return override.replace("\\", "/").strip("/")
    try:
        gp = game.get_game_path()
        dp = game.get_mod_data_path()
    except Exception:
        return ""
    if not gp or not dp:
        return ""
    try:
        rel = Path(dp).relative_to(Path(gp))
    except ValueError:
        return ""
    return "" if rel == Path(".") else rel.as_posix()


def plugins_routing_ctx(game) -> "tuple | None":
    """(resolve_fn, data_rel_lower) for games that route staged files through
    deploy rules (UE5-style ``_resolve_entry``) AND load plugins from a folder
    BELOW the deploy root - e.g. Oblivion Remastered's
    ``Content/Dev/ObvData/Data``. None for every other game.

    Such games can ship a plugin anywhere inside a mod (nested under a wrapper
    like ``OblivionRemastered/Content/Dev/ObvData/Data/x.esp``) and the deploy
    rules still place it in the plugins dir, so "plugin at the mod root" is the
    wrong test for what belongs in plugins.txt - the routed destination is.
    """
    resolve = getattr(game, "_resolve_entry", None)
    if resolve is None:
        return None
    try:
        gp = game.get_game_path()
        dp = (game.get_vanilla_plugins_path()
              if hasattr(game, "get_vanilla_plugins_path") else None)
    except Exception:
        return None
    if not gp or not dp:
        return None
    try:
        rel = Path(dp).relative_to(Path(gp))
    except ValueError:
        return None
    if rel == Path("."):
        return None
    return resolve, rel.as_posix().lower()


def routed_plugin_name(ctx, staged_rel: str,
                       exts: tuple) -> "str | None":
    """Filename if *staged_rel* (a mod-relative staging path) deploys DIRECTLY
    into the plugins data dir per *ctx* (from plugins_routing_ctx), else None.
    A plugin nested BELOW the data dir (e.g. ``.../Data/optional/x.esp``) is
    not loadable and returns None."""
    resolve, data_rel_low = ctx
    norm = staged_rel.replace("\\", "/")
    name = norm.rsplit("/", 1)[-1]
    if not name.lower().endswith(tuple(exts)):
        return None
    try:
        dest, final_rel = resolve(norm)
    except Exception:
        return None
    full = f"{dest}/{final_rel}" if dest else final_rel
    parent = full.rsplit("/", 1)[0] if "/" in full else ""
    return name if parent.lower() == data_rel_low else None


def routed_mod_plugin_names(game, mod_dir: Path) -> list[str]:
    """Plugin files anywhere inside *mod_dir* whose routed deploy destination
    is the top level of the game's plugins data dir. [] for games without
    routing rules (plugins_routing_ctx is None) or on any error.

    Used by plugins.txt sync (enable/disable/remove) so nested plugins -
    which DO deploy into the data dir - get the same plugins.txt treatment
    as mod-root ones."""
    ctx = plugins_routing_ctx(game)
    if ctx is None:
        return []
    exts = tuple(e.lower() for e in
                 (getattr(game, "plugin_extensions", []) or []))
    if not exts or not mod_dir.is_dir():
        return []
    names: list[str] = []
    try:
        import os
        for root, _dirs, files in os.walk(mod_dir):
            rel_root = Path(root).relative_to(mod_dir).as_posix()
            for fname in files:
                if not fname.lower().endswith(exts):
                    continue
                rel = f"{rel_root}/{fname}" if rel_root != "." else fname
                if routed_plugin_name(ctx, rel, exts):
                    names.append(fname)
    except OSError:
        return names
    return names


def _vanilla_plugins_for_game(game) -> dict[str, str]:
    """Return {lowercase_name: original_name} for vanilla plugins."""
    result: dict[str, str] = {}
    base_plugins = list(getattr(game, "vanilla_plugins", []) or [])
    dlc_plugins = getattr(game, "vanilla_dlc_plugins", []) or []
    ccc_name = getattr(game, "vanilla_ccc_filename", None)

    # Base, DLC, and CC entries are only treated as vanilla if the file is
    # present in the Data folder - users may not own every DLC/expansion, and
    # vanilla lists include plugins from future expansions (e.g. Starfield's
    # SFBGS* placeholders). We scan the live folder without subtracting another
    # profile's deployment: vanilla names are a fixed list and CC names come
    # from the .ccc manifest, so cross-profile mod plugins can't accidentally
    # match here.
    data_dir = game.get_vanilla_plugins_path() if hasattr(game, "get_vanilla_plugins_path") else None
    present: set[str] = set()
    if data_dir and data_dir.is_dir():
        try:
            present = {entry.name.lower() for entry in data_dir.iterdir() if entry.is_file()}
        except OSError:
            pass

    for name in base_plugins:
        if name.lower() in present:
            result[name.lower()] = name

    if not dlc_plugins and not ccc_name:
        return result

    for name in dlc_plugins:
        if name.lower() in present:
            result.setdefault(name.lower(), name)

    for low, orig in _read_ccc_manifest(game, ccc_name, present).items():
        result.setdefault(low, orig)
    return result


def _read_ccc_manifest(game, ccc_name: str, present: "set[str]") -> dict[str, str]:
    """Return {lower: original} for CC plugins listed in the .ccc manifest that
    are present on disk. *present* is the set of lowercased filenames in Data/."""
    result: dict[str, str] = {}
    if not ccc_name:
        return result
    candidates: list = []
    # Starfield reads its .ccc from My Games first, then the game root
    # (libloadorder 17.0.0 behavior); other games only ship it in the root.
    if getattr(game, "ccc_in_my_games", False) and hasattr(game, "_mygames_paths"):
        try:
            candidates.extend(d / ccc_name for d in game._mygames_paths())
        except Exception:
            pass
    game_path = game.get_game_path()
    if game_path:
        candidates.append(game_path / ccc_name)
    ccc = next((c for c in candidates if c.is_file()), None)
    if ccc is None:
        return result
    try:
        for line in ccc.read_text(encoding="utf-8", errors="ignore").splitlines():
            n = line.strip()
            if n and not n.startswith("#") and n.lower() in present:
                result.setdefault(n.lower(), n)
    except OSError:
        pass
    return result


def _ensure_profile_primary_plugin_order(game, profile_dir: Path) -> None:
    """Seed/fix a new profile's loadorder with present primary plugins.

    Skyrim-era games omit native plugins from plugins.txt, so loadorder.txt is
    the profile's durable copy of their display order.  Existing mod entries
    and enabled states are preserved; this only inserts missing primary files
    and moves that fixed block to the front.
    """
    from Utils.plugins import (
        PluginEntry, enforce_primary_plugin_order, primary_plugin_order,
        read_loadorder, read_plugins, write_loadorder, write_plugins,
    )

    preferred = primary_plugin_order(game)
    if not preferred:
        return
    vanilla = _vanilla_plugins_for_game(game)
    present_primary = [
        vanilla[name.lower()] for name in preferred if name.lower() in vanilla
    ]
    if not present_primary:
        return

    loadorder_path = profile_dir / "loadorder.txt"
    plugins_path = profile_dir / "plugins.txt"
    star = bool(getattr(game, "plugins_use_star_prefix", True))
    current = read_loadorder(loadorder_path)
    if not current:
        current = [e.name for e in read_plugins(plugins_path, star_prefix=star)]
    seen = {name.lower() for name in current}
    combined = [PluginEntry(name, True) for name in present_primary
                if name.lower() not in seen]
    combined.extend(PluginEntry(name, True) for name in current)
    ordered, _ = enforce_primary_plugin_order(game, combined)
    new_names = [e.name for e in ordered]
    if new_names != current:
        write_loadorder(loadorder_path, ordered)

    # A few engines require native plugins in plugins.txt too.  Keep that file
    # aligned when such a game opts into a primary order in the future.
    if bool(getattr(game, "plugins_include_vanilla", False)):
        listed = read_plugins(plugins_path, star_prefix=star)
        listed_lower = {e.name.lower() for e in listed}
        listed = [PluginEntry(name, True) for name in present_primary
                  if name.lower() not in listed_lower] + listed
        listed, changed = enforce_primary_plugin_order(game, listed)
        if changed or any(name.lower() not in listed_lower
                          for name in present_primary):
            write_plugins(plugins_path, listed, star_prefix=star)


def _load_games(timing=None) -> list[str]:
    """Discover game handlers and return sorted display names (configured games only)."""
    phase_started = time.perf_counter()
    new_games = discover_games(timing=timing)
    if timing is not None:
        timing.record("Discover and load game handlers",
                      phase_started=phase_started, category="game setup")
    phase_started = time.perf_counter()
    _GAMES.clear()
    _GAMES.update(new_games)
    discover_plugins()
    if timing is not None:
        timing.record("Discover game plugins",
                      phase_started=phase_started, category="game setup")
    phase_started = time.perf_counter()
    for game in _GAMES.values():
        if getattr(game, "loot_sort_enabled", False) and getattr(game, "game_id", None):
            get_loot_game_dir(game.instance_id)
    names = sorted(name for name, game in _GAMES.items() if game.is_configured())
    if timing is not None:
        timing.record("Initialize game resources and configuration state",
                      phase_started=phase_started, category="game setup")
    return names if names else ["No games configured"]


def _unavailable_games() -> dict[str, list[Path]]:
    return {
        name: missing
        for name, game in _GAMES.items()
        if not game.is_configured()
        if (missing := game.missing_configured_paths())
    }


def _profiles_for_game(game_name: str) -> list[str]:
    """Return sorted profile folder names for the given game, 'default' first."""
    game = _GAMES.get(game_name)
    if game is not None:
        profiles_dir = game.get_profile_root() / "profiles"
    else:
        profiles_dir = get_profiles_dir() / game_name / "profiles"
    if not profiles_dir.is_dir():
        return ["default"]
    names = sorted(p.name for p in profiles_dir.iterdir()
                   if p.is_dir() and not p.name.startswith(".profile-copy-"))
    # Ensure 'default' is always first if present
    if "default" in names:
        names.remove("default")
        names.insert(0, "default")
    return names if names else ["default"]


def get_collection_url_from_profile(profile_dir: Path) -> str | None:
    """Return the collection URL from profile_state profile_settings, or None if not set."""
    url = read_profile_settings(profile_dir, None).get("collection_url")
    return url if url else None


def save_collection_url_to_profile(profile_dir: Path, collection_url: str) -> None:
    """Save collection_url into profile_settings, merging with existing keys."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    merge_profile_settings(profile_dir, {"collection_url": collection_url})


def find_profile_with_collection_url(game_name: str, collection_url: str) -> str | None:
    """Return the profile name whose profile_state contains *collection_url*, or None."""
    game = _GAMES.get(game_name)
    if game is not None:
        profiles_dir = game.get_profile_root() / "profiles"
    else:
        profiles_dir = get_profiles_dir() / game_name / "profiles"
    if not profiles_dir.is_dir():
        return None
    for p in profiles_dir.iterdir():
        if p.is_dir():
            url = get_collection_url_from_profile(p)
            if url and url == collection_url:
                return p.name
    return None


def find_profile_with_collection_slug(game_name: str, slug: str) -> str | None:
    """Return the profile name whose stored collection_url matches *slug*, regardless
    of which /revisions/{N} suffix (if any) is attached. Use this to find a profile
    eligible for a revision swap (update) rather than an exact-URL reinstall."""
    if not slug:
        return None
    game = _GAMES.get(game_name)
    if game is not None:
        profiles_dir = game.get_profile_root() / "profiles"
    else:
        profiles_dir = get_profiles_dir() / game_name / "profiles"
    if not profiles_dir.is_dir():
        return None
    needle = f"/collections/{slug}"
    for p in profiles_dir.iterdir():
        if not p.is_dir():
            continue
        url = get_collection_url_from_profile(p)
        if not url:
            continue
        if needle in url and (url.endswith(needle) or f"{needle}/" in url):
            return p.name
    return None


def _create_profile(
    game_name: str,
    profile_name: str,
    profile_specific_mods: bool = False,
) -> Path:
    """Create a new profile folder, copying modlist.txt from default."""
    game = _GAMES.get(game_name)
    if game is not None:
        profiles_root = game.get_profile_root()
    else:
        profiles_root = get_profiles_dir() / game_name
    profile_dir = profiles_root / "profiles" / profile_name
    default_dir = profiles_root / "profiles" / "default"

    if not profile_specific_mods and default_dir.is_dir():
        # Non-specific profiles share the mods folder, so a brand-new one should
        # be a 1:1 clone of default - modlist, plugins, loadorder, loot.json,
        # userlist.yaml, fomod selections, ini files, profile_state.json all
        # carry over so it deploys identically out of the gate. Exclude backups/
        # and generated deployment state. That matters most for .amethyst-vfs:
        # it is a symlink view of the whole game, and this copy follows links.
        # If profile_dir already exists (re-create), fall through to the
        # touch()-based init below.
        if not profile_dir.exists():
            from Utils.profiles.copy import COPY_TEMP_PREFIX, is_generated_entry
            skipped = {"backups"}
            if read_profile_settings(default_dir, None).get("profile_specific_mods"):
                # The clone uses the shared mods folder, so it would never read these.
                skipped |= {"mods", "overwrite", "Root_Folder"}

            def _skip_generated(src, names):
                # Only skip generated top-level state, not nested matches.
                if Path(src) == default_dir:
                    return {n for n in names if n in skipped or is_generated_entry(n)}
                return set()
            # Build it hidden, so an interrupted copy never shows up as a profile.
            with tempfile.TemporaryDirectory(
                    prefix=COPY_TEMP_PREFIX, dir=profile_dir.parent) as temporary:
                stage = Path(temporary) / "profile"
                shutil.copytree(default_dir, stage, copy_function=shutil.copy2,
                                ignore=_skip_generated, dirs_exist_ok=False)
                # A clone is never the (locked, un-removable) original default, and
                # must not inherit its lock - scrub those flags from the copied
                # profile_settings while keeping the rest (e.g. collection_url).
                settings = read_profile_settings(stage, None)
                for k in ("original_default", "profile_locked", "profile_specific_mods"):
                    settings.pop(k, None)
                write_profile_settings(stage, settings)
                if game is not None:
                    _ensure_profile_primary_plugin_order(game, stage)
                stage.rename(profile_dir)
            return profile_dir

    profile_dir.mkdir(parents=True, exist_ok=True)
    plugins = profile_dir / "plugins.txt"
    if not plugins.exists():
        if profile_specific_mods:
            # Profile-specific mods start empty, so its plugin list must too -
            # the shared default plugins reference mods this profile won't have.
            plugins.touch()
        else:
            # Fallback (no default folder to clone): inherit at least the plugin
            # list so the profile isn't blank.
            default_plugins = default_dir / "plugins.txt"
            if default_plugins.exists():
                shutil.copy2(default_plugins, plugins)
            else:
                plugins.touch()
    modlist = profile_dir / "modlist.txt"
    if not modlist.exists():
        if profile_specific_mods:
            # Profile-specific mods folder starts empty - don't inherit the
            # default modlist which references the shared mods directory.
            modlist.touch()
        else:
            default_modlist = default_dir / "modlist.txt"
            if default_modlist.exists():
                shutil.copy2(default_modlist, modlist)
            else:
                modlist.touch()
    if profile_specific_mods:
        write_profile_settings(profile_dir, {"profile_specific_mods": True})
        # Create the profile-specific mods, overwrite, and Root_Folder directories
        # up front so they exist as soon as the profile is selected.
        (profile_dir / "mods").mkdir(exist_ok=True)
        (profile_dir / "overwrite").mkdir(exist_ok=True)
        (profile_dir / "Root_Folder").mkdir(exist_ok=True)
    if game is not None:
        _ensure_profile_primary_plugin_order(game, profile_dir)
    return profile_dir


def _save_last_game(game_name: str) -> None:
    """Persist the last-selected game name to the config directory."""
    try:
        get_last_game_path().write_text(
            json.dumps({"last_game": game_name}), encoding="utf-8"
        )
    except OSError:
        pass


def _load_last_game() -> str | None:
    """Return the previously saved game name, or None if not set / unreadable."""
    try:
        data = json.loads(get_last_game_path().read_text(encoding="utf-8"))
        return data.get("last_game")
    except (OSError, ValueError, KeyError):
        return None


def _clear_game_config(game_name: str) -> None:
    """Remove this game's config from ~/.config/AmethystModManager/games/<game_name>/.
    Causes the game to show as unconfigured on next use."""
    from Utils.games.instances import registry_lock
    from Utils.operations import acquire_game_operation
    with registry_lock():
        game = _GAMES.get(game_name)
        if game is None:
            _clear_game_config_locked(game_name)
        else:
            with acquire_game_operation(game, "instance.remove_configuration"):
                _clear_game_config_locked(game_name)


def _clear_game_config_locked(game_name):
    game_config_dir = get_config_dir() / "games" / game_name
    from Utils.games.instances import InstanceError
    state = game_config_dir / "deploy_state.json"
    game = _GAMES.get(game_name)
    if ((state.is_file() and json.loads(state.read_text()).get("deploy_active"))
            or (game is not None and game.get_deploy_active())):
        raise InstanceError("game_deployed", "Restore this instance before removing its configuration.")
    if game is not None and getattr(game, "is_instance", False):
        from Utils.games.instances import reserve_retained_storage
        reserve_retained_storage(game._instance_record, game.get_profile_root())
    if (getattr(game, "is_instance", False) or (game_config_dir / "instance.json").is_file()):
        from Utils.config_paths import remove_game_download_cache_link
        remove_game_download_cache_link(game_name)
    if game_config_dir.is_dir():
        shutil.rmtree(game_config_dir)
    if game is not None:
        if getattr(game, "is_instance", False):
            _GAMES.pop(game_name, None)
            return
        game.set_active_profile_dir(None)
        game.load_paths()
