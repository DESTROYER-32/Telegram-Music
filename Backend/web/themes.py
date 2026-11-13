DEFAULT_THEME = "night"

THEMES = {
    "night": {
        "name": "Night",
        "is_dark": True,
        "colors": {
            "primary": "#A855F7",
            "on_primary": "#FFFFFF",
            "background": "#09090B",
            "card": "#18181B",
            "card_high": "#27272A",
            "border": "#27272A",
            "text": "#FAFAFA",
            "text_secondary": "#A1A1AA",
            "danger": "#EF4444",
            "ok": "#10B981",
        },
    },
    "ink": {
        "name": "Ink",
        "is_dark": True,
        "colors": {
            "primary": "#E9A23B",
            "on_primary": "#1A1405",
            "background": "#121212",
            "card": "#1A1A19",
            "card_high": "#232321",
            "border": "#2E2D2A",
            "text": "#EFECE6",
            "text_secondary": "#8F8A82",
            "danger": "#E5534B",
            "ok": "#7BB662",
        },
    },
}


def get_theme(theme_name: str = DEFAULT_THEME):
    return THEMES.get(theme_name, THEMES[DEFAULT_THEME])


def get_all_themes():
    return THEMES


def theme_key(request) -> str:
    key = request.cookies.get("theme") or request.session.get("theme")
    return key if key in THEMES else DEFAULT_THEME
