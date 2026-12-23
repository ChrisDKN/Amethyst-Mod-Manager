"""Modlist delegate - paints rows for the QTreeView.

Graduates the spike's painting onto the multi-column model:
  - separator rows: full-width band + bold label
  - Name column: conflict strip, checkbox, lock glyph, elided name
  - other columns: plain text via the base delegate

Colours come from the active palette so themes carry over.
"""

from __future__ import annotations

from functools import lru_cache

from gui_qt.runtime.row_flags import RowFlag, flag_icon, flag_tip, row_flags

from PySide6.QtCore import (
    Qt, QRect, QSize, QEvent, QPersistentModelIndex, QT_TRANSLATE_NOOP,
)
from PySide6.QtGui import (
    QColor, QFont, QFontMetrics, QPen, QBrush, QLinearGradient,
)
from PySide6.QtWidgets import QStyledItemDelegate, QStyle, QToolTip

from Utils.filegraph.constants import ARCHIVE_CONFLICT_INTERNAL
from gui_qt.appearance.theme import bind_theme, _c, qc, qc_contrast, link_on
from gui_qt.appearance.icons import icon
from gui_qt.widgets.tooltips import InteractiveTooltip, wrap_tooltip
from gui_qt.modlist.model import (
    EntryRole, ConflictRole, BsaConflictRole, UuidConflictRole, FlagsRole,
    HighlightRole, ContentRole,
    COL_NAME, COL_FLAGS, COL_CONFLICTS, COL_VERSION, COL_PRIORITY, COL_CONTENT,
)
from gui_qt.modlist.content import BADGE_LABELS
from gui_qt.modlist.data import (
    FLAG_UPDATE, FLAG_ENDORSED, FLAG_ROOT, FLAG_MODIFIED_MF, FLAG_MISSING_REQS,
    FLAG_COLLECTION_BUNDLED, FLAG_COLLECTION_PATCHED, FLAG_NOTE, FLAG_XEDIT,
    FLAG_BUNDLE, FLAG_MODIO_UPDATE, FLAG_PRERTX, FLAG_ROOT_RULE,
    FLAG_RERUN_FOMOD, FLAG_THUNDERSTORE_UPDATE, FLAG_HEXIUM_UPDATE, FLAG_SKSE_INCOMPATIBLE, FLAG_SYMLINK, FLAG_PROVIDER_UPDATE,
)

# Flag bit → icon filename, painted left-to-right in the Flags column, in the
# SAME order as the Tk modlist (gui/modlist_panel.py ~2878): note, bundle,
# missing-reqs, update, modio-update, endorsed, info (pre-RTX OR collection -
# mutually exclusive, handled in _flag_icons), modified-MF, xEdit, root.
_FLAG_ICONS = [
    (FLAG_NOTE, "note.png"),
    (FLAG_SYMLINK, "symlink.png"),
    (FLAG_BUNDLE, "bundle_settings.png"),
    (FLAG_SKSE_INCOMPATIBLE, "error.png"),
    (FLAG_MISSING_REQS, "warning.png"),
    (FLAG_RERUN_FOMOD, "rerun_fomod.png"),
    (FLAG_UPDATE, "update.png"),
    (FLAG_MODIO_UPDATE, "update_modio.png"),
    (FLAG_THUNDERSTORE_UPDATE, "update_thunderstore.png"),
    (FLAG_HEXIUM_UPDATE, "update_hexium.png"),
    (FLAG_PROVIDER_UPDATE, "update.png"),
    (FLAG_ENDORSED, "endorsed.png"),
    # info.png: pre-RTX OR collection bundled/patched - only ONE ever paints (see
    # _flag_icons). The hover tooltip distinguishes which.
    (FLAG_PRERTX, "info.png"),
    (FLAG_COLLECTION_BUNDLED, "info.png"),
    (FLAG_COLLECTION_PATCHED, "info.png"),
    (FLAG_MODIFIED_MF, "eye2_white.png"),
    (FLAG_XEDIT, "brush.png"),
    # root.png: meta root_folder OR a custom root-routing rule (same icon).
    (FLAG_ROOT, "root.png"),
    (FLAG_ROOT_RULE, "root.png"),
]

_MONO_FLAG_ICONS = {"symlink.png", "bundle_settings.png", "root.png", "eye2_white.png"}

# The info-icon flags, in precedence order (Tk: pre-RTX wins, else collection).
_INFO_FLAGS = (FLAG_PRERTX, FLAG_COLLECTION_BUNDLED, FLAG_COLLECTION_PATCHED)
# The root-icon flags - only one root.png ever paints.
_ROOT_FLAGS = (FLAG_ROOT, FLAG_ROOT_RULE)
_CLICKABLE_FLAG_BITS = frozenset({
    FLAG_NOTE,
    FLAG_BUNDLE,
    FLAG_MISSING_REQS,
    FLAG_RERUN_FOMOD,
    FLAG_UPDATE,
    FLAG_MODIO_UPDATE,
    FLAG_THUNDERSTORE_UPDATE,
    FLAG_HEXIUM_UPDATE,
    FLAG_PROVIDER_UPDATE,
})
_ALIGN_CENTER = Qt.AlignVCenter | Qt.AlignHCenter
_ALIGN_LEFT = Qt.AlignVCenter | Qt.AlignLeft

# Flag bit → hover tooltip text (verbatim from the Tk modlist, ~5114). The two
# root sources have DISTINCT text (meta root_folder vs a custom routing rule);
# the note/xedit/missing tips are per-mod dynamic (see _flag_tip in the delegate).
# Wrapped in self.tr() at show time (see _flag_tip); registered here for lupdate.
_FLAG_TIPS = {
    FLAG_SYMLINK: QT_TRANSLATE_NOOP("ModRowDelegate", "Mods linked between profiles"),
    FLAG_NOTE: QT_TRANSLATE_NOOP("ModRowDelegate", "Note"),
    FLAG_BUNDLE: QT_TRANSLATE_NOOP("ModRowDelegate", "Click here to open bundle settings"),
    FLAG_MISSING_REQS: QT_TRANSLATE_NOOP("ModRowDelegate", "Missing requirements"),
    FLAG_SKSE_INCOMPATIBLE: QT_TRANSLATE_NOOP("ModRowDelegate", "Contains an incompatible script extender plugin"),
    FLAG_RERUN_FOMOD: QT_TRANSLATE_NOOP("ModRowDelegate", "A FOMOD patch option's plugin is now installed - click to re-run the FOMOD installer"),
    FLAG_UPDATE: QT_TRANSLATE_NOOP("ModRowDelegate", "Update available on Nexus Mods"),
    FLAG_MODIO_UPDATE: QT_TRANSLATE_NOOP("ModRowDelegate", "Update available on mod.io"),
    FLAG_HEXIUM_UPDATE: QT_TRANSLATE_NOOP("ModRowDelegate", "Update available on Hexium"),
    FLAG_THUNDERSTORE_UPDATE: QT_TRANSLATE_NOOP("ModRowDelegate", "Update available on Thunderstore"),
    FLAG_PROVIDER_UPDATE: QT_TRANSLATE_NOOP("ModRowDelegate", "Update available from mod provider"),
    FLAG_ENDORSED: QT_TRANSLATE_NOOP("ModRowDelegate", "Endorsed"),
    FLAG_PRERTX: QT_TRANSLATE_NOOP("ModRowDelegate", "Pre-RTX mod"),
    FLAG_COLLECTION_BUNDLED: QT_TRANSLATE_NOOP("ModRowDelegate", "This mod is a collection bundled mod"),
    FLAG_COLLECTION_PATCHED: QT_TRANSLATE_NOOP("ModRowDelegate", "This mod has diff patches applied during a collection or Wabbajack install"),
    FLAG_MODIFIED_MF: QT_TRANSLATE_NOOP("ModRowDelegate", "Modified in Mod Files tab"),
    FLAG_XEDIT: QT_TRANSLATE_NOOP("ModRowDelegate", "Contains a plugin modified in xEdit"),
    FLAG_ROOT: QT_TRANSLATE_NOOP("ModRowDelegate", "This mod is sent to the root folder"),
    FLAG_ROOT_RULE: QT_TRANSLATE_NOOP("ModRowDelegate", "This mod contains files that route to the game root"),
}


