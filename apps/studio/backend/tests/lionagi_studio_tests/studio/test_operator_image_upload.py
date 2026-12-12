# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import stat
import struct
import tempfile
import zlib

import pytest

from lionagi_studio.operator import _image_upload
from lionagi_studio.operator._image_upload import stage_image
from lionagi_studio.operator.store import OperatorValidationError

pytestmark = pytest.mark.asyncio

# A 1x1 RGBA PNG, also used in tests/protocols/messages/test_instruction.py.
_PIXEL = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
_PIXEL_SHA256 = "6b7fa434f92a8b80aab02d9bf1a12e49ffcae424e4013a1c4f68b67e3d2bbcd0"


async def chunks(*parts):
    for part in parts:
        yield part


def png(width, height):
    ihdr = b"IHDR" + struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return _PIXEL[:12] + ihdr + struct.pack(">I", zlib.crc32(ihdr))


def gif(signature=b"GIF89a", width=640, height=480):
    return signature + struct.pack("<HHBBB", width, height, 0, 0, 0)


def jpeg(width, height, marker=0xC0):
    frame = struct.pack(">BHHBBBB", 8, height, width, 1, 1, 0x11, 0)
    return b"\xff" + bytes([marker]) + struct.pack(">H", len(frame) + 2) + frame


def riff_chunk(kind, data):
    return kind + struct.pack("<I", len(data)) + data + bytes(len(data) % 2)


def webp(*parts):
    body = b"WEBP" + b"".join(parts)
    return b"RIFF" + struct.pack("<I", len(body)) + body


@pytest.mark.parametrize(
    ("data", "media_type", "width", "height"),
    [
        pytest.param(_PIXEL, "image/png", 1, 1, id="png"),
        pytest.param(
            png(8000, 27) + b"damaged image payload", "image/png", 8000, 27, id="png-header-only"
        ),
        pytest.param(gif(b"GIF87a"), "image/gif", 640, 480, id="gif87a"),
        pytest.param(gif(), "image/gif", 640, 480, id="gif89a"),
        pytest.param(b"\xff\xd8" + jpeg(321, 123), "image/jpeg", 321, 123, id="jpeg-baseline"),
        pytest.param(
            b"\xff\xd8\xff\xe1\x00\x0cExif\x00\x00\xff\xc0ab\xff" + jpeg(9, 7, 0xC2),
            "image/jpeg",
            9,
            7,
            id="jpeg-progressive-with-metadata-and-fill",
        ),
        pytest.param(
            b"\xff\xd8" + jpeg(80, 60, 0xDE) + jpeg(8, 6),
            "image/jpeg",
            80,
            60,
            id="jpeg-hierarchical-canvas",
        ),
        pytest.param(
            webp(riff_chunk(b"VP8 ", b"\x10\x00\x00\x9d\x01\x2a" + struct.pack("<HH", 777, 222))),
            "image/webp",
            777,
            222,
            id="webp-lossy",
        ),
        pytest.param(
            webp(riff_chunk(b"VP8L", b"\x2f" + struct.pack("<I", 255 | (16 << 14) | (1 << 28)))),
            "image/webp",
            256,
            17,
            id="webp-lossless",
        ),
        pytest.param(
            webp(riff_chunk(b"XMP ", b"x"), riff_chunk(b"VP8X", b"\x02\0\0\0\xff\x01\0\x0b\0\0")),
            "image/webp",
            512,
            12,
            id="webp-animation-canvas-after-padded-metadata",
        ),
    ],
)
async def test_header_and_original_bytes_survive_chunk_boundaries(
    tmp_path, data, media_type, width, height
):
    # Include empty chunks; the producer may split a header at any byte.
    async with stage_image(
        chunks(b"", *(data[n : n + 1] for n in range(len(data)))), tmp_path
    ) as staged:
        assert (staged.media_type, staged.width, staged.height) == (media_type, width, height)
        assert staged.byte_count == len(data)
        assert staged.sha256 == hashlib.sha256(data).hexdigest()
        assert staged.path.parent == tmp_path
        assert staged.path.read_bytes() == data
        if os.name == "posix":
            assert stat.S_IMODE(staged.path.stat().st_mode) == 0o600
    assert not tuple(tmp_path.iterdir())


