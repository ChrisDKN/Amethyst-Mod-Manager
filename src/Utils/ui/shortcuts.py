from __future__ import annotations

from functools import partial

from PySide6.QtCore import Qt, QKeyCombination
from PySide6.QtGui import QKeySequence

from . import shortcut_bindings
from .shortcut_bindings import (
    ShortcutDefinition, SHORTCUT_DEFINITIONS, MOUSE_ACTION_IDS, shortcut_definitions,
)


_EDITABLE_MODIFIERS = (
    Qt.ControlModifier | Qt.AltModifier |
    Qt.ShiftModifier | Qt.MetaModifier
)
_MAX_MOUSE_BUTTON = Qt.ExtraButton24.value
_RESERVED_KEYS = {
    0, Qt.Key_unknown.value, Qt.Key_Escape.value,
    Qt.Key_Control.value, Qt.Key_Shift.value, Qt.Key_Alt.value,
    Qt.Key_Meta.value, Qt.Key_AltGr.value,
}


def shortcut_from_parts(modifiers: int, key: int) -> str:
    """Return one portable Qt key sequence from modifier/key integer values."""
    if (key in _RESERVED_KEYS
            or modifiers & ~_EDITABLE_MODIFIERS.value):
        return ""
    try:
        combination = QKeyCombination(
            Qt.KeyboardModifier(modifiers), Qt.Key(key))
        return QKeySequence(combination).toString(QKeySequence.PortableText)
    except (TypeError, ValueError):
        return ""


def shortcut_parts(sequence: str) -> "tuple[int, int] | None":
    """Return ``(modifiers, key)`` for a valid single-stroke sequence."""
    try:
        parsed = QKeySequence.fromString(
            str(sequence), QKeySequence.PortableText)
        if parsed.isEmpty() or parsed.count() != 1:
            return None
        combination = parsed[0]
        modifiers = combination.keyboardModifiers().value
        key = combination.key().value
        if (key in _RESERVED_KEYS
                or modifiers & ~_EDITABLE_MODIFIERS.value):
            return None
        return modifiers, key
    except (TypeError, ValueError):
        return None


def normalise_shortcut(sequence: str) -> str:
    parts = shortcut_parts(sequence)
    return shortcut_from_parts(*parts) if parts is not None else ""


def shortcut_identity(sequence: str) -> "tuple[int, int] | None":
    """Comparable identity; Return and keypad Enter count as one shortcut."""
    parts = shortcut_parts(sequence)
    if parts is None:
        return None
    modifiers, key = parts
    if key in (Qt.Key_Return.value, Qt.Key_Enter.value):
        key = Qt.Key_Return.value
    return modifiers, key


def shortcut_key_text(key: int) -> str:
    return shortcut_from_parts(Qt.NoModifier.value, key)


def shortcut_modifier_text(modifiers: int) -> str:
    if not modifiers:
        return ""
    sequence = shortcut_from_parts(modifiers, Qt.Key_A.value)
    return sequence.rsplit("+", 1)[0] if "+" in sequence else ""


def mouse_shortcut_from_parts(modifiers: int, button: int) -> str:
    """Return a mouse binding, excluding the reserved left/right buttons."""
    if (button < Qt.MiddleButton.value or button > _MAX_MOUSE_BUTTON
            or button & (button - 1)
            or modifiers & ~_EDITABLE_MODIFIERS.value):
        return ""
    prefix = shortcut_modifier_text(modifiers)
    name = f"Mouse {button.bit_length()}"
    return f"{prefix}+{name}" if prefix else name


def mouse_shortcut_parts(sequence: str) -> "tuple[int, int] | None":
    head, marker, number = str(sequence).strip().rpartition("Mouse ")
    if not marker or not number.isdigit():
        return None
    mouse_number = int(number)
    if not 3 <= mouse_number <= _MAX_MOUSE_BUTTON.bit_length():
        return None
    modifiers = Qt.NoModifier.value
    if head:
        if not head.endswith("+"):
            return None
        parsed = shortcut_parts(f"{head}A")
        if parsed is None or parsed[1] != Qt.Key_A.value:
            return None
        modifiers = parsed[0]
    button = 1 << (mouse_number - 1)
    return ((modifiers, button)
            if mouse_shortcut_from_parts(modifiers, button) else None)


def mouse_shortcut_button_text(button: int) -> str:
    return mouse_shortcut_from_parts(Qt.NoModifier.value, button)


def binding_from_parts(kind: str, modifiers: int, input_value: int) -> str:
    if kind == "mouse":
        return mouse_shortcut_from_parts(modifiers, input_value)
    if kind == "keyboard":
        return shortcut_from_parts(modifiers, input_value)
    return ""


def binding_parts(sequence: str) -> "tuple[str, int, int] | None":
    mouse = mouse_shortcut_parts(sequence)
    if mouse is not None:
        return "mouse", *mouse
    keyboard = shortcut_parts(sequence)
    if keyboard is not None:
        return "keyboard", *keyboard
    return None


def normalise_binding(sequence: str) -> str:
    parts = binding_parts(sequence)
    return binding_from_parts(*parts) if parts is not None else ""


def binding_identity(sequence: str) -> "tuple[str, int, int] | None":
    parts = binding_parts(sequence)
    if parts is None:
        return None
    kind, modifiers, input_value = parts
    if (kind == "keyboard"
            and input_value in (Qt.Key_Return.value, Qt.Key_Enter.value)):
        input_value = Qt.Key_Return.value
    return kind, modifiers, input_value


def binding_input_text(kind: str, input_value: int) -> str:
    if kind == "mouse":
        return mouse_shortcut_button_text(input_value)
    if kind == "keyboard":
        return shortcut_key_text(input_value)
    return ""


shortcut_defaults = partial(shortcut_bindings.shortcut_defaults, normalise_binding)
duplicate_groups = partial(shortcut_bindings.duplicate_groups, identify=binding_identity)
validated_shortcuts = partial(
    shortcut_bindings.validated_shortcuts, normalize=normalise_binding, identify=binding_identity)
load_shortcuts = partial(
    shortcut_bindings.load_shortcuts, normalize=normalise_binding, identify=binding_identity)
