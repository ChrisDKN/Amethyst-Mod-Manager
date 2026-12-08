#!/usr/bin/env python3
"""
cli.py
Command-line interface for Amethyst Mod Manager.

Usage:
    python cli.py --version
    python cli.py list-games
    python cli.py list-profiles <game>
    python cli.py deploy <game> <profile_name>
    python cli.py launch <game> [--profile <name>] [--no-deploy]
    python cli.py launch <game> --profile <name> --target nvforever
    python cli.py restore <game>
    python cli.py clear-credentials
    python cli.py export-filemap <game> <profile_name> [--output-dir DIR] [--refresh]
    python cli.py headless --stdio

<game> can be an instance ID (e.g. 'skyrim_se' or 'skyrim_se_gog'), its display name
(e.g. 'Skyrim Special Edition'), or a Steam app ID.  Matching is
case-insensitive.
"""

from __future__ import annotations

import argparse
import sys

from version import __version__


def _setup_path():
    """Ensure src/ is on sys.path so Utils/Games/etc can be imported."""
    import app_bootstrap

    # Launcher handoffs must not leave log readers for Steam's reaper to adopt.
    app_bootstrap.setup_environment(capture_diagnostics=sys.argv[1:2] != ["launch"])


def _find_game(games: dict, key: str):
    from Utils.games.instances import InstanceError, resolve_game
    try:
        return resolve_game(games, key)
    except InstanceError as exc:
        raise SystemExit(f"Error: {exc}") from exc


def _log(msg: str):
    from Utils.app_log import safe_print
    safe_print(msg, flush=True)


def cmd_list_games(games: dict):
    if not games:
        print("No games discovered.")
        return
    print(f"{'Game Name':<40} {'instance_id':<30} {'Configured'}")
    print("-" * 80)
    for name, game in sorted(games.items()):
        configured = "yes" if game.is_configured() else "no"
        gid = getattr(game, "instance_id", getattr(game, "game_id", ""))
        print(f"{name:<40} {gid:<30} {configured}")


def cmd_list_profiles(games: dict, key: str):
    game = _find_game(games, key)
    if game is None:
        print(f"Error: game '{key}' not found.", file=sys.stderr)
        sys.exit(1)
    profile_root = game.get_profile_root()
    profiles_dir = profile_root / "profiles"
    if not profiles_dir.is_dir():
        print(f"No profiles directory found at: {profiles_dir}")
        return
    profiles = sorted(p.name for p in profiles_dir.iterdir() if p.is_dir())
    if not profiles:
        print("No profiles found.")
    else:
        for p in profiles:
            print(p)


def cmd_deploy(games: dict, key: str, profile: str):
    game = _find_game(games, key)
    if game is None:
        print(f"Error: game '{key}' not found.", file=sys.stderr)
        sys.exit(1)
    if not game.is_configured():
        print(f"Error: game '{game.name}' is not configured (game path not set).", file=sys.stderr)
        sys.exit(1)

    from Utils.deployment.pipeline import run_deploy_pipeline

    profile_dir = game.get_profile_root() / "profiles" / profile
    if not profile_dir.is_dir():
        print(f"Error: profile '{profile}' does not exist at {profile_dir}", file=sys.stderr)
        sys.exit(1)

    success = run_deploy_pipeline(
        game, profile, log_fn=_log, operation_owner="cli:deploy")
    if not success:
        sys.exit(1)

    _log(f"Deploy complete: {game.name} / {profile}")


