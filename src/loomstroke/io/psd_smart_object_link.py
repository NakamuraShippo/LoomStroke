"""Preserve Photoshop external links and resolve local files on demand."""

from __future__ import annotations

import os
import re
import stat
from datetime import UTC, datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from struct import error as StructError
from typing import BinaryIO
from urllib.parse import unquote, urlsplit
from uuid import UUID, uuid5

from psd_tools.constants import LinkedLayerType, Tag
from psd_tools.psd.bin_utils import is_readable, read_length_block, write_bytes, write_padding
from psd_tools.psd.descriptor import DescriptorBlock, String
from psd_tools.psd.linked_layer import LinkedLayer, LinkedLayers
from psd_tools.psd.tagged_blocks import TYPES

from .psd_smart_object_preview import MAX_SMART_OBJECT_BYTES

MAX_SMART_OBJECT_LINK_BYTES = MAX_SMART_OBJECT_BYTES + 64 * 1024
_INVALID_LINK = "Invalid or unsupported Photoshop Smart Object link."
_PSD_KINDS = {b"8BPS\0\1": (".psd", b"8BPS"), b"8BPS\0\2": (".psb", b"8BPB")}
_LOCATION_KEYS = (b"fullPath", b"originalPath", b"relPath")
_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:$")
_WINDOWS_DEVICE = re.compile(
    r"^(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", re.I
)
_IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003
_IO_REPARSE_TAG_CLOUD = 0x9000001A
_CLOUD_SUBTYPE_MASK = 0xFFFF0FFF
_CLOUD_RECALL_ATTRIBUTES = stat.FILE_ATTRIBUTE_OFFLINE | 0x00040000 | 0x00400000
_MAX_SELECTED_LINK_HOPS = 32
_RECORD_ERRORS = (
    AssertionError,
    AttributeError,
    IndexError,
    KeyError,
    NotImplementedError,
    OSError,
    OverflowError,
    RecursionError,
    StructError,
    TypeError,
    ValueError,
)


class _NativeLinkedLayer(LinkedLayer):
    """Retain the Photoshop v8 descriptor omitted by psd-tools' record parser."""

    extension = b""

    def write(self, fp: BinaryIO, padding: int = 1, **kwargs) -> int:
        written = super().write(fp, padding=1, **kwargs)
        written += write_bytes(fp, self.extension)
        return written + write_padding(fp, written, padding)


class _NativeLinkedLayers(LinkedLayers):
    @classmethod
    def read(cls, fp: BinaryIO, **kwargs) -> _NativeLinkedLayers:
        records = []
        while is_readable(fp, 8):
            raw = read_length_block(fp, fmt="Q", padding=4)
            with BytesIO(raw) as data:
                record = _NativeLinkedLayer.read(data)
                if record.version >= 8:
                    record.extension = data.read()
            records.append(record)
        return cls(records)


# psd-tools' parser discards these version-8 descriptors. Preserve the
# native bytes at decode time, including reads from embedded documents.
if TYPES.get(Tag.LINKED_LAYER_EXTERNAL) is LinkedLayers:
    TYPES[Tag.LINKED_LAYER_EXTERNAL] = _NativeLinkedLayers


def _descriptor_text(record: LinkedLayer, key: bytes) -> str:
    assert record.linked_file is not None
    field = record.linked_file.get(key)
    if field is None:
        return ""
    if not isinstance(field, String):
        raise ValueError(_INVALID_LINK)
    text = field.value.rstrip("\0")
    if "\0" in text:
        raise ValueError(_INVALID_LINK)
    return text


def _check_record(record: LinkedLayer, source_id: str) -> None:
    if (
        record.kind is not LinkedLayerType.EXTERNAL
        or record.uuid != source_id
        or len(record.filetype) != 4
        or record.linked_file is None
        or record.filesize is None
        or record.filesize < 0
        or len(record.data or b"") > MAX_SMART_OBJECT_BYTES
    ):
        raise ValueError(_INVALID_LINK)
    locations = tuple(_descriptor_text(record, key) for key in _LOCATION_KEYS)
    if not any(locations):
        raise ValueError(_INVALID_LINK)


def capture_smart_object_link(record: LinkedLayer, source_id: str) -> bytes:
    """Serialize one native external record without accessing its referenced file."""
    try:
        _check_record(record, source_id)
        raw = record.tobytes()
        parse_smart_object_link(raw, source_id)
        return raw
    except _RECORD_ERRORS as error:
        raise ValueError(_INVALID_LINK) from error


