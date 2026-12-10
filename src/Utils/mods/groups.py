"""Profile-local mod groups; modlist order remains authoritative."""

from __future__ import annotations

from copy import deepcopy
from contextlib import contextmanager
import hashlib
import json


def group_state_revision(raw, groups) -> str:
    payload = json.dumps(groups, sort_keys=True, ensure_ascii=True).encode("ascii")
    return hashlib.sha256(raw + b"\0" + payload).hexdigest()


@contextmanager
def group_edit_state(modlist_path):
    from Utils.mods.modlist import modlist_lock, parse_modlist_text
    from Utils.profiles import state as profile_state

    with modlist_lock(modlist_path), profile_state._lock_for(modlist_path.parent):
        raw = modlist_path.read_bytes() if modlist_path.is_file() else b""
        state = profile_state.read_profile_state(modlist_path.parent)
        entries = parse_modlist_text(raw.decode("utf-8", errors="surrogateescape"))
        original = profile_state.read_mod_groups(modlist_path.parent, state)
        yield raw, state, entries, original


def save_group_edit(modlist_path, raw, state, entries, groups, *, validate=None):
    from Utils.atomic_write import write_atomic
    from Utils.mods.modlist import parse_modlist_text, write_modlist
    from Utils.profiles import state as profile_state

    groups = normalize_groups(groups, entries)
    entries = prioritize_leaders(with_group_headers(entries, groups), groups)
    entries = [entry for entry in entries if not entry.is_group_header]
    old_entries = parse_modlist_text(raw.decode("utf-8", errors="surrogateescape"))
    order_changed = entries != old_entries
    groups_changed = groups != profile_state.read_mod_groups(modlist_path.parent, state)
    existed = modlist_path.exists()
    if order_changed:
        if validate is not None:
            validate(old_entries, entries)
        write_modlist(modlist_path, entries)
    try:
        if groups_changed:
            profile_state.write_profile_state(modlist_path.parent, {**state, "mod_groups": groups})
    except BaseException:
        if order_changed:
            if existed:
                write_atomic(modlist_path, raw)
            else:
                modlist_path.unlink(missing_ok=True)
        raise
    return entries, groups, order_changed, groups_changed


def normalize_groups(raw, entries=None) -> dict[str, dict]:
    groups = {}
    if not isinstance(raw, dict):
        return groups
    entries = ([e for e in entries if not e.is_group_header]
               if entries is not None else None)
    positions = ({e.name: i for i, e in enumerate(entries)
                  if not e.is_separator} if entries is not None else None)
    claimed = set()
    for leader, value in raw.items():
        if not isinstance(leader, str) or not leader or not isinstance(value, dict):
            continue
        members = value.get("members")
        title = value.get("title")
        cosmetic = isinstance(title, str) and bool(title.strip())
        if not isinstance(members, list):
            continue
        members = list(dict.fromkeys(n for n in members
                                     if isinstance(n, str) and n and n != leader))
        if positions is not None:
            if (not cosmetic and leader not in positions) or (cosmetic and leader in positions):
                continue
            members = [n for n in members if n in positions]
            members.sort(key=positions.__getitem__)
        names = {leader, *members}
        if not members or names & claimed:
            continue
        if positions is not None:
            slots = [positions[n] for n in (members if cosmetic else names)]
            if max(slots) - min(slots) + 1 != len(slots):
                continue
        groups[leader] = {"members": members,
                          "collapsed": value.get("collapsed") is not False}
        if cosmetic:
            groups[leader]["title"] = title.strip()
        claimed.update(names)
    return groups


def with_group_headers(entries, groups):
    from Utils.mods.modlist import ModEntry
    existing = {e.name: e for e in entries if e.is_group_header}
    entries = [e for e in entries if not e.is_group_header]
    headers = {data["members"][0]: (leader, data)
               for leader, data in groups.items() if "title" in data}
    result = []
    for entry in entries:
        if entry.name in headers:
            leader, data = headers[entry.name]
            header = existing.get(leader)
            if header is None or header.group_title != data["title"]:
                header = ModEntry(leader, True, False, group_title=data["title"])
            result.append(header)
        result.append(entry)
    return result


def owners(groups) -> dict[str, str]:
    return {name: leader for leader, data in groups.items()
            for name in (leader, *data["members"])}


def blocks(entries, groups):
    membership = owners(groups)
    result = []
    for entry in entries:
        leader = membership.get(entry.name)
        if (leader and result
                and membership.get(result[-1][0].name) == leader):
            result[-1].append(entry)
        else:
            result.append([entry])
    return result


