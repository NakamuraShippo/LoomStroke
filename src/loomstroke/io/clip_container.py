"""Read bounded chunks and metadata from a Clip Studio Paint document."""

from __future__ import annotations

import os
import sqlite3
import struct
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

_FILE_HEADER = struct.Struct(">8sQQ")
_CHUNK_HEADER = struct.Struct(">8sQ")
_PNG_HEADER = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
_MAX_FILE_BYTES = 512 * 1024 * 1024
_MAX_DATABASE_BYTES = 64 * 1024 * 1024
_MAX_EXTERNAL_CHUNKS = 65_536
_MAX_SCHEMA_ROWS = 4_096
_MAX_PREVIEW_PIXELS = 67_108_864
_SAFE_FUNCTIONS = frozenset(
    {"abs", "coalesce", "count", "ifnull", "length", "max", "min", "typeof"}
)


@dataclass
class ClipContainer:
    db: sqlite3.Connection
    external_chunks: dict[int, tuple[int, int]]
    _file: BinaryIO
    _file_size: int

    def read_at(self, offset: int, length: int) -> bytes:
        return _read_at(self._file, self._file_size, offset, length)

    def preview_png(
        self, *, max_pixels: int = _MAX_PREVIEW_PIXELS, canvas_size: tuple[int, int] | None = None
    ) -> bytes:
        """Return the stored canvas image when it matches the canvas dimensions."""
        width, height = canvas_size or (None, None)
        rows = self.db.execute(
            "SELECT p.ImageData, p.ImageWidth, p.ImageHeight "
            "FROM main.CanvasPreview AS p JOIN main.Canvas AS c ON p.CanvasId = c.MainId "
            "WHERE p.ImageType = 1 AND typeof(p.ImageData) = 'blob' "
            "AND p.ImageWidth = coalesce(?, c.CanvasWidth) "
            "AND p.ImageHeight = coalesce(?, c.CanvasHeight) LIMIT 2",
            (width, height),
        ).fetchall()
        if len(rows) != 1:
            raise ValueError("The CLIP file has no unique full-size canvas preview")
        png, width, height = rows[0]
        if len(png) < 33 or not png.startswith(_PNG_HEADER):
            raise ValueError("The CLIP canvas preview is not a PNG")
        png_width, png_height = struct.unpack_from(">II", png, len(_PNG_HEADER))
        if (
            (png_width, png_height) != (width, height)
            or min(png_width, png_height) == 0
            or png_width * png_height > max_pixels
        ):
            raise ValueError("The CLIP canvas preview dimensions are invalid")
        return png


def _read_at(file: BinaryIO, file_size: int, offset: int, length: int) -> bytes:
    if offset < 0 or length < 0 or offset + length > file_size:
        raise ValueError("A CLIP chunk extends outside the file")
    file.seek(offset)
    payload = file.read(length)
    if len(payload) != length:
        raise ValueError("Unexpected end of CLIP file")
    return payload


def _read_chunk(file: BinaryIO, file_size: int, offset: int, expected: bytes) -> tuple[int, int]:
    name, length = _CHUNK_HEADER.unpack(_read_at(file, file_size, offset, _CHUNK_HEADER.size))
    payload_offset = offset + _CHUNK_HEADER.size
    if name != expected or payload_offset + length > file_size:
        raise ValueError("The CLIP chunk directory is invalid")
    return payload_offset, length