def cmd_launch_nvforever(games: dict, key: str, profile: str) -> int:
    import signal
    import time

    from amethyst_backend import AmethystService, ServiceError

    stop_signal = None

    def request_stop(signum, _frame):
        nonlocal stop_signal
        stop_signal = signum

    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    previous = {sig: signal.signal(sig, request_stop) for sig in signals}
    try:
        service = AmethystService(games)
        try:
            started = service.call("launch.start", {"game": key, "profile": profile, "target": "nvforever"})
            launch_args = {"launch_id": started["launch"]["id"]}
            job_args = {"job_id": started["job"]["id"]}
            sequence = 0
            job_finished = False
            while True:
                launch = service.call("launch.get", launch_args)["launch"]
                for entry in launch["logs"]:
                    if entry["sequence"] > sequence:
                        _log(entry["message"])
                        sequence = entry["sequence"]
                if stop_signal and launch["stop_supported"]:
                    try:
                        service.call("launch.stop", {**launch_args, "confirm": True})
                    except ServiceError as exc:
                        if exc.name != "launch_not_stoppable":
                            raise
                if not job_finished:
                    job = service.call("jobs.get", job_args)["job"]
                    state = job["state"]
                    if not stop_signal and state in {"failed", "cancelled"}:
                        message = (job["error"] or {}).get("message", "NVForever launch cancelled.")
                        raise SystemExit(f"Error: {message}")
                    job_finished = state in {"succeeded", "failed", "cancelled"}
                if job_finished and not launch["active"]:
                    if stop_signal:
                        return 128 + stop_signal
                    if launch["error"]:
                        raise SystemExit(f"Error: {launch['error']['message']}")
                    return 0
                time.sleep(0.2)
        finally:
            service.close()
    except ServiceError as exc:
        raise SystemExit(f"Error: {exc}") from exc
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def cmd_launch(games: dict, key: str, profile: "str | None" = None,
               deploy: bool = True,
               vanilla_command: "list[str] | None" = None,
               sandbox_bridge: bool = False):
    """Launch through the deployed profile, or pass through vanilla unchanged.

    Intended for a launcher wrapper, so the game remains a child of Steam,
    Heroic, Lutris, or Faugus and keeps that launcher's tracking/integration.
    The launcher appends its normal game command after ``--``. External loaders
    ignore it; profile-VFS handlers retarget it into the private game view.

    Only handlers that require a launch wrapper (``native_launch_required``)
    are supported: either a native external loader or a VFS wrapper around the
    command the launcher supplied. When no profile is deployed, a supplied
    launcher command is executed unchanged and no profile is selected or
    deployed. Everything else uses the normal GUI launch router.
    """
    import base64
    import os
    import shlex

    def _launch_log(message: str) -> None:
        # The Flatpak bridge reserves stdout for one shell-quoted command.
        # Keeping deploy diagnostics on stderr also prevents launcher logs (or
        # a mod name containing shell punctuation) from entering the command
        # which the launcher evaluates.
        if sandbox_bridge:
            print(message, file=sys.stderr, flush=True)
        else:
            _log(message)

    def _emit_sandbox_bridge(
            command: list[str], *, cwd=None,
            env: "dict[str, str] | None" = None) -> None:
        env_command = [
            "/usr/bin/env",
            *(f"{name}={value}" for name, value in (env or {}).items()),
            *command,
        ]
        prefix = f"cd {shlex.quote(str(cwd))} && " if cwd is not None else ""
        bridge_command = f"{prefix}exec {shlex.join(env_command)}"
        encoded = base64.b64encode(bridge_command.encode("utf-8")).decode(
            "ascii")
        print(f"AMETHYST_VFS_BRIDGE:{encoded}", flush=True)

    def _vanilla_passthrough_command(command: list[str], game) -> list[str]:
        """Return launcher argv on the side of the sandbox that owns it."""
        if os.environ.get("FLATPAK_ID") != "io.github.Amethyst.ModManager":
            return list(command)
        from Utils.flatpak.env import flatpak_forward_env_args
        portal = ["flatpak-spawn", "--host"]
        try:
            game_root = game.get_game_path()
        except Exception:
            game_root = None
        if game_root:
            portal.append(f"--directory={game_root}")
        portal.extend(flatpak_forward_env_args(os.environ))
        return [*portal, *command]

    def _frame_generation_command(command):
        from Utils.executables.launch import (
            apply_lsfg_launch_setting, forward_manager_env_through_flatpak_spawn,
            load_lsfg_settings,
        )
        settings = load_lsfg_settings(game)
        env = dict(os.environ)
        if settings["enabled"] and settings["backend"] == "mako":
            from Utils.executables.mako import wrap_command
            apply_lsfg_launch_setting(game, env, log_fn=_launch_log)
            command = forward_manager_env_through_flatpak_spawn(command, env)
            command = wrap_command(command, env, sandbox_bridge=sandbox_bridge,
                                   log_fn=_launch_log)
        return command, env

    game = _find_game(games, key)
    if game is None:
        print(f"Error: game '{key}' not found.", file=sys.stderr)
        sys.exit(1)
    if not game.is_configured():
        print(f"Error: game '{game.name}' is not configured (game path not set).",
              file=sys.stderr)
        sys.exit(1)

    # A launcher handoff is a permanent setting, while deployment is
    # temporary. Restore deliberately keeps the last-profile name for later
    # convenience but clears deploy_active. In that state the saved wrapper
    # must become transparent: do not select or redeploy a profile, just give
    # Steam/Heroic/Lutris/Faugus its original command back unchanged.
    if vanilla_command and not game.get_deploy_active():
        _launch_log(
            f"No Amethyst profile is deployed for {game.name}; "
            "launching the original unmodded command.")
        if sandbox_bridge:
            try:
                command, _env = _frame_generation_command(list(vanilla_command))
            except (OSError, RuntimeError) as exc:
                print(f"Error: {exc}", file=sys.stderr)
                sys.exit(1)
            _emit_sandbox_bridge(command)
            return
        passthrough = _vanilla_passthrough_command(
            list(vanilla_command), game)
        try:
            passthrough, env = _frame_generation_command(passthrough)
            os.execvpe(passthrough[0], passthrough, env)
            return
        except (OSError, RuntimeError) as exc:
            print(f"Error: could not run {passthrough[0]}: {exc}",
                  file=sys.stderr)
            sys.exit(1)

    # A launcher handoff must never turn Play into an implicit deployment.
    # Large profiles can take a long time to build, and the manager is the
    # authoritative place where users choose when changed mods are applied.
    # ``deploy`` remains meaningful for a direct CLI launch which did not
    # receive a launcher-owned command after ``--``.
    if vanilla_command:
        deploy = False

    # Default to the profile that was last DEPLOYED, not the one merely
    # selected in the GUI. That keeps a bare "launch <game>" launch option
    # correct across profile switches: the user switches and deploys in the
    # manager, and the configured launcher follows without its wrapper being
    # edited. Selecting a profile without deploying it is not a decision to
    # play it.
    if not profile:
        profile = (game.get_last_deployed_profile()
                   or game.get_last_active_profile() or "default")
    profile_dir = game.get_profile_root() / "profiles" / profile
    if not profile_dir.is_dir():
        print(f"Error: profile '{profile}' does not exist at {profile_dir}",
              file=sys.stderr)
        sys.exit(1)

    # Profile settings can change the launch mechanism (for example VFS),
    # so select and reload before checking native_launch_required.
    game.set_active_profile_dir(profile_dir)
    game.load_paths()
    if not hasattr(game, "get_launch_command"):
        print(f"Error: '{game.name}' cannot be launched from the CLI.",
              file=sys.stderr)
        sys.exit(1)
    requires_wrapper = bool(getattr(game, "native_launch_required", False))
    allows_passthrough = bool(
        vanilla_command
        and (
            getattr(game, "launch_passthrough_supported", False)
            or getattr(game, "steam_launch_passthrough_supported", False)
        )
    )
    if not requires_wrapper and not allows_passthrough:
        # Refusing beats launching the wrong thing: without a native command
        # this would need the full Proton/store routing, and a
        # launcher-owned process re-entering a store is unsafe.
        print(f"Error: '{game.name}' does not need an external launch wrapper. "
              "Launch it from the configured launcher as normal.",
              file=sys.stderr)
        sys.exit(1)

    if deploy:
        from Utils.deployment.pipeline import run_deploy_pipeline
        _launch_log(f"Deploying {game.name} / {profile} ...")
        if not run_deploy_pipeline(
                game, profile, log_fn=_launch_log,
                operation_owner="cli:launch"):
            print("Error: deploy failed - refusing to launch.", file=sys.stderr)
            sys.exit(1)

    cmd = None
    plugin_launch = None

    def _cancel_plugin_launch():
        if plugin_launch is not None:
            plugin_launch.finish({"started": False, "cancelled": True,
                                  "stopped": False, "returncodes": []})

    try:
        from amethyst_plugins.launch import prepare_launch
        plugin_launch = prepare_launch(game, log_fn=_launch_log)
        vfs_builder = getattr(game, "get_vfs_passthrough_command", None)
        if not callable(vfs_builder):
            vfs_builder = getattr(game, "get_vfs_steam_command", None)
        if getattr(game, "vfs_launch_enabled", False) and callable(vfs_builder):
            if not vanilla_command:
                raise RuntimeError(
                    "The launcher's game command was not supplied after '--'. "
                    "Copy the complete wrapper settings from Amethyst.")
            if sandbox_bridge:
                bridge_builder = getattr(
                    game, "get_vfs_sandbox_passthrough_command", None)
                if not callable(bridge_builder):
                    raise RuntimeError(
                        "this VFS handler does not support an in-sandbox "
                        "Flatpak launcher bridge")
                cmd, bridge_cwd, bridge_env = bridge_builder(vanilla_command)
            else:
                cmd = vfs_builder(vanilla_command)
        elif sandbox_bridge:
            raise RuntimeError(
                "the in-sandbox launcher bridge is only available for an "
                "active profile VFS deployment")
        elif allows_passthrough:
            cmd = list(vanilla_command or [])
        else:
            cmd = game.get_launch_command()
    except Exception as exc:
        _cancel_plugin_launch()
        print(f"Error: could not build the launch command: {exc}",
              file=sys.stderr)
        sys.exit(1)
    if not cmd:
        _cancel_plugin_launch()
        reason = ""
        try:
            reason = game.native_launch_blocked_reason() or ""
        except Exception:
            pass
        print(f"Error: cannot launch {game.name} - "
              f"{reason or 'the mod loader is not ready.'}", file=sys.stderr)
        sys.exit(1)

    try:
        cmd, launch_env = _frame_generation_command(cmd)
    except (OSError, RuntimeError) as exc:
        _cancel_plugin_launch()
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    if sandbox_bridge:
        # This is consumed by a launcher-side Bash command substitution.  Each
        # token is quoted independently; no launcher-provided argument is ever
        # evaluated as shell source.  ``exec`` keeps Heroic/Steam/Lutris/Faugus
        # attached to the actual game process rather than the coordinator.
        _emit_sandbox_bridge(cmd, cwd=bridge_cwd, env=bridge_env)
        plugin_launch.detach()
        return

    _launch_log("Launching: " + " ".join(cmd))
    try:
        # exec, don't spawn: launchers track the process they started, so
        # replacing it keeps their Stop button attached to the real game.
        os.execvpe(cmd[0], cmd, launch_env)
    except OSError as exc:
        _cancel_plugin_launch()
        print(f"Error: could not run {cmd[0]}: {exc}", file=sys.stderr)
        sys.exit(1)


