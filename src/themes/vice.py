"""Vice theme - a neon Florida sunset, inspired by the look of GTA VI.

Violet night surfaces, hot-pink accent and selection, peach / gold sunset
highlights and ocean teal for links and info.  Every key mirrors dark.py.
"""

NAME = "Vice"

CTK_APPEARANCE = "dark"

# Theme-aware defaults for legacy/Tk conflict and separator colour hooks.
THEME_DEFAULTS_OVERRIDE: dict[str, str] = {
    "conflict_higher":    "#14695c",
    "conflict_lower":     "#8c2136",
    "plugin_mod":         "#96521f",
    "plugin_separator":   "#96521f",
    "conflict_separator": "#54307a",
    "separator_bg":       "#4a2470",
}

# Signature colours
#   pink     #ff5fa8   selection / checkboxes (#ff85bf accent: light enough for dark labels)
#   peach    #ffb27a   separators, arrows, folders
#   gold     #ffd166   warnings
#   teal     #3fe0d0   links / info
#   violet   #150c22 -> #4a2470   surfaces and separator bars

PALETTE: dict[str, str | tuple] = {
    # Backgrounds - violet dusk.
    "BG_DEEP":       "#150c22",
    "BG_PANEL":      "#1d1130",
    "BG_HEADER":     "#26163e",
    "BG_ROW":        "#1b102c",
    "BG_ROW_ALT":    "#221437",
    "BG_ROW_HOVER":  "#3a2058",
    "BG_LIST":       "#120a1d",
    "BG_SEP":        "#4a2470",
    "BG_HOVER":      "#472461",
    "BG_SELECT":     "#ff5fa8",
    "BG_HOVER_ROW":  "#3a2058",

    # Accents - neon pink.
    "ACCENT":        "#ff85bf",
    "ACCENT_HOV":    "#ffa3cf",
    "TEXT_ON_ACCENT":"#1c0a1e",

    # Text - warm blush white fading to lavender.
    "TEXT_MAIN":     "#ffe8f0",
    "TEXT_DIM":      "#b094c8",
    "TEXT_MUTED":    "#d6bce2",
    "TEXT_FAINT":    "#8a6ca6",
    "TEXT_SEP":      "#ffc79e",
    "TEXT_WHITE":    "#ffffff",
    "TEXT_BLACK":    "#1c0a1e",
    "TEXT_OK":       "#5fe3b0",
    "TEXT_ERR":      "#ff6b7d",
    "TEXT_WARN":     "#ffd166",
    "TEXT_OK_BRIGHT":   "#7ff5c6",
    "TEXT_ERR_BRIGHT":  "#ff8593",
    "TEXT_WARN_BRIGHT": "#ffe08a",

    # Borders - purple haze.
    "BORDER":        "#43285f",
    "BORDER_DIM":    "#533373",
    "BORDER_FAINT":  "#684389",

    # Buttons - reds.
    "RED_BTN":       "#d42c4e",
    "RED_HOV":       "#ee4263",
    "BTN_DANGER":        "#d42c4e",
    "BTN_DANGER_HOV":    "#ee4263",
    "BTN_DANGER_ALT":    "#a8243f",
    "BTN_DANGER_ALT_HOV":"#c42e4c",
    "BTN_DANGER_DEEP":   "#741c33",
    "BTN_DANGER_DEEP_HOV":"#932541",
    "BTN_CANCEL":        "#b52a49",
    "BTN_CANCEL_HOV":    "#d0385a",

    # Buttons - palm greens.
    "BTN_SUCCESS":          "#14806c",
    "BTN_SUCCESS_HOV":      "#1a9a82",
    "BTN_SUCCESS_ALT":      "#116a5a",
    "BTN_SUCCESS_ALT_HOV":  "#14806c",
    "BTN_SUCCESS_DEEP":     "#0e5448",
    "BTN_SUCCESS_DEEP_HOV": "#116a5a",

    # Buttons - sunset oranges.
    "BTN_WARN":          "#ff8f52",
    "BTN_WARN_HOV":      "#ffa673",
    "BTN_WARN_DEEP":     "#a8501f",
    "BTN_WARN_DEEP_HOV": "#c26029",
    "BTN_WARN_BROWN":    "#7d3f22",
    "BTN_WARN_BROWN_HOV":"#96502d",
    "BTN_WARN_ORANGE":   "#ff8a5c",
    "BTN_WARN_ORANGE_HOV":"#ff986e",

    # Buttons - ocean blues.
    "BTN_INFO":          "#1f7596",
    "BTN_INFO_HOV":      "#278db4",
    "BTN_INFO_DEEP":     "#195a76",
    "BTN_INFO_DEEP_HOV": "#1f7596",
    "BTN_NEUTRAL":       "#5a3a80",
    "BTN_NEUTRAL_HOV":   "#6e4a99",

    # Buttons - violet-grey neutrals.
    "BTN_GREY":        "#3a2456",
    "BTN_GREY_HOV":    "#4c316e",
    "BTN_GREY_ALT":    "#2e1c47",
    "BTN_GREY_ALT_HOV":"#40285e",

    # Buttons - purples.
    "BTN_PURPLE":     "#8a45d0",
    "BTN_PURPLE_HOV": "#a05fe3",

    # Tree tags.
    "TAG_FOLDER":       "#ffb27a",
    "TAG_BSA":          "#ffd166",
    "TAG_BSA_ALT":      "#3fe0d0",
    "TAG_INI_PROFILE":  "#3fe0d0",
    "TAG_BUNDLED_FG":   "#8fd8ff",
    "TAG_BUNDLED_BG":   "#173a55",
    "TAG_INSTALLED_BG": "#134a42",
    "TAG_UNORDERED_FG": "#8a6ca6",

    # Tones.
    "TONE_GREEN":     "#5fe3b0",
    "TONE_RED":       "#ff6b7d",
    "TONE_BLUE":      "#62b8ff",
    "TONE_CYAN":      "#3fe0d0",
    "TONE_BLUE_SOFT": "#8fd8ff",
    "TONE_FLAG":      "#ffb27a",

    # Scrollbars.
    "SCROLL_BG":     "#54307a",
    "SCROLL_TROUGH": "#120a1d",
    "SCROLL_ACTIVE": "#ff5fa8",

    # Overlays / special surfaces.
    "BG_OVERLAY_ERR":  "#351226",
    "BG_OVERLAY_DEEP": "#0f0819",
    "BG_CARD":         "#26163e",
    "BG_CARD_ALT":     "#1f1233",
    "BG_GREEN_ROW":    "#134a42",
    "BG_GREEN_DEEP":   "#103b36",
    "BG_RED_DEEP":     "#521a30",
    "BG_ORANGE_DEEP":  "#5a301c",
    "BG_GREEN_TEXT":   "#a4f5d6",
    "BG_RED_TEXT":     "#ffb8c4",
    "BG_ORANGE_TEXT":  "#ffd3ab",
    "BG_BLUE_DEEP":    "#173a55",
    "BG_BLUE_TEXT":    "#b0e4ff",
    "BG_DARK_BLUE":    "#14203c",
    "BG_DARK_GREEN":   "#102a2c",
    "BG_ENTRY":        "#120a1d",
    "BG_BTN_SAVE":     "#1f7596",
    "BG_SELECT_BAR":   "#472461",
    "BG_MOD_REQ":      "#14806c",
    "BG_MOD_OPT":      "#a8501f",

    # Status colours.
    "STATUS_ERR_BRIGHT":    "#ff8593",
    "STATUS_BADGE_RED":     "#d42c4e",
    "STATUS_BADGE_GREEN":   "#1a9a82",
    "STATUS_SUCCESS_SOLID": "#5fe3b0",
    "STATUS_QUEUED":        "#ffb27a",
    "STATUS_DL_GREEN":      "#3fe0b0",

    # Card text.
    "TEXT_CARD":     "#ffe8f0",
    "TEXT_CARD_DIM": "#b094c8",
    "TEXT_CARD_MED": "#d6bce2",
    "TEXT_TREE_FG":  "#5fe3b0",

    # CTk light/dark tuples.
    "CTK_TEXT":       ("#1c0a1e", "#ffe8f0"),
    "CTK_FOOTER_FG":  ("#f3e8f5", "#26163e"),
    "CTK_FOOTER_HOV": ("#e8d8ec", "#3a2058"),
    "CTK_SEP":        ("#d8c4e0", "#43285f"),
    "CTK_SEP_ALT":    ("#e0d0e6", "#533373"),
    "CTK_BTN_HOVER":  ("gray90", "#3a2058"),

    # Dropdown / combobox arrow glyph.
    "DROPDOWN_ARROW": "#ffb27a",

    # Links.
    "LINK_BLUE":     "#3fe0d0",

    # Plugin-cycle status rows.
    "PLUGIN_CYCLE_ERR_BG":  "#521a30",
    "PLUGIN_CYCLE_ERR_FG":  "#ffb8c4",
    "PLUGIN_CYCLE_OK_BG":   "#134a42",
    "PLUGIN_CYCLE_OK_FG":   "#a4f5d6",
    "PLUGIN_CYCLE_WARN_BG": "#5a301c",
    "PLUGIN_CYCLE_WARN_FG": "#ffd3ab",
    "PLUGIN_CYCLE_ANCHOR":  "#ffb27a",
    "PLUGIN_CYCLE_LINK":    "#3fe0d0",

    # File conflict states.
    "FILE_WIN":      "#1fa88c",
    "FILE_LOSE":     "#e04a66",
    "FILE_DIM":      "#8a6ca6",
    "FILE_ANCHOR":   "#e08345",

    # Drag selection outline.
    "HIGHLIGHT_DRAG": "#3fe0d0",

    # Cross-panel conflict row highlights - row fills behind normal text.
    "CONFLICT_HL_WIN":    "#14695c",
    "CONFLICT_HL_LOSE":   "#8c2136",
    "CONFLICT_HL_ANCHOR": "#96521f",
    "REQ_HL_REQUIRES":    "#6d35ad",
    "REQ_HL_REQUIRED_BY": "#215a94",

    # Framework-status banner rows.
    "FRAMEWORK_INSTALLED_BG": "#134a42", "FRAMEWORK_INSTALLED_FG": "#a4f5d6",
    "FRAMEWORK_STAGED_BG":    "#5a301c", "FRAMEWORK_STAGED_FG":    "#ffd3ab",
    "FRAMEWORK_DISABLED_BG":  "#173a55", "FRAMEWORK_DISABLED_FG":  "#b0e4ff",
    "FRAMEWORK_MISSING_BG":   "#521a30", "FRAMEWORK_MISSING_FG":   "#ffb8c4",

    # Modlist boundary separator bands.
    "OVERWRITE_SEP_BG": "#7a2458", "OVERWRITE_SEP_FG": "#ffd9e8",
    "ROOT_SEP_BG":      "#17505c", "ROOT_SEP_FG":      "#a8f2ea",

    # Checkbox fill when checked.
    "CHECK_FILL": "#ff5fa8",
}