def _read_directory(file: BinaryIO, file_size: int) -> tuple[dict[int, tuple[int, int]], bytes]:
    if not _FILE_HEADER.size <= file_size <= _MAX_FILE_BYTES:
        raise ValueError("The CLIP file exceeds the input size limit or is incomplete")
    magic, declared_size, first_chunk = _FILE_HEADER.unpack(
        _read_at(file, file_size, 0, _FILE_HEADER.size)
    )
    if magic != b"CSFCHUNK" or declared_size != file_size or first_chunk != _FILE_HEADER.size:
        raise ValueError("The CLIP file header is invalid")

    head_offset, head_length = _read_chunk(file, file_size, first_chunk, b"CHNKHead")
    if head_length < 16:
        raise ValueError("The CLIP header chunk is incomplete")
    database_chunk = struct.unpack(">Q", _read_at(file, file_size, head_offset + 8, 8))[0]
    offset = head_offset + head_length
    if not offset <= database_chunk < file_size:
        raise ValueError("The CLIP database offset is invalid")

    external_chunks = {}
    while offset < database_chunk:
        if len(external_chunks) >= _MAX_EXTERNAL_CHUNKS:
            raise ValueError("The CLIP file has too many external chunks")
        payload_offset, length = _read_chunk(file, file_size, offset, b"CHNKExta")
        external_chunks[offset] = payload_offset, length
        offset = payload_offset + length
    if offset != database_chunk:
        raise ValueError("CLIP external data overlaps the database")

    database_offset, database_length = _read_chunk(file, file_size, database_chunk, b"CHNKSQLi")
    if not 100 <= database_length <= _MAX_DATABASE_BYTES:
        raise ValueError("The embedded CLIP database exceeds the size limit or is incomplete")
    footer, footer_length = _read_chunk(
        file, file_size, database_offset + database_length, b"CHNKFoot"
    )
    if footer != file_size or footer_length != 0:
        raise ValueError("The CLIP footer is invalid")

    return external_chunks, _read_at(file, file_size, database_offset, database_length)


def _validate_database_header(data: bytes) -> None:
    if not data.startswith(b"SQLite format 3\x00"):
        raise ValueError("The embedded CLIP database is not SQLite")
    page_size = struct.unpack_from(">H", data, 16)[0]
    if page_size == 1:
        page_size = 65_536
    if page_size < 512 or page_size & (page_size - 1) or len(data) % page_size:
        raise ValueError("The embedded CLIP database has invalid page sizing")


def _configure_database(db: sqlite3.Connection, data: bytes) -> None:
    _validate_database_header(data)
    db.execute("PRAGMA trusted_schema=OFF")
    db.deserialize(data)
    db.execute("PRAGMA query_only=ON")
    db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _MAX_DATABASE_BYTES)
    remaining = 10_000

    def limit_query_work() -> int:
        nonlocal remaining
        remaining -= 1
        return int(remaining <= 0)

    db.set_progress_handler(limit_query_work, 1_000)
    schema = db.execute("PRAGMA main.table_list").fetchmany(_MAX_SCHEMA_ROWS + 1)
    if len(schema) > _MAX_SCHEMA_ROWS:
        raise ValueError("The embedded CLIP database has too many tables")
    tables = frozenset(name.lower() for _, name, kind, *_ in schema if kind == "table")

    def authorize(action: int, target, argument, database, source) -> int:
        # Only plain table reads are useful. Never expand a view supplied by the file.
        if source is None:
            if action == sqlite3.SQLITE_SELECT:
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_READ and database == "main" and target.lower() in tables:
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_FUNCTION and argument in _SAFE_FUNCTIONS:
                return sqlite3.SQLITE_OK
            if (
                action == sqlite3.SQLITE_PRAGMA
                and target == "table_info"
                and argument
                and argument.lower() in tables
            ):
                return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    db.set_authorizer(authorize)
    db.row_factory = sqlite3.Row


@contextmanager
def open_clip_container(path: Path) -> Iterator[ClipContainer]:
    """Open the source read-only and keep its SQLite payload in memory."""
    with Path(path).open("rb") as file, closing(sqlite3.connect(":memory:")) as db:
        file_size = os.fstat(file.fileno()).st_size
        external_chunks, data = _read_directory(file, file_size)
        try:
            _configure_database(db, data)
            del data
            yield ClipContainer(db, external_chunks, file, file_size)
        except sqlite3.DatabaseError as exc:
            raise ValueError("The embedded CLIP database could not be read") from exc
