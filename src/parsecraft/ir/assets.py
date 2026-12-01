"""Materializing the IR's assets as files.

A backend hands the IR an asset whose ``uri`` is a ``data:`` URI: the
payload, base64-encoded, inside the result. That keeps a conversion
self-contained — one JSON file carries everything — but it also **buries the
figures**: a consumer that wants the PICTURE has to decode base64 itself,
and a Markdown projection cannot show it at all.

This module is the seam that lets a caller ask for the assets as files:
:func:`materialize_assets` writes every inlined payload under a directory
and returns a result whose assets point at the written files. The IR stays
the single source of truth — the projection still renders from it, and now a
figure whose asset is a file renders as an image link instead of a line of
nothing.

The writer is deliberately plain: bytes in, bytes out, one file per asset,
named after the asset's id. It does not transcode, resize, deduplicate or
guess — the payload a backend produced is the payload on disk.
"""

from __future__ import annotations

import base64
import binascii
from pathlib import Path
from urllib.parse import unquote_to_bytes

from parsecraft.ir.models import DocumentResult, ExtractedAsset, PageResult

#: File extension per media type — the written asset's name.
_EXTENSIONS: dict[str, str] = {
    "application/pdf": ".pdf",
    "image/bmp": ".bmp",
    "image/gif": ".gif",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/svg+xml": ".svg",
    "image/tiff": ".tiff",
    "image/webp": ".webp",
    "image/x-emf": ".emf",
    "image/x-msmetafile": ".emf",
    "image/x-wmf": ".wmf",
    "text/csv": ".csv",
    "text/plain": ".txt",
}

#: The extension of an asset whose media type the table does not know.
_DEFAULT_EXTENSION = ".bin"

#: The prefix of an inline payload.
_DATA_URI = "data:"

#: The marker that says the inline payload is base64.
_BASE64_MARKER = ";base64,"


def materialize_assets(result: DocumentResult, directory: Path) -> DocumentResult:
    """Write every inlined asset to ``directory``; return a result pointing at the files.

    An asset whose ``uri`` is a ``data:`` URI is decoded and written to
    ``<directory>/<asset id><extension>``; its ``uri`` becomes that path, so
    the JSON output carries a path a program can open and the Markdown
    projection can link to. An asset that ALREADY points at a file is left
    alone — the writer never overwrites a payload it did not inline.

    The result is a NEW document: the one passed in is not mutated, and the
    pages keep their order, their blocks and their diagnostics.
    """
    directory.mkdir(parents=True, exist_ok=True)
    taken: set[str] = set()
    pages = [_page_with_written_assets(page, directory, taken) for page in result.pages]
    return result.model_copy(update={"pages": pages})


def _page_with_written_assets(page: PageResult, directory: Path, taken: set[str]) -> PageResult:
    """One page whose inlined assets now point at written files."""
    if not page.assets:
        return page
    assets = [_written_asset(asset, directory, taken) for asset in page.assets]
    return page.model_copy(update={"assets": assets})


def _written_asset(asset: ExtractedAsset, directory: Path, taken: set[str]) -> ExtractedAsset:
    """One asset: written to a file when it is inlined, untouched otherwise."""
    payload = _inline_payload(asset.uri)
    if payload is None:
        return asset
    path = directory / _file_name(asset, taken)
    path.write_bytes(payload)
    return asset.model_copy(update={"uri": str(path)})


def _inline_payload(uri: str) -> bytes | None:
    """The bytes an inline ``data:`` URI carries, or ``None`` when it is not one.

    A ``data:`` URI whose payload cannot be read yields NO bytes rather than
    an exception: the asset still gets its file, and the file is empty. The
    engine builds these URIs itself, so a broken one means a broken payload
    — not a broken conversion.
    """
    if not is_inline(uri):
        return None
    _, _, remainder = uri.partition(",")
    if not remainder:
        return b""
    if _BASE64_MARKER in uri:
        try:
            return base64.b64decode(remainder, validate=True)
        except (binascii.Error, ValueError):
            return b""
    return unquote_to_bytes(remainder)


def is_inline(uri: str) -> bool:
    """Whether the URI carries its payload inline (a ``data:`` URI)."""
    return uri.startswith(_DATA_URI)


def _file_name(asset: ExtractedAsset, taken: set[str]) -> str:
    """A file name for the asset, unique within the document.

    The asset's id is the name — it already carries the backend and the
    page, so two assets of one document never collide. An id that repeats
    anyway (two backends, one id) gets a numeric suffix rather than
    overwriting a payload that is already on disk.
    """
    extension = _EXTENSIONS.get(asset.media_type, _DEFAULT_EXTENSION)
    stem = asset.id
    name = f"{stem}{extension}"
    counter = 1
    while name in taken:
        counter += 1
        name = f"{stem}-{counter}{extension}"
    taken.add(name)
    return name
