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
    local d=$1 stat args arg script module="" base namespace line found=""
    local -a fields argv namespace_pids folders environment paths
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
            -m) module=${argv[args+1]}; [[ $module == run_qt ]] || return 1; break;;
            -*) return 1;;
            *) break;;
        esac
    done
    script=${argv[args]}
    if [[ -n $module ]]; then
        # Installed packages run the module, so look where Python would find it.
        folders=("$d/cwd")
        mapfile -d '' -t environment < "$d/environ" 2>/dev/null
        for line in "${environment[@]}"; do
            [[ $line == PYTHONPATH=* ]] || continue
            IFS=: read -r -a paths <<< "${line#*=}"
            for base in "${paths[@]}"; do
                [[ $base == /* ]] && folders+=("$d/root$base")
            done
        done
        base=$(readlink "$d/exe") || return 1
        base=${base##*/}
        folders+=("$d"/root/{app,usr,usr/local}/lib{,64}/{"${base%% *}",python3}/{site,dist}-packages)
    elif [[ ${script##*/} != run_qt.py ]]; then
        return 1
    elif [[ $script == /* ]]; then
        folders=("$d/root${script%/*}")
    elif [[ $script == */* ]]; then
        folders=("$d/cwd/${script%/*}")
    else
        folders=("$d/cwd")
    fi
    for base in "${folders[@]}"; do
        if [[ -f "$base/gui_qt/app.py" && -f "$base/Nexus/nxm_handler.py" ]]; then
            found=1
            break
        fi
    done
    [[ -n $found ]] || return 1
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


def _target(argv: list[bytes]) -> tuple[bytes, bool] | None:
    """Return what a Python command line runs, and whether it is a module."""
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
        elif arg == b"-m":
            return (argv[index + 1], True) if index + 1 < len(argv) else None
        elif arg.startswith(b"-"):
            return None
        else:
            break
    return (argv[index], False) if index < len(argv) else None


def _module_folders(process: bytes) -> list[bytes]:
    """Return the folders an installed package's Python would load modules from."""
    folders = [process + b"/cwd"]
    try:
        with open(process + b"/environ", "rb") as stream:
            environment = stream.read().split(b"\0")
    except OSError:
        environment = []
    for variable in environment:
        if variable.startswith(b"PYTHONPATH="):
            folders += [process + b"/root" + path
                        for path in variable.partition(b"=")[2].split(b":")
                        if path.startswith(b"/")]
    # The executable names the version; " (deleted)" follows it after an update.
    version = os.readlink(process + b"/exe").rpartition(b"/")[2].split(b" ")[0]
    folders += [b"/".join((process, b"root", prefix, library, python, packages))
                for prefix in (b"app", b"usr", b"usr/local")
                for library in (b"lib", b"lib64")
                for python in (version, b"python3")
                for packages in (b"site-packages", b"dist-packages")]
    return folders


def _started(process: bytes, uid: int) -> int | None:
    """Return the start time of an Amethyst process, matching the script's identify."""
    if os.stat(process).st_uid != uid:
        return None
    with open(process + b"/cmdline", "rb") as stream:
        target = _target(stream.read().removesuffix(b"\0").split(b"\0"))
    if target is None:
        return None
    script, is_module = target
    folder, _slash, name = script.rpartition(b"/")
    if is_module and script == b"run_qt":
        folders = _module_folders(process)
    elif not is_module and name == b"run_qt.py":
        folders = [process + (b"/root" if script.startswith(b"/") else b"/cwd/") + folder]
    else:
        return None
    if not any(os.path.isfile(base + b"/gui_qt/app.py")
               and os.path.isfile(base + b"/Nexus/nxm_handler.py") for base in folders):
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