def prioritize_leaders(entries, groups):
    membership = owners(groups)
    result = []
    for block in blocks(entries, groups):
        leader = membership.get(block[0].name)
        if leader:
            result.extend(e for e in block if e.name == leader)
            result.extend(e for e in block if e.name != leader)
        else:
            result.extend(block)
    return result


def load_grouped_modlist(modlist_path):
    from Utils.mods.modlist import modlist_lock, read_modlist, write_modlist
    from Utils.profiles.state import read_mod_groups, write_mod_groups
    with modlist_lock(modlist_path):
        entries = read_modlist(modlist_path)
        original = read_mod_groups(modlist_path.parent)
        groups = normalize_groups(original, entries)
        ordered = prioritize_leaders(entries, groups)
        if ordered != entries:
            write_modlist(modlist_path, ordered)
        try:
            if groups != original:
                write_mod_groups(modlist_path.parent, groups)
        except Exception:
            if ordered != entries:
                write_modlist(modlist_path, entries)
            raise
        return ordered, groups


def expand_leaders(names, groups) -> set[str]:
    names = set(names)
    return names | {n for leader in names if leader in groups
                    for n in groups[leader]["members"]}


def detach(groups, names) -> dict[str, dict]:
    names = set(names)
    result = deepcopy(groups)
    for leader in list(result):
        if leader in names:
            del result[leader]
        else:
            result[leader]["members"] = [n for n in result[leader]["members"]
                                          if n not in names]
    return normalize_groups(result)


def rename_group_mod(groups, old, new) -> dict[str, dict]:
    if old == new:
        return deepcopy(groups)
    result = detach(groups, [new])
    if old in result:
        result[new] = result.pop(old)
    for data in result.values():
        data["members"] = [new if n == old else n for n in data["members"]]
    return normalize_groups(result)


def boundary_slot(entries, groups, slot, *, after=False) -> int:
    slot = max(0, min(len(entries), slot))
    membership = owners(groups)
    if 0 < slot < len(entries):
        leader = membership.get(entries[slot].name)
        if leader and membership.get(entries[slot - 1].name) == leader:
            step = 1 if after else -1
            while 0 < slot < len(entries):
                name = entries[slot if after else slot - 1].name
                if membership.get(name) != leader:
                    break
                slot += step
    return slot


def group_with(entries, groups, names, leader, reverse=False):
    membership = owners(groups)
    moving = expand_leaders(names, groups)
    if leader in moving or membership.get(leader, leader) != leader:
        return entries, groups
    available = {e.name: e for e in entries if not e.is_separator}
    if leader not in available or not moving or not moving <= available.keys():
        return entries, groups
    if any(available[n].locked for n in moving):
        return entries, groups
    moved = [e for e in entries if e.name in moving]
    rest = [e for e in entries if e.name not in moving]
    result = detach(groups, moving)
    target = {leader, *result.get(leader, {}).get("members", [])}
    slots = [i for i, e in enumerate(rest) if e.name in target]
    at = min(slots) if reverse else max(slots) + 1
    rest[at:at] = moved
    result[leader] = {**groups.get(leader, {}),
                      "members": [e.name for e in rest
                                  if e.name in (target | moving) - {leader}
                                  and not e.is_group_header],
                      "collapsed": True}
    return rest, normalize_groups(result, rest)


def relocate(entries, groups, names, slot, *, retain=None):
    moving = expand_leaders(names, groups)
    block = [e for e in entries if e.name in moving]
    if not block or any(e.locked and not e.is_separator for e in block):
        return entries, groups
    if retain is None:
        slot = boundary_slot(entries, groups, slot, after=True)
    result = deepcopy(groups)
    for leader, data in list(result.items()):
        if leader not in moving and leader != retain:
            data["members"] = [n for n in data["members"] if n not in moving]
    at = slot - sum(e.name in moving for e in entries[:slot])
    rest = [e for e in entries if e.name not in moving]
    rest[at:at] = block
    return rest, normalize_groups(result, rest)


