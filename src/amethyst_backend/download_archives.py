from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

from Utils.downloads.archive_files import (
    ArchiveOperationError, archive_paths, file_token, move_archive,
    move_collisions, plan_move, relocate_hidden_archive, remove_archive,
)

from .jobs import JobError, _validated_archive_path


@contextmanager
def _job_errors():
    try:
        yield
    except ArchiveOperationError as exc:
        raise JobError(exc.name, str(exc), exc.details) from exc


@_job_errors()
def _token(path: Path, *, required: bool) -> list[int] | None:
    """Archive identity token for Headless callers, raising ``JobError``."""
    return file_token(path, required=required)


@_job_errors()
def _removal_plan(
    game: Any, profile_dir: Path, archive_ids: list[str],
) -> tuple[dict[str, Any], list[tuple[Path, list[Path], list[int], list[list[int] | None]]]]:
    from Utils.downloads.inventory import build_inventory

    if not profile_dir.is_dir() or profile_dir.is_symlink():
        raise JobError("profile_not_found",
                       "The selected profile is no longer available.",
                       {"profile": profile_dir.name})
    inventory = build_inventory(game, profile_dir)
    by_id = {archive["id"]: archive for archive in inventory["archives"]}
    public: list[dict[str, Any]] = []
    fingerprints: list[dict[str, Any]] = []
    paths: list[tuple[Path, list[Path], list[int], list[list[int] | None]]] = []
    for archive_id in archive_ids:
        archive = by_id.get(archive_id)
        if archive is None:
            raise JobError("archive_not_found",
                           "The selected archive is no longer in download inventory.",
                           {"archive_id": archive_id})
        path = _validated_archive_path(inventory, archive)
        token = file_token(path, required=True)
        sidecars = archive_paths(path)[1:]
        sidecar_tokens = [file_token(sidecar, required=False)
                          for sidecar in sidecars]
        present_sidecars = [sidecar for sidecar, value
                            in zip(sidecars, sidecar_tokens) if value is not None]
        public.append({
            "id": archive_id,
            "name": archive["name"],
            "path": str(path),
            "size_bytes": token[3],
            "installed": archive["installed"],
            "sidecars": [str(sidecar) for sidecar in present_sidecars],
        })
        fingerprints.append({
            "id": archive_id, "path": str(path),
            "installed": archive["installed"], "archive": token,
            "sidecars": sidecar_tokens,
        })
        paths.append((path, sidecars, token, sidecar_tokens))
    payload = {"profile": str(profile_dir.resolve(strict=False)),
               "archives": fingerprints}
    revision = hashlib.sha256(json.dumps(
        payload, sort_keys=True, ensure_ascii=True).encode("ascii")).hexdigest()
    return ({"revision": revision, "profile": profile_dir.name,
             "archives": public,
             "total_bytes": sum(item["size_bytes"] for item in public)},
            paths)


def plan_removal(
    game: Any, profile_dir: Path, archive_ids: list[str],
) -> dict[str, Any]:
    from Utils.operations import acquire_game_operation

    with acquire_game_operation(
        game, "downloads.remove.plan", owner="headless:downloads.remove.plan",
    ):
        plan, _paths = _removal_plan(game, profile_dir, archive_ids)
        return plan


def plan_runner(
    game: Any, profile_dir: Path, archive_ids: list[str],
) -> Callable:
    def run(_log: Callable[..., None], progress: Callable[..., None]) -> dict:
        progress(0, 1, "Inspecting downloaded archives")
        plan = plan_removal(game, profile_dir, archive_ids)
        progress(1, 1, "Archive removal plan ready")
        return {"plan": plan}
    return run


def remove_runner(
    game: Any, profile_dir: Path, archive_ids: list[str],
    revision: str,
) -> Callable:
    def run(log: Callable[..., None], progress: Callable[..., None]) -> dict:
        from Utils.operations import acquire_game_operation, acquire_resource_operation

        with acquire_game_operation(
            game, "downloads.remove", owner="headless:downloads.remove",
        ), acquire_resource_operation(
            "downloads.settings", "downloads.remove",
            owner="headless:downloads.remove",
        ):
            plan, paths = _removal_plan(game, profile_dir, archive_ids)
            if plan["revision"] != revision:
                raise JobError("download_removal_plan_changed",
                               "The selected archives changed; inspect the plan again.",
                               {"plan": plan})
            removed: list[str] = []
            try:
                for index, (path, sidecars, token, sidecar_tokens) in enumerate(paths):
                    progress(index, len(paths), "Removing downloaded archives")
                    with _job_errors():
                        remove_archive(path, sidecars, token, sidecar_tokens)
                    removed.append(str(path))
                    log(f"Removed downloaded archive: {path.name}")
            except JobError as exc:
                if removed:
                    raise JobError(exc.name, str(exc),
                                   {**exc.details, "removed": removed}) from exc
                raise
            progress(len(paths), len(paths), "Downloaded archives removed")
            return {"removed": removed, "count": len(removed),
                    "total_bytes": plan["total_bytes"]}
    return run


