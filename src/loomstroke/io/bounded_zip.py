"""Bound ZIP payload reads independently of the declared member size."""

from __future__ import annotations

import copy
import stat
import zlib
from io import BufferedIOBase, BytesIO
from pathlib import Path
from typing import IO, Literal, cast
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo

_READ_CHUNK_BYTES = 64 * 1024


class BoundedZipFile(ZipFile):
    """Track the payload bytes consumed during one archive read operation."""

    def __init__(self, path: Path | IO[bytes], *, max_read_bytes: int) -> None:
        super().__init__(path, "r")
        self.remaining_read_bytes = max_read_bytes


class BoundedZipExtractor(ZipFile):
    """Apply the same read limits while using ZipFile's standard extraction paths."""

    def __init__(self, path: Path, *, max_read_bytes: int, max_member_bytes: int) -> None:
        super().__init__(path, "r")
        self.remaining_read_bytes = max_read_bytes
        self._max_member_bytes = max_member_bytes

    def open(
        self,
        name: str | ZipInfo,
        mode: Literal["r", "w"] = "r",
        pwd: bytes | None = None,
        *,
        force_zip64: bool = False,
    ) -> IO[bytes]:
        if mode != "r":
            return super().open(name, mode, pwd=pwd, force_zip64=force_zip64)
        info = self.getinfo(name) if isinstance(name, str) else name
        _validate_member_limits(info, self._max_member_bytes, self.remaining_read_bytes)
        source = super().open(_unclamped_info(info), pwd=pwd)
        return cast(IO[bytes], _BoundedMemberStream(source, info, self))


class _BoundedMemberStream(BufferedIOBase):
    def __init__(
        self,
        source: IO[bytes],
        info: ZipInfo,
        archive: BoundedZipFile | BoundedZipExtractor | None,
    ) -> None:
        super().__init__()
        self._source = source
        self._name = info.filename
        self._remaining_bytes = info.file_size
        self._archive = archive
        self._expected_crc = getattr(info, "CRC", None)
        self._crc = 0

    def read(self, size: int | None = -1) -> bytes:
        if size == 0:
            return b""
        limit = self._remaining_bytes + 1
        archive = self._archive
        if archive is not None:
            limit = min(limit, archive.remaining_read_bytes + 1)
        chunk = self._source.read(limit if size is None or size < 0 else min(limit, size))
        if archive is not None:
            archive.remaining_read_bytes -= len(chunk)
        if len(chunk) > self._remaining_bytes:
            raise ValueError(f"Archive entry {self._name!r} stream exceeds declared size")
        if archive is not None and archive.remaining_read_bytes < 0:
            raise ValueError(f"Archive read budget exceeded reading {self._name!r}")
        self._remaining_bytes -= len(chunk)
        if not chunk and self._remaining_bytes:
            raise ValueError(f"Archive entry {self._name!r} stream is shorter than declared size")
        self._crc = zlib.crc32(chunk, self._crc)
        if not chunk and self._expected_crc is not None and self._crc != self._expected_crc:
            raise BadZipFile(f"Bad CRC-32 for file {self._name!r}")
        return chunk

    def readable(self) -> bool:
        return True

    def close(self) -> None:
        try:
            self._source.close()
        finally:
            super().close()


def validate_zip_entry(info: ZipInfo) -> None:
    # ZipInfo.filename is already truncated at a NUL by Python's ZIP parser.
    if "\x00" in info.orig_filename:
        raise ValueError(f"Archive entry has a NUL in its name: {info.filename}")
    if stat.S_ISLNK(info.external_attr >> 16):
        raise ValueError(f"Archive contains a symlink entry: {info.filename}")
    if min(info.file_size, info.compress_size) < 0 or (info.file_size and not info.compress_size):
        raise ValueError(
            f"Archive entry has an invalid compressed size (compress_size={info.compress_size}, "
            f"file_size={info.file_size}): {info.filename}"
        )


def read_zip_member(archive: ZipFile, name: str | ZipInfo, *, max_bytes: int) -> bytes:
    """Read one validated member in chunks and enforce its size while reading."""
    info = archive.getinfo(name) if isinstance(name, str) else name
    budget = archive if isinstance(archive, BoundedZipFile) else None
    _validate_member_limits(info, max_bytes, budget.remaining_read_bytes if budget else None)
    source = archive.open(_unclamped_info(info))
    with _BoundedMemberStream(source, info, budget) as stream, BytesIO() as payload:
        while chunk := stream.read(_READ_CHUNK_BYTES):
            payload.write(chunk)
        return payload.getvalue()


def read_zip_prefix(archive: ZipFile, info: ZipInfo, length: int) -> bytes:
    """Inspect a member header without reading the rest of the payload."""
    _validate_bounded_compression(info)
    with _BoundedMemberStream(archive.open(_unclamped_info(info)), info, None) as stream:
        return stream.read(length)


def _unclamped_info(info: ZipInfo) -> ZipInfo:
    """Let one byte past the declared size through so a forged size is detected.

    ``ZipFile`` truncates output at the declared ``file_size`` and then reports a
    CRC mismatch, which hides an oversized stream. The wrapper stream enforces the
    declared size and verifies the CRC itself.
    """
    probe = copy.copy(info)
    probe.file_size = info.file_size + 1
    if not probe.flag_bits & 0x1:  # Encrypted entries need the CRC for the password check.
        del probe.CRC
    return probe


def _validate_member_limits(info: ZipInfo, max_bytes: int, remaining_bytes: int | None) -> None:
    _validate_bounded_compression(info)
    if info.file_size > max_bytes:
        raise ValueError(f"Archive entry {info.filename!r} exceeds max size ({max_bytes:,} bytes)")
    if remaining_bytes is not None and info.file_size > remaining_bytes:
        raise ValueError(f"Archive read budget exceeded before reading {info.filename!r}")


def _validate_bounded_compression(info: ZipInfo) -> None:
    validate_zip_entry(info)
    # Python's ZIP reader bounds decompressor output for stored and deflated entries.
    if info.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
        raise ValueError(f"Archive entry {info.filename!r} uses an unsupported compression method")
