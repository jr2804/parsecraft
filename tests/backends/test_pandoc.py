"""Offline tests for the pandoc backend (binary + wrapper stubbed)."""

from __future__ import annotations

import hashlib
import importlib
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from parsecraft.backends.errors import BackendError
from parsecraft.backends.pandoc.pandoc import (
    DESCRIPTOR,
    PANDOC_FORMATS,
    PANDOC_LAST_RESORT_FORMATS,
    PANDOC_READERS,
    factory,
)
from parsecraft.backends.protocol import BackendConfig, ConversionRequest, SourceDocument
from parsecraft.ir.models import ChunkKind, FailureCode, PageRange
from parsecraft.routing.models import RoutingConstraints
from parsecraft.routing.rules import is_hard_eligible

_CONFIG = BackendConfig(name="pandoc")


# ── descriptor: only verified formats ──────────────────────────────────────


def test_descriptor_declares_exactly_the_verified_formats() -> None:
    assert DESCRIPTOR.name == "pandoc"
    assert DESCRIPTOR.version == "0.1.0"
    assert set(DESCRIPTOR.capabilities.supported_formats) == set(PANDOC_FORMATS)
    # pandoc 3.11 has no ods/odp reader — never declared (verification rule)
    assert "application/vnd.oasis.opendocument.spreadsheet" not in PANDOC_FORMATS
    assert "application/vnd.oasis.opendocument.presentation" not in PANDOC_FORMATS
    assert set(PANDOC_READERS) == set(PANDOC_FORMATS)
    capabilities = DESCRIPTOR.capabilities
    assert capabilities.supports_page_ranges is False
    assert capabilities.supports_multi_page is False
    # Base dependency (pc-s7g) plus the engine gate that replaces the extra.
    assert capabilities.optional_dependency_group is None
    assert capabilities.convert_extra is None
    assert capabilities.required_engine == "pandoc"
    assert capabilities.gpu_requirement == 0.0
    assert capabilities.model_asset is None


def test_the_office_format_is_a_last_resort_claim() -> None:
    """Pandoc reads a DOCX, but its output for one is a lossy projection.

    The claim is what keeps it from leading while a backend that reads the
    format natively is eligible — and what lets it stay for the host that has
    neither, the caller who names it, and the document whose native readers
    all failed.
    """
    capabilities = DESCRIPTOR.capabilities
    assert set(capabilities.last_resort_formats) == set(PANDOC_LAST_RESORT_FORMATS)
    assert capabilities.last_resort_formats == ["application/vnd.openxmlformats-officedocument.wordprocessingml.document"]
    # The formats pandoc is the RIGHT reader for are not fallback claims.
    assert "text/html" not in capabilities.last_resort_formats
    assert "application/epub+zip" not in capabilities.last_resort_formats


# ── light factory: typed boundary errors ───────────────────────────────────


