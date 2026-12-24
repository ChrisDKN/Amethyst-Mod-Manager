from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path


# Run the same scan on the host for Flatpak, without requiring host Python.
_SCRIPT = r'''
own_namespace=$1
own_pid=$2
mode=$3
sig=$4
shift 4

identify() {
    local d=$1 stat args arg script base namespace line
    local -a fields argv namespace_pids
    [[ -O "$d" ]] || return 1
    # Splitting stat is slow in bash, so rule out other programs by name first.
    mapfile -d '' -t argv < "$d/cmdline" 2>/dev/null || return 1
    [[ ${argv[0]##*/} =~ ^python([0-9]+(\.[0-9]+)*)?$ ]] || return 1
    IFS= read -r stat < "$d/stat" 2>/dev/null || return 1
    read -r -a fields <<< "${stat##*) }"
    [[ ${fields[0]} != Z && ${fields[0]} != X ]] || return 1
    started=${fields[19]}
    [[ $started =~ ^[0-9]+$ ]] || return 1
    args=1
    while (( args < ${#argv[@]} )); do
        arg=${argv[args]}
        case "$arg" in
            -u|-B|-E|-s|-S|-I|-O|-OO|-P) ((args+=1));;
            -W|-X) ((args+=2));;
            --) ((args+=1)); break;;
            -*) return 1;;
            *) break;;
        esac
    done
    script=${argv[args]}
    [[ ${script##*/} == run_qt.py ]] || return 1
    if [[ $script == /* ]]; then
        base="$d/root${script%/*}"
    elif [[ $script == */* ]]; then
        base="$d/cwd/${script%/*}"
    else
        base="$d/cwd"
    fi
    [[ -f "$base/gui_qt/app.py" && -f "$base/Nexus/nxm_handler.py" ]] || return 1
    namespace=$(readlink "$d/ns/pid") || return 1
    if [[ $namespace == "$own_namespace" ]]; then
        while IFS= read -r line; do
            if [[ $line == NSpid:* ]]; then
                read -r -a namespace_pids <<< "$line"
                [[ ${namespace_pids[-1]} == "$own_pid" ]] && return 1
                break
            fi
        done < "$d/status"
    fi
    return 0
}

if [[ $mode == scan ]]; then
    [[ -d /proc/self ]] || exit 1
    for d in /proc/[0-9]*; do
        if identify "$d"; then
            printf '%s:%s\n' "${d##*/}" "$started"
        fi
    done
else
    failed=0
    for identity do
        pid=${identity%%:*}
        expected=${identity#*:}
        [[ $pid =~ ^[0-9]+$ && $expected =~ ^[0-9]+$ && $pid -gt 1 ]] || exit 1
        if identify "/proc/$pid" && [[ $started == "$expected" ]]; then
            if ! kill -"$sig" "$pid" 2>/dev/null; then
                if identify "/proc/$pid" && [[ $started == "$expected" ]]; then
                    printf 'Could not terminate Amethyst process %s\n' "$pid" >&2
                    failed=1
                fi
            fi
        fi
    done
    exit "$failed"
fi
'''


_PYTHON = re.compile(rb"python([0-9]+(\.[0-9]+)*)?")
_FLAGS = {b"-u", b"-B", b"-E", b"-s", b"-S", b"-I", b"-O", b"-OO", b"-P"}


@dataclass(frozen=True)
class Instance:
    pid: int
    started: int


def _in_flatpak() -> bool:
    return Path("/.flatpak-info").is_file()


def _script_path(argv: list[bytes]) -> bytes | None:
    """Return the script a Python command line runs, or None if it runs none."""
    if not argv or not _PYTHON.fullmatch(argv[0].rsplit(b"/", 1)[-1]):
        return None
    index = 1
    while index < len(argv):
        arg = argv[index]
        if arg in _FLAGS:
            index += 1
        elif arg in (b"-W", b"-X"):
            index += 2
        elif arg == b"--":
            index += 1
            break
        elif arg.startswith(b"-"):
            return None
        else:
            break
    return argv[index] if index < len(argv) else None


def _started(process: bytes, uid: int) -> int | None:
    """Return the start time of an Amethyst process, matching the script's identify."""
    if os.stat(process).st_uid != uid:
        return None
    with open(process + b"/cmdline", "rb") as stream:
        script = _script_path(stream.read().removesuffix(b"\0").split(b"\0"))
    if script is None:
        return None
    folder, _slash, name = script.rpartition(b"/")
    if name != b"run_qt.py":
        return None
    base = process + (b"/root" if script.startswith(b"/") else b"/cwd/") + folder
    if not (os.path.isfile(base + b"/gui_qt/app.py")
            and os.path.isfile(base + b"/Nexus/nxm_handler.py")):
        return None
    with open(process + b"/stat", "rb") as stream:
        fields = stream.read().rpartition(b") ")[2].split()
    return None if fields[0] in (b"Z", b"X") else int(fields[19])


def _scan() -> list[Instance]:
    """Find other Amethyst processes without starting a shell."""
    try:
        own = os.fsencode(os.readlink("/proc/self"))
        names = os.listdir(b"/proc")
    except OSError as exc:
        raise RuntimeError(f"Could not check Amethyst processes: {exc}") from exc
    found = []
    uid = os.geteuid()
    for name in names:
        if not name.isdigit() or name == own:
            continue
        try:
            started = _started(b"/proc/" + name, uid)
        except (OSError, ValueError, IndexError):
            continue
        if started is not None:
            found.append(Instance(int(name), started))
    return found


def _run(mode: str, instances=(), sig: int = 0) -> str:
    from Utils.environment.xdg import host_env

    command = ["bash", "-c", _SCRIPT, "amethyst-instance-check",
               os.readlink("/proc/self/ns/pid"), str(os.getpid()), mode, str(sig),
               *(f"{item.pid}:{item.started}" for item in instances)]
    if _in_flatpak():
        command = ["flatpak-spawn", "--host", *command]
    try:
        result = subprocess.run(command, capture_output=True, text=True,
                                timeout=5, env=host_env())
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Could not check Amethyst processes: {exc}") from exc
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "Amethyst process check failed")
    return result.stdout


def running_instances() -> list[Instance]:
    if _in_flatpak():
        found = [Instance(*(int(part) for part in line.split(":")))
                 for line in _run("scan").splitlines()]
    else:
        found = _scan()
    return sorted(found, key=lambda item: item.pid)


def terminate_instances(instances: list[Instance]) -> None:
    remaining = set(instances) & set(running_instances())
    for sig, grace in ((15, 3.0), (9, 2.0)):
        if not remaining:
            return
        _run("signal", remaining, sig)
        deadline = time.monotonic() + grace
        while remaining and time.monotonic() < deadline:
            time.sleep(0.1)
            remaining &= set(running_instances())
    if remaining:
        raise RuntimeError("Amethyst processes are still running: "
                           + ", ".join(str(item.pid) for item in remaining))
