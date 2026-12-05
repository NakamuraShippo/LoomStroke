"""Bound the number of bytes read from an aiohttp response stream."""

from __future__ import annotations

import aiohttp

_READ_CHUNK_BYTES = 64 * 1024


async def read_response_bytes(
    response: aiohttp.ClientResponse, max_bytes: int, *, prefix_only: bool = False
) -> bytes:
    """Read a bounded response or a bounded prefix for diagnostics."""
    body = bytearray()
    remaining = max_bytes
    probe_bytes = 0 if prefix_only else 1
    while chunk := await response.content.read(min(_READ_CHUNK_BYTES, remaining + probe_bytes)):
        remaining -= len(chunk)
        if remaining < 0:
            raise aiohttp.ClientPayloadError(f"HTTP response exceeds {max_bytes:,} bytes")
        body.extend(chunk)
    return bytes(body)
