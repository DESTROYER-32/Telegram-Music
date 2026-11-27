import io
from unittest.mock import AsyncMock, MagicMock, patch

from mutagen.id3 import ID3
import pytest

from Backend.streaming.utils import FlacMetadataRepairer, repair_flac_metadata


def _block(btype: int, body: bytes, last: bool = False) -> bytes:
    return bytes([btype | (0x80 if last else 0)]) + len(body).to_bytes(3, "big") + body


def _streaminfo() -> bytes:
    return (
        (4096).to_bytes(2, "big") + (4096).to_bytes(2, "big")
        + (16).to_bytes(3, "big") + (4096).to_bytes(3, "big")
        + bytes(8) + bytes(16)
    )


def _picture(mime: bytes = b"image/jpeg", data: bytes = b"\xff\xd8fakejpeg") -> bytes:
    desc = b""
    return (
        (3).to_bytes(4, "big")
        + len(mime).to_bytes(4, "big") + mime
        + len(desc).to_bytes(4, "big") + desc
        + (100).to_bytes(4, "big") + (100).to_bytes(4, "big")
        + (24).to_bytes(4, "big") + (0).to_bytes(4, "big")
        + len(data).to_bytes(4, "big") + data
    )


AUDIO = b"\xff\xf8" + bytes(range(256)) * 40


def _flac(*blocks: bytes) -> bytes:
    return b"fLaC" + b"".join(blocks) + AUDIO


def test_non_flac_unchanged():
    data = b"ID3\x04\x00" + bytes(1000)
    assert repair_flac_metadata(data) is data


def test_valid_picture_unchanged():
    data = _flac(_block(0, _streaminfo()), _block(6, _picture(), last=True))
    assert repair_flac_metadata(data) is data


def test_empty_mime_picture_becomes_padding():
    pic = _picture(mime=b"")
    data = _flac(_block(0, _streaminfo()), _block(6, pic, last=True))
    out = repair_flac_metadata(data)
    assert len(out) == len(data)
    pos = 4 + 4 + 34
    assert out[pos] == 0x81  # PADDING, last-block flag preserved
    assert out[pos + 1:pos + 4] == len(pic).to_bytes(3, "big")
    assert out[pos + 4:pos + 4 + len(pic)] == pic
    assert out.endswith(AUDIO)
    assert out[:pos] == data[:pos]


def test_truncated_picture_data_becomes_padding():
    pic = _picture()[:-5]  # data_len claims more bytes than present
    body = pic[:-4] + (len(pic) + 100).to_bytes(4, "big") + pic[-4:]
    data = _flac(_block(0, _streaminfo()), _block(6, body, last=True))
    out = repair_flac_metadata(data)
    assert out[4 + 4 + 34] == 0x81
    assert len(out) == len(data)


def test_picture_spanning_chunk_end_untouched():
    pic = _picture()
    data = _flac(_block(0, _streaminfo()), _block(6, pic, last=True))
    cut = data[:4 + 4 + 34 + 4 + 20]  # header + partial picture body
    assert repair_flac_metadata(cut) is cut


def test_only_broken_block_fixed_and_last_flag_kept():
    comment = _block(4, b"\x00\x00\x00\x00\x00\x00\x00\x00")
    broken = _block(6, _picture(mime=b""))
    padding = _block(1, bytes(64), last=True)
    data = _flac(_block(0, _streaminfo()), comment, broken, padding)
    out = repair_flac_metadata(data)
    assert len(out) == len(data)
    assert out[4 + 4 + 34:4 + 4 + 34 + len(comment)] == comment
    pic_pos = 4 + 4 + 34 + len(comment)
    assert out[pic_pos] == 0x01  # not last, converted to PADDING
    pad_pos = pic_pos + len(broken)
    assert out[pad_pos] == 0x81  # original last block keeps flag
    assert out.endswith(AUDIO)


def test_short_header_chunk_unchanged():
    assert repair_flac_metadata(b"fLaC\x00") == b"fLaC\x00"