@_job_errors()
def _move_plan(
    game: Any, profile_dir: Path, archive_ids: list[str], destination_id: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    from Utils.downloads.inventory import build_inventory
    from .download_settings import locations_snapshot

    if not profile_dir.is_dir() or profile_dir.is_symlink():
        raise JobError("profile_not_found",
                       "The selected profile is no longer available.",
                       {"profile": profile_dir.name})
    inventory = build_inventory(game, profile_dir)
    location = next((item for item in inventory["locations"]
                     if item["id"] == destination_id), None)
    if location is None:
        raise JobError("download_location_not_found",
                       "The destination is not an enabled download location.",
                       {"location_id": destination_id})
    try:
        destination = Path(location["path"]).resolve(strict=True)
        if not destination.is_dir():
            raise OSError("Destination is not a directory")
    except (OSError, RuntimeError, ValueError) as exc:
        raise JobError("download_location_unavailable",
                       "The destination download location is unavailable.",
                       {"location_id": destination_id, "reason": str(exc)}) from exc

    by_id = {item["id"]: item for item in inventory["archives"]}
    public: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    fingerprints: list[dict[str, Any]] = []
    target_names: set[str] = set()
    for archive_id in archive_ids:
        archive = by_id.get(archive_id)
        if archive is None:
            raise JobError("archive_not_found",
                           "The selected archive is no longer in download inventory.",
                           {"archive_id": archive_id})
        source = _validated_archive_path(inventory, archive)
        target = destination / source.name
        if source.name in target_names:
            raise JobError("download_move_target_conflict",
                           "Selected archives share a destination filename.",
                           {"name": source.name})
        target_names.add(source.name)
        entry = plan_move(source, target)
        source_tokens = entry["source_tokens"]
        target_tokens = entry["target_tokens"]
        same_location = entry["same_location"]
        collisions = move_collisions(entry)
        public.append({
            "id": archive_id, "name": source.name,
            "source": str(source), "destination": str(target),
            "size_bytes": source_tokens[0][3],
            "sidecars": [str(path) for path, token in
                         zip(entry["source_paths"][1:], source_tokens[1:])
                         if token is not None],
            "replaced_paths": collisions,
            "already_at_destination": same_location,
        })
        fingerprints.append({
            "id": archive_id, "source": str(source),
            "source_tokens": source_tokens, "target": str(target),
            "target_tokens": target_tokens,
        })
        entries.append(entry)
    payload = {
        "profile": str(profile_dir.resolve(strict=False)),
        "destination_id": destination_id,
        "locations_revision": locations_snapshot()["revision"],
        "hidden_revision": inventory["hidden_revision"],
        "archives": fingerprints,
    }
    revision = hashlib.sha256(json.dumps(
        payload, sort_keys=True, ensure_ascii=True).encode("ascii")).hexdigest()
    return ({
        "revision": revision, "profile": profile_dir.name,
        "destination": {"id": destination_id, "path": str(destination),
                        "label": location["label"]},
        "archives": public,
        "total_bytes": sum(item["size_bytes"] for item in public
                           if not item["already_at_destination"]),
        "collisions": [path for item in public for path in item["replaced_paths"]],
    }, entries)


def plan_move_runner(
    game: Any, profile_dir: Path, archive_ids: list[str], destination_id: str,
) -> Callable:
    def run(_log: Callable[..., None], progress: Callable[..., None]) -> dict:
        from Utils.operations import acquire_game_operation, acquire_resource_operation

        with acquire_game_operation(
            game, "downloads.move.plan", owner="headless:downloads.move.plan",
        ), acquire_resource_operation(
            "downloads.settings", "downloads.move.plan",
            owner="headless:downloads.move.plan",
        ):
            progress(0, 1, "Inspecting archive move")
            plan, _entries = _move_plan(
                game, profile_dir, archive_ids, destination_id)
            progress(1, 1, "Archive move plan ready")
            return {"plan": plan}
    return run


def move_runner(
    game: Any, profile_dir: Path, archive_ids: list[str],
    destination_id: str, revision: str, if_exists: str,
) -> Callable:
    def run(log: Callable[..., None], progress: Callable[..., None]) -> dict:
        from Utils.operations import acquire_game_operation, acquire_resource_operation

        with acquire_game_operation(
            game, "downloads.move", owner="headless:downloads.move",
        ), acquire_resource_operation(
            "downloads.settings", "downloads.move",
            owner="headless:downloads.move",
        ):
            plan, entries = _move_plan(
                game, profile_dir, archive_ids, destination_id)
            if plan["revision"] != revision:
                raise JobError("download_move_plan_changed",
                               "The archive move changed; inspect the plan again.",
                               {"plan": plan})
            if plan["collisions"] and if_exists == "fail":
                raise JobError("download_move_target_exists",
                               "The destination contains files that would be replaced.",
                               {"collisions": plan["collisions"]})
            moved: list[dict[str, str]] = []
            try:
                for index, entry in enumerate(entries):
                    progress(index, len(entries), "Moving downloaded archives")
                    if entry["same_location"]:
                        continue
                    result = move_archive(entry)
                    moved.append(result)
                    relocate_hidden_archive(result["source"], result["destination"])
                    log(f"Moved downloaded archive: {Path(result['source']).name}")
            except (ArchiveOperationError, JobError, OSError) as exc:
                if isinstance(exc, (ArchiveOperationError, JobError)):
                    name, details = exc.name, exc.details
                else:
                    name, details = "download_move_failed", {"reason": str(exc)}
                raise JobError(name, str(exc),
                               {**details, "moved": moved}) from exc
            progress(len(entries), len(entries), "Downloaded archives moved")
            return {"moved": moved, "count": len(moved),
                    "skipped": len(entries) - len(moved),
                    "replaced_paths": plan["collisions"] if if_exists == "replace" else []}
    return run
