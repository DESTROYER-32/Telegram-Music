"""Source-level regression tests for UI error-UX hardening.

These assert the browser-side source without needing a browser runtime: a
success toast must never be shown for a failed HTTP response, loading states
must be cleared on failure, and the mini players must surface stream errors.
"""

import re
from pathlib import Path

import pytest

from Backend.web.router import AVATAR_MAX_BYTES

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "Backend" / "web" / "templates"
STATIC_JS = ROOT / "Backend" / "web" / "static" / "js"


def _source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _js_function(source: str, name: str) -> str:
    """Return one top-level JS function body using brace matching."""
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
def base() -> str:
    return _source(TEMPLATES / "base.html")


@pytest.fixture(scope="module")
def app_js() -> str:
    return _source(STATIC_JS / "app.js")


def test_shared_response_error_helper(base: str) -> None:
    assert "window.responseErrorMessage = responseErrorMessage" in base
    helper = _js_function(base, "responseErrorMessage")
    assert "res, fallback" in helper
    assert "if (!res || res.ok) return null;" in helper
    assert "JSON.parse(text)" in helper
    for token in ("body.detail", "body.message", "body.error.message", "Array.isArray"):
        assert token in helper
    assert "HTTP ${res.status}" in helper
    assert "generic" in helper


@pytest.mark.parametrize(
    ("template", "function_name"),
    [
        ("settings.html", "saveBotPool"),
        ("settings.html", "saveServerSettings"),
        ("settings.html", "clearChannelData"),
        ("settings.html", "confirmClearScanDatabase"),
        ("settings.html", "submitAddChannel"),
        ("settings.html", "startScan"),
        ("settings.html", "pauseScan"),
        ("settings.html", "cancelScan"),
        ("settings.html", "deleteChannel"),
        ("dashboard.html", "triggerScan"),
        ("dashboard.html", "confirmClearScanDatabase"),
        ("dashboard.html", "dashClearChannel"),
        ("dashboard.html", "submitDashAddChannel"),
        ("dashboard.html", "dashDeleteChannel"),
        ("dashboard.html", "dashStartScan"),
        ("dashboard.html", "dashPauseScan"),
        ("dashboard.html", "dashCancelScan"),
        ("access_manage.html", "deleteUser"),
    ],
)
def test_action_handlers_report_http_failures(template: str, function_name: str) -> None:
    source = _source(TEMPLATES / template)
    handler = _js_function(source, function_name)
    assert "res.ok" in handler, f"{function_name} ignores the HTTP status"
    assert "responseErrorMessage(" in handler, f"{function_name} has no readable error message"
    assert "alert(" in handler, f"{function_name} has no visible failure state"


@pytest.mark.parametrize("template", ["settings.html", "dashboard.html"])
def test_http_200_scan_status_failures_are_visible(template: str) -> None:
    source = _source(TEMPLATES / template)
    helper = _js_function(source, "channelStatusError")
    assert '"not_found"' in helper
    assert '"not_scanning"' in helper
    assert source.count("channelStatusError(") >= 3
    assert "return alert(statusError)" in source


@pytest.mark.parametrize(
    ("template", "function_name"),
    [
        ("dashboard.html", "copyToClipboard"),
        ("access_manage.html", "copyToClipboard"),
    ],
)
def test_clipboard_success_wait_for_promise(template: str, function_name: str) -> None:
    handler = _js_function(_source(TEMPLATES / template), function_name)
    assert "await navigator.clipboard.writeText" in handler
    assert "catch (" in handler
    assert "Failed to copy" in handler
    success_index = handler.index("Copied to clipboard")
    write_index = handler.index("await navigator.clipboard.writeText")
    assert success_index > write_index


def test_dashboard_server_url_includes_rest_endpoint() -> None:
    source = _source(TEMPLATES / "dashboard.html")
    url_fn = _js_function(source, "subsonicUrl")
    assert 'window.location.origin + "/rest"' in url_fn
    assert "copyToClipboard(subsonicUrl())" in source
    assert "urlDisplay.textContent = subsonicUrl()" in source


def test_media_library_load_clears_loading_state_on_failure() -> None:
    source = _source(TEMPLATES / "media.html")
    loader = _js_function(source, "loadLibrary")
    for token in ("try {", "catch (e)", "res.ok", "responseErrorMessage(", "media-error"):
        assert token in loader
    assert "renderTracks()" in loader
    assert 'id="media-error"' in source


def test_media_player_reports_stream_errors() -> None:
    source = _source(TEMPLATES / "media.html")
    probe = _js_function(source, "probeStream")
    assert "responseErrorMessage(" in probe
    assert 'method: "HEAD"' in probe
    error_index = source.index('audio.addEventListener("error"')
    error_handler = source[error_index : error_index + 600]
    assert "showMediaError(" in error_handler
    assert "streamProbe" in error_handler


def test_app_silent_fetch_paths_now_show_toasts(app_js: str) -> None:
    assert "window.showToast = showToast" in app_js
    for name in (
        "loadHomeFeed",
        "openAlbumDetail",
        "playAlbumDirect",
        "openArtistDetail",
        "loadUserPlaylists",
        "loadSmartPlaylist",
        "loadStarredPlaylist",
        "openPlaylistDetail",
        "loadAllAlbums",
        "loadAllArtists",
        "loadAllTracks",
    ):
        handler = _js_function(app_js, name)
        assert "showToast(" in handler, f"{name} still fails silently"
        assert "responseErrorMessage(" in handler, f"{name} does not surface the server reason"


def test_app_audio_error_uses_stream_probe(app_js: str) -> None:
    probe = _js_function(app_js, "probeStream")
    assert 'method: "HEAD"' in probe
    assert "responseErrorMessage(" in probe
    error_index = app_js.index('audio.addEventListener("error"')
    error_handler = app_js[error_index : error_index + 700]
    assert "streamProbe" in error_handler
    assert 'showToast(reason || "Playback failed for this track.' in error_handler
    assert app_js.count("streamProbe = probeStream(") >= 2


def test_profile_avatar_preview_is_wired() -> None:
    source = _source(TEMPLATES / "profile.html")
    assert 'id="avatar-file"' in source
    assert 'onchange="previewAvatar(this)"' in source
    assert "function previewAvatar(input)" in source


def test_profile_avatar_limit_matches_backend() -> None:
    source = _source(TEMPLATES / "profile.html")
    assert AVATAR_MAX_BYTES == 2 * 1024 * 1024
    assert "up to 2 MB" in source
    assert "2 * 1024 * 1024" in source
