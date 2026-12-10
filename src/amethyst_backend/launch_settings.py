from Utils.executables import settings

from .jobs import JobError


def get_settings(game, profile):
    try:
        return settings.get_settings(game, profile)
    except settings.LaunchSettingsError as exc:
        raise JobError(exc.name, str(exc), exc.details) from exc


def set_settings(game, profile, revision, changes, log):
    try:
        return settings.set_settings(game, profile, revision, changes, log)
    except settings.LaunchSettingsError as exc:
        raise JobError(exc.name, str(exc), exc.details) from exc
