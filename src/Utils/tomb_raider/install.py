from __future__ import annotations

import shutil
from pathlib import Path

from Utils.ui import hooks


class VariationCancelled(RuntimeError):
    install_cancelled = True


def select_variation(root: Path, name: str, log_fn, *, interactive=True) -> None:
    def markers(directory):
        return {path.name.lower(): path for path in directory.iterdir()
                if path.is_file() and path.name.lower() in {"variation.txt", "variation.png"}}

    variations = []
    for path in sorted(root.rglob("*")):
        if (path.is_dir() and not path.is_symlink() and markers(path)
                and not any(path.is_relative_to(parent) for parent in variations)):
            variations.append(path)
    if not variations and markers(root):
        variations.append(root)
    if not variations:
        return
    options = [path.relative_to(root).as_posix() if path != root else name for path in variations]
    details = {}
    for path, label in zip(variations, options):
        files = markers(path)
        description = files.get("variation.txt")
        image = files.get("variation.png")
        details[label] = {
            "description": description.read_text(errors="replace")[:16000] if description else "",
            "image": str(image) if image else "",
        }
    if not hooks.has_choice_handler():
        raise RuntimeError(f"{name} requires a Tomb Raider mod variation selection.")
    selected = hooks.ask_choice("Tomb Raider mod variation",
                               f"Choose a variation of {name}.", options,
                               log_fn=log_fn, details=details)
    if selected is hooks.USE_DEFAULTS:
        selected = options[0]
    if selected not in options:
        raise VariationCancelled(f"Variation selection cancelled for {name}")
    chosen = variations[options.index(selected)]
    if chosen == root:
        for marker in markers(root).values():
            marker.unlink()
        log_fn(f"Selected Tomb Raider variation: {selected}")
        return
    payload = [(path, path.relative_to(chosen)) for path in chosen.rglob("*")
               if path.is_file() and path.name.lower() not in {"variation.txt", "variation.png"}]
    # The upstream package treats variant files relative to their own directory.
    # Move the selected payload out before clearing the variant directories.
    import tempfile
    with tempfile.TemporaryDirectory(prefix=".tr-variation-", dir=root.parent) as scratch:
        scratch = Path(scratch)
        for source, relative in payload:
            dest = root / relative
            if dest.exists() and not any(dest.is_relative_to(folder) for folder in variations):
                raise RuntimeError(f"Variation {selected} duplicates common file {relative}")
            temporary = scratch / relative
            temporary.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, temporary)
        for path in variations:
            shutil.rmtree(path)
        for _, relative in payload:
            dest = root / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(scratch / relative), dest)
    log_fn(f"Selected Tomb Raider variation: {selected}")
