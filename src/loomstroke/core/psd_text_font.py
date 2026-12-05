"""Match PSD text and Qt font faces using OpenType names."""

from collections.abc import Iterable
from struct import iter_unpack, unpack_from

from PySide6.QtGui import QRawFont


def postscript_name(table: bytes) -> str | None:
    """OpenType name ID 6 identifies the font face to Photoshop."""
    if len(table) < 6:
        return None
    _, count, string_offset = unpack_from(">HHH", table)
    record_end = 6 + 12 * count
    if not record_end <= string_offset <= len(table):
        return None
    for platform, _, _, name_id, length, offset in iter_unpack(">6H", table[6:record_end]):
        if name_id != 6 or platform not in (0, 1, 3):
            continue
        start = string_offset + offset
        if start + length > len(table):
            continue
        encoding = "mac_roman" if platform == 1 else "utf-16-be"
        name = table[start : start + length].decode(encoding, errors="replace")
        if name and all("!" <= char <= "~" and char not in "[](){}<>/%" for char in name):
            return name
    return None


def has_glyphs(font: QRawFont, characters: Iterable[str]) -> bool:
    return all(font.supportsCharacter(ord(character)) for character in set(characters))
