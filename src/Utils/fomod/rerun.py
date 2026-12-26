"""Decide which FOMOD mods are worth reinstalling for the current load order."""

from __future__ import annotations

from pathlib import Path

from Utils.fomod.installer import (
    FLAG_OPT_SEP, iter_option_conditions, missing_present_members,
    option_has_present_member, option_met, prune_satisfied_conditions,
    satisfied_present_members)


def _recorded(meta) -> tuple:
    return (meta.fomod_pending_deps, meta.fomod_pending_baselined,
            meta.fomod_active_deps, meta.fomod_active_deps_seen)


def _save(meta_path: Path, meta, changes: dict) -> None:
    """Write *changes* unless the mod was reinstalled since *meta* was read."""
    from Nexus.nexus_meta import read_meta, set_meta_keys
    from Utils.mods.metadata import meta_file_lock
    try:
        with meta_file_lock(meta_path):
            if _recorded(read_meta(meta_path)) == _recorded(meta):
                set_meta_keys(meta_path, changes)
    except Exception:
        pass


def find_rerun_mods(staging: Path, names, enabled: set[str],
                    installed: set[str]) -> dict[str, tuple[str, list[str]]]:
    """Map each mod to flag to ``("pending"|"active", [plugin names])``.

    *enabled* and *installed* are lowercase plugin names. Reads, and may write,
    one meta.ini per mod, so call it off the UI thread.

      • ``fomodPendingDeps`` (UNSELECTED options' deps): flag when an AND-clause
        becomes FULLY present - a patch you skipped is now relevant. On the
        FIRST evaluation after a (re)install (``fomodPendingBaselined`` unset)
        clauses that ALREADY hold are pruned instead of fired: the wizard
        offered those patches against this very load order and the user
        declined them - an informed choice, not a change. Only a dep that
        appears AFTER install raises the flag.
      • ``fomodActiveDeps`` (SELECTED options' deps): flag when an AND-clause is
        NO LONGER fully present - a patch you installed is now orphaned (its
        required mod was removed/disabled). Gated on ``fomodActiveDepsSeen``:
        only a clause we have OBSERVED satisfied can go on to be "orphaned".
        A clause that was never satisfied was never a real gate (older
        installers recorded merely-Recommended patterns too), so it can't
        fire the flag on a mod whose dep mod was never installed at all.
    """
    from Nexus.nexus_meta import read_meta

    out: dict[str, tuple[str, list[str]]] = {}
    for name in names:
        meta_path = staging / name / "meta.ini"
        try:
            meta = read_meta(meta_path)
        except Exception:
            continue
        changes: dict = {}
        pending_raw = meta.fomod_pending_deps or ""
        if pending_raw and not meta.fomod_pending_baselined:
            pending_raw = prune_satisfied_conditions(pending_raw, enabled, installed)
            changes["fomodPendingDeps"] = pending_raw or None   # None removes the key
            changes["fomodPendingBaselined"] = "true"
        # Require at least one PRESENT member across the option (a non-">"
        # literal) so a condition that only needs something ABSENT - true almost
        # always - doesn't fire constantly.
        triggers: list[str] = []
        for _cond, alts in iter_option_conditions(pending_raw):
            if (option_met(alts, enabled, installed)
                    and option_has_present_member(alts)):
                triggers += [m for m in satisfied_present_members(alts, enabled, installed)
                             if m not in triggers]
        if triggers:
            out[name] = ("pending", triggers)
        else:
            # For an OR option, having ONE of its plugins is still valid - don't fire.
            seen_list = [c.strip() for c in (meta.fomod_active_deps_seen or "")
                         .split(FLAG_OPT_SEP) if c.strip()]
            seen = {c.lower() for c in seen_list}
            fire = False
            missing: list[str] = []
            for cond, alts in iter_option_conditions(meta.fomod_active_deps or ""):
                if option_met(alts, enabled, installed):
                    if cond.lower() not in seen:
                        seen.add(cond.lower())
                        seen_list.append(cond)
                        changes["fomodActiveDepsSeen"] = FLAG_OPT_SEP.join(seen_list)
                elif cond.lower() in seen:
                    fire = True
                    missing += [m for m in missing_present_members(alts, enabled)
                                if m not in missing]
            if fire:
                out[name] = ("active", missing)
        if changes:
            _save(meta_path, meta, changes)
    return out