def parse_smart_object_link(raw: bytes, source_id: str) -> LinkedLayer:
    """Validate exact, bounded record data without interpreting paths."""
    if not 0 < len(raw) <= MAX_SMART_OBJECT_LINK_BYTES:
        raise ValueError(_INVALID_LINK)
    try:
        record = _read_link(raw)
        _check_record(record, source_id)
        if record.tobytes() != raw:
            raise ValueError(_INVALID_LINK)
        return record
    except _RECORD_ERRORS as error:
        raise ValueError(_INVALID_LINK) from error


def _read_link(raw: bytes) -> _NativeLinkedLayer:
    stream = BytesIO(raw)
    record = _NativeLinkedLayer.read(stream)
    extension = stream.read()
    if extension:
        if record.version < 8:
            raise ValueError(_INVALID_LINK)
        descriptor = DescriptorBlock.frombytes(extension)
        content_id = descriptor.get(b"contentID")
        if (
            not isinstance(content_id, String)
            or not content_id.value.endswith("\0")
            or str(UUID(content_id.value[:-1])) != content_id.value[:-1].lower()
            or descriptor.tobytes(padding=1) != extension
        ):
            raise ValueError(_INVALID_LINK)
        record.extension = extension
    return record


def _update_content_id(record: _NativeLinkedLayer, value: str) -> None:
    descriptor = (
        DescriptorBlock.frombytes(record.extension)
        if record.extension
        else DescriptorBlock(name="\0", classID=b"null")
    )
    descriptor[b"contentID"] = String(str(uuid5(UUID(record.uuid), value)) + "\0")
    record.extension = descriptor.tobytes(padding=1)


def prepare_smart_object_link_for_export(raw: bytes, source_id: str) -> LinkedLayer:
    """Provide the v8 content descriptor when an older record omitted it."""
    record = parse_smart_object_link(raw, source_id)
    assert isinstance(record, _NativeLinkedLayer)
    if record.version >= 8 and not record.extension:
        _update_content_id(record, "photoshop-external-content")
    return record


def _valid_component(component: str) -> bool:
    return (
        component != ".."
        and not any(ord(character) < 32 or character in ':<>|?*"\\' for character in component)
        and (
            os.name != "nt"
            or (component[-1] not in ". " and _WINDOWS_DEVICE.match(component) is None)
        )
    )


def _local_drive(path: Path) -> bool:
    if os.name != "nt":
        return path.anchor == "/"
    if not _WINDOWS_DRIVE.fullmatch(path.drive):
        return False
    from ctypes import windll  # noqa: PLC0415

    # A mapped network drive looks like an ordinary drive-letter path.
    return windll.kernel32.GetDriveTypeW(path.anchor) in (2, 3, 5, 6)


def _eligible_psd_path(path: Path) -> bool:
    return (
        path.is_absolute()
        and path.suffix.lower() in {".psd", ".psb"}
        and all(_valid_component(part) for part in path.parts[1:])
        and _local_drive(path)
    )


def _selected_link_target(component: Path, suffix: tuple[str, ...]) -> Path | None:
    raw_target = os.readlink(component)
    if os.name == "nt" and raw_target.startswith("\\\\?\\"):
        raw_target = raw_target[4:]
        if not re.match(r"^[A-Za-z]:[\\/]", raw_target):
            return None
    target = Path(raw_target)
    if target.anchor and not target.is_absolute():
        return None
    combined = component.parent / target
    return Path(os.path.normpath(combined.joinpath(*suffix)))


def _local_file(path: Path, *, selected: bool) -> tuple[Path, os.stat_result] | None:
    try:
        for _ in range(_MAX_SELECTED_LINK_HOPS):
            if not _eligible_psd_path(path):
                break
            for index, component in enumerate((*reversed(path.parents), path)):
                info = component.lstat()
                attributes = getattr(info, "st_file_attributes", 0)
                tag = getattr(info, "st_reparse_tag", 0)
                is_link = stat.S_ISLNK(info.st_mode)
                if not is_link and not attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    continue
                if not selected:
                    return None
                if is_link or tag == _IO_REPARSE_TAG_MOUNT_POINT:
                    target = _selected_link_target(component, path.parts[index + 1 :])
                    if target is None:
                        return None
                    path = target
                    break
                resident_cloud = (
                    tag & _CLOUD_SUBTYPE_MASK == _IO_REPARSE_TAG_CLOUD
                    and not attributes & _CLOUD_RECALL_ATTRIBUTES
                )
                if not resident_cloud:
                    return None
            else:
                return (path, info) if stat.S_ISREG(info.st_mode) else None
    except OSError:
        return None
    return None