def test_factory_missing_extra_is_typed(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        raise ImportError("No module named 'pypandoc'", name="pypandoc")

    monkeypatch.setattr(importlib, "import_module", fake_import)
    with pytest.raises(BackendError) as exc_info:
        factory(_CONFIG)
    assert "base dependency" in str(exc_info.value)


def test_factory_rejects_impl_without_create(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib, "import_module", lambda name: ModuleType("bare.impl"))
    with pytest.raises(BackendError, match="must expose create"):
        factory(_CONFIG)


def test_missing_binary_is_typed_at_instantiation(monkeypatch: pytest.MonkeyPatch) -> None:
    # No fixture: install only the failing stub (binary missing at create()).
    monkeypatch.setitem(sys.modules, "pypandoc", make_fake_pypandoc({}, version_error=True))
    sys.modules.pop("parsecraft.backends.pandoc._impl", None)
    with pytest.raises(BackendError) as exc_info:
        factory(_CONFIG)
    assert "pandoc binary" in str(exc_info.value)  # the system binary, not the wrapper
    sys.modules.pop("parsecraft.backends.pandoc._impl", None)


# ── analyze: cheap size proxy ──────────────────────────────────────────────


def test_analyze_reports_single_text_bearing_page(pypandoc_stub: dict[str, Any]) -> None:
    backend = factory(_CONFIG)
    payload = b"PK\x03\x04office container bytes"
    analysis = backend.analyze(_source(payload))
    assert analysis.page_count == 1
    signal = analysis.signals[0]
    assert signal.has_native_text is True
    assert signal.blank is False
    assert signal.text_chars == len(payload)  # documented size proxy
    assert signal.replacement_char_ratio is None


def test_analyze_reads_file_uri(tmp_path: Path, pypandoc_stub: dict[str, Any]) -> None:
    path = tmp_path / "doc.docx"
    path.write_bytes(b"on disk")
    backend = factory(_CONFIG)
    analysis = backend.analyze(SourceDocument(uri=f"file://{path}", media_type=None, content=None))
    assert analysis.signals[0].text_chars == len(b"on disk")


# ── convert: bounds and typed failures ─────────────────────────────────────


def test_convert_single_page_happy_path(pypandoc_stub: dict[str, Any]) -> None:
    backend = factory(_CONFIG)
    result = backend.convert(make_request())
    assert result.failures == []
    assert len(result.pages) == 1
    block = result.pages[0].blocks[0]
    assert block.id == "pandoc-p1-b0"
    assert block.kind is ChunkKind.PARAGRAPH
    assert block.metadata == {"backend": "pandoc"}
    # the fake recorded the verified reader mapping
    assert pypandoc_stub["format"] == "docx"
    assert pypandoc_stub["to"] == "gfm"
    # the source is written to a file, so pandoc resolves the media it
    # references relative to the document
    assert pypandoc_stub["src_bytes"] == b"PK\x03\x04fake-office-bytes"
    # extraction is on by default: pandoc is asked for the payloads it names
    assert "--extract-media" in pypandoc_stub["extra_args"]


def test_convert_unsupported_media_type_is_typed(pypandoc_stub: dict[str, Any]) -> None:
    backend = factory(_CONFIG)
    result = backend.convert(make_request(media_type="text/plain"))
    assert result.pages == []
    assert [f.code for f in result.failures] == [FailureCode.INVALID_INPUT]
    assert "no verified reader" in result.failures[0].detail
    assert pypandoc_stub == {}  # conversion never attempted


def test_convert_page_range_beyond_page_one_is_typed(pypandoc_stub: dict[str, Any]) -> None:

    backend = factory(_CONFIG)
    result = backend.convert(make_request(page_range=PageRange(start=2, end=3)))
    assert [f.code for f in result.failures] == [FailureCode.INVALID_INPUT]
    assert "single-page" in result.failures[0].detail


def test_convert_cancellation_before_extraction(pypandoc_stub: dict[str, Any]) -> None:
    backend = factory(_CONFIG)
    result = backend.convert(make_request(cancellation=lambda: True))
    assert [f.code for f in result.failures] == [FailureCode.CANCELLED]
    assert result.pages == []


def test_convert_timeout_before_conversion(monkeypatch: pytest.MonkeyPatch, pypandoc_stub: dict[str, Any]) -> None:
    times = iter([0.0, 100.0, 100.0, 100.0])
    impl_module = importlib.import_module("parsecraft.backends.pandoc._impl")
    assert impl_module.monotonic is not None
    monkeypatch.setattr(impl_module, "monotonic", lambda: next(times))
    backend = factory(_CONFIG)
    result = backend.convert(make_request(timeout_s=1.0))
    assert [f.code for f in result.failures] == [FailureCode.TIMEOUT]
    assert result.failures[0].budget_s == 1.0


def test_convert_budget_exceeded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "pypandoc", make_fake_pypandoc({}, markdown="x" * 50))
    sys.modules.pop("parsecraft.backends.pandoc._impl", None)
    backend = factory(_CONFIG)
    result = backend.convert(make_request(max_output_chars=10))
    assert [f.code for f in result.failures] == [FailureCode.BUDGET_EXCEEDED]
    assert "50 produced" in result.failures[0].detail


def test_convert_failure_is_typed_when_pandoc_rejects_input(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "pypandoc", make_fake_pypandoc({}, convert_error=OSError("docx zip is corrupt")))
    sys.modules.pop("parsecraft.backends.pandoc._impl", None)
    backend = factory(_CONFIG)
    result = backend.convert(make_request())
    assert [f.code for f in result.failures] == [FailureCode.BACKEND_ERROR]
    assert "docx zip is corrupt" in result.failures[0].detail


