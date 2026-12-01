"""Materializing the IR's assets as files — the seam that unburies the figures."""

from __future__ import annotations

import base64
import hashlib
from datetime import UTC, datetime
from pathlib import Path

from parsecraft.ir import (
    AssetKind,
    ChunkKind,
    DocumentMetadata,
    DocumentResult,
    ExtractedAsset,
    PageResult,
    StructuredChunk,
    materialize_assets,
    to_markdown,
)
from parsecraft.ir.assets import AssetMode, drop_assets, is_inline

_PAYLOAD = b"\x89PNG pixels"
_SHA = hashlib.sha256(_PAYLOAD).hexdigest()


def test_an_inlined_asset_is_written_to_a_file(tmp_path: Path) -> None:
    """The payload lands on disk, byte-identical, and the asset points at it."""
    document = _document(_asset("a1", "image/png", _data_uri(_PAYLOAD)))
    result = materialize_assets(document, tmp_path / "assets")
    written = result.pages[0].assets[0]
    path = Path(written.uri)
    assert path == tmp_path / "assets" / "a1.png"
    assert path.read_bytes() == _PAYLOAD
    # The digest the backend recorded still describes the bytes on disk.
    assert written.sha256 == _SHA == hashlib.sha256(path.read_bytes()).hexdigest()


def test_the_document_passed_in_is_not_mutated(tmp_path: Path) -> None:
    """The writer returns a NEW document; the caller's result is untouched."""
    document = _document(_asset("a1", "image/png", _data_uri(_PAYLOAD)))
    materialize_assets(document, tmp_path)
    assert document.pages[0].assets[0].uri.startswith("data:")


def test_an_asset_that_is_already_a_file_is_left_alone(tmp_path: Path) -> None:
    """The writer never overwrites a payload it did not inline."""
    existing = tmp_path / "already.png"
    existing.write_bytes(b"not ours")
    document = _document(_asset("a1", "image/png", str(existing)))
    result = materialize_assets(document, tmp_path)
    assert result.pages[0].assets[0].uri == str(existing)
    assert existing.read_bytes() == b"not ours"


def test_an_unknown_media_type_gets_the_default_extension(tmp_path: Path) -> None:
    """A media type the table does not know still gets a file."""
    document = _document(_asset("a1", "application/x-exotic", _data_uri(_PAYLOAD)))
    result = materialize_assets(document, tmp_path)
    assert Path(result.pages[0].assets[0].uri).name == "a1.bin"


def test_a_repeated_asset_id_does_not_overwrite(tmp_path: Path) -> None:
    """Two assets with one id get two files — no payload is lost."""
    document = _document(
        _asset("a1", "image/png", _data_uri(b"first")),
        _asset("a1", "image/png", _data_uri(b"second")),
    )
    result = materialize_assets(document, tmp_path)
    first, second = (Path(asset.uri) for asset in result.pages[0].assets)
    assert first.name == "a1.png"
    assert second.name == "a1-2.png"
    assert first.read_bytes() == b"first"
    assert second.read_bytes() == b"second"


def test_a_plain_data_uri_is_percent_decoded(tmp_path: Path) -> None:
    """A ``data:`` URI that is not base64 carries its payload as text."""
    document = _document(_asset("a1", "text/plain", "data:text/plain,hello%20world"))
    result = materialize_assets(document, tmp_path)
    assert Path(result.pages[0].assets[0].uri).read_bytes() == b"hello world"


def test_a_broken_base64_payload_writes_no_bytes(tmp_path: Path) -> None:
    """A payload that cannot be decoded is empty, never a crash."""
    document = _document(_asset("a1", "image/png", "data:image/png;base64,!!!not-base64!!!"))
    result = materialize_assets(document, tmp_path)
    assert Path(result.pages[0].assets[0].uri).read_bytes() == b""


def test_a_data_uri_without_a_payload_writes_no_bytes(tmp_path: Path) -> None:
    """A ``data:`` URI with no comma carries nothing."""
    document = _document(_asset("a1", "image/png", "data:image/png"))
    result = materialize_assets(document, tmp_path)
    assert Path(result.pages[0].assets[0].uri).read_bytes() == b""