def _note_to_tooltip_html(note: str) -> str:
    """Render Markdown for the interactive note preview."""
    try:
        from PySide6.QtGui import QTextDocument
        doc = QTextDocument()
        doc.setMarkdown(note, QTextDocument.MarkdownDialectGitHub)
        return doc.toHtml()
    except Exception:
        import html
        return f'<div style="white-space:pre-wrap;">{html.escape(note)}</div>'

# Conflict code → icon (lightning), painted in the Conflicts column (Tk parity).
_CONFLICT_ICONS = {
    1: "conflict-winner.png",
    -1: "conflict-loser.png",
    2: "conflict-mixed.png",
    3: "conflict-redundant.png",   # FULL - fully overridden / redundant
}

# BSA/BA2 archive conflict gets its own icon set (drawn right of the loose one).
_BSA_CONFLICT_ICONS = {
    1: "archive-conflict-winner.png",
    -1: "archive-conflict-loser.png",
    2: "archive-conflict-mixed.png",
    3: "archive-conflict-redundant.png",   # FULL - every archive file overridden
    ARCHIVE_CONFLICT_INTERNAL: "warning.png",
}

# BG3 module-UUID conflicts: two mods shipping the same .pak module under
# different file names. Own icon set - "partial" means a mod with several paks
# won some UUIDs and lost others. There is no redundant/FULL variant: a mod that
# loses every one of its paks is still just a loser.
_UUID_CONFLICT_ICONS = {
    1: "UUID_Winner.png",
    -1: "UUID_Loser.png",
    2: "UUID_Partial.png",
    3: "UUID_Loser.png",
}

# Conflict code → hover tooltip (verbatim from the Tk modlist, ~5217). Loose-file
# and BSA conflicts each get their own text; static so lupdate can extract them
# (wrapped in self.tr() at show time - see _conflict_tip).
_LOOSE_CONFLICT_TIPS = {
    1:  QT_TRANSLATE_NOOP("ModRowDelegate", "Loose file conflict - Winning"),
    -1: QT_TRANSLATE_NOOP("ModRowDelegate", "Loose file conflict - Losing"),
    2:  QT_TRANSLATE_NOOP("ModRowDelegate", "Loose file conflict - Partial"),
    3:  QT_TRANSLATE_NOOP("ModRowDelegate", "Loose file conflict - Full"),
}
_BSA_CONFLICT_TIPS = {
    1:  QT_TRANSLATE_NOOP("ModRowDelegate", "Archive conflict - Winning"),
    -1: QT_TRANSLATE_NOOP("ModRowDelegate", "Archive conflict - Losing"),
    2:  QT_TRANSLATE_NOOP("ModRowDelegate", "Archive conflict - Partial"),
    3:  QT_TRANSLATE_NOOP("ModRowDelegate", "Archive conflict - Full"),
    ARCHIVE_CONFLICT_INTERNAL: QT_TRANSLATE_NOOP("ModRowDelegate", "Different replacements for the same resource within this mod. Click to resolve."),
}
_UUID_CONFLICT_TIPS = {
    c: QT_TRANSLATE_NOOP("ModRowDelegate", "UUID Conflict")
    for c in (1, -1, 2, 3)
}

def _lin(c: float) -> float:
    """sRGB channel -> linear light. Module level on purpose: pyside6-lupdate
    loses class context for the REST OF THE FILE when a def sits inside a block
    (try/if/for) in a MODULE-LEVEL function - self.tr() strings then extract
    with an empty <name/> context and can never be translated. (The same
    nesting inside a method is fine - the class context is already open.)"""
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _contrasting_text_color(hex_bg: str) -> str:
    """'#111111' or '#eeeeee' based on the luminance of *hex_bg* so separator
    text stays readable on a custom colour. Inlined from gui.theme (which pulls
    in customtkinter/tkinter - unavailable in the Qt app)."""
    try:
        hex_bg = hex_bg.lstrip("#")
        r, g, b = (int(hex_bg[i:i + 2], 16) / 255.0 for i in (0, 2, 4))
        lum = 0.2126 * _lin(r) + 0.7152 * _lin(g) + 0.0722 * _lin(b)
        return "#111111" if lum > 0.179 else "#eeeeee"
    except Exception:
        return "#eeeeee"

_SEP_GRAD_LIGHT = 110
_SEP_GRAD_DARK = 107

def _sep_gradient(base: QColor, r) -> QLinearGradient:
    """Top-to-bottom gradient derived from *base*, spanning the row rect *r*.

    Dark bands lighten toward the bottom and light bands darken, so the effect
    stays visible whichever end of the luminance range the colour sits at."""
    g = QLinearGradient(0, r.top(), 0, r.bottom())
    if base.lightness() < 128:
        g.setColorAt(0.0, base.darker(_SEP_GRAD_DARK))
        g.setColorAt(1.0, base.lighter(_SEP_GRAD_LIGHT))
    else:
        g.setColorAt(0.0, base.lighter(_SEP_GRAD_LIGHT))
        g.setColorAt(1.0, base.darker(_SEP_GRAD_DARK))
    return g


# Target contrast ratio of the strike line against the band behind it. ~2.1
# reads clearly at 1px without competing with the label (which sits at 5-12).
_SEP_RULE_CONTRAST = 1.5
_SEP_RULE_ALPHA_MIN = 60
_SEP_RULE_ALPHA_MAX = 160


def _rel_luminance(c: QColor) -> float:
    """WCAG relative luminance of *c* (sRGB, 0.0-1.0)."""
    def _lin(v: float) -> float:
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    return (0.2126 * _lin(c.redF()) + 0.7152 * _lin(c.greenF())
            + 0.0722 * _lin(c.blueF()))


def _contrast_ratio(a: QColor, b: QColor) -> float:
    """WCAG contrast ratio between two opaque colours (1.0-21.0)."""
    l1, l2 = sorted((_rel_luminance(a), _rel_luminance(b)), reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)


@lru_cache(maxsize=64)
def _sep_rule_alpha(text_rgb: int, band_rgb: int) -> int:
    """Alpha that puts *text_rgb* over *band_rgb* at _SEP_RULE_CONTRAST.

    Solved rather than fixed: themes vary a lot in how strongly TEXT_SEP reads
    against BG_SEP (5.2 in light, 11.8 in adwaita), so one flat alpha leaves the
    weaker ones washed out. Keying on the achieved contrast instead makes the
    line equally visible everywhere, custom separator colours included. Cached
    because paint() runs per visible cell."""
    text, band = QColor.fromRgb(text_rgb), QColor.fromRgb(band_rgb)
    # Monotonic in alpha, so a plain scan at integer precision is enough.
    for a in range(_SEP_RULE_ALPHA_MIN, _SEP_RULE_ALPHA_MAX + 1):
        f = a / 255.0
        mixed = QColor.fromRgbF(
            text.redF() * f + band.redF() * (1 - f),
            text.greenF() * f + band.greenF() * (1 - f),
            text.blueF() * f + band.blueF() * (1 - f))
        if _contrast_ratio(mixed, band) >= _SEP_RULE_CONTRAST:
            return a
    return _SEP_RULE_ALPHA_MAX


def _sep_rule_pen(text_color: QColor, band: QColor) -> QPen:
    """1px pen for a separator's strike line, derived from its *text_color*.

    BORDER is tuned for panel edges against the deep window background, so on
    the lighter BG_SEP band it lands at a 1.0-1.7 contrast ratio - invisible in
    every theme. The separator's own text colour is guaranteed to read against
    the band it sits on (including user-picked custom colours, where it comes
    from _contrasting_text_color), so the rule borrows it at the alpha that
    hits _SEP_RULE_CONTRAST: clearly visible, still subordinate to the label."""
    c = QColor(text_color)
    c.setAlpha(_sep_rule_alpha(QColor(text_color).rgb(), QColor(band).rgb()))
    return QPen(c, 1)


# Row metrics - ~10% larger than the Tk baseline (30px) for readability.
ROW_H = 33
SEP_H = 33
CHECK_BOX = 17
ICON_SZ = 20        # flag / conflict / arrow / lock icon size
FONT_PX = 14        # row text size


