# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Stage the raw bytes of an Operator image upload (ADR-0083 D9)."""

from __future__ import annotations

import hashlib
import os
import struct
import tempfile
import uuid
import zlib
from collections.abc import AsyncIterable, AsyncIterator
from contextlib import ExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from lionagi.ln.concurrency import run_sync

from ..config import OperatorAttachmentLimits
from .store import OperatorValidationError

_WRITE_BLOCK = 64 * 1024
_DEFAULT_ATTACHMENT_LIMITS = OperatorAttachmentLimits()
# T.81 sets no limit on the markers or 0xFF fill bytes before a JPEG frame header,
# so a body of empty segments or fill bytes would run the scan once per byte of the
# upload. Past either bound the header is refused.
_JPEG_MAX_MARKERS = 1024  # stand-alone TEM markers included
_JPEG_MAX_FILL_BYTES = 1024  # over the whole scan


@dataclass(frozen=True)
class StagedImage:
    path: Path
    sha256: str
    byte_count: int
    media_type: str
    width: int
    height: int


def _bad_header() -> OperatorValidationError:
    return OperatorValidationError(
        "Expected a PNG, JPEG, GIF or WebP image header with dimensions."
    )


def _read(file: BinaryIO, size: int) -> bytes:
    data = file.read(size)
    if len(data) != size:
        raise _bad_header()
    return data


def _jpeg_dimensions(file: BinaryIO) -> tuple[int, int]:
    # T.81 B.2/B.3. APP/COM/table segments can be large and precede the frame.
    # A hierarchical sequence declares its final dimensions in DHP before its first SOF.
    file.seek(2)
    fill_bytes = 0
    for _ in range(_JPEG_MAX_MARKERS):
        if _read(file, 1) != b"\xff":
            break
        marker = _read(file, 1)[0]
        while marker == 0xFF:
            fill_bytes += 1
            if fill_bytes > _JPEG_MAX_FILL_BYTES:
                raise _bad_header()
            marker = _read(file, 1)[0]
        if marker == 0x01:  # stand-alone TEM marker
            continue
        if marker == 0 or 0xD0 <= marker <= 0xDA:  # no frame before scan/end
            raise _bad_header()
        length = int.from_bytes(_read(file, 2), "big")
        if length < 2:
            raise _bad_header()
        if marker == 0xDE or (0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC)):
            precision, height, width, components = struct.unpack(">BHHB", _read(file, 6))
            if not (2 <= precision <= 16 and components and length == 8 + 3 * components):
                raise _bad_header()
            if marker == 0xC0 and precision != 8:
                raise _bad_header()
            _read(file, 3 * components)
            if height == 0:
                raise OperatorValidationError("JPEG height must be declared before the first scan.")
            return width, height
        file.seek(length - 2, 1)
    raise _bad_header()


def _webp_dimensions(file: BinaryIO, riff_size: int) -> tuple[int, int]:
    # RFC 9649. RIFF chunks are little-endian and odd payload lengths have a pad byte.
    end = 8 + riff_size
    while file.tell() + 8 <= end:
        kind, size = struct.unpack("<4sI", _read(file, 8))
        next_chunk = file.tell() + size + size % 2
        if next_chunk > end:
            raise _bad_header()
        if kind == b"VP8X" and size == 10:
            header = _read(file, 10)
            width = 1 + int.from_bytes(header[4:7], "little")
            height = 1 + int.from_bytes(header[7:], "little")
            return width, height
        if kind == b"VP8L" and size >= 5:
            signature, bits = struct.unpack("<BI", _read(file, 5))
            if signature != 0x2F or bits >> 29:
                raise _bad_header()
            return 1 + (bits & 0x3FFF), 1 + ((bits >> 14) & 0x3FFF)
        if kind == b"VP8 " and size >= 10:
            header = _read(file, 10)
            if header[0] & 1 or header[3:6] != b"\x9d\x01\x2a":
                raise _bad_header()
            width, height = struct.unpack_from("<HH", header, 6)
            return width & 0x3FFF, height & 0x3FFF
        if kind in (b"VP8X", b"VP8L", b"VP8 ", b"ANIM", b"ANMF", b"ALPH", b"ICCP"):
            raise _bad_header()
        file.seek(next_chunk)  # metadata or an unknown chunk may precede the image header
    raise _bad_header()