# ── media: the payloads pandoc names (pc-5ps) ───────────────────────────────


def test_an_extracted_image_is_recorded_and_linked(monkeypatch: pytest.MonkeyPatch) -> None:
    """The image pandoc names comes back as a payload, not as a dangling path.

    The payload lives in the ASSET and nowhere else, and the image's place in
    the document is a FIGURE chunk linking it — the shape every other backend
    emits (pc-8xz).
    """
    payload = b"\x89PNG\r\n\x1a\nfake-pixels"
    monkeypatch.setitem(
        sys.modules,
        "pypandoc",
        make_fake_pypandoc({}, markdown='<img src="__MEDIA__/logo.png" />', media={"logo.png": payload}),
    )
    sys.modules.pop("parsecraft.backends.pandoc._impl", None)
    backend = factory(_CONFIG)
    result = backend.convert(make_request())
    assert result.failures == []
    page = result.pages[0]
    # The text keeps neither the payload nor a link to a file that is not there.
    content = page.blocks[0].content
    assert "__MEDIA__" not in content
    assert "data:image/png;base64," not in content
    # The payload is indexed as an asset, so a consumer finds it by hash.
    assert len(page.assets) == 1
    assert page.assets[0].media_type == "image/png"
    assert page.assets[0].sha256 == hashlib.sha256(payload).hexdigest()
    assert "data:image/png;base64," in page.assets[0].uri
    # And the figure links the asset, the shape every other backend emits.
    figure = page.blocks[1]
    assert figure.kind is ChunkKind.FIGURE
    assert figure.metadata["asset_id"] == page.assets[0].id
    assert page.diagnostics == []
    sys.modules.pop("parsecraft.backends.pandoc._impl", None)


def test_a_figure_carries_the_images_alt_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """The alt text is what the figure chunk carries, as everywhere else."""
    payload = b"\x89PNG\r\n\x1a\nfake-pixels"
    monkeypatch.setitem(
        sys.modules,
        "pypandoc",
        make_fake_pypandoc(
            {},
            markdown="![A logo](__MEDIA__/logo.png)",
            media={"logo.png": payload},
        ),
    )
    sys.modules.pop("parsecraft.backends.pandoc._impl", None)
    backend = factory(_CONFIG)
    page = backend.convert(make_request()).pages[0]
    figure = next(block for block in page.blocks if block.kind is ChunkKind.FIGURE)
    assert figure.content == "A logo"
    # The reference itself is gone from the text - the figure took its place.
    assert "logo.png" not in page.blocks[0].content
    sys.modules.pop("parsecraft.backends.pandoc._impl", None)


def test_a_markdown_reference_is_taken_out_of_the_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Markdown form of the reference goes too - not only the HTML one."""
    payload = b"\x89PNG\r\n\x1a\nfake-pixels"
    monkeypatch.setitem(
        sys.modules,
        "pypandoc",
        make_fake_pypandoc(
            {},
            markdown="Before\n\n![A logo](__MEDIA__/logo.png)\n\nAfter",
            media={"logo.png": payload},
        ),
    )
    sys.modules.pop("parsecraft.backends.pandoc._impl", None)
    backend = factory(_CONFIG)
    page = backend.convert(make_request()).pages[0]
    assert "logo.png" not in page.blocks[0].content
    assert "Before" in page.blocks[0].content
    assert "After" in page.blocks[0].content
    assert len(page.assets) == 1
    sys.modules.pop("parsecraft.backends.pandoc._impl", None)


def test_extraction_off_leaves_the_reference_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without extraction the output names an image it does not carry — said out loud."""
    monkeypatch.setitem(
        sys.modules,
        "pypandoc",
        make_fake_pypandoc({}, markdown='<img src="media/image1.png" />'),
    )
    sys.modules.pop("parsecraft.backends.pandoc._impl", None)
    backend = factory(BackendConfig(name="pandoc", options={"extract_images": False}))
    result = backend.convert(make_request())
    page = result.pages[0]
    assert page.assets == []
    assert "media/image1.png" in page.blocks[0].content
    assert [diagnostic.code for diagnostic in page.diagnostics] == ["images-not-extracted"]
    sys.modules.pop("parsecraft.backends.pandoc._impl", None)