def cmd_clear_credentials():
    from Nexus.nexus_api import clear_api_key
    from Nexus.nexus_oauth import clear_oauth_tokens
    clear_api_key()
    clear_oauth_tokens()
    print("Nexus credentials cleared.")


def cmd_restore(games: dict, key: str):
    game = _find_game(games, key)
    if game is None:
        print(f"Error: game '{key}' not found.", file=sys.stderr)
        sys.exit(1)
    if not game.is_configured():
        print(f"Error: game '{game.name}' is not configured (game path not set).", file=sys.stderr)
        sys.exit(1)

    profile = (game.get_last_active_profile()
               or game.get_last_deployed_profile() or "default")
    profile_dir = game.get_profile_root() / "profiles" / profile
    if not profile_dir.is_dir():
        print(f"Error: profile '{profile}' does not exist at {profile_dir}",
              file=sys.stderr)
        sys.exit(1)

    from Utils.deployment.pipeline import run_restore_pipeline
    if not run_restore_pipeline(
            game, profile, log_fn=_log, operation_owner="cli:restore"):
        sys.exit(1)

    _log(f"Restore complete: {game.name}")


def cmd_export_filemap(games: dict, key: str, profile: str, *,
                       output_dir: "str | None" = None,
                       refresh: bool = False):
    """Write compatibility maps from one reconciled filegraph generation."""
    from pathlib import Path

    game = _find_game(games, key)
    if game is None:
        print(f"Error: game '{key}' not found.", file=sys.stderr)
        sys.exit(1)
    profile_dir = game.get_profile_root() / "profiles" / profile
    if not profile_dir.is_dir():
        print(f"Error: profile '{profile}' does not exist at {profile_dir}",
              file=sys.stderr)
        sys.exit(1)

    game.set_active_profile_dir(profile_dir)
    game.load_paths()
    from Utils.filegraph.service import FileGraphService
    library = FileGraphService.open_library(game, profile_dir, log_fn=_log)
    try:
        status = library.status()
        if refresh:
            status = library.refresh(profile_dir)
        elif not status.ready:
            raise RuntimeError(
                "the filegraph catalog is not ready; open this profile in "
                "Amethyst first or rerun with --refresh")
        session = library.open_profile(profile_dir)
        session.reconcile(operation_hint={"kind": "full"})
        destination = (Path(output_dir) if output_dir else
                       game.get_effective_filemap_path().parent)
        normal, root = session.export_legacy_maps(destination)
    except Exception as exc:
        print(f"Error: could not export filemap: {exc}", file=sys.stderr)
        sys.exit(1)
    _log(f"Exported {normal}")
    _log(f"Exported {root}")


