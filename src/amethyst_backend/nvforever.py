from __future__ import annotations

from Utils.bethesda import nvforever
from Utils.operations import OperationBusy

from .jobs import JobCancelled, JobError
from .tool_install import _archive_path, _selected_game


def status(game, profile):
    home = nvforever.profile_home(profile)
    return {
        "installed_version": nvforever.installed_version(game),
        "application_path": str(nvforever.application_dir(game)),
        "home_path": str(home),
        "ini_path": str(nvforever._profile_ini(home)),
        "saves_path": str(home / "saves"),
        "logs_path": str(home / "logs"),
        "launch_target": "nvforever",
    }


def display(game, profile):
    return _display_result(nvforever.display_state(game, profile))


def _display_result(state):
    return {
        **state,
        "scope": "game_instance",
        "defaults": nvforever.DISPLAY_DEFAULTS.copy(),
        "choices": {key: list(values) for key, values in nvforever.DISPLAY_CHOICES.items()},
    }


def write_display(game, profile, revision, changes):
    def run(log, _progress):
        try:
            updated = nvforever.save_display_settings(game, changes, profile_dir=profile, revision=revision)
        except nvforever.DisplaySettingsChanged as exc:
            raise JobError("nvforever_display_changed", str(exc)) from exc
        except ValueError as exc:
            raise JobError("invalid_nvforever_display_settings", str(exc)) from exc
        log("Saved shared NVForever display settings for the next launch.")
        return {"display": _display_result(updated)}
    return run


def _releases(include_prereleases, cancel):
    _checkpoint(cancel)
    releases = nvforever.fetch_releases(checkpoint=lambda: _checkpoint(cancel))
    return [release for release in releases if include_prereleases or not release.prerelease]


def _checkpoint(cancel):
    if cancel.is_set():
        raise JobCancelled("NVForever operation cancelled.")


def list_releases(game, include_prereleases, cancel):
    def run(_log, progress):
        progress(0, 1, "check_releases")
        try:
            releases = _releases(include_prereleases, cancel)
        except JobCancelled:
            raise
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            raise JobError("nvforever_releases_unavailable", str(exc)) from exc
        _checkpoint(cancel)
        installed = nvforever.installed_version(game)
        progress(1, 1, "check_releases")
        return {"installed_version": installed, "releases": [
            {"tag": release.tag, "prerelease": release.prerelease, "asset": release.name,
             "is_update": bool(installed and nvforever.release_key(release.tag) > nvforever.release_key(installed))}
            for release in releases]}
    return run


def install(game, profile, *, archive, tag, include_prereleases, cancel):
    def run(log, progress):
        selected = _selected_game(game, profile)
        if not selected.is_configured():
            raise JobError("game_not_configured", "Configure Fallout New Vegas before installing NVForever.")

        def checkpoint():
            _checkpoint(cancel)

        try:
            checkpoint()
            if archive is not None:
                source = _archive_path(archive)
                progress(0, 0, "install")
                version = nvforever.install_archive(selected, source, log_fn=log,
                                                     checkpoint=checkpoint, cancel=cancel)
            else:
                progress(0, 1, "check_releases")
                release = next((entry for entry in _releases(include_prereleases, cancel)
                                if tag is None or tag == entry.tag), None)
                if release is None:
                    raise JobError("nvforever_release_not_found", "No compatible NVForever release matched the request.")
                version = nvforever.install_release(
                    selected, release, log_fn=log, checkpoint=checkpoint, cancel=cancel,
                    progress=lambda value: progress(value, 100, "download"),
                    installing=lambda: progress(0, 0, "install"))
        except (JobError, JobCancelled, OperationBusy):
            raise
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            checkpoint()
            raise JobError("nvforever_install_failed", str(exc)) from exc
        progress(1, 1, "install")
        return {"version": version, "nvforever": status(selected, profile)}
    return run