def test_a_remote_reference_is_not_a_missing_image(monkeypatch: pytest.MonkeyPatch) -> None:
    """A document that LINKS an image does not carry it: nothing is missing."""
    monkeypatch.setitem(
        sys.modules,
        "pypandoc",
        make_fake_pypandoc({}, markdown='<img src="https://example.test/logo.png" />'),
    )
    sys.modules.pop("parsecraft.backends.pandoc._impl", None)
    backend = factory(_CONFIG)
    result = backend.convert(make_request())
    page = result.pages[0]
    assert page.assets == []
    assert page.diagnostics == []
    sys.modules.pop("parsecraft.backends.pandoc._impl", None)


def test_a_reference_that_resolves_to_nothing_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reference to a file the engine did not extract is a missing image."""
    monkeypatch.setitem(
        sys.modules,
        "pypandoc",
        make_fake_pypandoc({}, markdown='<img src="media/absent.png" />'),
    )
    sys.modules.pop("parsecraft.backends.pandoc._impl", None)
    backend = factory(_CONFIG)
    result = backend.convert(make_request())
    page = result.pages[0]
    assert page.assets == []
    assert [diagnostic.code for diagnostic in page.diagnostics] == ["images-not-extracted"]
    assert "media/absent.png" in page.blocks[0].content
    sys.modules.pop("parsecraft.backends.pandoc._impl", None)


def test_a_file_source_is_handed_to_pandoc_as_that_file(tmp_path: Path, pypandoc_stub: dict[str, Any]) -> None:
    """The document's own directory is pandoc's resource path.

    A relative ``<img src="logo.png">`` means "next to the document", so
    pandoc must read the document where it lies — a scratch copy would lose
    the directory and the image with it.
    """
    source = tmp_path / "page.html"
    source.write_bytes(b"<html><body>hi</body></html>")
    backend = factory(_CONFIG)
    backend.convert(make_request(uri=f"file://{source}", media_type="text/html"))
    assert pypandoc_stub["src"] == str(source)
    assert str(tmp_path) in pypandoc_stub["extra_args"]


def test_source_bytes_rejects_non_file_uri(pypandoc_stub: dict[str, Any]) -> None:
    backend = factory(_CONFIG)
    with pytest.raises(BackendError, match="only file:// URIs are read from disk"):
        backend.analyze(_source(None, uri="https://example.test/doc.docx"))


def test_source_bytes_missing_local_file_is_typed(tmp_path: Path, pypandoc_stub: dict[str, Any]) -> None:
    backend = factory(_CONFIG)
    missing = tmp_path / "absent.docx"
    with pytest.raises(BackendError, match="cannot read source"):
        backend.analyze(_source(None, uri=f"file://{missing}"))


@pytest.fixture
def pypandoc_stub(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """Install a fake `pypandoc` and force a fresh heavy-impl import (liteparse pattern)."""
    records: dict[str, Any] = {}
    monkeypatch.setitem(sys.modules, "pypandoc", make_fake_pypandoc(records))
    sys.modules.pop("parsecraft.backends.pandoc._impl", None)
    yield records
    sys.modules.pop("parsecraft.backends.pandoc._impl", None)


def make_fake_pypandoc(
    records: dict[str, Any],
    *,
    markdown: str = "converted markdown",
    version_error: bool = False,
    convert_error: Exception | None = None,
    media: dict[str, bytes] | None = None,
) -> ModuleType:
    stub = ModuleType("pypandoc")

    def get_pandoc_version() -> str:
        if version_error:
            raise OSError("No pandoc was found")
        return "3.11"

    def convert_file(src: Any, *, to: str, format: str, extra_args: Any = None, **kwargs: Any) -> str:
        records.update(
            {
                "src": src,
                "src_bytes": Path(str(src)).read_bytes(),
                "to": to,
                "format": format,
                "extra_args": list(extra_args or []),
            }
        )
        if convert_error is not None:
            raise convert_error
        args = list(extra_args or [])
        text = markdown
        if "--extract-media" in args:
            # pandoc writes the payloads it extracted into the media dir it was
            # given, and rewrites each reference to that path
            media_dir = Path(str(args[args.index("--extract-media") + 1]))
            media_dir.mkdir(parents=True, exist_ok=True)
            for name, payload in (media or {}).items():
                (media_dir / name).write_bytes(payload)
                text = text.replace(f"__MEDIA__/{name}", str(media_dir / name))
        return text

    stub.get_pandoc_version = get_pandoc_version  # ty: ignore[missing-attribute] — fake module
    stub.convert_file = convert_file  # ty: ignore[missing-attribute] — fake module
    return stub


def _source(
    content: bytes | None,
    *,
    media_type: str | None = "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    uri: str = "mem://doc.docx",
) -> SourceDocument:
    return SourceDocument(uri=uri, media_type=media_type, content=content)


# ── real-binary integration (active only with the `pandoc` extra) ──────────


def test_real_pandoc_docx_round_trip(tmp_path: Path) -> None:
    pypandoc = pytest.importorskip("pypandoc", reason="pypandoc is not installed")
    try:
        pypandoc.get_pandoc_version()
    except OSError as exc:
        # The WRAPPER is installed; the engine is not. That is the same condition
        # routing handles in production (ADR-0008 d13: pandoc is engine-gated), so
        # the real-binary test skips instead of failing a runner that has no pandoc.
        pytest.skip("pandoc binary not installed (engine-gated; install it from your package manager): " + str(exc))
    docx = tmp_path / "sample.docx"
    pypandoc.convert_text(
        "# Hello pandoc\n\nReal round-trip body.",
        to="docx",
        format="markdown",
        outputfile=str(docx),
    )
    sys.modules.pop("parsecraft.backends.pandoc._impl", None)
    backend = factory(_CONFIG)
    result = backend.convert(make_request(docx.read_bytes(), uri=f"file://{docx}"))
    assert result.failures == []
    content = result.pages[0].blocks[0].content
    assert "Hello pandoc" in content
    assert "Real round-trip body." in content
    sys.modules.pop("parsecraft.backends.pandoc._impl", None)


def make_request(
    content: bytes | None = b"PK\x03\x04fake-office-bytes",
    *,
    media_type: str | None = "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    uri: str = "mem://doc.docx",
    **kwargs: Any,
) -> ConversionRequest:
    source = SourceDocument(uri=uri, media_type=media_type, content=content)
    return ConversionRequest(source=source, **kwargs)


def test_pandoc_is_eligible_only_where_the_binary_is_present() -> None:
    """The engine gate replaced the extra (pc-s7g): no binary, no eligibility.

    The extra never checked for the binary; ``required_engine`` does, so this is a
    stronger guarantee than the extra gave. ``is_hard_eligible`` reads the host fact
    (``engines``), never a probe of its own.
    """
    descriptor = factory.descriptor
    docx = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    with_binary = RoutingConstraints(formats={docx}, engines={"pandoc"})
    without_binary = with_binary.model_copy(update={"engines": set()})

    assert is_hard_eligible(descriptor, with_binary) is True
    assert is_hard_eligible(descriptor, without_binary) is False


def test_pandoc_declares_html_its_role() -> None:
    """HTML is what pandoc is here for; the office formats it can also read are not."""
    assert "text/html" in PANDOC_FORMATS
    assert PANDOC_READERS["text/html"] == "html"
    # The office formats it could read left the list: liteparse reads them
    # natively, docling/openpyxl read the ones they specialise in.
    assert "application/rtf" not in PANDOC_FORMATS
    assert "application/vnd.oasis.opendocument.text" not in PANDOC_FORMATS
    assert "application/vnd.openxmlformats-officedocument.presentationml.presentation" not in PANDOC_FORMATS
    assert "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" not in PANDOC_FORMATS
    # The DOCX fallback stays: a host with neither LibreOffice nor the extras
    # still converts a DOCX here, and only then.
    assert "application/vnd.openxmlformats-officedocument.wordprocessingml.document" in PANDOC_FORMATS
    # EPUB has no other claimant, so it stays too.
    assert "application/epub+zip" in PANDOC_FORMATS