async def test_overlapping_uploads_keep_independent_paths_hashes_and_raw_order(tmp_path):
    data = gif() + bytes(range(251)) * 600
    async with stage_image(chunks(_PIXEL), tmp_path) as first:
        async with stage_image(
            chunks(data[:8], data[8:100_008], data[100_008:]), tmp_path
        ) as second:
            assert first.path != second.path
            assert first.sha256 == _PIXEL_SHA256
            assert second.sha256 == hashlib.sha256(data).hexdigest()
            target = tmp_path / "published"
            second.path.rename(target)
        assert first.path.read_bytes() == _PIXEL
    assert list(tmp_path.iterdir()) == [target]
    assert target.read_bytes() == data


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b"not an image" * 4, id="unknown"),
        pytest.param(_PIXEL[:24], id="truncated-ihdr"),
        pytest.param(png(0x8000_0000, 1), id="invalid-png-dimension"),
        pytest.param(_PIXEL[:32] + bytes([_PIXEL[32] ^ 1]), id="bad-ihdr-crc"),
        pytest.param(gif(width=0), id="zero-canvas"),
        pytest.param(gif()[:-1], id="truncated-logical-screen"),
        pytest.param(b"\xff\xd8\xff\xe1\0\x40" + jpeg(2, 3), id="truncated-jpeg-app"),
        pytest.param(b"\xff\xd8\xff\xda" + b"\0" * 20 + jpeg(2, 3), id="scan-before-frame"),
        pytest.param(b"\xff\xd8" + jpeg(3, 5)[:-1], id="short-frame-header"),
        pytest.param(
            b"\xff\xd8" + jpeg(3, 5).replace(b"\x08", b"\x0c", 1), id="invalid-baseline-precision"
        ),
        pytest.param(webp(riff_chunk(b"VP8L", b"\x2f\0\0\0\xe0")), id="lossless-version"),
        pytest.param(webp(riff_chunk(b"VP8 ", bytes(10))), id="vp8-start-code"),
        pytest.param(webp(riff_chunk(b"VP8X", bytes(9))), id="short-vp8x"),
        pytest.param(b"RIFF\x04\0\0\0WEBP" + riff_chunk(b"VP8X", bytes(10)), id="outside-riff"),
    ],
)
async def test_unrecognized_or_incomplete_header_refuses_and_removes_stage(tmp_path, data):
    with pytest.raises(OperatorValidationError) as exc:
        async with stage_image(chunks(data), tmp_path):
            pytest.fail("invalid image staged")
    assert exc.value.code == "validation"
    assert not getattr(exc.value, "details", {})
    assert not tuple(tmp_path.iterdir())


async def test_jpeg_with_height_deferred_to_dnl_needs_a_pre_scan_height(tmp_path):
    # T.81 B.2.5 permits this representation. Even with DNL, the initial frame lacks height.
    data = (
        b"\xff\xd8"
        + jpeg(2, 0)
        + b"\xff\xda\0\x08\x01\x01\0\0\x3f\0\x01\xff\xdc\0\x04\0\x05\xff\xd9"
    )
    with pytest.raises(OperatorValidationError, match="before the first scan") as exc:
        async with stage_image(chunks(data), tmp_path):
            pytest.fail("deferred height admitted")
    assert exc.value.code == "validation"
    assert not getattr(exc.value, "details", {})
    assert not tuple(tmp_path.iterdir())


