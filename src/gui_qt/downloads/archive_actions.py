from pathlib import Path

from PySide6.QtCore import QObject, Signal
from shiboken6 import isValid

from Utils.downloads.archive_files import (
    archive_paths, file_token, move_archive, move_collisions, plan_move,
    relocate_hidden_archive, remove_archive,
)
from Utils.operations import acquire_game_operation, acquire_resource_operation
from gui_qt.dialogs.confirm import ConfirmOverlay
from gui_qt.downloads.move_overlay import MoveDownloadsOverlay
from gui_qt.runtime.worker import run_in_worker


class ArchiveActions(QObject):
    _ready = Signal(object)

    def __init__(self, window, refresh):
        super().__init__(window)
        self._window = window
        self._refresh = refresh
        self.busy = False
        self._ready.connect(self._finish)

    def _start(self, operation, game, work, done, *, mutation=False):
        if self.busy:
            self._window._notify(self._window.tr("An archive operation is already running."), "warning")
            return
        self.busy = True

        def worker():
            try:
                with acquire_game_operation(game, operation, owner="desktop"), \
                        acquire_resource_operation("downloads.settings", operation, owner="desktop"):
                    return done, work(), None, mutation
            except Exception as exc:
                return done, None, exc, mutation

        run_in_worker(worker, self._ready, name=operation)

    def _finish(self, result):
        self.busy = False
        done, value, error, mutation = result
        if error is not None:
            self._window._notify(
                self._window.tr("Archive operation failed: {0}").format(error), "error")
            self._window._append_log(f"[downloads] {error} {getattr(error, 'details', '')}")
            if mutation:
                self._refresh()
        else:
            done(value)

    def _complete(self, view, count, message):
        self._window._notify(message.format(count), "info")
        if isValid(view):
            view.clear_checks()
        self._refresh()

    @staticmethod
    def _paths(paths):
        return list(dict.fromkeys(Path(path) for path in paths))

    def remove(self, paths, *, view):
        paths = self._paths(paths)
        if not paths:
            return
        window = self._window
        game = window._gs.game

        def plan():
            entries = []
            for path in paths:
                paths_to_remove = archive_paths(path.parent.resolve(strict=True) / path.name)
                archive, *sidecars = paths_to_remove
                entries.append((archive, sidecars, file_token(archive, required=True, allow_symlinks=True),
                                [file_token(sidecar, required=False, allow_symlinks=True)
                                 for sidecar in sidecars]))
            return entries

        def ready(entries):
            def confirmed(ok):
                if not ok:
                    return

                def work():
                    for entry in entries:
                        remove_archive(*entry, allow_symlinks=True)
                    return len(entries)

                self._start("downloads.remove", game, work, lambda count: self._complete(
                    view, count, window.tr("Removed {0} archive(s)")), mutation=True)

            ConfirmOverlay.show_over(
                window, window.tr("Remove archives"),
                window.tr("Permanently delete {0} archive(s) from disk?").format(len(entries)),
                confirmed, confirm_label=window.tr("Delete"),
                list_items=[path.name for path in paths])

        self._start("downloads.remove.plan", game, plan, ready)

    def move(self, paths, *, view):
        paths = self._paths(paths)
        if not paths:
            return
        window = self._window
        game = window._gs.game
        game_name = window._gs.game_name

        def picked(destination):
            if destination is not None:
                self._plan_move(paths, destination, game, view)

        MoveDownloadsOverlay.show_over(window, len(paths), game_name, picked)

    def _plan_move(self, paths, destination, game, view):
        window = self._window
        duplicate_names = window.tr("Selected archives share a destination filename.")

        def plan():
            target_dir = destination.resolve(strict=True)
            if not target_dir.is_dir():
                raise NotADirectoryError(str(destination))
            if len({path.name for path in paths}) != len(paths):
                raise ValueError(duplicate_names)
            return [plan_move(path.parent.resolve(strict=True) / path.name,
                              target_dir / path.name, allow_symlinks=True) for path in paths]

        def ready(entries):
            def work():
                moved = 0
                for entry in entries:
                    if entry["same_location"]:
                        continue
                    result = move_archive(entry)
                    relocate_hidden_archive(result["source"], result["destination"])
                    moved += 1
                return moved

            def confirmed(ok):
                if ok:
                    self._start("downloads.move", game, work, lambda count: self._complete(
                        view, count, window.tr("Moved {0} archive(s)")), mutation=True)

            collisions = [Path(path).name for entry in entries for path in move_collisions(entry)]
            if collisions:
                ConfirmOverlay.show_over(
                    window, window.tr("Overwrite archives"),
                    window.tr("{0} file(s) already exist in that folder and will be overwritten.").format(len(collisions)),
                    confirmed, confirm_label=window.tr("Overwrite"), list_items=collisions)
            else:
                confirmed(True)

        self._start("downloads.move.plan", game, plan, ready)