def test_streaming_repairer_handles_header_split_across_chunks():
    pic = _picture(mime=b"", data=bytes(1000))
    file_bytes = _flac(_block(0, _streaminfo()), _block(6, pic, last=True))
    pic_pos = 4 + 4 + 34
    split = pic_pos + 2  # PICTURE header straddles the chunk boundary

    repairer = FlacMetadataRepairer()
    out = (
        repairer.feed(file_bytes[:split])
        + repairer.feed(file_bytes[split:])
        + b"".join(repairer.flush())
    )

    assert len(out) == len(file_bytes)
    assert out[pic_pos] == 0x81
    assert out[pic_pos + 1:pic_pos + 4] == len(pic).to_bytes(3, "big")
    assert out.endswith(AUDIO)


def _id3_prefix() -> bytes:
    buf = io.BytesIO()
    ID3().save(buf)
    return buf.getvalue()


def test_id3_prefixed_flac_picture_becomes_padding():
    pic = _picture(mime=b"")
    prefix = _id3_prefix()
    data = prefix + _flac(_block(0, _streaminfo()), _block(6, pic, last=True))

    out = repair_flac_metadata(data)

    assert len(out) == len(data)
    assert out[:len(prefix)] == prefix
    assert out[len(prefix):len(prefix) + 4] == b"fLaC"
    pic_pos = len(prefix) + 4 + 4 + 34
    assert out[pic_pos] == 0x81
    assert out[pic_pos + 1:pic_pos + 4] == len(pic).to_bytes(3, "big")
    assert out.endswith(AUDIO)


def test_invalid_id3_header_does_not_repair_flac():
    pic = _picture(mime=b"")
    # Synchsafe size bytes must not have their high bit set.
    bad_prefix = b"ID3\x04\x00\x00\xff\x00\x00\x00"
    data = bad_prefix + _flac(_block(0, _streaminfo()), _block(6, pic, last=True))
    assert repair_flac_metadata(data) is data


@pytest.mark.asyncio
async def test_stream_range_repairs_first_chunk():
    from Backend.streaming.streamer import AudioStreamer

    pic = _picture(mime=b"")
    file_bytes = _flac(_block(0, _streaminfo()), _block(6, pic, last=True))

    streamer = AudioStreamer(MagicMock())
    fake_fid = MagicMock(dc_id=2)
    session = MagicMock()
    session.send = AsyncMock(return_value=MagicMock(bytes=file_bytes))

    with patch.object(streamer, "get_file_properties", AsyncMock(return_value=fake_fid)), \
         patch.object(streamer, "_get_media_session", AsyncMock(return_value=session)), \
         patch("Backend.telegram.clients.select_best_client", return_value=(0, streamer.client)), \
         patch("Backend.database.db.MusicDB.get_cached_setting", side_effect=lambda k, d=None: d):
        out = b"".join([
            chunk async for chunk in streamer.stream_range(
                chat_id=-100111, message_id=1, start_byte=0, end_byte=len(file_bytes) - 1,
            )
        ])

    assert len(out) == len(file_bytes)
    assert out != file_bytes
    pic_pos = 4 + 4 + 34
    assert out[pic_pos] == 0x81
    assert out.endswith(AUDIO)


@pytest.mark.asyncio
async def test_stream_range_repairs_id3_prefixed_first_chunk():
    from Backend.streaming.streamer import AudioStreamer

    pic = _picture(mime=b"")
    prefix = _id3_prefix()
    file_bytes = prefix + _flac(_block(0, _streaminfo()), _block(6, pic, last=True))

    streamer = AudioStreamer(MagicMock())
    fake_fid = MagicMock(dc_id=2)
    session = MagicMock()
    session.send = AsyncMock(return_value=MagicMock(bytes=file_bytes))

    with patch.object(streamer, "get_file_properties", AsyncMock(return_value=fake_fid)), \
         patch.object(streamer, "_get_media_session", AsyncMock(return_value=session)), \
         patch("Backend.telegram.clients.select_best_client", return_value=(0, streamer.client)), \
         patch("Backend.database.db.MusicDB.get_cached_setting", side_effect=lambda k, d=None: d):
        out = b"".join([
            chunk async for chunk in streamer.stream_range(
                chat_id=-100111, message_id=1, start_byte=0, end_byte=len(file_bytes) - 1,
            )
        ])

    assert len(out) == len(file_bytes)
    assert out[:len(prefix)] == prefix
    pic_pos = len(prefix) + 4 + 4 + 34
    assert out[pic_pos] == 0x81
    assert out.endswith(AUDIO)