@pytest.mark.parametrize(
    "data",
    [
        png(8001, 2),
        gif(height=8001),
        b"\xff\xd8" + jpeg(8001, 5),
        webp(riff_chunk(b"VP8X", bytes(7) + (8000).to_bytes(3, "little"))),
    ],
    ids=["png-width", "gif-height", "jpeg-width", "webp-height"],
)
async def test_edge_limit_has_its_own_reason(tmp_path, data):
    with pytest.raises(OperatorValidationError) as exc:
        async with stage_image(chunks(data), tmp_path):
            pytest.fail("over-limit image staged")
    assert exc.value.details == {"reason": "image_dimensions_exceeded"}
    assert not tuple(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("unit", "admitted"),
    [
        pytest.param(b"\xff", _image_upload._JPEG_MAX_FILL_BYTES, id="fill-bytes"),
        pytest.param(
            b"\xff\xff\xff\xe0\0\x02",
            _image_upload._JPEG_MAX_FILL_BYTES // 2,
            id="fill-bytes-across-markers",
        ),
        pytest.param(b"\xff\x01", _image_upload._JPEG_MAX_MARKERS - 1, id="tem-markers"),
        pytest.param(b"\xff\xe0\0\x02", _image_upload._JPEG_MAX_MARKERS - 1, id="empty-segments"),
    ],
)
async def test_jpeg_header_scan_is_bounded(tmp_path, unit, admitted):
    async with stage_image(chunks(b"\xff\xd8" + unit * admitted + jpeg(4, 3)), tmp_path) as staged:
        assert (staged.media_type, staged.width, staged.height) == ("image/jpeg", 4, 3)
    with pytest.raises(OperatorValidationError) as exc:
        async with stage_image(chunks(b"\xff\xd8" + unit * (admitted + 1) + jpeg(4, 3)), tmp_path):
            pytest.fail("header past the scan bound staged")
    assert exc.value.code == "validation"
    assert not getattr(exc.value, "details", {})
    assert not tuple(tmp_path.iterdir())


async def test_raw_limit_is_inclusive_and_first_excess_chunk_stops_the_stream(tmp_path):
    data = _PIXEL + bytes(3_750_000 - len(_PIXEL))
    async with stage_image(chunks(data), tmp_path) as uploaded:
        assert uploaded.byte_count == 3_750_000

    async def over_limit():
        yield data
        yield b"x"
        pytest.fail("body polled after first excess byte")

    with pytest.raises(OperatorValidationError) as exc:
        async with stage_image(over_limit(), tmp_path):
            pytest.fail("oversized image staged")
    assert exc.value.details == {"reason": "image_bytes_exceeded"}
    assert not tuple(tmp_path.iterdir())


async def test_stream_failure_and_consumer_failure_remove_partial_or_valid_files(tmp_path):
    async def interrupted():
        yield _PIXEL + bytes(65536)
        raise OSError("body read failed")

    with pytest.raises(OSError, match="body read failed"):
        async with stage_image(interrupted(), tmp_path):
            pytest.fail("incomplete stream staged")
    assert not tuple(tmp_path.iterdir())

    with pytest.raises(RuntimeError, match="consumer failed"):
        async with stage_image(chunks(_PIXEL), tmp_path):
            raise RuntimeError("consumer failed")
    assert not tuple(tmp_path.iterdir())


@pytest.mark.parametrize("fail_operation", ["write", "flush"])
async def test_disk_failure_closes_and_unlinks_staging_file(tmp_path, monkeypatch, fail_operation):
    factory = tempfile.NamedTemporaryFile
    files = []

    def failing_file(**kwargs):
        file = factory(**kwargs)
        files.append(file)

        def fail(*_args):
            raise OSError("staging disk failure")

        setattr(file, fail_operation, fail)
        return file

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", failing_file)
    with pytest.raises(OSError, match="staging disk failure"):
        async with stage_image(chunks(_PIXEL), tmp_path):
            pytest.fail("failed staging file yielded")
    assert len(files) == 1 and files[0].closed
    assert not tuple(tmp_path.iterdir())


async def test_a_single_over_limit_chunk_is_refused_before_any_write(tmp_path, monkeypatch):
    factory = tempfile.NamedTemporaryFile

    def guarded_file(**kwargs):
        file = factory(**kwargs)
        file.write = lambda _data: pytest.fail("oversized chunk written")
        return file

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", guarded_file)
    with pytest.raises(OperatorValidationError) as exc:
        async with stage_image(chunks(bytes(3_750_001)), tmp_path):
            pytest.fail("oversized image staged")
    assert exc.value.details == {"reason": "image_bytes_exceeded"}
    assert not tuple(tmp_path.iterdir())


async def test_cancelled_upload_removes_partial_file(tmp_path):
    received = asyncio.Event()

    async def paused():
        yield _PIXEL + bytes(65536)
        received.set()
        await asyncio.Event().wait()

    async def upload():
        async with stage_image(paused(), tmp_path):
            pytest.fail("incomplete stream staged")

    task = asyncio.create_task(upload())
    try:
        await asyncio.wait_for(received.wait(), timeout=10)
        assert len(list(tmp_path.iterdir())) == 1
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not tuple(tmp_path.iterdir())
