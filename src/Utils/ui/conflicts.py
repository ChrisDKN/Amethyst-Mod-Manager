"""File-level conflict computation for the toolkit-neutral conflicts view.

Given a mod, produces three lists of the files it provides plus a tint set:
  - files_win        : (path, "modA, modB")  - this mod overrides those mods here
  - files_lose       : (path, winning_mod)   - this mod is overridden here
  - files_no_conflict: [path]                - no other enabled mod provides it
  - bsa_win_paths    : {path}                - win rows beating archive contents
                        only; the UI tints these cyan like the archive rows

Both loose files and BSA/BA2 archive contents are projected from one immutable
Filegraph snapshot (BSA rows are prefixed ``archive.bsa : inner/path``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from Utils.games.conflict_blacklist import path_is_ignored
from Utils.filegraph.constants import FLAG_CONFLICT_IGNORED

# Rows whose path looks like ``archive.bsa : inner/path`` (or .ba2/.pak) come from an archive.
BSA_ROW_RE = re.compile(r"^[^/\\:]+\.(?:bsa|ba2|pak)\s+:\s", re.IGNORECASE)


@dataclass(frozen=True)
class ConflictPartners:
    loose_beats: frozenset[str]
    loose_beaten_by: frozenset[str]
    archive_beats: frozenset[str]
    archive_beaten_by: frozenset[str]


def _stack_owners(names) -> list[str]:
    """Provider owners in load order, each mod once at its highest occurrence.

    Follows Mod Organizer 2: a mod that provides a path more than once sits
    at its highest position, so a stack A < B < A means A beats B and B
    never beats A.
    """
    names = list(names)
    last = {name: index for index, name in enumerate(names)}
    return [name for index, name in enumerate(names) if last[name] == index]


def all_conflict_partners(snapshot, mod_name: str) -> ConflictPartners:
    """MO2-style conflict partners: every provider of every file of the mod.

    Unlike the chain edges used by the per-file views (only direct neighbours
    in each provider stack), this considers ALL other providers of each of the
    mod's files: for a stack A (wins) > B > C, selecting B reports A (beats B)
    and C (beaten by B); selecting A reports B and C; selecting C reports A
    and B.
    """
    loose_beats: set[str] = set()
    loose_beaten_by: set[str] = set()
    archive_beats: set[str] = set()
    archive_beaten_by: set[str] = set()
    for file in (*snapshot.mod_files(mod_name), *snapshot.archive_files(mod_name)):
        if file.flags & FLAG_CONFLICT_IGNORED:
            continue
        if file.provider_kind != "archive_member" and not file.deployable:
            continue
        ns = file.namespace
        owners = _stack_owners(
            p.mod_name
            for p in snapshot.providers(
                file.target, file.destination_key, namespace=ns)
        )
        if mod_name not in owners:
            continue
        idx = owners.index(mod_name)
        lower = set(owners[:idx])
        higher = set(owners[idx + 1:])
        if ns == "archive":
            archive_beats |= lower
            archive_beaten_by |= higher
        else:
            loose_beats |= lower
            loose_beaten_by |= higher
        if ns == "normal":
            root_owners = {
                p.mod_name
                for p in snapshot.providers(
                    file.target, file.destination_key, namespace="root")
            }
            loose_beaten_by |= root_owners - {mod_name}
        elif ns == "root":
            normal_owners = {
                p.mod_name
                for p in snapshot.providers(
                    file.target, file.destination_key, namespace="normal")
            }
            loose_beats |= normal_owners - {mod_name}
        if snapshot.loose_beats_archive:
            if ns == "archive":
                normal_owners = {
                    p.mod_name
                    for p in snapshot.providers(
                        file.target, file.destination_key, namespace="normal")
                }
                archive_beaten_by |= normal_owners - {mod_name}
            elif ns == "normal":
                archive_owners = {
                    p.mod_name
                    for p in snapshot.providers(
                        file.target, file.destination_key, namespace="archive")
                }
                archive_beats |= archive_owners - {mod_name}
    return ConflictPartners(
        loose_beats=frozenset(loose_beats),
        loose_beaten_by=frozenset(loose_beaten_by),
        archive_beats=frozenset(archive_beats),
        archive_beaten_by=frozenset(archive_beaten_by),
    )


def _compute_snapshot_conflicts(
    mod_name: str, snapshot, data_prefix: str = "", ignore_rules=None,
    *, structured: bool = False,
):
    """File-level projection from one immutable graph generation."""
    files_win: list[tuple[str, str | list[str]]] = []
    files_lose: list[tuple[str, str]] = []
    files_no_conflict: list[str] = []
    archive_only: set[str] = set()
    identity_wins: set[str] = set()
    identity_losses: set[str] = set()
    for edge in snapshot.conflict_state().edges:
        if edge.kind != "identity":
            continue
        if edge.winner == mod_name:
            identity_wins.add(edge.loser)
        elif edge.loser == mod_name:
            identity_losses.add(edge.winner)

    def _owners(providers):
        return _stack_owners(provider.mod_name for provider in providers)

    data_prefix = str(data_prefix or "").replace("\\", "/").strip("/")
    data_prefix_lower = data_prefix.lower()

    def _display(file) -> str:
        if file.provider_kind == "archive_member":
            key = file.destination_key
            if isinstance(key, (bytes, bytearray)):
                key = bytes(key).decode("utf-8", "surrogateescape")
            key = str(key or "")
            if key.startswith("pak:") and key != (file.legacy_rel or ""):
                return key
        legacy = (file.legacy_rel or file.source).replace("\\", "/")
        destination = file.destination.replace("\\", "/")
        if file.namespace == "root":
            prefix = data_prefix_lower + "/" if data_prefix_lower else ""
            if prefix and legacy.lower().startswith(prefix):
                return legacy[len(prefix):]
            return legacy
        expected = (
            f"{data_prefix}/{legacy}" if data_prefix and legacy else
            data_prefix or legacy
        )
        # Ordinary Data-domain candidates retain the old filemap-relative
        # display. A real routing transform (UE/custom/Witcher) remains in
        # final game-root coordinates, matching the old conflict key view.
        return legacy if destination.lower() == expected.lower() else destination

    files = (*snapshot.mod_files(mod_name), *snapshot.archive_files(mod_name))
    for file in files:
        source_path = (file.legacy_rel or file.source).replace("\\", "/")
        if ignore_rules and path_is_ignored(source_path, ignore_rules):
            continue
        display = _display(file)
        if not display:
            continue
        if file.provider_kind == "archive_member":
            archive = file.source.replace("\\", "/").rsplit("/", 1)[-1]
            display = f"{archive} : {display}"
        if file.flags & FLAG_CONFLICT_IGNORED:
            files_no_conflict.append(display)
            continue
        is_archive = file.provider_kind == "archive_member"
        if not is_archive and not file.deployable:
            # The retired index still listed disabled Mod Files rows, while the
            # resolved map had no winner for them. Preserve that diagnostic in
            # Show Conflicts without making the raw file a graph provider.
            files_lose.append((display, "(no winner - disabled?)"))
            continue
        by_namespace = {
            namespace: snapshot.providers(
                file.target, file.destination_key, namespace=namespace)
            for namespace in ("normal", "root", "archive")
        }
        owners = {
            namespace: _owners(providers)
            for namespace, providers in by_namespace.items()
        }
        active_candidate = any(
            provider.candidate_id == file.candidate_id
            for providers in by_namespace.values()
            for provider in providers
        )
        # Follows Mod Organizer 2: every lower provider of the file counts,
        # not just the adjacent one.  Keep the provider namespaces on each
        # edge.  A mod can provide the same destination from both a loose
        # file and an archive; folding those into one owner-only edge makes
        # its archive row inherit the loose row's result (and vice versa).
        direct: list[tuple[str, str, str, str, str]] = []
        for namespace, kind in (("normal", "loose"), ("root", "loose"),
                                ("archive", "archive")):
            stack = owners[namespace]
            direct.extend(
                (stack[i], stack[j], kind, namespace, namespace)
                for i in range(len(stack))
                for j in range(i + 1, len(stack))
                if stack[i] != stack[j]
            )
        if owners["normal"] and owners["root"]:
            root_winner = owners["root"][-1]
            direct.extend(
                (loser, root_winner, "loose", "normal", "root")
                for loser in owners["normal"]
                if loser != root_winner
            )
        if (snapshot.loose_beats_archive
                and owners["archive"] and owners["normal"]):
            normal_winner = owners["normal"][-1]
            direct.extend(
                (loser, normal_winner, "loose_archive", "archive", "normal")
                for loser in owners["archive"]
                if loser != normal_winner
            )

        beaten: dict[str, str] = {
            loser: kind
            for loser, winner, kind, _loser_namespace, winner_namespace in direct
            if (winner == mod_name and winner_namespace == file.namespace
                and loser != mod_name)
        }
        destination_involved = any(
            (loser == mod_name and loser_namespace == file.namespace)
            or (winner == mod_name and winner_namespace == file.namespace)
            for (loser, winner, _kind, loser_namespace,
                 winner_namespace) in direct)
        if not destination_involved and file.conflict_status:
            for loser in identity_wins:
                beaten.setdefault(loser, "identity")
        if beaten:
            partners = sorted(beaten)
            files_win.append((display, partners if structured else ", ".join(partners)))
            if all(beaten[partner] == "loose_archive" for partner in partners):
                archive_only.add(display)

        winner = owners[file.namespace][-1] if owners[file.namespace] else None
        if file.namespace == "normal" and owners["root"]:
            winner = owners["root"][-1]
        elif (file.namespace == "archive" and snapshot.loose_beats_archive
              and owners["normal"] and owners["normal"][-1] != mod_name):
            winner = owners["normal"][-1]
        if winner is not None and winner != mod_name:
            files_lose.append((display, winner))
        elif (not destination_involved and file.conflict_status < 0
              and identity_losses):
            files_lose.append((display, sorted(identity_losses)[-1]))
        elif not is_archive and not active_candidate and not beaten:
            files_lose.append((display, "(no winner - disabled?)"))
        elif is_archive and not active_candidate and winner is None:
            # The retired archive view omitted an inactive archive member when
            # no other archive/loose provider won that path.
            continue
        elif not beaten:
            files_no_conflict.append(display)
    files_win.sort(key=lambda row: row[0].lower())
    files_lose.sort(key=lambda row: row[0].lower())
    files_no_conflict.sort(key=str.lower)
    return files_win, files_lose, files_no_conflict, archive_only


def compute_mod_conflicts(
    mod_name: str, *, snapshot, data_prefix: str = "", ignore_rules=None,
    structured: bool = False,
):
    """Return file-level conflicts from a required pinned snapshot."""
    if snapshot is None:
        raise RuntimeError("Show Conflicts requires a published Filegraph snapshot")
    return _compute_snapshot_conflicts(
        mod_name, snapshot, data_prefix, ignore_rules,
        structured=structured)
