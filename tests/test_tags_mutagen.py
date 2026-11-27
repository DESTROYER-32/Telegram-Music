import io
from mutagen.id3 import ID3, TIT2, TPE1, TALB, TRCK, TDRC, TCON
from Backend.metadata.tags import (
    clean_str,
    parse_filename_fallback,
    parse_tags_from_buffer,
)


def test_clean_str():
    assert clean_str("@some_channel Song Title [FLAC]") == "Song Title"
    assert clean_str("Artist  -  Track [320kbps] @promo") == "Artist - Track"
    assert clean_str(None) == ""


def test_parse_filename_fallback():
    res1 = parse_filename_fallback("01 - Daft Punk - One More Time.flac")
    assert res1["track_number"] == 1
    assert res1["artist_name"] == "Daft Punk"
    assert res1["title"] == "One More Time"

    res2 = parse_filename_fallback("Queen - Bohemian Rhapsody.mp3")
    assert res2["artist_name"] == "Queen"
    assert res2["title"] == "Bohemian Rhapsody"

    res3 = parse_filename_fallback("JustASongTitle.wav")
    assert res3["artist_name"] == "Unknown Artist"
    assert res3["title"] == "JustASongTitle"


def test_parse_id3_from_buffer():
    bio = io.BytesIO()
    id3 = ID3()
    id3.add(TIT2(encoding=3, text="Test Title"))
    id3.add(TPE1(encoding=3, text="Test Artist"))
    id3.add(TALB(encoding=3, text="Test Album"))
    id3.add(TRCK(encoding=3, text="3/12"))
    id3.add(TDRC(encoding=3, text="2021"))
    id3.add(TCON(encoding=3, text="Electronic"))
    id3.save(bio)

    raw_data = bio.getvalue() + b"\x00" * 500
    tags = parse_tags_from_buffer(raw_data, "test.mp3")

    assert tags["title"] == "Test Title"
    assert tags["artist_name"] == "Test Artist"
    assert tags["album_name"] == "Test Album"
    assert tags["track_number"] == 3
    assert tags["year"] == 2021
    assert tags["genre"] == "Electronic"


def test_parse_tags_invalid_buffer():
    assert parse_tags_from_buffer(b"") == {}
    assert parse_tags_from_buffer(b"\x00" * 10) == {}
    assert parse_tags_from_buffer(b"gibberishrandombytes" * 5) == {}