def _image_header(file: BinaryIO, max_edge: int) -> tuple[str, int, int]:
    file.seek(0)
    header = _read(file, 12)
    if header == b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0d":
        chunk = _read(file, 17)
        crc = int.from_bytes(_read(file, 4), "big")
        if chunk[:4] != b"IHDR" or zlib.crc32(chunk) != crc:
            raise _bad_header()
        width, height, depth, color, compression, filtering, interlace = struct.unpack_from(
            ">IIBBBBB", chunk, 4
        )
        depths = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
        if max(width, height) > 0x7FFF_FFFF or depth not in depths.get(color, ()):
            raise _bad_header()
        if compression or filtering or interlace > 1:
            raise _bad_header()
        media_type = "image/png"
    elif header[:6] in (b"GIF87a", b"GIF89a"):
        _read(file, 1)  # complete logical screen descriptor
        width, height = struct.unpack_from("<HH", header, 6)
        media_type = "image/gif"
    elif header[:2] == b"\xff\xd8":
        width, height = _jpeg_dimensions(file)
        media_type = "image/jpeg"
    elif header[:4] == b"RIFF" and header[8:] == b"WEBP":
        width, height = _webp_dimensions(file, int.from_bytes(header[4:8], "little"))
        media_type = "image/webp"
    else:
        raise _bad_header()
    if not width or not height:
        raise _bad_header()
    if max(width, height) > max_edge:
        raise OperatorValidationError(
            f"Image width or height exceeds {max_edge:,} pixels.",
            details={"reason": "image_dimensions_exceeded"},
        )
    return media_type, width, height


async def _blocks(chunks: AsyncIterable[bytes], max_bytes: int) -> AsyncIterator[bytes | bytearray]:
    size = 0
    pending = bytearray()
    async for chunk in chunks:
        size += len(chunk)
        if size > max_bytes:
            raise OperatorValidationError(
                f"Image exceeds {max_bytes:,} bytes.", details={"reason": "image_bytes_exceeded"}
            )
        if pending and len(pending) + len(chunk) > _WRITE_BLOCK:
            yield pending
            pending.clear()
        if len(chunk) >= _WRITE_BLOCK:
            yield chunk
        else:
            pending.extend(chunk)
    if pending:
        yield pending


@asynccontextmanager
async def stage_image(
    chunks: AsyncIterable[bytes],
    directory: Path | int,
    limits: OperatorAttachmentLimits = _DEFAULT_ATTACHMENT_LIMITS,
) -> AsyncIterator[StagedImage]:
    """Stage within an existing, server-owned conversation directory; yield a closed, flushed file.

    The caller may rename it within the context. Any temporary name still present is removed on
    exit, including a failed or cancelled upload or consumer.
    """
    with ExitStack() as cleanup:

        def open_temp() -> tuple[BinaryIO, Path]:
            if isinstance(directory, int):
                path = Path(f".upload-{uuid.uuid4().hex}")
                fd = os.open(
                    path,
                    os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=directory,
                )

                def unlink() -> None:
                    with suppress(FileNotFoundError):
                        os.unlink(path, dir_fd=directory)

                cleanup.callback(unlink)
                try:
                    file = os.fdopen(fd, "w+b")
                except BaseException:
                    os.close(fd)
                    raise
            else:
                file = tempfile.NamedTemporaryFile(dir=directory, prefix=".upload-", delete=False)
                path = Path(file.name)
                cleanup.callback(path.unlink, missing_ok=True)
            cleanup.callback(file.close)
            return file, path

        try:
            file, path = await run_sync(open_temp)
            digest = hashlib.sha256()

            def write_block(block: bytes | bytearray) -> None:
                file.write(block)
                digest.update(block)

            async for block in _blocks(chunks, limits.max_image_bytes):
                await run_sync(write_block, block)

            def finish() -> StagedImage:
                file.flush()
                size = file.tell()
                media_type, width, height = _image_header(file, limits.max_image_edge)
                os.fsync(file.fileno())
                file.close()
                return StagedImage(path, digest.hexdigest(), size, media_type, width, height)

            yield await run_sync(finish)
        finally:
            # run_sync settles each active worker before cleanup. ExitStack also owns the file
            # if cancellation prevents the cleanup worker itself from starting.
            await run_sync(cleanup.close)