def main():
    parser = argparse.ArgumentParser(
        prog="amethyst",
        description="Amethyst Mod Manager - CLI",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}")
    subparsers =parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("list-games", help="List all discovered games and whether they are configured")

    lp = subparsers.add_parser("list-profiles", help="List profiles for a game")
    lp.add_argument("game", help="instance ID or display name (case-insensitive)")

    dp = subparsers.add_parser("deploy", help="Build filemap and deploy mods for a profile")
    dp.add_argument("game", help="instance ID or display name (case-insensitive)")
    dp.add_argument("profile", help="Profile name")

    gp = subparsers.add_parser(
        "launch", help="Launch through the active deployment or mod loader")
    gp.add_argument("game", help="instance ID or display name (case-insensitive)")
    gp.add_argument("--profile", default=None,
                    help="Profile to deploy and launch (default: last active)")
    gp.add_argument("--target", choices=("game", "nvforever"), default="game",
                    help="Launch a selected New Vegas profile natively with NVForever")
    gp.add_argument("--no-deploy", action="store_true",
                    help="Launch the existing mod list without deploying first")
    gp.add_argument(
        "--sandbox-bridge", action="store_true", help=argparse.SUPPRESS)

    rp = subparsers.add_parser("restore", help="Restore the game directory (undo last deploy)")
    rp.add_argument("game", help="instance ID or display name (case-insensitive)")

    ep = subparsers.add_parser(
        "export-filemap", help="Export legacy maps from the filegraph catalog")
    ep.add_argument("game", help="instance ID or display name (case-insensitive)")
    ep.add_argument("profile", help="Profile name")
    ep.add_argument("--output-dir", default=None,
                    help="Destination directory (default: former map directory)")
    ep.add_argument("--refresh", action="store_true",
                    help="Refresh raw manifests before exporting")

    subparsers.add_parser("clear-credentials", help="Remove stored Nexus Mods API key and OAuth tokens")

    vp = subparsers.add_parser("plugin-validate", help="Validate a plugin without importing its code")
    vp.add_argument("path", help="Plugin directory or plugin.json file")

    hp = subparsers.add_parser(
        "headless", aliases=["rpc"],
        help="Run the versioned headless JSON-RPC service")
    hp.add_argument(
        "--stdio", action="store_true", required=True,
        help="Exchange newline-delimited JSON-RPC messages over stdin/stdout")

    # Launcher wrappers append the vanilla launch command after ``--`` (Steam
    # gets it from %command%; Heroic/Lutris/Faugus append it implicitly).
    # Retain that command for VFS handlers; external loaders simply ignore it.
    argv = sys.argv[1:]
    vanilla_command: list[str] = []
    if "--" in argv:
        separator = argv.index("--")
        vanilla_command = argv[separator + 1:]
        argv = argv[:separator]
    args = parser.parse_args(argv)
    if args.command == "launch" and args.target == "nvforever":
        if not args.profile:
            gp.error("--target nvforever requires --profile")
        if args.sandbox_bridge or vanilla_command:
            gp.error("--target nvforever takes no launcher command after --")

    if args.command == "plugin-validate":
        from amethyst_plugins.diagnostics import validate_path
        from Utils import json_limits as json
        result = validate_path(args.path)
        print(json.dumps(result, indent=2))
        raise SystemExit(0 if result["ok"] else 1)

    protocol_stdout = None
    if args.command in ("headless", "rpc"):
        # Keep incidental backend prints away from the protocol stream.
        protocol_stdout = sys.stdout
        sys.stdout = sys.stderr

    _setup_path()
    if protocol_stdout is not None:
        sys.stdout = sys.stderr

    if args.command == "clear-credentials":
        cmd_clear_credentials()
        return

    from Utils.games.discovery import discover_games
    games = discover_games()

    if args.command in ("headless", "rpc"):
        from amethyst_backend import AmethystService
        from amethyst_backend.rpc import run_stdio
        raise SystemExit(run_stdio(
            service=AmethystService(games), output_stream=protocol_stdout))
    elif args.command == "list-games":
        cmd_list_games(games)
    elif args.command == "list-profiles":
        cmd_list_profiles(games, args.game)
    elif args.command == "deploy":
        cmd_deploy(games, args.game, args.profile)
    elif args.command == "launch":
        if args.target == "nvforever":
            raise SystemExit(cmd_launch_nvforever(games, args.game, args.profile))
        cmd_launch(games, args.game, args.profile, deploy=not args.no_deploy,
                   vanilla_command=vanilla_command,
                   sandbox_bridge=args.sandbox_bridge)
    elif args.command == "restore":
        cmd_restore(games, args.game)
    elif args.command == "export-filemap":
        cmd_export_filemap(
            games, args.game, args.profile,
            output_dir=args.output_dir, refresh=args.refresh)


if __name__ == "__main__":
    main()
