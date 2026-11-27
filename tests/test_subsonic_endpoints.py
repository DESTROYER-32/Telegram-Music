from Backend.subsonic.router import (
    subsonic_response,
    subsonic_error,
    _format_song,
    safe_int,
)


def test_subsonic_response_format():
    res = subsonic_response({"testKey": "testVal"})
    body = res.body.decode("utf-8")
    assert '"status":"ok"' in body or '"status": "ok"' in body
    assert '"openSubsonic":true' in body or '"openSubsonic": true' in body
    assert "testKey" in body


def test_subsonic_error_format():
    res = subsonic_error(40, "Wrong username or password")
    body = res.body.decode("utf-8")
    assert '"status":"failed"' in body or '"status": "failed"' in body
    assert '"code":40' in body or '"code": 40' in body
    assert "Wrong username or password" in body


def test_safe_int():
    assert safe_int("42") == 42
    assert safe_int("invalid", 10) == 10
    assert safe_int(None, 5) == 5
    assert safe_int(123) == 123


def test_format_song():
    track_doc = {
        "id": "t123",
        "title": "Song Title",
        "artist_name": "Artist Name",
        "album_name": "Album Name",
        "year": 2023,
        "genre": "Rock",
        "track_number": 2,
        "disc_number": 1,
        "duration": 210,
        "size": 5242880,
        "suffix": "flac",
        "mime_type": "audio/flac",
        "starred": 1700000000.0,
    }
    formatted = _format_song(track_doc)
    assert formatted["id"] == "t123"
    assert formatted["title"] == "Song Title"
    assert formatted["artist"] == "Artist Name"
    assert formatted["album"] == "Album Name"
    assert formatted["year"] == 2023
    assert formatted["genre"] == "Rock"
    assert formatted["track"] == 2
    assert formatted["coverArt"] == "tr-t123"
    assert formatted["starred"] == 1700000000000