@pytest.mark.asyncio
async def test_stream_range_mid_file_range_untouched():
    from Backend.streaming.streamer import AudioStreamer

    pic = _picture(mime=b"")
    file_bytes = _flac(_block(0, _streaminfo()), _block(6, pic, last=True))
    start = 4 + 4 + 34 + 4 + len(pic)  # first audio byte

    streamer = AudioStreamer(MagicMock())
    fake_fid = MagicMock(dc_id=2)
    session = MagicMock()
    session.send = AsyncMock(return_value=MagicMock(bytes=file_bytes))

    with patch.object(streamer, "get_file_properties", AsyncMock(return_value=fake_fid)), \
         patch.object(streamer, "_get_media_session", AsyncMock(return_value=session)), \
         patch("Backend.telegram.clients.select_best_client", return_value=(0, streamer.client)), \
         patch("Backend.database.db.MusicDB.get_cached_setting", side_effect=lambda k, d=None: d):
        out = b"".join([
            chunk async for chunk in streamer.stream_range(
                chat_id=-100111, message_id=1, start_byte=start, end_byte=len(file_bytes) - 1,
            )
        ])

    assert out == file_bytes[start:]


@pytest.mark.asyncio
async def test_first_chunk_still_repaired_after_auth_key_session_refresh():
    from pyrogram.errors import AuthKeyUnregistered
    from Backend.streaming.streamer import AudioStreamer

    pic = _picture(mime=b"")
    file_bytes = _flac(_block(0, _streaminfo()), _block(6, pic, last=True))

    stale = MagicMock()
    stale.stop = AsyncMock()
    stale.send = AsyncMock(side_effect=AuthKeyUnregistered())
    fresh = MagicMock()
    fresh.send = AsyncMock(return_value=MagicMock(bytes=file_bytes))

    streamer = AudioStreamer(MagicMock())
    streamer.client.media_sessions = {2: stale}
    acquisitions = []

    async def get_session(dc_id, client=None):
        acquisitions.append(dc_id)
        return stale if len(acquisitions) == 1 else fresh

    with patch.object(streamer, "get_file_properties", AsyncMock(return_value=MagicMock(dc_id=2))), \
         patch.object(streamer, "_get_media_session", AsyncMock(side_effect=get_session)), \
         patch("Backend.telegram.clients.select_best_client", return_value=(0, streamer.client)), \
         patch("Backend.telegram.clients.client_failures", {}), \
         patch("Backend.telegram.clients.work_loads", {}), \
         patch("Backend.streaming.streamer.asyncio.sleep", new_callable=AsyncMock), \
         patch("Backend.database.db.MusicDB.get_cached_setting", side_effect=lambda k, d=None: d):
        out = b"".join([
            chunk async for chunk in streamer.stream_range(
                chat_id=-100111, message_id=1, start_byte=0, end_byte=len(file_bytes) - 1,
            )
        ])

    assert len(out) == len(file_bytes)
    assert out[4 + 4 + 34] == 0x81
    assert out.endswith(AUDIO)
    stale.stop.assert_awaited_once()
    fresh.send.assert_awaited()