def test_the_directory_is_created(tmp_path: Path) -> None:
    """A directory that does not exist yet is created."""
    target = tmp_path / "deep" / "assets"
    document = _document(_asset("a1", "image/png", _data_uri(_PAYLOAD)))
    materialize_assets(document, target)
    assert target.is_dir()


def test_a_page_without_assets_is_returned_as_it_was(tmp_path: Path) -> None:
    """Nothing to write means nothing changes."""
    document = _document()
    result = materialize_assets(document, tmp_path)
    assert result.pages[0].assets == []


def test_is_inline_tells_an_inline_uri_from_a_file() -> None:
    assert is_inline("data:image/png;base64,AAA") is True
    assert is_inline("assets/a1.png") is False


def test_the_projection_links_a_figure_whose_asset_is_a_file(tmp_path: Path) -> None:
    """A figure with a file asset renders as an image link."""
    document = _document(_asset("a1", "image/png", _data_uri(_PAYLOAD)), blocks=[_figure("a1")])
    result = materialize_assets(document, tmp_path)
    markdown = to_markdown(result)
    assert f"![]({tmp_path / 'a1.png'})" in markdown


def test_dropping_the_assets_takes_their_figures_with_them(tmp_path: Path) -> None:
    """A figure chunk whose asset is gone would DANGLE - it goes too."""
    document = _document(
        _asset("a1", "image/png", _data_uri(_PAYLOAD)),
        blocks=[_figure("a1"), _paragraph("b1", "after the figure")],
    )
    result = drop_assets(document)
    page = result.pages[0]
    assert page.assets == []
    assert [block.content for block in page.blocks] == ["after the figure"]
    # The page says why the picture is missing.
    assert [diagnostic.code for diagnostic in page.diagnostics] == ["images-not-extracted"]
    assert "1 image(s) were not extracted" in page.diagnostics[0].message


def test_dropping_the_assets_leaves_a_page_without_any_untouched(tmp_path: Path) -> None:
    """A page that never had an asset is not given a warning."""
    document = _document(blocks=[_paragraph("b1", "just text")])
    result = drop_assets(document)
    assert result.pages[0].diagnostics == []
    assert [block.content for block in result.pages[0].blocks] == ["just text"]


def test_the_asset_modes_are_the_three_delivery_shapes() -> None:
    """The closed set a caller thinks in: inline, files, none."""
    assert [mode.value for mode in AssetMode] == ["inline", "files", "none"]


def _data_uri(payload: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(payload).decode("ascii")


def _asset(asset_id: str, media_type: str, uri: str) -> ExtractedAsset:
    return ExtractedAsset(
        id=asset_id,
        kind=AssetKind.IMAGE,
        media_type=media_type,
        uri=uri,
        sha256=_SHA,
    )


def _paragraph(block_id: str, content: str) -> StructuredChunk:
    return StructuredChunk(
        id=block_id,
        kind=ChunkKind.PARAGRAPH,
        content=content,
        page_number=1,
        reading_order=1,
    )


def _figure(asset_id: str) -> StructuredChunk:
    return StructuredChunk(
        id="figure-1",
        kind=ChunkKind.FIGURE,
        content="",
        page_number=1,
        reading_order=0,
        metadata={"asset_id": asset_id},
    )


def _document(*assets: ExtractedAsset, blocks: list[StructuredChunk] | None = None) -> DocumentResult:
    page = PageResult(page_number=1, blocks=list(blocks or []), assets=list(assets))
    return DocumentResult(metadata=_metadata(page_count=1), pages=[page])


def _metadata(*, page_count: int) -> DocumentMetadata:
    return DocumentMetadata(
        format="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        package_version="0.0.0",
        page_count=page_count,
        produced_at=datetime(2026, 12, 1, tzinfo=UTC),
        source_hash="0" * 64,
        source_uri="file:///doc.docx",
    )