class ModRowDelegate(QStyledItemDelegate):
    def __init__(self, parent=None):
        super().__init__(parent)
        try:
            from Utils.ui.config import load_hide_endorsed_flag
            self._hide_endorsed_flag = load_hide_endorsed_flag()
        except Exception:
            self._hide_endorsed_flag = False
        bind_theme(self, roles={
            "BG_ROW", "BG_ROW_ALT", "BG_ROW_HOVER", "BG_SELECT", "BG_SEP",
            "BG_DEEP", "TEXT_MAIN", "TEXT_DIM", "TEXT_ON_ACCENT",
            "TEXT_SEP", "TEXT_WARN", "TEXT_ERR_BRIGHT", "TEXT_OK_BRIGHT",
            "BORDER", "CHECK_FILL", "DROPDOWN_ARROW", "LINK_BLUE",
            "CONFLICT_HL_WIN", "CONFLICT_HL_LOSE", "CONFLICT_HL_ANCHOR",
            "REQ_HL_REQUIRES", "REQ_HL_REQUIRED_BY", "OVERWRITE_SEP_BG",
            "OVERWRITE_SEP_FG", "ROOT_SEP_BG", "ROOT_SEP_FG",
        })
        # Shared row/label fonts - paint() runs per visible cell, so build
        # these once instead of allocating a QFont per call.
        self.f_row = QFont()
        self.f_row.setPixelSize(FONT_PX)
        self.f_bold = QFont()
        self.f_bold.setBold(True)
        self.f_bold.setPixelSize(FONT_PX)
        self.fm_row = QFontMetrics(self.f_row)
        self._name_widths: dict[str, int] = {}

    def set_hide_endorsed_flag(self, hidden: bool) -> None:
        hidden = bool(hidden)
        if self._hide_endorsed_flag == hidden:
            return
        self._hide_endorsed_flag = hidden
        parent = self.parent()
        if parent is not None:
            parent.viewport().update()

    def refresh_theme(self, p: dict) -> None:
        self.c_sep_bg = qc(p, "BG_SEP")
        self.c_sep_text = qc(p, "TEXT_SEP")
        self.c_row = qc(p, "BG_ROW")
        self.c_row_alt = qc(p, "BG_ROW_ALT")
        self.c_sel = qc(p, "BG_SELECT")
        self.c_hover = qc(p, "BG_ROW_HOVER")
        self.c_text = qc(p, "TEXT_MAIN")
        self.c_text_dim = qc(p, "TEXT_DIM")
        self.c_text_on_sel = qc(p, "TEXT_ON_ACCENT")
        self.c_tick = qc_contrast(p, "CHECK_FILL")   # tick reads on the checkbox fill
        self.c_border = qc(p, "BORDER")
        self.c_arrow = _c(p, "DROPDOWN_ARROW")   # separator collapse arrow tint
        self.c_flag_tint = "#" + _c(p, "TEXT_MAIN").lstrip("#")
        self.c_lock = qc(p, "TEXT_WARN")
        self.c_win = qc(p, "TEXT_OK_BRIGHT")
        self.c_lose = qc(p, "TEXT_ERR_BRIGHT")
        self.c_check = qc(p, "CHECK_FILL")   # checkbox fill when enabled
        self.c_check_off = qc(p, "BG_DEEP")   # checkbox fill when disabled
        self.c_overwrite_bg = qc(p, "OVERWRITE_SEP_BG")  # Overwrite band
        self.c_root_bg = qc(p, "ROOT_SEP_BG")            # Root Folder band
        # Cross-panel highlight row tints (palette-driven; seeded from Tk colours).
        self.c_hl_higher = qc(p, "CONFLICT_HL_WIN")    # selection beats this mod (green)
        self.c_hl_lower = qc(p, "CONFLICT_HL_LOSE")    # this mod beats selection (red)
        self.c_hl_anchor = qc(p, "CONFLICT_HL_ANCHOR") # plugin-selected mod (orange)
        self.c_hl_requires = qc(p, "REQ_HL_REQUIRES")        # selection requires this mod (purple)
        self.c_hl_required_by = qc(p, "REQ_HL_REQUIRED_BY")  # this mod requires selection (blue)
        self.c_root_text = qc(p, "ROOT_SEP_FG")
        self.c_overwrite_text = qc(p, "OVERWRITE_SEP_FG")
        self.c_badge = qc(p, "LINK_BLUE")   # separator deploy-path badge
        # Hovered clickable number (Version / Priority) - reads as a link. The
        # tint is resolved per row fill, not once: several themes derive
        # BG_SELECT (and the conflict bands) from the same accent as LINK_BLUE,
        # so a single colour would vanish on exactly those rows.
        # The tint has to clear the fill behind it AND differ from the text it
        # replaces, so each entry names both. The plain-row base uses
        # BG_ROW_HOVER (the tint only paints on a row the cursor is over);
        # highlighted rows swap in TEXT_ON_ACCENT, which is what they paint.
        self.c_action_hover = link_on(p, "BG_ROW_HOVER", "TEXT_MAIN")
        self.c_action_hover_dim = link_on(p, "BG_ROW_HOVER", "TEXT_DIM")
        self._action_hover_by_fill = {
            "sel": link_on(p, "BG_SELECT", "TEXT_ON_ACCENT"),
            2: link_on(p, "CONFLICT_HL_ANCHOR", "TEXT_ON_ACCENT"),
            3: link_on(p, "REQ_HL_REQUIRES", "TEXT_ON_ACCENT"),
            -3: link_on(p, "REQ_HL_REQUIRED_BY", "TEXT_ON_ACCENT"),
            1: link_on(p, "CONFLICT_HL_WIN", "TEXT_ON_ACCENT"),
            -1: link_on(p, "CONFLICT_HL_LOSE", "TEXT_ON_ACCENT"),
        }
        parent = self.parent()
        if parent is not None:
            try:
                parent.viewport().update()
            except AttributeError:
                parent.update()

    def sizeHint(self, opt, index):
        e = index.data(EntryRole)
        h = SEP_H if (e and e.is_separator) else ROW_H
        if index.row() in getattr(self.parent(), "_group_end_markers", {}):
            h += SEP_H
        return QSize(opt.rect.width(), h)

    def paint_drop_divider(self, p, rect):
        p.fillRect(rect, self.c_row)
        pen = _sep_rule_pen(self.c_text_dim, self.c_row)
        pen.setStyle(Qt.PenStyle.DashLine)
        p.setPen(pen)
        p.drawLine(rect.left() + 8, rect.center().y(),
                   rect.right() - 8, rect.center().y())

    def paint(self, p, opt, index):
        e = index.model().entry(index.row())
        if e is None:
            super().paint(p, opt, index)
            return
        r = QRect(opt.rect)
        if index.row() in getattr(self.parent(), "_group_end_markers", {}):
            r.setHeight(r.height() - SEP_H)
        p.save()
        p.setRenderHint(p.RenderHint.Antialiasing, False)

        # Separator: paint a full band only on the name column; blank elsewhere
        # so the band reads as one strip across the row. A collapsed separator
        # whose child mod is a conflict partner is tinted green/red/orange.
        if e.is_separator:
            from gui_qt.modlist.model import OVERWRITE_NAME, ROOT_FOLDER_NAME
            from gui_qt.modlist.sort import DIVIDER_NAME
            if e.name == DIVIDER_NAME:
                self.paint_drop_divider(p, r)
                p.restore()
                return
            sep_hl = index.data(HighlightRole) or 0
            selected = bool(opt.state & QStyle.State_Selected)
            on_highlight = selected or sep_hl in (2, 3, -3, 1, -1)
            # A custom colour applies only to plain separators, and only when no
            # selection / cross-panel highlight band overrides it (Tk parity).
            custom = index.model().sep_color(e.name)
            sep_text = self.c_text_on_sel if on_highlight else None
            # The band actually filled below - the strike line contrasts
            # against this, not against the default BG_SEP.
            if selected:
                sep_band = self.c_sel
                p.fillRect(r, sep_band)
            elif sep_hl == 2:
                sep_band = self.c_hl_anchor
                p.fillRect(r, sep_band)
            elif sep_hl == 3:
                sep_band = self.c_hl_requires
                p.fillRect(r, sep_band)
            elif sep_hl == -3:
                sep_band = self.c_hl_required_by
                p.fillRect(r, sep_band)
            elif sep_hl == 1:
                sep_band = self.c_hl_higher
                p.fillRect(r, sep_band)
            elif sep_hl == -1:
                sep_band = self.c_hl_lower
                p.fillRect(r, sep_band)
            elif e.name == OVERWRITE_NAME:
                sep_band = self.c_overwrite_bg
                p.fillRect(r, _sep_gradient(sep_band, r))
            elif e.name == ROOT_FOLDER_NAME:
                sep_band = self.c_root_bg
                p.fillRect(r, _sep_gradient(sep_band, r))
            elif custom:
                sep_band = QColor(custom)
                p.fillRect(r, _sep_gradient(sep_band, r))
                sep_text = QColor(_contrasting_text_color(custom))
            else:
                sep_band = self.c_sep_bg
                p.fillRect(r, _sep_gradient(sep_band, r))
            if index.column() == COL_NAME:
                self._paint_separator(p, r, e, index, sep_text, sep_band,
                                      on_highlight)
            p.restore()
            return

        # Row background. Selection wins, then cross-panel highlight tint
        # (green/red/orange), then hover, then the zebra base.
        selected = bool(opt.state & QStyle.State_Selected)
        hl = index.data(HighlightRole) or 0
        highlighted = False
        if selected:
            p.fillRect(r, self.c_sel)
        elif hl == 2:
            p.fillRect(r, self.c_hl_anchor); highlighted = True
        elif hl == 3:
            p.fillRect(r, self.c_hl_requires); highlighted = True
        elif hl == -3:
            p.fillRect(r, self.c_hl_required_by); highlighted = True
        elif hl == 1:
            p.fillRect(r, self.c_hl_higher); highlighted = True
        elif hl == -1:
            p.fillRect(r, self.c_hl_lower); highlighted = True
        elif opt.state & QStyle.State_MouseOver:
            p.fillRect(r, self.c_hover)
        else:
            p.fillRect(r, self.c_row_alt if self.parent().is_alternate_row(index.row())
                       else self.c_row)

        text_color = (self.c_text_on_sel if (selected or highlighted)
                      else (self.c_text if e.enabled else self.c_text_dim))

        if index.column() == COL_NAME:
            self._paint_name(p, r, e, index, text_color)
        elif index.column() == COL_FLAGS:
            self._paint_icons(p, r, self._flag_icons(index.data(FlagsRole) or 0, row_flags(index)))
        elif index.column() == COL_CONFLICTS:
            self._paint_conflicts(p, r, index.data(ConflictRole) or 0,
                                  index.data(BsaConflictRole) or 0,
                                  index.data(UuidConflictRole) or 0)
        elif index.column() == COL_CONTENT:
            self._paint_content(p, r, index.data(ContentRole) or ())
        else:
            # Plain columns (Installed/Version/Priority): centred to match the
            # centred headers + the icon columns.
            val = index.data(Qt.DisplayRole) or ""
            if self._is_hover_action_cell(index):
                text_color = self._action_hover_color(
                    selected, highlighted, hl, e.enabled)
            p.setPen(text_color)
            p.setFont(self.f_row)
            pad = QRect(r.left() + 6, r.top(), r.width() - 12, r.height())
            alignment = index.data(Qt.TextAlignmentRole) or _ALIGN_CENTER
            text = self.fm_row.elidedText(str(val), Qt.ElideRight, max(0, pad.width()))
            p.drawText(pad, alignment, text)

        p.restore()

    # Geometry shared by paint + editorEvent so the hit areas match exactly.
    ARROW_SZ = ICON_SZ
    LOCK_SZ = ICON_SZ
    PAD = 10

    def _arrow_rect(self, r):
        y = r.top() + (r.height() - self.ARROW_SZ) // 2
        return QRect(r.left() + self.PAD, y, self.ARROW_SZ, self.ARROW_SZ)

    def _arrow_hit_rect(self, r):
        return self._arrow_rect(r).adjusted(-6, -6, 6, 6).intersected(r)

    def _lock_rect(self, r):
        y = r.top() + (r.height() - self.LOCK_SZ) // 2
        return QRect(r.right() - self.PAD - self.LOCK_SZ, y,
                     self.LOCK_SZ, self.LOCK_SZ)

    def _col_rect(self, col, r):
        """Sub-rect of a (full-width, spanned) separator row aligned with a
        given column, so separator content sits under the right header."""
        view = self.parent()
        try:
            x = view.columnViewportPosition(col)
            w = view.columnWidth(col)
            return QRect(x, r.top(), w, r.height())
        except Exception:
            return r

    def _paint_separator(self, p, r, e, index, text_color=None, band=None,
                         on_highlight=False):
        model = index.model()
        band = band if band is not None else self.c_sep_bg
        # Boundary separators (Overwrite / Root Folder) are pinned + not
        # collapsible/lockable: just a centred name + strikethrough, no controls.
        from gui_qt.modlist.model import (_BOUNDARY_NAMES, ROOT_FOLDER_NAME,
                                          OVERWRITE_NAME)
        if e.name in _BOUNDARY_NAMES:
            p.setFont(self.f_bold)
            cy = r.center().y()
            nr = self._col_rect(COL_NAME, r)
            # These rows own a folder, not a block of mods - the "(N)" counts
            # the files in it (blank until the async walk lands).
            n = (model.boundary_file_count(e.name)
                 if hasattr(model, "boundary_file_count") else None)
            label = e.display_name if n is None else f"{e.display_name}   ({n})"
            tw = p.fontMetrics().horizontalAdvance(label)
            cx = nr.center().x(); gap = tw // 2 + 12
            txt = (text_color if text_color is not None else
                   self.c_overwrite_text if e.name == OVERWRITE_NAME else
                   self.c_root_text if e.name == ROOT_FOLDER_NAME else
                   self.c_sep_text)
            p.setPen(_sep_rule_pen(txt, band))
            p.drawLine(r.left() + 6, cy, cx - gap, cy)
            p.drawLine(cx + gap, cy, r.right() - 6, cy)
            p.setPen(txt)
            p.drawText(nr, Qt.AlignVCenter | Qt.AlignHCenter, label)
            self._paint_icons(
                p, self._col_rect(COL_FLAGS, r),
                self._flag_icons(index.data(FlagsRole) or 0, row_flags(index)))
            return

        text_color = text_color if text_color is not None else self.c_sep_text
        name = e.display_name
        collapsed = model.is_collapsed(name)
        locked = model.is_sep_locked(name)
        block = model.sep_block_rows(index.row())
        deploy = model.sep_deploy_info(e.name) if hasattr(model, "sep_deploy_info") else {}
        has_badge = bool(deploy.get("path") or deploy.get("raw"))

        name_rect = self._col_rect(COL_NAME, r)
        p.setFont(self.f_bold)
        label = f"{name}   ({len(block)})"
        tw = p.fontMetrics().horizontalAdvance(label)
        cx = name_rect.center().x()
        cy = r.center().y()

        # Collapse arrow - right.png when collapsed, arrow.png when expanded.
        a = self._arrow_rect(r)
        ico = icon("right.png" if collapsed else "arrow.png", self.ARROW_SZ,
                   color=self.c_text_on_sel if on_highlight else self.c_arrow)
        if not ico.isNull():
            ico.paint(p, a)

        if has_badge:
            # Custom deploy override: left-aligned name after the arrow, with
            # the "⇒ path" badge flowing right of it (Tk parity - no lines).
            tx = a.right() + 8
            p.setPen(text_color)
            p.drawText(QRect(tx, r.top(), tw, r.height()),
                       Qt.AlignVCenter | Qt.AlignLeft, label)
            self._paint_deploy_badge(p, r, deploy, tx + tw + 10, collapsed,
                                     on_highlight)
        else:
            # Strikethrough line across the row, broken around the centred name
            # (Tk-style - makes separators easy to distinguish). The left line
            # starts just past the collapse arrow so it doesn't run under it.
            p.setPen(_sep_rule_pen(text_color, band))
            gap = tw // 2 + 12
            left_start = a.right() + 8
            if left_start < cx - gap:
                p.drawLine(left_start, cy, cx - gap, cy)
            p.drawLine(cx + gap, cy, r.right() - 6, cy)

            # Centred name + "(N)" count over the Mod Name column.
            p.setPen(text_color)
            p.drawText(name_rect, Qt.AlignVCenter | Qt.AlignHCenter, label)

        # Grouped flags/conflicts when collapsed - each under its own column.
        # Plus the priority range of the hidden mods in the Priority column
        # (Tk parity - e.g. "0 - 20", dim + centred).
        if collapsed:
            self._paint_grouped_icons(p, r, model, block)
            prio_text = (model.sep_block_priority_range(index.row())
                         if hasattr(model, "sep_block_priority_range") else "")
            if prio_text:
                p.setFont(self.f_row)
                p.setPen(self.c_text_on_sel if on_highlight else self.c_text_dim)
                # Keep the range clear of the lock box on the far right - clamp
                # the column rect so it never runs under the lock icon.
                pr = self._col_rect(COL_PRIORITY, r)
                lock_left = self._lock_rect(r).left() - 8
                if pr.right() > lock_left:
                    pr.setRight(lock_left)
                if self.fm_row.horizontalAdvance(prio_text) > pr.width():
                    prio_text = prio_text.partition(" - ")[0]
                p.drawText(pr, Qt.AlignVCenter | Qt.AlignHCenter, prio_text)

        # Lock checkbox on the far right - always drawn so it reads as a
        # clickable control. Empty box when unlocked; the (gold) lock.png on a
        # neutral fill when locked (lock.png is gold, so the fill stays neutral).
        from gui_qt.modlist.external import external
        if external(e):
            return
        lk = self._lock_rect(r)
        p.setPen(QPen(self.c_border, 1))
        p.setBrush(QBrush(self.c_check_off))
        p.drawRoundedRect(lk, 3, 3)
        if locked:
            lico = icon("lock.png", self.LOCK_SZ - 2)
            if not lico.isNull():
                lico.paint(p, lk.adjusted(1, 1, -1, -1))

    def _paint_deploy_badge(self, p, r, deploy, x, collapsed, on_highlight=False):
        """Paint the custom-deploy badge ("⇒ ~/path  [raw]", or "[raw deploy]"
        when only the raw flag is set) starting at *x*, in the link-blue tone.
        Elided to stop before the lock box - and, when the separator is
        collapsed, before the Flags column so the grouped icons stay clear."""
        path = deploy.get("path", "")
        if path:
            try:
                from pathlib import Path
                dp = Path(path)
                home = Path.home()
                if dp.is_relative_to(home):
                    path = "~/" + str(dp.relative_to(home))
            except Exception:
                pass
            text = f"⇒ {path}  [raw]" if deploy.get("raw") else f"⇒ {path}"
        else:
            text = "[raw deploy]"
        right = self._lock_rect(r).left() - 8
        if collapsed:
            right = min(right, self._col_rect(COL_NAME, r).right() - 6)
        if right - x < 16:
            return
        p.setFont(self.f_row)
        elided = p.fontMetrics().elidedText(text, Qt.ElideMiddle, right - x)
        p.setPen(self.c_text_on_sel if on_highlight else self.c_badge)
        p.drawText(QRect(x, r.top(), right - x, r.height()),
                   Qt.AlignVCenter | Qt.AlignLeft, elided)

    def _paint_grouped_icons(self, p, r, model, block):
        """Collapsed-separator summary: union of the block's flag icons painted
        in the Flags column, and its conflict icons in the Conflicts column -
        each kept under the relevant header."""
        bits, conflicts, bsa_conflicts, uuid_conflicts = \
            model.sep_block_summary(block)

        def _summarise(codes, icons):
            # Both winners + losers (or any mixed) → one mixed icon, else lone.
            # A fully-redundant (3) member is shown with its own icon if present,
            # else folds into the "loses" bucket.
            if ARCHIVE_CONFLICT_INTERNAL in codes and ARCHIVE_CONFLICT_INTERNAL in icons:
                return [icons[ARCHIVE_CONFLICT_INTERNAL]]
            if 2 in codes or (1 in codes and -1 in codes):
                return [icons[2]]
            if 3 in codes and 3 in icons:
                return [icons[3]]
            if 1 in codes:
                return [icons[1]]
            if -1 in codes or 3 in codes:
                return [icons[-1]]
            return []

        conflict_icons = (_summarise(conflicts, _CONFLICT_ICONS)
                          + _summarise(bsa_conflicts, _BSA_CONFLICT_ICONS)
                          + _summarise(uuid_conflicts, _UUID_CONFLICT_ICONS))
        self._paint_icons(p, self._col_rect(COL_FLAGS, r),
                          self._flag_icons(bits, model.row_flag_summary(block)))
        self._paint_icons(p, self._col_rect(COL_CONFLICTS, r), conflict_icons)
        # Content badges for the hidden mods, under the Content header. Only
        # worth the walk when the column is actually shown.
        view = self.parent()
        try:
            shown = not view.isColumnHidden(COL_CONTENT)
        except AttributeError:
            shown = False
        if shown and hasattr(model, "sep_block_content"):
            self._paint_content(p, self._col_rect(COL_CONTENT, r),
                                model.sep_block_content(block))

    def _paint_name(self, p, r, e, index, text_color):
        from gui_qt.modlist.external import external
        if external(e) and not e.checkable:
            p.setPen(text_color)
            p.setFont(self.f_row)
            rect = r.adjusted(12, 0, -6, 0)
            p.drawText(rect, Qt.AlignVCenter, p.fontMetrics().elidedText(e.display_name, Qt.ElideRight, rect.width()))
            return
        leader = None if external(e) else index.model().display_group_leader(e.name)
        x = r.left() + (24 if leader and leader != e.name else 0)

        # Checkbox (accent fill + white tick when enabled; hollow when not).
        box = QRect(x + 10, r.top() + (r.height() - CHECK_BOX) // 2,
                    CHECK_BOX, CHECK_BOX)
        p.setRenderHint(p.RenderHint.Antialiasing, True)
        p.setPen(QPen(self.c_border, 1))
        p.setBrush(QBrush(self.c_check if e.enabled else self.c_check_off))
        p.drawRoundedRect(box, 3, 3)
        if e.enabled:
            p.setPen(QPen(self.c_tick, 2))
            p.drawLine(box.left() + 4, box.center().y() + 1,
                       box.center().x() - 1, box.bottom() - 4)
            p.drawLine(box.center().x() - 1, box.bottom() - 4,
                       box.right() - 3, box.top() + 4)
        p.setRenderHint(p.RenderHint.Antialiasing, False)

        tx = box.right() + 10
        if leader:
            if leader == e.name:
                arrow = icon("right.png" if index.model().display_group_collapsed(e.name)
                             else "arrow.png", self.ARROW_SZ, color=self.c_arrow)
                arrow.paint(p, self._group_arrow_rect(r))
            tx += 24

        # Lock glyph.
        if e.locked and not external(e):
            p.setPen(self.c_lock)
            p.drawText(QRect(tx, r.top(), 16, r.height()),
                       Qt.AlignVCenter, "\U0001F512")
            tx += 18

        # Name (elided).
        p.setPen(text_color)
        p.setFont(self.f_row)
        name_rect = QRect(tx, r.top(), r.right() - tx - 6, r.height())
        name = e.display_name
        if leader == e.name:
            name += f" ({len(index.model()._mod_groups[leader]['members'])})"
        text_width = self._name_widths.get(name)
        if text_width is None:
            text_width = self.fm_row.horizontalAdvance(name)
            self._name_widths[name] = text_width
        shown = (name if text_width <= name_rect.width()
                 else self.fm_row.elidedText(name, Qt.ElideRight,
                                             name_rect.width()))
        p.drawText(name_rect, _ALIGN_LEFT, shown)

    def _group_arrow_rect(self, rect):
        return QRect(rect.left() + 10 + CHECK_BOX + 9,
                     rect.top() + (rect.height() - self.ARROW_SZ) // 2,
                     self.ARROW_SZ, self.ARROW_SZ)

    def _checkbox_hit_rect(self, rect, index):
        name = index.data(EntryRole).name
        leader = index.model().display_group_leader(name)
        offset = 24 if leader and leader != name else 0
        return QRect(rect.left() + offset + 6, rect.top(), 26, rect.height())

    def _paint_conflicts(self, p, r, loose, bsa, uuid=0):
        """Conflicts cell: loose-file conflict icon on the left, BSA/BA2 archive
        conflict icon next (Tk parity), then the BG3 module-UUID icon. Any may be
        absent; a lone icon is centred, several are laid out around the centre."""
        names = self._conflict_icon_names(loose, bsa, uuid)
        if names:
            self._paint_icons(p, r, names)

    @staticmethod
    def _conflict_icon_names(loose, bsa, uuid):
        """Icon file names for the Conflicts cell, in paint order. Single source
        of truth for painting, hit-testing and tooltips - they must agree."""
        return [n for n in (_CONFLICT_ICONS.get(loose),
                            _BSA_CONFLICT_ICONS.get(bsa),
                            _UUID_CONFLICT_ICONS.get(uuid)) if n]

    def _effective_flag_bits(self, bits, extra=()):
        """Collapse the mutually-exclusive icon groups: only ONE info.png (pre-RTX
        wins over collection bundled/patched) and only ONE root.png ever paint -
        matching Tk. Returns the active FLAG_ICONS entries after the collapse."""
        if self._hide_endorsed_flag:
            bits &= ~FLAG_ENDORSED
        # Info group: keep the first present in precedence order, drop the rest.
        info_keep = next((f for f in _INFO_FLAGS if bits & f), 0)
        root_keep = next((f for f in _ROOT_FLAGS if bits & f), 0)
        out = []
        for bit, name in _FLAG_ICONS:
            if bit in _INFO_FLAGS and bit != info_keep:
                continue
            if bit in _ROOT_FLAGS and bit != root_keep:
                continue
            if bits & bit:
                out.append((bit, name))
        out.extend((flag, flag) for flag in extra)
        return out

    def _flag_icons(self, bits, extra=()):
        """Icon names for the Flags cell. Mono white glyphs get the theme's
        text colour appended as a "#rrggbb" tint so they stay visible on light
        themes (_paint_icons splits it back off)."""
        return [name + self.c_flag_tint if name in _MONO_FLAG_ICONS else name
                for _bit, name in self._effective_flag_bits(bits, extra)]

    def _hit_flag_bit(self, pos, r, bits, extra=()):
        """Which FLAG_* bit's icon (if any) is under *pos* within the Flags cell
        rect *r*. Recomputes the same left-to-right centred geometry as
        _paint_icons so a click lands on the icon the user sees."""
        active = self._effective_flag_bits(bits, extra)
        if not active:
            return 0
        sz, gap = ICON_SZ, 3
        total = len(active) * sz + (len(active) - 1) * gap
        x = r.left() + max(6, (r.width() - total) // 2)
        y = r.top() + (r.height() - sz) // 2
        # Walk the collapsed ACTIVE bits in paint order so the hit maps to the
        # correct flag even when several share an icon (info / root).
        for bit, _name in active:
            if QRect(x, y, sz, sz).contains(pos):
                return bit
            x += sz + gap
        return 0

    def _hit_clickable_flag_bit(self, pos, r, bits, extra=()):
        hit = self._hit_flag_bit(pos, r, bits, extra)
        return hit if hit in _CLICKABLE_FLAG_BITS else 0

    def _hit_conflict_icon(self, pos, r, index):
        """True if *pos* lands on a conflict icon in the Conflicts cell rect *r*.
        Recomputes the same centred geometry as _paint_conflicts/_paint_icons so
        the hit area matches the painted icons."""
        names = self._conflict_icon_names(index.data(ConflictRole) or 0,
                                          index.data(BsaConflictRole) or 0,
                                          index.data(UuidConflictRole) or 0)
        if not names:
            return False
        sz, gap = ICON_SZ, 3
        total = len(names) * sz + (len(names) - 1) * gap
        x = r.left() + max(6, (r.width() - total) // 2)
        y = r.top() + (r.height() - sz) // 2
        for _name in names:
            if QRect(x, y, sz, sz).contains(pos):
                return True
            x += sz + gap
        return False

    def _conflict_tip(self, pos, r, index):
        """Tooltip for the hovered conflict icon (Tk parity - the loose-file icon
        is drawn left, the BSA/BA2 icon right; each gets its own text). Returns
        None when *pos* is not over a conflict icon."""
        loose = index.data(ConflictRole) or 0
        bsa = index.data(BsaConflictRole) or 0
        uuid = index.data(UuidConflictRole) or 0
        # Rebuild the same left-to-right layout as _paint_icons, tagging each
        # slot with the text it should show. Full strings kept static (not
        # composed) so lupdate can extract them.
        slots = []
        if _CONFLICT_ICONS.get(loose):
            slots.append(_LOOSE_CONFLICT_TIPS.get(loose))
        if _BSA_CONFLICT_ICONS.get(bsa):
            slots.append(_BSA_CONFLICT_TIPS.get(bsa))
        if _UUID_CONFLICT_ICONS.get(uuid):
            slots.append(_UUID_CONFLICT_TIPS.get(uuid))
        if not slots:
            return None
        sz, gap = ICON_SZ, 3
        total = len(slots) * sz + (len(slots) - 1) * gap
        x = r.left() + max(6, (r.width() - total) // 2)
        y = r.top() + (r.height() - sz) // 2
        for tip in slots:
            if tip and QRect(x, y, sz, sz).contains(pos):
                return self.tr(tip)
            x += sz + gap
        return None

    def _flag_tip(self, hit, index):
        """Tooltip for the hovered flag *hit*. The Note flag shows the actual
        note text rendered from Markdown (Tk parity + rich text), the
        rerun-FOMOD flag names the plugins that triggered it; everything else
        uses the static _FLAG_TIPS."""
        if isinstance(hit, RowFlag):
            return flag_tip(hit)
        if hit == FLAG_SYMLINK:
            entry = index.data(EntryRole)
            link = index.model()._mod_links.get(entry.name) if entry else None
            if link is not None:
                from gui_qt.i18n import profile_display
                if link.source is not None:
                    tip = (self.tr("Sourced from profile {0}").format(
                        profile_display(link.source_profile)) if link.source_profile
                        else self.tr("Sourced from shared mod storage"))
                    if not link.available:
                        tip += "\n" + self.tr("Source unavailable")
                    return tip + "\n" + str(link.source)
                return self.tr("Linked to profiles: {0}").format(
                    ", ".join(profile_display(name) for name in link.targets)) + "\n" + str(link.path)
        if hit == FLAG_SKSE_INCOMPATIBLE:
            model = index.model()
            entry = index.data(EntryRole)
            issues = model.skse_issues_for(entry.name) if entry is not None else ()
            lines = []
            for issue in issues:
                is_f4se = issue.extender == "F4SE"
                heading = (self.tr("{0}: your profile uses Fallout 4 {1}.") if is_f4se
                           else self.tr("{0}: your profile uses Skyrim {1}."))
                lines.append(heading.format(issue.dll, issue.runtime))
                if issue.reason == "runtime":
                    if issue.versions:
                        supported = (self.tr("Supported Fallout 4 versions: {0}.") if is_f4se
                                     else self.tr("Supported Skyrim versions: {0}."))
                        lines.append(supported.format(", ".join(issue.versions)))
                    else:
                        lines.append(self.tr("This plugin does not declare support for this Fallout 4 version.") if is_f4se
                                     else self.tr("This plugin does not declare support for this Skyrim version."))
                elif issue.reason == "pre629":
                    lines.append(self.tr("This plugin requires Skyrim earlier than 1.6.629."))
                elif issue.reason == "post629":
                    lines.append(self.tr("This plugin requires Skyrim 1.6.629 or later."))
                elif issue.reason == "32bit":
                    lines.append(self.tr("This is a 32-bit plugin and cannot load in Fallout 4.") if is_f4se
                                 else self.tr("This is a 32-bit plugin and cannot load in Skyrim Special Edition."))
                elif issue.reason == "address_library":
                    lines.append(self.tr("The Address Library file for this Fallout 4 version is missing or disabled.") if is_f4se
                                 else self.tr("The Address Library file for this Skyrim version is missing or disabled."))
                elif issue.reason == "extender":
                    lines.append(self.tr("This plugin requires {0} {1} or later.").format(
                        issue.extender, issue.versions[0]))
                lines.append("")
            if lines:
                return "\n".join(lines).rstrip()
        if hit == FLAG_NOTE:
            try:
                model = index.model()
                name = index.data(EntryRole).name
                note = model.note_for(name) if hasattr(model, "note_for") else ""
                if note:
                    return _note_to_tooltip_html(note)
            except Exception:
                pass
        if hit == FLAG_RERUN_FOMOD:
            try:
                model = index.model()
                name = index.data(EntryRole).name
                reason = (model.rerun_fomod_reason(name)
                          if hasattr(model, "rerun_fomod_reason") else None)
                if reason and reason[1]:
                    kind, plugins = reason
                    names = ", ".join(plugins[:6]) + \
                        ("…" if len(plugins) > 6 else "")
                    if kind == "active":
                        return self.tr(
                            "A plugin an installed FOMOD option requires left "
                            "the load order ({0}) - click to re-run the FOMOD "
                            "installer").format(names)
                    return self.tr(
                        "A FOMOD option you didn't select is now relevant "
                        "({0} is in the load order) - click to re-run the "
                        "FOMOD installer").format(names)
            except Exception:
                pass
        tip = _FLAG_TIPS.get(hit)
        return self.tr(tip) if tip else None

    def _check_note_tooltip(self, *_args):
        view = self.parent()
        popup = view._note_tooltip
        if not popup.isVisible():
            return
        index = view._note_tooltip_index
        entry = index.data(EntryRole) if index.isValid() else None
        if (entry is None or not (index.data(FlagsRole) or 0) & FLAG_NOTE
                or index.model().note_for(entry.name) != view._note_tooltip_text):
            popup.hide()

    def _show_flag_tooltip(self, hit, tip, event, view, rect, index):
        if hit == FLAG_NOTE:
            popup = getattr(view, "_note_tooltip", None)
            if popup is None:
                popup = InteractiveTooltip(view.viewport())
                view._note_tooltip = popup
                view.verticalScrollBar().valueChanged.connect(popup.hide)
                view.horizontalScrollBar().valueChanged.connect(popup.hide)
                model = view.model()
                model.modelReset.connect(popup.hide)
                model.layoutChanged.connect(popup.hide)
                model.dataChanged.connect(self._check_note_tooltip)
                model.shared_state_changed.connect(self._check_note_tooltip)
                model.rowsRemoved.connect(popup.hide)
            view._note_tooltip_index = QPersistentModelIndex(index)
            view._note_tooltip_text = index.model().note_for(index.data(EntryRole).name)
            popup.show_text(tip, event.globalPos(), rect)
        else:
            QToolTip.showText(event.globalPos(), wrap_tooltip(tip), view, rect)

    def helpEvent(self, event, view, opt, index):
        """Show the per-flag tooltip when hovering a flag icon (Tk parity -
        distinguishes e.g. collection bundled vs patched)."""
        try:
            if event.type() == QEvent.ToolTip and index.isValid():
                popup = getattr(view, "_note_tooltip", None)
                entry = index.data(EntryRole)
                if popup is not None:
                    flags_rect = (self._col_rect(COL_FLAGS, opt.rect)
                                  if entry is not None and entry.is_separator
                                  else opt.rect)
                    over_note = (
                        (index.column() == COL_FLAGS
                         or (entry is not None and entry.is_separator))
                        and self._hit_flag_bit(
                            event.pos(), flags_rect,
                            index.data(FlagsRole) or 0, row_flags(index)) == FLAG_NOTE)
                    if (not over_note or (entry is not None
                            and index.model().display_group_collapsed(entry.name))):
                        popup.hide()
                if (entry is not None and index.model().display_group_collapsed(entry.name)
                        and index.column() in (COL_FLAGS, COL_CONFLICTS)):
                    if index.column() == COL_FLAGS:
                        hit = self._hit_flag_bit(
                            event.pos(), opt.rect, index.data(FlagsRole) or 0, row_flags(index))
                        tip = flag_tip(hit)
                        if tip is None and hit in _FLAG_TIPS:
                            tip = self.tr(_FLAG_TIPS[hit])
                    else:
                        tip = self._conflict_tip(event.pos(), opt.rect, index)
                    if tip:
                        tip = self.tr("Group summary: {0}\nExpand the group to act on individual mods.").format(tip)
                        QToolTip.showText(event.globalPos(), wrap_tooltip(tip), view, opt.rect)
                    else:
                        QToolTip.hideText()
                    return True
                if entry is not None and entry.is_separator:
                    # The separator row is spanned, so hit-test against each
                    # column's sub-rect rather than opt.rect.
                    model = index.model()
                    content_rect = self._col_rect(COL_CONTENT, opt.rect)
                    if (content_rect.contains(event.pos())
                            and hasattr(model, "sep_block_content")):
                        badges = model.sep_block_content(
                            model.sep_block_rows(index.row()))
                        tip = self._content_tip(event.pos(), content_rect,
                                                badges)
                        if tip:
                            QToolTip.showText(
                                event.globalPos(), wrap_tooltip(tip), view,
                                content_rect)
                            return True
                    flags_rect = self._col_rect(COL_FLAGS, opt.rect)
                    bits = index.data(FlagsRole) or 0
                    if model.is_collapsed(entry.display_name):
                        bits = model.sep_block_summary(model.sep_block_rows(index.row()))[0]
                    hit = self._hit_flag_bit(event.pos(), flags_rect, bits, row_flags(index))
                    tip = self._flag_tip(hit, index)
                    if tip:
                        self._show_flag_tooltip(
                            hit, tip, event, view, flags_rect, index)
                        return True
                    QToolTip.hideText()
                if index.column() == COL_FLAGS:
                    bits = index.data(FlagsRole) or 0
                    if bits or row_flags(index):
                        hit = self._hit_flag_bit(event.pos(), opt.rect, bits, row_flags(index))
                        tip = self._flag_tip(hit, index)
                        if tip:
                            self._show_flag_tooltip(
                                hit, tip, event, view, opt.rect, index)
                            return True
                    QToolTip.hideText()
                elif index.column() == COL_CONFLICTS:
                    tip = self._conflict_tip(event.pos(), opt.rect, index)
                    if tip:
                        QToolTip.showText(
                            event.globalPos(), wrap_tooltip(tip), view,
                            opt.rect)
                        return True
                    QToolTip.hideText()
                elif index.column() == COL_CONTENT:
                    tip = self._content_tip(event.pos(), opt.rect,
                                            index.data(ContentRole) or ())
                    if tip:
                        QToolTip.showText(
                            event.globalPos(), wrap_tooltip(tip), view,
                            opt.rect)
                        return True
                    QToolTip.hideText()
        except Exception:
            pass
        return super().helpEvent(event, view, opt, index)

    # -- Content column (badge pills) --------------------------------------
    # Pill metrics. PILL_PAD is the horizontal padding inside a pill; PILL_GAP
    # the space between two pills. Kept as constants so _pill_layout is the one
    # place geometry is computed - paint, hit-testing and tooltips all read it,
    # which is what keeps a hovered pill's tip matching what was drawn.
    PILL_H = 17
    PILL_PAD = 7
    PILL_GAP = 4
    PILL_FONT_PX = 11
    PILL_RADIUS = 8

    def _pill_font(self):
        f = getattr(self, "_f_pill", None)
        if f is None:
            f = QFont()
            f.setPixelSize(self.PILL_FONT_PX)
            self._f_pill = f
            self._fm_pill = QFontMetrics(f)
        return f

    def _pill_layout(self, r, badges):
        """Lay the pills out as one horizontally-centred run within *r*.

        Returns (items, overflow) where items is [(rect, label, from_archive)]
        and overflow counts the badges that did not fit. When at least one
        badge is dropped, room is reserved for a "+N" chip so the count can
        never itself be clipped. The run is centred under the column header
        (like the Flags/Conflicts icons); once it fills the cell it starts at
        the left edge instead, so a full row never spills past either side."""
        if not badges:
            return [], 0
        self._pill_font()
        fm = self._fm_pill
        labels = [(b, self.tr(BADGE_LABELS.get(b, b)), a) for b, a in badges]
        widths = [fm.horizontalAdvance(text) + self.PILL_PAD * 2
                  for _b, text, _a in labels]
        left = r.left() + 6
        right = r.right() - 5
        avail = right - left
        y = r.top() + (r.height() - self.PILL_H) // 2

        # How many fit, reserving space for the "+N" chip whenever some are cut.
        count = 0
        used = 0
        for i, w in enumerate(widths):
            remaining = len(widths) - i - 1
            step = w if count == 0 else self.PILL_GAP + w
            need = used + step
            if remaining:
                need += self.PILL_GAP + fm.horizontalAdvance(
                    f"+{remaining}") + self.PILL_PAD * 2
            if need > avail:
                break
            used += step
            count += 1

        overflow = len(labels) - count
        chip_w = 0
        if overflow:
            chip_w = (fm.horizontalAdvance(f"+{overflow}")
                      + self.PILL_PAD * 2)
            used += (self.PILL_GAP if count else 0) + chip_w

        # Centre the whole run; clamp to the left edge when it fills the cell.
        x = left + max(0, (avail - used) // 2)

        items = []
        for i in range(count):
            _b, text, from_archive = labels[i]
            items.append((QRect(x, y, widths[i], self.PILL_H), text,
                          from_archive))
            x += widths[i] + self.PILL_GAP
        if overflow:
            items.append((QRect(x, y, chip_w, self.PILL_H),
                          f"+{overflow}", None))
        return items, overflow

    def _paint_content(self, p, r, badges):
        """Paint the Content column's badge pills.

        Tone carries the source: loose content in the "ok" green, content that
        only exists inside a BSA/BA2/pak in the link tone, and the overflow
        chip dimmed. Pills are outlined rather than filled so a row of them
        stays readable over the selection and conflict-highlight fills."""
        items, _overflow = self._pill_layout(r, badges)
        if not items:
            return
        p.save()
        p.setFont(self._pill_font())
        p.setBrush(Qt.NoBrush)
        p.setRenderHint(p.RenderHint.Antialiasing, True)
        for rect, text, from_archive in items:
            colour = (self.c_text_dim if from_archive is None
                      else self.c_badge if from_archive else self.c_win)
            p.setPen(QPen(colour, 1))
            p.drawRoundedRect(rect, self.PILL_RADIUS, self.PILL_RADIUS)
            p.drawText(rect, Qt.AlignCenter, text)
        p.setRenderHint(p.RenderHint.Antialiasing, False)
        p.restore()

    def _content_tip(self, pos, rect, badges):
        """Tooltip for the Content cell.

        Only the archive-toned pills explain themselves: their colour is the
        one thing in the cell that isn't self-evident. A pill whose label the
        user can already read needs no tooltip, and the "+N" chip is answered
        by widening the column."""
        if not badges:
            return None
        items, _overflow = self._pill_layout(rect, badges)
        for prect, text, from_archive in items:
            if not from_archive:
                continue   # loose pills and the "+N" chip stay silent
            if prect.adjusted(-2, -4, 2, 4).contains(pos):
                return self.tr("{0} - packed inside an archive").format(text)
        return None

    def _paint_icons(self, p, r, names):
        """Paint a horizontally-centred row of icons (Flags + Conflicts cells,
        and the collapsed-separator summary) so they line up under the column."""
        if not names:
            return
        sz, gap = ICON_SZ, 3
        total = len(names) * sz + (len(names) - 1) * gap
        x = r.left() + max(6, (r.width() - total) // 2)
        y = r.top() + (r.height() - sz) // 2
        for name in names:
            # A "file.png#rrggbb" name carries a tint colour (e.g. the bundle
            # flag recolours its glyph white to read on any row). Re-attach the
            # "#" - QColor requires it, and a bare "ffffff" is invalid (→ black).
            if isinstance(name, RowFlag):
                ic = flag_icon(name, sz, icon)
            else:
                fname, sep, hexpart = name.partition("#")
                color = ("#" + hexpart) if sep else None
                ic = icon(fname, sz, color)
            if not ic.isNull():
                ic.paint(p, QRect(x, y, sz, sz))
            x += sz + gap
            if x > r.right() - sz:
                break

    def _action_hover_color(self, selected, highlighted, hl, enabled=True):
        """Link tint for the hovered number, matched to the fill behind it."""
        if selected:
            return self._action_hover_by_fill["sel"]
        if highlighted:
            return self._action_hover_by_fill.get(
                hl, self._action_hover_by_fill["sel"])
        return self.c_action_hover if enabled else self.c_action_hover_dim

    def _is_hover_action_cell(self, index):
        """True when the view says this Version/Priority number is hovered."""
        cell = getattr(self.parent(), "_hover_action_cell", None)
        return cell is not None and cell == (index.row(), index.column())

    def _hit_centered_text(self, pos, rect, index):
        text = str(index.data(Qt.DisplayRole) or "")
        if not text:
            return False
        width = min(self.fm_row.horizontalAdvance(text),
                    max(0, rect.width() - 12))
        hit = QRect(0, 0, width,
                    self.fm_row.height())
        hit.moveCenter(rect.center())
        return hit.contains(pos)

    def editorEvent(self, event, model, opt, index):
        from gui_qt.modlist.external import external
        if index.isValid() and external(model.entry(index.row())):
            entry = model.entry(index.row())
            if (entry.checkable and not entry.is_separator and index.column() == COL_NAME
                    and event.type() == QEvent.MouseButtonRelease
                    and event.button() == Qt.LeftButton
                    and self._checkbox_hit_rect(opt.rect, index).contains(event.position().toPoint())):
                model.toggle(index.row())
                return True
            return False
        if event.type() != QEvent.MouseButtonRelease:
            return False
        if index.column() not in (COL_NAME, COL_FLAGS, COL_CONFLICTS,
                                  COL_VERSION, COL_PRIORITY):
            return False
        pos = event.position().toPoint()
        e = model.entry(index.row())
        if (model.display_group_collapsed(e.name)
                and index.column() in (COL_FLAGS, COL_CONFLICTS)):
            return False

        if index.column() == COL_VERSION:
            if (event.button() != Qt.LeftButton or e.is_separator
                    or not self._hit_centered_text(pos, opt.rect, index)):
                return False
            from gui_qt.modlist.menu import _set_version
            _set_version(self.parent(), model, index.row())
            return True

        if index.column() == COL_PRIORITY:
            if (event.button() != Qt.LeftButton or e.is_separator
                    or e.locked or model.flat_sort_active
                    or not self._hit_centered_text(pos, opt.rect, index)):
                return False
            from gui_qt.modlist.menu import _set_priority
            _set_priority(self.parent(), model, index.row())
            return True

        # Only flags backed by an action consume the click.
        if index.column() == COL_FLAGS:
            if e.is_separator:
                return False
            bits = model.data(index, FlagsRole) or 0
            hit = self._hit_clickable_flag_bit(pos, opt.rect, bits, row_flags(index))
            if hit:
                view = self.parent()
                cb = getattr(view, "on_flag_clicked", None)
                if callable(cb):
                    cb(index.row(), hit)
                    return True
            return False

        # Conflicts cell: a click on a conflict icon opens the Show Conflicts
        # tab for the mod (same tab as the right-click menu item).
        if index.column() == COL_CONFLICTS:
            if e.is_separator:
                return False
            if self._hit_conflict_icon(pos, opt.rect, index):
                view = self.parent()
                cb = getattr(view, "on_show_conflicts", None)
                if callable(cb):
                    cb(e.name)
                    return True
            return False

        if e.is_separator:
            # The view handles the arrow and lock controls. Releases elsewhere
            # stay unhandled so normal separator-row selection can complete.
            return False

        # Mod row: checkbox area toggles enabled.
        box = self._checkbox_hit_rect(opt.rect, index)
        if box.contains(pos):
            model.toggle(index.row())
            return True
        return False
