"""Source-level regressions for the remaining UI error-UX fixes.

These tests read the browser source directly (no browser runtime): they cover
the dashboard mini-player, stream-probe reason capture, helper consolidation in
profile.html, the deprecated legacy template, and leftover silent fetch paths.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "Backend" / "web" / "templates"
STATIC_JS = ROOT / "Backend" / "web" / "static" / "js"
ROUTER = ROOT / "Backend" / "web" / "router.py"

LISTED_SOURCES = [
    STATIC_JS / "app.js",
    TEMPLATES / "base.html",
    TEMPLATES / "dashboard.html",
    TEMPLATES / "media.html",
    TEMPLATES / "access_manage.html",
    TEMPLATES / "profile.html",
    TEMPLATES / "index.html",
]


def _source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _js_function(source: str, name: str) -> str:
    """Return one JS function declaration/expression using brace matching."""
    pattern = (
        r"\b(?:async\s+)?function\s+" + re.escape(name) + r"\s*\("
        + r"|window\." + re.escape(name) + r"\s*=\s*(?:async\s+)?function\s*\("
    )
    match = re.search(pattern, source)
    assert match, f"function {name}() is missing"
    opening = source.index("{", match.end())
    depth = 0
    for index in range(opening, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[match.start() : index + 1]
    raise AssertionError(f"function {name}() has unbalanced braces")


@pytest.fixture(scope="module")
def app_js() -> str:
    return _source(STATIC_JS / "app.js")


def test_dashboard_mini_player_reports_stream_errors() -> None:
    source = _source(TEMPLATES / "dashboard.html")
    assert 'id="dashboard-player-error"' in source
    status = _js_function(source, "showDashboardPlayerError")
    assert "textContent = message" in status
    assert 'classList.remove("hidden")' in status

    probe = _js_function(source, "probeStream")
    assert 'method: "HEAD"' in probe
    assert "responseErrorMessage(" in probe
    assert "Server reason:" in probe

    play = _js_function(source, "playMini")
    for token in (
        "currentStreamSrc = `/api/stream/",
        "audio.src = currentStreamSrc",
        "streamProbe = probeStream(currentStreamSrc,",
        "playPromise.catch(",
    ):
        assert token in play, f"dashboard playMini() is missing {token}"

    error_index = source.index('audio.addEventListener("error"')
    error_handler = source[error_index : error_index + 700]
    assert "showDashboardPlayerError(" in error_handler
    assert "streamProbe" in error_handler


@pytest.mark.parametrize(
    "path",
    [
        STATIC_JS / "app.js",
        TEMPLATES / "media.html",
        TEMPLATES / "dashboard.html",
    ],
)
def test_stream_probe_keeps_fallback_and_server_reason(path: Path) -> None:
    source = _source(path)
    probe = _js_function(source, "probeStream")
    assert 'method: "HEAD"' in probe
    assert 'responseErrorMessage(res, "")' in probe
    assert '"Request failed."' in probe
    assert (
        "Playback failed for this track. Verify connection or format." in source
    ), "good fallback copy is missing"
    assert "Server reason:" in probe
    # One bounded GET reads the error body that HEAD cannot carry. It is gated
    # on a known size, requests a single byte, and aborts after headers.
    assert 'headers: { Range: "bytes=0-0" }' in probe
    assert "AbortController" in probe
    assert "controller.abort()" in probe
    assert "Number(size) > 0" in probe
    assert "clearTimeout(timer)" in probe
    assert "after playback begins" in source
    assert "Range GET" in source


@pytest.mark.parametrize(
    "path",
    [
        STATIC_JS / "app.js",
        TEMPLATES / "media.html",
        TEMPLATES / "dashboard.html",
    ],
)
def test_play_rejections_surface_captured_stream_reason(path: Path) -> None:
    source = _source(path)
    assert "playPromise.catch(" in source
    assert "Promise.resolve(streamProbe).then(" in source
    assert source.count("streamProbe = probeStream(") >= 1
    assert "probeStream(currentStreamSrc," in source


def test_stream_probe_is_gated_on_known_track_size() -> None:
    app = _source(STATIC_JS / "app.js")
    assert "probeStream(currentStreamSrc, track.size)" in app
    assert "probeStream(currentStreamSrc, t.size)" in app
    for name in ("media.html", "dashboard.html"):
        source = _source(TEMPLATES / name)
        assert "playMini(t.id, t.title, t.artist_name || \"\", t.size)" in source


def test_profile_uses_shared_response_error_helper() -> None:
    source = _source(TEMPLATES / "profile.html")
    assert "async function responseErrorMessage" not in source
    wrapper = _js_function(source, "profileErrorMessage")
    assert wrapper.startswith("async function profileErrorMessage(")
    assert "await window.responseErrorMessage(res, fallback)" in wrapper
    assert "File or request is too large." in wrapper
    assert source.count("await profileErrorMessage(res,") >= 10
    assert "await responseErrorMessage(res," not in source


def test_legacy_index_template_is_marked_non_routable() -> None:
    source = _source(TEMPLATES / "index.html")
    assert "DEPRECATED / NON-ROUTABLE" in source
    assert "No route" in source and "renders it" in source
    assert "player DOM IDs" in source
    assert "index.html" not in _source(ROUTER)


@pytest.mark.parametrize(
    ("path", "function_name", "fallback_fragment"),
    [
        (STATIC_JS / "app.js", "restorePlayerState", "saved queue"),
        (STATIC_JS / "app.js", "loadStarredList", "liked songs"),
        (STATIC_JS / "app.js", "toggleCurrentStar", "liked songs"),
        (STATIC_JS / "app.js", "loadTrackLyrics", "lyrics"),
        (TEMPLATES / "dashboard.html", "loadRecent", "recent tracks"),
        (TEMPLATES / "dashboard.html", "loadDashboardChannels", "channels"),
        (TEMPLATES / "dashboard.html", "pollStreamMonitor", "telemetry"),
    ],
)
def test_remaining_fetch_failures_are_visible(
    path: Path, function_name: str, fallback_fragment: str
) -> None:
    handler = _js_function(_source(path), function_name)
    assert "responseErrorMessage(" in handler, f"{function_name} hides the server reason"
    assert "res.ok" in handler, f"{function_name} does not check the HTTP status"
    assert fallback_fragment in handler, f"{function_name} lacks a user-facing fallback"


def test_base_background_fetches_report_failures() -> None:
    source = _source(TEMPLATES / "base.html")
    assert "if (!res.ok) return;" not in source
    assert "Could not save preferences." in source
    assert "Could not load your profile." in source
    assert source.count("responseErrorMessage(res,") >= 2


@pytest.mark.parametrize("path", LISTED_SOURCES)
def test_no_silent_status_returns_remain(path: Path) -> None:
    source = _source(path)
    assert not re.search(r"if\s*\(\s*!\s*res\.ok\s*\)\s*return\s*;", source), path