def local_smart_object_path(path: Path, *, selected: bool = False) -> Path | None:
    """Check a local PSD/PSB path, following local aliases only if user-selected."""
    checked = _local_file(path, selected=selected)
    return checked[0] if checked is not None else None


def _absolute_reference(text: str) -> Path | None:
    if not text or any(ord(character) < 32 for character in text):
        return None
    if text.lower().startswith("file:"):
        try:
            uri = urlsplit(text)
            if uri.netloc or uri.query or uri.fragment or not uri.path.startswith("/"):
                return None
            text = unquote(uri.path, errors="strict")
        except ValueError:
            return None
        if os.name == "nt" and re.match(r"^/[A-Za-z]:/", text):
            text = text[1:]
    candidate = Path(text)
    return candidate if candidate.is_absolute() else None


def _relative_reference(text: str, document_dir: Path | None) -> Path | None:
    candidate = Path(text.replace("\\", "/"))
    if document_dir is None or candidate.anchor or not candidate.parts:
        return None
    if not all(_valid_component(part) for part in candidate.parts):
        return None
    return document_dir / candidate


def smart_object_link_targets_path(record: LinkedLayer, path: Path) -> bool:
    """Recognize an export that would overwrite its own linked contents."""
    output = path.absolute()
    normalized = os.path.normcase(os.path.normpath(output))
    full, original, relative = (_descriptor_text(record, key) for key in _LOCATION_KEYS)
    relative_path = Path(relative.replace("\\", "/"))
    for candidate in (
        _absolute_reference(full),
        output.parent / relative_path if relative_path.parts and not relative_path.anchor else None,
        _absolute_reference(original),
    ):
        if candidate is not None and os.path.normcase(os.path.normpath(candidate)) == normalized:
            return True
    return False


def resolve_smart_object_link(raw: bytes, source_id: str, document_dir: Path | None) -> Path | None:
    """Resolve an external link only when a caller explicitly requests it."""
    record = parse_smart_object_link(raw, source_id)
    full, original, relative = (_descriptor_text(record, key) for key in _LOCATION_KEYS)
    for candidate in (
        _absolute_reference(full),
        _relative_reference(relative, document_dir),
        _absolute_reference(original),
    ):
        if candidate is not None and local_smart_object_path(candidate) is not None:
            return candidate
    return None


def retarget_smart_object_link(raw: bytes, source_id: str, path: Path, contents: bytes) -> bytes:
    """Point the existing external record to a verified user-selected PSD/PSB."""
    record = parse_smart_object_link(raw, source_id)
    kind = _PSD_KINDS.get(contents[:6])
    checked = _local_file(path, selected=True)
    if kind is None or not 0 < len(contents) <= MAX_SMART_OBJECT_BYTES or checked is None:
        raise ValueError(_INVALID_LINK)
    path, info = checked
    if path.suffix.lower() != kind[0] or info.st_size != len(contents):
        raise ValueError(_INVALID_LINK)
    try:
        with path.open("rb") as stream:
            matches_contents = stream.read(len(contents) + 1) == contents
            opened = os.fstat(stream.fileno())
            if (
                not matches_contents
                or not os.path.samestat(opened, info)
                or opened.st_mtime_ns != info.st_mtime_ns
            ):
                raise ValueError(_INVALID_LINK)
    except OSError as error:
        raise ValueError(_INVALID_LINK) from error

    assert record.linked_file is not None
    record.filename = path.name + "\0"
    record.filetype = kind[1]
    record.filesize = len(contents)
    record.data = b""
    if record.child_id is not None:
        record.child_id = "\0"
    record.linked_file[b"Nm  "] = String(record.filename)
    record.linked_file[b"fullPath"] = String(path.as_uri() + "\0")
    record.linked_file[b"originalPath"] = String(str(path) + "\0")
    # The future parent export location is unknown.
    record.linked_file[b"relPath"] = String("\0")
    if record.version > 3:
        time = datetime.fromtimestamp(info.st_mtime, UTC)
        record.timestamp = (
            time.year,
            time.month,
            time.day,
            time.hour,
            time.minute,
            float(time.second),
        )
    if record.version >= 8:
        assert isinstance(record, _NativeLinkedLayer)
        _update_content_id(record, sha256(contents).hexdigest())
    return capture_smart_object_link(record, source_id)