def test_large_picture_with_real_mime_and_wrong_data_length_is_detected():
    from Backend.streaming.utils import _PICTURE_PREFIX_BYTES, _picture_block_invalid

    data = b"\xff\xd8" + bytes(100 * 1024)
    assert _PICTURE_PREFIX_BYTES >= 12 + len(b"image/jpeg") + 20
    valid = _picture(mime=b"image/jpeg", data=data)
    assert not _picture_block_invalid(
        valid[:_PICTURE_PREFIX_BYTES], declared_length=len(valid)
    )

    broken = bytearray(valid)
    declared_len_pos = len(broken) - 4 - len(data)
    broken[declared_len_pos:declared_len_pos + 4] = (len(data) + 7).to_bytes(4, "big")
    assert _picture_block_invalid(
        bytes(broken[:_PICTURE_PREFIX_BYTES]), declared_length=len(broken)
    )


@pytest.mark.asyncio
async def test_stream_range_repairs_large_picture_with_real_mime_and_wrong_length():
    from Backend.streaming.streamer import AudioStreamer

    data = b"\xff\xd8" + bytes(100 * 1024)
    pic = bytearray(_picture(mime=b"image/jpeg", data=data))
    declared_len_pos = len(pic) - 4 - len(data)
    pic[declared_len_pos:declared_len_pos + 4] = (len(data) + 7).to_bytes(4, "big")
    assert len(pic) > 64 * 1024
    file_bytes = _flac(_block(0, _streaminfo()), _block(6, bytes(pic), last=True))

    streamer = AudioStreamer(MagicMock())
    session = MagicMock()
    session.send = AsyncMock(side_effect=lambda *a, **kw: MagicMock(bytes=file_bytes))

    with patch.object(streamer, "get_file_properties", AsyncMock(return_value=MagicMock(dc_id=2))), \
         patch.object(streamer, "_get_media_session", AsyncMock(return_value=session)), \
         patch("Backend.telegram.clients.select_best_client", return_value=(0, streamer.client)), \
         patch("Backend.database.db.MusicDB.get_cached_setting",
               side_effect=lambda k, d=None: 64 if k == "streaming_chunk_size_kb" else d):
        out = b"".join([
            chunk async for chunk in streamer.stream_range(
                chat_id=-100111, message_id=1, start_byte=0, end_byte=len(file_bytes) - 1,
            )
        ])

    assert len(out) == len(file_bytes)  # byte length and range offsets unchanged
    pic_pos = 4 + 4 + 34
    assert out[pic_pos] == 0x81
    assert out[pic_pos + 1:pic_pos + 4] == len(pic).to_bytes(3, "big")
    assert out[pic_pos + 4:pic_pos + 4 + len(pic)] == bytes(pic)
    assert out.endswith(AUDIO)


@pytest.mark.asyncio
async def test_stream_range_repairs_picture_larger_than_first_chunk():
    from Backend.streaming.streamer import AudioStreamer

    # 64 KB is the smallest configured chunk; a malformed PICTURE block much
    # larger than that used to stay untouched because repair ran once only on
    # the first chunk.
    pic = _picture(mime=b"", data=b"\xff\xd8" + bytes(100 * 1024))
    assert len(pic) > 64 * 1024
    file_bytes = _flac(_block(0, _streaminfo()), _block(6, pic, last=True))

    streamer = AudioStreamer(MagicMock())
    session = MagicMock()
    session.send = AsyncMock(side_effect=lambda *a, **kw: MagicMock(bytes=file_bytes))

    with patch.object(streamer, "get_file_properties", AsyncMock(return_value=MagicMock(dc_id=2))), \
         patch.object(streamer, "_get_media_session", AsyncMock(return_value=session)), \
         patch("Backend.telegram.clients.select_best_client", return_value=(0, streamer.client)), \
         patch("Backend.database.db.MusicDB.get_cached_setting",
               side_effect=lambda k, d=None: 64 if k == "streaming_chunk_size_kb" else d):
        out = b"".join([
            chunk async for chunk in streamer.stream_range(
                chat_id=-100111, message_id=1, start_byte=0, end_byte=len(file_bytes) - 1,
            )
        ])

    assert len(out) == len(file_bytes)
    pic_pos = 4 + 4 + 34
    assert out[pic_pos] == 0x81
    assert out[pic_pos + 1:pic_pos + 4] == len(pic).to_bytes(3, "big")
    assert out.endswith(AUDIO)