def move_into_group(entries, groups, names, leader, slot):
    moving = expand_leaders(names, groups)
    available = {e.name: e for e in entries if not e.is_separator}
    if (leader not in groups or leader in moving or not moving
            or not moving <= available.keys() or any(available[n].locked for n in moving)):
        return entries, groups
    target = {leader, *groups[leader]["members"]}
    positions = [i for i, e in enumerate(entries) if e.name in target]
    slot = max(min(positions) + 1, min(slot, max(positions) + 1))
    at = slot - sum(e.name in moving for e in entries[:slot])
    rest = [e for e in entries if e.name not in moving]
    rest[at:at] = [e for e in entries if e.name in moving]
    result = detach(groups, moving)
    member_names = (target | moving) - {leader}
    result[leader] = {
        **groups[leader],
        "members": [e.name for e in rest if e.name in member_names
                    and not e.is_group_header],
        "collapsed": groups[leader]["collapsed"],
    }
    return rest, normalize_groups(result, rest)


def promote(groups, leader, new):
    if leader not in groups or new not in groups[leader]["members"]:
        return groups
    result = deepcopy(groups)
    data = result.pop(leader)
    data["members"] = ([] if "title" in data else [leader]) + [
        n for n in data["members"] if n != new]
    data.pop("title", None)
    result[new] = data
    return result


def ungroup(entries, groups, names, reverse=False):
    names = set(names)
    result = detach(groups, names)
    rest = list(entries)
    for leader, data in groups.items():
        if leader in names:
            continue
        leaving = names & set(data["members"])
        if not leaving or leader not in result:
            continue
        moving = [e for e in rest if e.name in leaving]
        rest = [e for e in rest if e.name not in leaving]
        staying = {leader, *result[leader]["members"]}
        slots = [i for i, e in enumerate(rest) if e.name in staying]
        at = min(slots) if reverse else max(slots) + 1
        rest[at:at] = moving
    return rest, normalize_groups(result, rest)


def reconcile_profile_groups(profile_dir, entries, *, renames=()):
    from Utils.profiles.state import read_mod_groups, write_mod_groups
    original = read_mod_groups(profile_dir)
    groups = original
    for old, new in renames:
        groups = rename_group_mod(groups, old, new)
    groups = normalize_groups(groups, entries)
    if groups != original:
        write_mod_groups(profile_dir, groups)
    return groups


def copy_complete_groups(source_profile, target_profile, name_map, *, source_groups=None):
    from Utils.mods.modlist import modlist_lock, read_modlist, write_modlist
    from Utils.profiles.state import read_mod_groups, write_mod_groups
    if source_groups is None:
        source_groups = read_mod_groups(source_profile)
    preserved = set()
    modlist_path = target_profile / "modlist.txt"
    with modlist_lock(modlist_path):
        original_entries = read_modlist(modlist_path)
        entries = list(original_entries)
        original = read_mod_groups(target_profile)
        target = deepcopy(original)
        claimed = owners(original)
        by_name = {e.name: e for e in entries if not e.is_separator}
        for leader, data in source_groups.items():
            cosmetic = "title" in data
            source_names = set(data["members"]) if cosmetic else {leader, *data["members"]}
            if not source_names <= name_map.keys():
                continue
            mapped = {name_map[n] for n in source_names}
            new_leader = leader if cosmetic else name_map[leader]
            if (len(mapped) != len(source_names) or not mapped <= by_name.keys()
                    or any(claimed.get(n) not in (None, new_leader) for n in mapped)):
                continue
            members = [name_map[n] for n in data["members"]]
            members.extend(n for n in target.get(new_leader, {}).get("members", [])
                           if n not in mapped and n in by_name)
            block_names = set(members) if cosmetic else {new_leader, *members}
            block = [by_name[n] for n in (members if cosmetic else (new_leader, *members))]
            at = next(i for i, e in enumerate(entries) if e.name in block_names)
            remaining = [e for e in entries if e.name not in block_names]
            remaining[at:at] = block
            old_positions = {e.name: i for i, e in enumerate(entries)}
            if any(e.locked and not e.is_separator
                   and old_positions[e.name] != i
                   for i, e in enumerate(remaining) if e.name in block_names):
                continue
            entries = remaining
            target[new_leader] = {
                "members": members,
                "collapsed": target.get(new_leader, data)["collapsed"],
            }
            if cosmetic:
                target[new_leader]["title"] = data["title"]
            claimed.update({n: new_leader for n in block_names})
            preserved.add(leader)
        target = normalize_groups(target, entries)
        if entries != original_entries:
            write_modlist(modlist_path, entries)
        try:
            if target != original:
                write_mod_groups(target_profile, target)
        except Exception:
            if entries != original_entries:
                write_modlist(modlist_path, original_entries)
            raise
    return preserved
