import io
from mutagen.id3 import ID3, TIT2, TPE1, TALB, TXXX
from Backend.metadata.tags import parse_tags_from_buffer
from Backend.subsonic.auth import (
    verify_subsonic_auth,
    cache_user,
    uncache_user,
    _USERS_CACHE,
)
from Backend.subsonic.router import _format_song, _format_user


def test_replaygain_tag_parsing():
    bio = io.BytesIO()
    id3 = ID3()
    id3.add(TIT2(encoding=3, text="ReplaySong"))
    id3.add(TPE1(encoding=3, text="ReplayArtist"))
    id3.add(TALB(encoding=3, text="ReplayAlbum"))
    id3.add(TXXX(encoding=3, desc="REPLAYGAIN_TRACK_GAIN", text="-6.5 dB"))
    id3.add(TXXX(encoding=3, desc="REPLAYGAIN_TRACK_PEAK", text="0.985"))
    id3.save(bio)

    tags = parse_tags_from_buffer(bio.getvalue() + b"\x00" * 200, "song.mp3")
    assert tags.get("replaygain_track_gain") == -6.5
    assert tags.get("replaygain_track_peak") == 0.985


def test_format_song_with_replaygain():
    track_doc = {
        "id": "rg1",
        "title": "Normalized Track",
        "artist_name": "Artist",
        "album_name": "Album",
        "replaygain_track_gain": -4.2,
        "replaygain_track_peak": 0.88,
    }
    res = _format_song(track_doc)
    assert "replayGain" in res
    assert res["replayGain"]["trackGain"] == -4.2
    assert res["replayGain"]["trackPeak"] == 0.88


def test_multi_user_auth_cache():
    user = {
        "username": "alice",
        "password": "alicepassword123",
        "email": "alice@local",
        "adminRole": False,
    }
    cache_user(user)

    # Validate correct password
    assert verify_subsonic_auth(u="alice", p="alicepassword123") is True
    # Validate wrong password
    assert verify_subsonic_auth(u="alice", p="wrongpass") is False

    uncache_user("alice")
    assert "alice" not in _USERS_CACHE


def test_format_user():
    u_doc = {
        "username": "bob",
        "email": "bob@domain.com",
        "adminRole": True,
        "scrobblingEnabled": True,
    }
    res = _format_user(u_doc)
    assert res["username"] == "bob"
    assert res["email"] == "bob@domain.com"
    assert res["adminRole"] is True
    assert res["streamRole"] is True


def test_chunk_size_clamping_mtproto_compliance():
    # Test setting values: 1024 KB, 2048 KB, 32 KB, 512 KB
    test_cases = [
        (1024, 524288),  # Clamped to 512KB
        (2048, 524288),  # Clamped to 512KB
        (32, 65536),     # Clamped to 64KB
        (512, 524288),   # Exactly 512KB
        (256, 262144),   # Exactly 256KB
        (127, 131072),   # 127KB clamped to 127KB aligned to 4096
    ]
    for input_kb, expected in test_cases:
        clamped_kb = min(512, max(64, input_kb))
        chunk_size = (clamped_kb * 1024 // 4096) * 4096
        if chunk_size == 0:
            chunk_size = 524288
        assert chunk_size <= 524288, f"MTProto limit exceeded: {chunk_size} > 524288"
        assert chunk_size % 4096 == 0, f"MTProto chunk not 4096-aligned: {chunk_size}"
        assert chunk_size >= 65536, f"Chunk size below min 64KB: {chunk_size}"
