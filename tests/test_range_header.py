from fastapi import HTTPException
import pytest
from Backend.streaming.utils import parse_range_header


def test_standard_range():
    start, end = parse_range_header("bytes=0-499", 1000)
    assert start == 0
    assert end == 499


def test_case_insensitive_and_whitespace():
    start, end = parse_range_header("  Bytes = 100 - 200  ", 1000)
    assert start == 100
    assert end == 200


def test_prefix_range():
    # bytes=500- (from 500 to end)
    start, end = parse_range_header("bytes=500-", 1000)
    assert start == 500
    assert end == 999


def test_suffix_range():
    # bytes=-200 (last 200 bytes)
    start, end = parse_range_header("bytes=-200", 1000)
    assert start == 800
    assert end == 999


def test_multi_range_fallback_to_first():
    # Multi-range header: take first range
    start, end = parse_range_header("bytes=0-50, 100-200", 1000)
    assert start == 0
    assert end == 50


def test_zero_or_negative_file_size():
    start, end = parse_range_header("bytes=0-100", 0)
    assert start == 0
    assert end == 0

    start, end = parse_range_header("bytes=0-100", -5)
    assert start == 0
    assert end == 0


def test_none_or_empty_header():
    start, end = parse_range_header(None, 1000)
    assert start == 0
    assert end == 999

    start, end = parse_range_header("", 1000)
    assert start == 0
    assert end == 999


def test_out_of_bounds_range():
    with pytest.raises(HTTPException) as exc_info:
        parse_range_header("bytes=1500-2000", 1000)
    assert exc_info.value.status_code == 416
