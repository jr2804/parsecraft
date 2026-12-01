"""Tests for ``parsecraft convert`` (auto and non-auto paths)."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest
from typer.testing import CliRunner, Result

import parsecraft.cli.convert as convert_module
from parsecraft.assets import AssetError, AssetManager, AssetPin
from parsecraft.backends import BackendRegistry
from parsecraft.backends.errors import BackendError, DependencyUnavailableError, UnsupportedDependencyVersionError
from parsecraft.backends.protocol import (
    AnalysisResult,
    BackendCapabilities,
    BackendConfig,
    BackendDescriptor,
    BackendRef,
    BackendResult,
    ConversionRequest,
    DocumentBackend,
    ModelAssetDescriptor,
    SourceDocument,
)
from parsecraft.cli import config as cli_config
from parsecraft.cli.app import app
from parsecraft.environment import EnvironmentInfo
from parsecraft.ir import (
    AssetKind,
    ChunkKind,
    Diagnostic,
    DiagnosticLevel,
    DocumentMetadata,
    DocumentResult,
    ExtractedAsset,
    PageResult,
    PageSignal,
    QualitySignal,
    StructuredChunk,
)
from parsecraft.pipeline.analysis import NoAnalyzerError, UnsupportedSourceError, choose_analyzer, media_type_for
from parsecraft.providers import _endpoints as endpoints
from parsecraft.routing import Intent, MachineProfile, PageContext, RoutingConstraints, RoutingJudge, RoutingPreference
from parsecraft.routing.classifier import (
    ClassifierSpec,
    OcrFacts,
    PageOcrClassifier,
    register_classifier_provider,
)
from parsecraft.routing.judge import DeterministicJudge, JudgeSpec
from parsecraft.routing.judge_providers import JudgeError, register_judge_provider
from parsecraft.routing.planner import _apply_preference
from tests.fixtures.documents import minimal_pdf

_LONG_TEXT = "A paragraph comfortably longer than the forty character routing threshold."

runner = CliRunner()


class _StubBackend:
    def __init__(
        self,
        name: str,
        capabilities: BackendCapabilities,
        content: str,
        *,
        pages: int = 1,
        convert_error: Exception | None = None,
        fail_on_page: int | None = None,
        seen: list[float | None] | None = None,
        assets: list[ExtractedAsset] | None = None,
    ) -> None:
        self.name = name
        self.capabilities = capabilities
        self._content = content
        self._pages = pages
        self._convert_error = convert_error
        self._fail_on_page = fail_on_page
        #: The deadlines the pipeline handed to this backend (pc-8e6).
        self._seen = seen
        #: The assets the page carries (the figure surface).
        self._assets = list(assets or [])

    def convert(self, request: ConversionRequest) -> BackendResult:
        if self._seen is not None:
            self._seen.append(request.timeout_s)
        numbers = self._requested_pages(request)
        if self._convert_error is not None:
            raise self._convert_error
        if self._fail_on_page is not None and self._fail_on_page in numbers:
            raise BackendError(f"stub cannot convert page {self._fail_on_page}")
        return BackendResult(
            backend=BackendRef(name=self.name, version="0.0.0"),
            pages=[
                PageResult(
                    page_number=number,
                    blocks=[
                        StructuredChunk(
                            id=f"{self.name}-{number}-0",
                            kind=ChunkKind.PARAGRAPH,
                            content=self._content,
                            page_number=number,
                            reading_order=0,
                        ),
                        *[
                            StructuredChunk(
                                id=f"{self.name}-{number}-1",
                                kind=ChunkKind.FIGURE,
                                content="",
                                page_number=number,
                                reading_order=1,
                                metadata={"asset_id": asset.id},
                            )
                            for asset in self._assets[:1]
                        ],
                    ],
                    assets=[asset.model_copy(update={"id": asset.id}) for asset in self._assets],
                )
                for number in numbers
            ],
            elapsed_s=0.0,
        )

    def analyze(self, source: SourceDocument) -> AnalysisResult:
        data = source.content or b""
        chars = len(data)
        return AnalysisResult(
            source_hash=hashlib.sha256(data).hexdigest(),
            page_count=self._pages,
            signals=[
                PageSignal(
                    page_number=page,
                    has_native_text=chars >= 40,
                    text_chars=chars,
                    image_count=0,
                    blank=chars == 0,
                )
                for page in range(1, self._pages + 1)
            ],
        )

    @staticmethod
    def _requested_pages(request: ConversionRequest) -> list[int]:
        page_range = request.page_range
        if page_range is None:
            return [1]
        return list(range(page_range.start, page_range.end + 1))


class _StubFactory:
    def __init__(
        self,
        descriptor: BackendDescriptor,
        *,
        content: str = "stub content",
        fail: bool = False,
        pages: int = 1,
        convert_error: Exception | None = None,
        fail_on_page: int | None = None,
        seen: list[float | None] | None = None,
        assets: list[ExtractedAsset] | None = None,
        seen_options: list[dict[str, object]] | None = None,
    ) -> None:
        self.descriptor = descriptor
        self._content = content
        self._fail = fail
        self._pages = pages
        self._convert_error = convert_error
        self._fail_on_page = fail_on_page
        self._seen = seen
        self._assets = list(assets or [])
        #: The constructor options this backend was built with.
        self._seen_options = seen_options

    def __call__(self, config: BackendConfig) -> DocumentBackend:
        if self._seen_options is not None:
            self._seen_options.append(dict(config.options))
        if self._fail:
            raise BackendError("stub factory failed")
        return _StubBackend(
            self.descriptor.name,
            self.descriptor.capabilities,
            self._content,
            pages=self._pages,
            convert_error=self._convert_error,
            fail_on_page=self._fail_on_page,
            seen=self._seen,
            assets=self._assets,
        )


# ── --classifier / --judge spec flags ─────────────────────────────────────────


class _FlaggingClassifier:
    """Classifier stub: flags page 1 of every source (the augment-only direction)."""

    @staticmethod
    def classify(source: SourceDocument) -> OcrFacts:
        return OcrFacts(pages_needing_ocr=frozenset({1}), source="cli-fake")


class _ReversingJudge:
    """Judge stub: reverses the case within each flavor, native-capable first.

    Reordering must respect the NATIVE contract (an OCR backend may never lead a
    page the rules called native), so this reverses *inside* the two groups and
    keeps the groups themselves in order — the way a provider judge has to.
    """

    @staticmethod
    def rank(intent: Intent, candidates: Sequence[BackendDescriptor], context: PageContext | None = None) -> Sequence[str]:
        native = [descriptor.name for descriptor in candidates if not descriptor.name.startswith("ocr-")]
        ocr = [descriptor.name for descriptor in candidates if descriptor.name.startswith("ocr-")]
        return [*reversed(native), *reversed(ocr)]


class _OcrLeadingJudge:
    """Judge stub that promotes an OCR fallback over native candidates."""

    @staticmethod
    def rank(intent: Intent, candidates: Sequence[BackendDescriptor], context: PageContext | None = None) -> Sequence[str]:
        names = [descriptor.name for descriptor in candidates]
        ocr = next(name for name in names if name.startswith("ocr-"))
        return [ocr, *(name for name in names if name != ocr)]


class _ExplodingJudge:
    """Judge stub that fails the test if the planner ever consumes it."""

    @staticmethod
    def rank(intent: Intent, candidates: Sequence[BackendDescriptor], context: PageContext | None = None) -> Sequence[str]:
        raise AssertionError("no judge spec was given — the deterministic default must plan")


@pytest.fixture
def _quiet_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neutralize the machine GPU probe so CLI output assertions stay exact."""
    monkeypatch.setattr(
        convert_module,
        "probe_environment",
        lambda: EnvironmentInfo(installed_extras=frozenset(), vram_budget_gb=0.0, offline=True),
    )


def test_media_type_for_supported_and_unsupported(tmp_path: Path) -> None:
    assert media_type_for(tmp_path / "a.TXT") == "text/plain"
    assert media_type_for(tmp_path / "a.md") == "text/markdown"
    with pytest.raises(UnsupportedSourceError) as error:
        media_type_for(tmp_path / "a.xyz")
    assert "unsupported source" in str(error.value)


def test_read_source_reads_bytes_and_reports_missing(tmp_path: Path) -> None:
    path = _source_file(tmp_path)
    source = convert_module.read_source(path, "text/plain")
    assert source.media_type == "text/plain"
    assert source.content == path.read_bytes()
    assert source.uri.startswith("file:")

    with pytest.raises(convert_module.ConvertError, match="cannot read source"):
        convert_module.read_source(tmp_path / "missing.txt", "text/plain")


def test_read_unknown_source_reports_unreadable_as_usage_error(tmp_path: Path) -> None:
    """Unreadable unknown-suffix input keeps the usage error (exit 2), not a crash (pc-9p6.14)."""
    with pytest.raises(UnsupportedSourceError) as error:
        media_type_for(tmp_path / "a.xyz")
    with pytest.raises(convert_module.ConvertError, match="unsupported source") as failure:
        convert_module.read_unknown_source(tmp_path / "missing.xyz", error.value)
    assert failure.value.exit_code == convert_module._USAGE_EXIT_CODE


def test_analysis_backend_prefers_native_then_name_and_errors() -> None:
    descriptors = [
        _descriptor("ocr-ovis", ("text/plain",)),
        _descriptor("native-text", ("text/plain",)),
        _descriptor("native-html", ("text/html",)),
    ]
    assert choose_analyzer(descriptors, "text/plain").name == "native-text"
    with pytest.raises(NoAnalyzerError) as error:
        choose_analyzer(descriptors, "application/pdf")
    assert "no installed backend can analyze" in str(error.value)


def test_build_constraints_from_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    # The extra is the shipped group ``ocr``, not a backend name: pc-r22 was exactly
    # this confusion, where the derivation looked for an ``ocr-`` extra prefix that
    # no real extra carries.
    monkeypatch.setattr(
        convert_module,
        "probe_environment",
        lambda: EnvironmentInfo(
            installed_extras=frozenset({"ocr"}),
            vram_budget_gb=8.0,
            offline=False,
            ocr_backends=("ocr-ovis",),
        ),
    )
    derived = convert_module.build_constraints("application/pdf", max_passes=2, allow_ocr=None)
    assert derived.formats == {"application/pdf"}
    assert derived.installed_extras == {"ocr"}
    assert derived.vram_budget_gb == 8.0
    assert derived.offline is False
    assert derived.allow_ocr is True
    assert derived.max_passes == 2

    overridden = convert_module.build_constraints("text/plain", max_passes=1, allow_ocr=False)
    assert overridden.allow_ocr is False


def test_preferred_backend_judge_orders_and_rejects() -> None:
    """The new contract: ``--backend`` is a routing preference, not a judge.

    The planner moves a preferred, eligible backend to the front of each
    page's valid order, and a preferred backend that is not eligible for a
    page leaves the order untouched (no document aborts because a single
    page cannot use the caller's favourite). The conversion cache keys on
    the preferred name, so two requests for different ``--backend`` values
    never share a cached artifact.
    """

    def _text_descriptor(name: str) -> BackendDescriptor:
        return _descriptor(name, ("text/plain",))

    candidates = [_text_descriptor("native-text"), _text_descriptor("other")]

    # Preferred, eligible on a NATIVE page → moves to the front.
    assert _apply_preference(["native-text", "other"], candidates, Intent.NATIVE, RoutingConstraints(preferred_backend="other")) == ["other", "native-text"]

    # Preferred, not eligible on this page → order is the judge's, unchanged.
    assert _apply_preference(["native-text"], candidates, Intent.NATIVE, RoutingConstraints(preferred_backend="missing")) == ["native-text"]

    # An OCR preferred on a NATIVE page leads: naming it is the caller
    # paying for that tier (pc-4u7.41). The guard that remains is the
    # UNPRICED case - a judge leading with a VLM nobody asked for.
    ocr_candidates = [
        _descriptor("native-text", ("text/plain",)),
        _descriptor("ocr-tesseract", ("text/plain",)),
        _descriptor("ocr-other", ("text/plain",)),
    ]
    assert _apply_preference(
        ["native-text", "ocr-tesseract", "ocr-other"],
        ocr_candidates,
        Intent.NATIVE,
        RoutingConstraints(preferred_backend="ocr-tesseract"),
    ) == ["ocr-tesseract", "native-text", "ocr-other"]


def test_convert_auto_native_markdown(tmp_path: Path, registry: BackendRegistry) -> None:
    _register(registry, _descriptor("native-text", ("text/plain",)), content="converted paragraph")
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path))])
    assert result.exit_code == 0
    assert "<!-- page 1 -->" in result.output
    assert "converted paragraph" in result.output


def test_convert_auto_json_emits_ir(tmp_path: Path, registry: BackendRegistry) -> None:
    _register(registry, _descriptor("native-text", ("text/plain",)), content="converted paragraph")
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path)), "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["metadata"]["format"] == "text/plain"
    assert payload["metadata"]["page_count"] == 1
    assert payload["pages"][0]["blocks"][0]["content"] == "converted paragraph"


def test_convert_json_names_the_backend_that_produced_each_page(tmp_path: Path, registry: BackendRegistry) -> None:
    """``convert --json`` answers "which backend ran" per page (pc-5nn)."""
    _register(registry, _descriptor("native-text", ("text/plain",)), content="converted paragraph")
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path)), "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert [page["backend"] for page in payload["pages"]] == ["native-text"]


def test_convert_warns_about_a_backend_dropped_for_a_missing_extra(tmp_path: Path, registry: BackendRegistry) -> None:
    """The human channel: a silent degradation becomes one stderr line (pc-mv0)."""
    _register(registry, _descriptor("native-text", ("text/plain",)), content="converted paragraph")
    _register(registry, _descriptor("extra-back", ("text/plain",), group="extra-back"))
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path))])
    assert result.exit_code == 0
    assert "extra-back was excluded" in _text(result)
    assert "not installed" in _text(result)


def test_convert_json_carries_the_dropped_backends(tmp_path: Path, registry: BackendRegistry) -> None:
    """The record is on the IR, so the JSON surface ships it (pc-mv0)."""
    _register(registry, _descriptor("native-text", ("text/plain",)), content="converted paragraph")
    _register(registry, _descriptor("extra-back", ("text/plain",), group="extra-back"))
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path)), "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert [diagnostic["code"] for diagnostic in payload["diagnostics"]] == ["routing-backend-excluded"]
    assert "extra-back" in payload["diagnostics"][0]["message"]


def test_convert_rejects_an_unknown_backend_option_as_a_usage_error(tmp_path: Path, registry: BackendRegistry) -> None:
    """A typo'd key is a usage error, not a silent no-op (pc-23b).

    The message names the option and the accepted set, and says nothing about
    the document: the document was never the problem.
    """
    _register(registry, _descriptor("liteparse", ("text/plain",), accepted_options=("extract_blocks", "extract_images")))
    result = runner.invoke(
        app,
        ["convert", str(_source_file(tmp_path)), "--backend", "liteparse", "--backend-option", "extract_block=true"],
    )
    assert result.exit_code == 2
    text = _text(result)
    assert "unknown option 'extract_block'" in text
    assert "extract_blocks" in text
    assert "document" not in text


def test_the_option_check_comes_before_any_backend_runs(tmp_path: Path, registry: BackendRegistry) -> None:
    """A usage mistake must not cost a document read and a conversion."""
    built: list[BackendConfig] = []

    class _RecordingFactory:
        """Fails the test if the run reaches the instantiation boundary."""

        descriptor = _descriptor("liteparse", ("text/plain",), accepted_options=("extract_blocks",))

        def __call__(self, config: BackendConfig) -> DocumentBackend:
            built.append(config)
            msg = "no backend may be built for a usage error"
            raise AssertionError(msg)

    registry.register("liteparse", _RecordingFactory())
    result = runner.invoke(
        app,
        ["convert", str(_source_file(tmp_path)), "--backend", "liteparse", "--backend-option", "nonsense=true"],
    )
    assert result.exit_code == 2
    assert "unknown option 'nonsense'" in _text(result)
    assert built == []  # not even the analyzer was built


def test_the_reserved_offline_option_is_not_a_caller_option(tmp_path: Path, registry: BackendRegistry) -> None:
    """``offline`` is the pipeline's key: the caller does not set it."""
    _register(registry, _descriptor("liteparse", ("text/plain",), accepted_options=("extract_blocks",)))
    result = runner.invoke(
        app,
        ["convert", str(_source_file(tmp_path)), "--backend", "liteparse", "--backend-option", "offline=true"],
    )
    assert result.exit_code == 2
    assert "set by the pipeline" in _text(result)


def test_options_naming_an_unregistered_backend_are_a_usage_error(tmp_path: Path, registry: BackendRegistry) -> None:
    """A typo'd backend name in the options map must not be inert."""
    _register(registry, _descriptor("native-text", ("text/plain",)))
    with pytest.raises(convert_module.ConvertError) as raised:
        convert_module.convert_source(
            _source_file(tmp_path),
            backend="native-text",
            backend_options={"not-registered": {"some_key": True}},
        )
    assert raised.value.exit_code == 2
    assert "not-registered" in str(raised.value)


def test_convert_output_flag_writes_byte_identical_projection(tmp_path: Path, registry: BackendRegistry) -> None:
    """-o writes exactly what stdout would have received; absent -o is unchanged."""
    _register(registry, _descriptor("native-text", ("text/plain",)), content="converted paragraph")
    source = _source_file(tmp_path)
    to_stdout = runner.invoke(app, ["convert", str(source)])
    assert to_stdout.exit_code == 0

    target = tmp_path / "out.md"
    target.write_text("stale bytes", encoding="utf-8")  # truncates like '>' redirection
    to_file = runner.invoke(app, ["convert", str(source), "-o", str(target)])
    assert to_file.exit_code == 0
    assert to_file.output == ""  # the sink switch moves ALL output, stdout stays empty
    assert target.read_text(encoding="utf-8") == to_stdout.output
    assert "stale bytes" not in target.read_text(encoding="utf-8")


def test_convert_output_json_composes(tmp_path: Path, registry: BackendRegistry) -> None:
    """-o composes with --json: the JSON DocumentResult lands in the file."""
    _register(registry, _descriptor("native-text", ("text/plain",)), content="converted paragraph")
    target = tmp_path / "ir.json"
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path)), "--json", "-o", str(target)])
    assert result.exit_code == 0
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["metadata"]["page_count"] == 1


def test_convert_output_missing_directory_is_usage_error(tmp_path: Path, registry: BackendRegistry) -> None:
    """No auto-create: a missing parent dir is a fail-fast usage error (exit 2)."""
    _register(registry, _descriptor("native-text", ("text/plain",)), content="converted paragraph")
    missing = tmp_path / "not-there"
    target = missing / "out.md"
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path)), "-o", str(target)])
    assert result.exit_code == 2
    text = _text(result)
    assert str(missing) in text
    assert "create it first" in text
    assert not target.exists()  # nothing was converted or written


def test_convert_output_write_failure_is_typed_error(tmp_path: Path, registry: BackendRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    """A real write failure is a typed exit-1 error, never a raw traceback."""
    _register(registry, _descriptor("native-text", ("text/plain",)), content="converted paragraph")
    source = _source_file(tmp_path)  # create BEFORE the patch — the source must stay writable
    target = tmp_path / "out.md"

    def _deny(self: Path, *args: object, **kwargs: object) -> None:
        raise PermissionError("disk says no")

    monkeypatch.setattr(Path, "write_text", _deny)
    result = runner.invoke(app, ["convert", str(source), "-o", str(target)])
    assert result.exit_code == 1
    text = _text(result)
    assert "cannot write" in text
    assert str(target) in text
    assert not target.exists()


def test_convert_assets_dir_writes_the_figures_as_files(tmp_path: Path, registry: BackendRegistry) -> None:
    """--assets-dir puts the pictures on disk and links them from the output."""
    _register(
        registry,
        _descriptor("native-text", ("text/plain",)),
        content="converted paragraph",
        assets=[_inline_asset("a1")],
    )
    target = tmp_path / "assets"
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path)), "--assets-dir", str(target)])
    assert result.exit_code == 0
    written = target / "doc" / "a1.png"
    assert written.read_bytes() == b"\x89PNG pixels"
    # The Markdown links the file instead of inlining the payload.
    assert f"![]({written})" in result.output
    assert "data:image" not in result.output


def test_convert_assets_dir_composes_with_json(tmp_path: Path, registry: BackendRegistry) -> None:
    """The JSON carries the path, so the payload is not inlined twice."""
    _register(
        registry,
        _descriptor("native-text", ("text/plain",)),
        content="converted paragraph",
        assets=[_inline_asset("a1")],
    )
    target = tmp_path / "ir.json"
    result = runner.invoke(
        app,
        ["convert", str(_source_file(tmp_path)), "--assets-dir", str(tmp_path / "assets"), "--json", "-o", str(target)],
    )
    assert result.exit_code == 0
    payload = json.loads(target.read_text(encoding="utf-8"))
    asset = payload["pages"][0]["assets"][0]
    assert asset["uri"] == str(tmp_path / "assets" / "doc" / "a1.png")
    assert "data:image" not in target.read_text(encoding="utf-8")


def test_convert_assets_dir_write_failure_is_a_typed_error(tmp_path: Path, registry: BackendRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    """A directory that cannot be written is a typed exit-1 error."""
    _register(
        registry,
        _descriptor("native-text", ("text/plain",)),
        content="converted paragraph",
        assets=[_inline_asset("a1")],
    )

    def _deny(self: Path, *args: object, **kwargs: object) -> int:
        raise PermissionError("disk says no")

    monkeypatch.setattr(Path, "mkdir", _deny)
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path)), "--assets-dir", str(tmp_path / "assets")])
    assert result.exit_code == 1
    assert "cannot write the assets" in _text(result)


def test_assets_mode_none_switches_the_figure_surface_off(tmp_path: Path, registry: BackendRegistry) -> None:
    """One spelling, every backend: the document comes back without pictures."""
    seen_options: list[dict[str, object]] = []
    _register(
        registry,
        _descriptor("native-text", ("text/plain",), accepted_options=("extract_images",)),
        content="converted paragraph",
        assets=[_inline_asset("a1")],
        seen_options=seen_options,
    )
    target = tmp_path / "ir.json"
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path)), "--assets-mode", "none", "--json", "-o", str(target)])
    assert result.exit_code == 0
    # The backend was told, in the SHARED vocabulary every figure surface accepts.
    assert any(options.get("extract_images") is False for options in seen_options)
    payload = json.loads(target.read_text(encoding="utf-8"))
    page = payload["pages"][0]
    assert page["assets"] == []
    # The figure chunk went with its asset — a dangling asset_id is worse.
    assert [block for block in page["blocks"] if block["kind"] == "figure"] == []
    assert [diagnostic["code"] for diagnostic in page["diagnostics"]] == ["images-not-extracted"]


def test_assets_mode_none_reaches_a_backend_that_does_not_declare_the_knob(tmp_path: Path, registry: BackendRegistry) -> None:
    """The IR-level drop is the safety net under the shared knob."""
    _register(
        registry,
        _descriptor("native-text", ("text/plain",)),
        content="converted paragraph",
        assets=[_inline_asset("a1")],
    )
    target = tmp_path / "ir.json"
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path)), "--assets-mode", "none", "--json", "-o", str(target)])
    assert result.exit_code == 0
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["pages"][0]["assets"] == []


def test_assets_mode_files_without_a_directory_is_a_usage_error(tmp_path: Path, registry: BackendRegistry) -> None:
    """The mode says WHAT, the directory says WHERE - one without the other fails."""
    _register(registry, _descriptor("native-text", ("text/plain",)))
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path)), "--assets-mode", "files"])
    assert result.exit_code == 2
    assert "--assets-mode files requires --assets-dir" in _text(result)


def test_an_unknown_assets_mode_is_a_usage_error(tmp_path: Path, registry: BackendRegistry) -> None:
    """The closed set is enforced by the CLI, not by a silent fallback."""
    _register(registry, _descriptor("native-text", ("text/plain",)))
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path)), "--assets-mode", "sideways"])
    assert result.exit_code == 2


def test_convert_no_auto_requires_backend(tmp_path: Path, registry: BackendRegistry) -> None:
    _register(registry, _descriptor("native-text", ("text/plain",)))
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path)), "--no-auto"])
    assert result.exit_code == 2
    assert "--no-auto requires --backend" in _text(result)


def test_convert_unknown_suffix_is_usage_error(tmp_path: Path, registry: BackendRegistry) -> None:
    """Binary bytes with an unknown suffix still reject (sniff runs before routing)."""
    path = tmp_path / "doc.xyz"
    path.write_bytes(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n" + bytes(200))
    result = runner.invoke(app, ["convert", str(path)])
    assert result.exit_code == 2
    assert "unsupported source" in _text(result)


def test_convert_unknown_text_suffix_converts(tmp_path: Path, registry: BackendRegistry) -> None:
    """Unknown suffixes carrying text convert as text/plain (pc-9p6.14)."""
    _register(registry, _descriptor("native-text", ("text/plain",)), content="converted paragraph")
    path = tmp_path / "doc.xyz"
    path.write_bytes((_LONG_TEXT + "\n").encode("utf-8"))
    result = runner.invoke(app, ["convert", str(path)])
    assert result.exit_code == 0
    assert "converted paragraph" in result.output


def test_convert_latin1_text_warns_on_stderr(tmp_path: Path) -> None:
    """Non-UTF-8 bytes convert with a heuristic-charset warning on stderr (pc-9p6.14)."""
    path = tmp_path / "notes.txt"
    path.write_bytes(("Record: Café naïve façade résumé\n" * 8).encode("latin-1"))
    result = runner.invoke(app, ["convert", str(path)])
    assert result.exit_code == 0
    assert "heuristic" in (result.stderr or "")
    assert "Record:" in result.output


@pytest.mark.usefixtures("_quiet_environment")
def test_convert_json_carries_encoding_diagnostic(tmp_path: Path) -> None:
    """The warning is also in the payload — stderr is a surface, the IR is the record."""
    path = tmp_path / "notes.txt"
    path.write_bytes(("Café naïve façade résumé\n" * 8).encode("latin-1"))
    result = runner.invoke(app, ["convert", str(path), "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert any(d["code"] == "text-encoding" for d in payload["pages"][0]["diagnostics"])
    assert "heuristic" in (result.stderr or "")


@pytest.mark.usefixtures("_quiet_environment")
def test_convert_unknown_text_suffix_end_to_end(tmp_path: Path) -> None:
    """Unknown suffix, real registry: text converts as text/plain (pc-9p6.14)."""
    path = tmp_path / "notes.xyz"
    path.write_bytes((_LONG_TEXT + "\n").encode("utf-8"))
    result = runner.invoke(app, ["convert", str(path), "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["metadata"]["format"] == "text/plain"


def test_warn_text_encoding_notes_dedupes_per_message(capsys: pytest.CaptureFixture[str]) -> None:
    """One stderr line per distinct message no matter how many pages repeat it."""
    note = Diagnostic(level=DiagnosticLevel.WARNING, code="text-encoding", message="heuristic note")
    other = Diagnostic(level=DiagnosticLevel.INFO, code="text-kind", message="unrelated")
    document = DocumentResult(
        metadata=DocumentMetadata(
            source_uri="mem://dedup",
            source_hash="0" * 64,
            format="text/plain",
            page_count=2,
            produced_at=datetime.now(UTC),
            package_version="0.0.0-test",
        ),
        pages=[
            PageResult(page_number=1, diagnostics=[note, other]),
            PageResult(page_number=2, diagnostics=[note]),
        ],
    )
    convert_module.warn_text_encoding_notes(document)
    captured = capsys.readouterr()
    assert captured.err.count("heuristic note") == 1
    assert captured.out == ""


def test_warn_empty_output_notes_dedupes_per_page(capsys: pytest.CaptureFixture[str]) -> None:
    """One stderr line per affected page; unrelated quality entries stay silent."""
    note = "scan-reader returned no content for a page that needs OCR"
    document = DocumentResult(
        metadata=DocumentMetadata(
            source_uri="mem://empty",
            source_hash="0" * 64,
            format="application/pdf",
            page_count=2,
            produced_at=datetime.now(UTC),
            package_version="0.0.0-test",
        ),
        pages=[PageResult(page_number=1), PageResult(page_number=2)],
        quality=[
            QualitySignal(name="degraded-empty-output", score=0.0, detail=note, page_number=1),
            QualitySignal(name="degraded-empty-output", score=0.0, detail=note, page_number=1),
            QualitySignal(name="degraded-empty-output", score=0.0, detail=note, page_number=2),
            QualitySignal(name="degraded-blank-page", score=0.0, detail=None, page_number=2),
            QualitySignal(name="degraded-short-text", score=0.5, detail="short", page_number=2),
        ],
    )
    convert_module.warn_empty_output_notes(document)
    captured = capsys.readouterr()
    assert captured.err == f"warning: page 1: {note}\nwarning: page 2: {note}\n"
    assert captured.out == ""


def test_convert_echoes_the_empty_output_note_on_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registry: BackendRegistry) -> None:
    """pc-8ti end to end: the default Markdown path must say a scan came back empty.

    ``--json`` already carried the page diagnostics; the Markdown projection carries
    no quality content, so without this line an empty page and a clean one printed
    exactly the same thing.
    """
    note = "scan-reader returned no content for a page that needs OCR"
    document = DocumentResult(
        metadata=DocumentMetadata(
            source_uri="mem://wired",
            source_hash="0" * 64,
            format="application/pdf",
            page_count=1,
            produced_at=datetime.now(UTC),
            package_version="0.0.0-test",
        ),
        pages=[PageResult(page_number=1)],
        quality=[QualitySignal(name="degraded-empty-output", score=0.0, detail=note, page_number=1)],
    )
    monkeypatch.setattr("parsecraft.cli.commands.convert_source", lambda *args, **kwargs: document)
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path))])
    assert result.exit_code == 0
    assert f"warning: page 1: {note}" in result.output


def test_convert_missing_file_is_usage_error(tmp_path: Path, registry: BackendRegistry) -> None:
    result = runner.invoke(app, ["convert", str(tmp_path / "missing.txt")])
    assert result.exit_code == 2


def test_convert_backend_path_prefers_named_backend(tmp_path: Path, registry: BackendRegistry) -> None:
    _register(registry, _descriptor("native-html", ("text/plain",)), content="html stub")
    _register(registry, _descriptor("native-text", ("text/plain",)), content="text stub")
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path)), "--backend", "native-html"])
    assert result.exit_code == 0
    assert "html stub" in result.output


def test_convert_backend_preferred_name_unknown_is_usage_error(tmp_path: Path, registry: BackendRegistry) -> None:
    """An unknown ``--backend`` name is a usage error caught before any source is read.

    The old PreferredBackendJudge raised a JudgeViolationError mid-execution
    for an eligible-but-uninstalled name; the new contract moves that check
    upfront (a typo) and silently falls back to the normal order for an
    *installed* but page-ineligible preferred (see the next test).
    """
    _register(registry, _descriptor("native-text", ("text/plain",)))
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path)), "--backend", "ocr-totally-fake"])
    assert result.exit_code == 2
    assert "not a registered backend" in _text(result)


def test_convert_backend_preferred_page_ineligible_falls_back_to_normal_order(tmp_path: Path, registry: BackendRegistry) -> None:
    """An installed preferred backend that is not eligible for this page's
    family is silently dropped: the document does NOT abort, the page uses
    the normal order. (The old judge raised; the planner no longer does.)
    """
    _register(registry, _descriptor("native-text", ("text/plain",)), content="stub content")
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path)), "--backend", "native-html"])
    assert result.exit_code == 0
    # The eligible stub ran (the preferred native-html was dropped because it
    # does not claim text/plain), so the page carries the stub's content.
    assert "stub content" in result.output


def test_convert_without_eligible_backend_fails(tmp_path: Path, registry: BackendRegistry) -> None:
    # Ineligible via the GPU gate, not a fake dependency group: the analyzer is a
    # base-install, non-OCR claimer so analysis succeeds, while routing drops it
    # (GPU_REQUIRED on a host with no usable GPU) — the shape this test is about.
    _register(registry, _descriptor("native-text", ("text/plain",), gpu=True))
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path))])
    assert result.exit_code == 1
    assert "routing failed" in _text(result)


def test_convert_analysis_failure_fails(tmp_path: Path, registry: BackendRegistry) -> None:
    _register(registry, _descriptor("native-text", ("text/plain",)), fail=True)
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path))])
    assert result.exit_code == 1
    assert "analysis with 'native-text' failed" in _text(result)


def test_convert_missing_optional_dependency_is_classified(tmp_path: Path, registry: BackendRegistry) -> None:
    """DependencyUnavailableError keeps exit 1 with its own actionable message (pc-4u7.28)."""

    class _MissingExtraFactory:
        descriptor = _descriptor("native-text", ("text/plain",))

        @staticmethod
        def __call__(config: BackendConfig) -> DocumentBackend:
            raise DependencyUnavailableError("some.module", "some-extra")

    registry.register("native-text", _MissingExtraFactory())
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path))])
    assert result.exit_code == 1
    assert "optional dependency missing" in _text(result)
    assert "backend dependency 'some.module' is not installed" in _text(result)


def test_convert_image_prefers_installed_claimer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An installed claimer beats a name-order-earlier backend whose extra is missing (pc-4u7.27)."""
    registry = BackendRegistry()
    monkeypatch.setattr("parsecraft.backends.registry.entry_points", lambda **kwargs: [])  # isolate: no real backends
    _register(registry, _descriptor("aaa-liteparse", ("image/png",), group="liteparse"), content="missing extra")
    _register(registry, _descriptor("zzz-ocr", ("image/png",), group="ocr-ovis"), content="installed claimer")
    monkeypatch.setattr(convert_module, "default_registry", registry)
    monkeypatch.setattr(
        convert_module,
        "probe_environment",
        lambda: EnvironmentInfo(
            installed_extras=frozenset({"ocr-ovis"}),
            vram_budget_gb=8.0,
            offline=False,
            ocr_backends=("zzz-ocr",),
        ),
    )
    path = tmp_path / "scan.png"
    # The 8-byte signature is LOAD-BEARING, not a placeholder: the stub models an
    # image with a size proxy (`has_native_text = chars >= 40`), so a small file is
    # a thin-text page -> OCR intent -> the installed OCR claimer wins. A valid
    # ~70-byte png would flip the intent to NATIVE, which no backend claims for
    # image/png, and this test would fail for a reason unrelated to what it pins.
    path.write_bytes(b"\x89PNG\r\n\x1a\n")
    result = runner.invoke(app, ["convert", str(path)])
    assert result.exit_code == 0
    assert "installed claimer" in result.output
    assert "missing extra" not in result.output


def test_convert_offline_image_never_downloads(registry: BackendRegistry, tmp_path: Path) -> None:
    """Offline reaches create(): an image convert fails typed, naming the model, with zero downloader calls (pc-e38).

    The ``registry`` fixture declares an offline host, so the analyzer's factory
    must see ``options["offline"]`` and refuse the uncached download — the
    asset error names the model id and the downloader is never invoked.
    """

    class _FakeDownloader:
        """Records calls; stands in for the Hugging Face downloader."""

        def __init__(self) -> None:
            self.calls: list[tuple[str, str, str, str]] = []

        def download(self, model_id: str, revision: str, filename: str, dest_dir: str) -> str:
            self.calls.append((model_id, revision, filename, dest_dir))
            return str(Path(dest_dir) / filename)

    downloader = _FakeDownloader()
    descriptor = _descriptor("ocr-image", ("image/png",))

    class _AssetFactory:
        """Factory that must acquire a model asset before it can convert."""

        def __init__(self, descriptor: BackendDescriptor) -> None:
            self.descriptor = descriptor

        def __call__(self, config: BackendConfig) -> DocumentBackend:
            manager = AssetManager(
                cache_dir=tmp_path / "cache",
                downloader=downloader,
                offline=bool(config.options.get("offline", False)),
            )
            manager.ensure(
                AssetPin(
                    descriptor=ModelAssetDescriptor(
                        model_id="ocr-model-x",
                        model_revision="v1",
                        model_license="MIT",
                        code_license="MIT",
                        asset_license="MIT",
                    ),
                    filenames=["weights.bin"],
                    expected_sha256={"weights.bin": "0" * 64},
                )
            )
            return _StubBackend(self.descriptor.name, self.descriptor.capabilities, "ocr content")

    registry.register("ocr-image", _AssetFactory(descriptor))
    path = tmp_path / "scan.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n")
    result = runner.invoke(app, ["convert", str(path)])
    assert result.exit_code == 1
    assert "ocr-model-x" in _text(result)
    assert downloader.calls == []


def test_convert_execution_asset_error_maps_to_convert_error(tmp_path: Path, registry: BackendRegistry) -> None:
    """The execution-path AssetError mapping (pc-e38): exit 1, model named.

    Analysis succeeds on a plain native stub; the plan's lead is a backend whose
    factory must acquire a model and refuses, so the executor's per-pass
    ``registry.create`` — not the analyzer's — is what surfaces the asset error.
    """

    class _AssetFactory:
        """Factory that must acquire a model asset before it can convert."""

        def __init__(self, descriptor: BackendDescriptor) -> None:
            self.descriptor = descriptor

        def __call__(self, config: BackendConfig) -> DocumentBackend:
            raise AssetError("ocr-demo", "r1", "local model dir not found: /nope")

    _register(registry, _descriptor("native-a", ("text/plain",)), content="converted paragraph")
    registry.register("native-b", _AssetFactory(_descriptor("native-b", ("text/plain",))))
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path)), "--backend", "native-b"])
    assert result.exit_code == 1
    assert "model assets unavailable" in _text(result)
    assert "ocr-demo" in _text(result)


def test_convert_unsupported_dependency_version_is_classified(tmp_path: Path, registry: BackendRegistry) -> None:
    """UnsupportedDependencyVersionError keeps exit 1 with its own actionable message (pc-4u7.37)."""

    class _WrongVersionFactory:
        descriptor = _descriptor("native-text", ("text/plain",))

        @staticmethod
        def __call__(config: BackendConfig) -> DocumentBackend:
            raise UnsupportedDependencyVersionError("transformers", "4.57.1", ">=5.17,<6")

    registry.register("native-text", _WrongVersionFactory())
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path))])
    assert result.exit_code == 1
    assert "unsupported dependency version" in _text(result)
    assert "transformers==4.57.1 does not satisfy the required range" in _text(result)


def test_convert_unclaimed_media_type_is_usage_error(tmp_path: Path, registry: BackendRegistry, monkeypatch: pytest.MonkeyPatch) -> None:
    # PNG is a supported suffix, but no backend here claims image/png:
    # the public NoAnalyzerError must map to exit 2 with the verbatim message.
    monkeypatch.setattr("parsecraft.backends.registry.entry_points", lambda **kwargs: [])  # isolate: no real backends
    path = tmp_path / "scan.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n")
    _register(registry, _descriptor("native-text", ("text/plain",)))
    result = runner.invoke(app, ["convert", str(path)])
    assert result.exit_code == 2
    assert "no installed backend can analyze image/png" in _text(result)


def test_convert_no_ocr_flag(tmp_path: Path, registry: BackendRegistry) -> None:
    _register(registry, _descriptor("native-text", ("text/plain",)))
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path)), "--no-ocr"])
    assert result.exit_code == 0


def test_convert_projection_survives_a_codepage_stdout(tmp_path: Path, registry: BackendRegistry) -> None:
    """pc-edn: a glyph outside the platform codepage must not fail the conversion.

    A redirected Windows stdout defaults to cp1252, where U+25AA raised
    UnicodeEncodeError and lost the whole projection; the CLI boundary now forces
    UTF-8, so the character arrives intact. The runner's ``charset`` reproduces
    that stdout on every platform.
    """
    _register(registry, _descriptor("native-text", ("text/plain",)), content="bullet \u25aa and \u201equote\u201c")
    source = _source_file(tmp_path, text=f"{_LONG_TEXT}\n")

    result = CliRunner(charset="cp1252").invoke(app, ["convert", str(source)])

    assert result.exit_code == 0, result.output
    assert "bullet \u25aa and \u201equote\u201c".encode() in result.stdout_bytes


# ── unusable-GPU warning ─────────────────────────────────────────────────


def test_warn_unusable_gpu_explains_a_present_but_unusable_gpu(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(convert_module, "cuda_runtime_note", lambda: "the installed torch build has no CUDA support")
    convert_module.warn_unusable_gpu(EnvironmentInfo(vram_budget_gb=8.0, gpu_usable=False))
    err = capsys.readouterr().err
    assert "8 GiB GPU detected but unusable" in err
    assert "no CUDA support" in err
    assert "GPU-only backends are excluded" in err


@pytest.mark.parametrize(
    ("vram", "usable"),
    [(0.0, False), (8.0, True)],  # no GPU at all, or a GPU that works: nothing to warn about
)
def test_warn_unusable_gpu_stays_silent(
    capsys: pytest.CaptureFixture[str],
    vram: float,
    usable: bool,
) -> None:
    convert_module.warn_unusable_gpu(EnvironmentInfo(vram_budget_gb=vram, gpu_usable=usable))
    assert capsys.readouterr().err == ""


def test_convert_classifier_flag_folds_ocr_need_into_routing(pdf_registry: Path) -> None:
    register_classifier_provider("cli-fake-classifier", _load_flagging_classifier)
    result = runner.invoke(app, ["convert", str(pdf_registry), "--classifier", "cli-fake-classifier/flag"])
    assert result.exit_code == 0
    assert "ocr content" in result.output
    assert "native content" not in result.output


def test_convert_without_classifier_flag_keeps_the_rule_table_route(pdf_registry: Path) -> None:
    register_classifier_provider("cli-fake-classifier", _load_flagging_classifier)
    result = runner.invoke(app, ["convert", str(pdf_registry)])
    assert result.exit_code == 0
    assert "native content" in result.output
    assert "ocr content" not in result.output


def test_convert_classifier_spec_error_is_a_usage_error(pdf_registry: Path) -> None:
    result = runner.invoke(app, ["convert", str(pdf_registry), "--classifier", "not-a-spec"])
    assert result.exit_code == 2
    assert "must look like" in _text(result)


def test_convert_unavailable_classifier_provider_is_a_runtime_error(pdf_registry: Path) -> None:
    result = runner.invoke(app, ["convert", str(pdf_registry), "--classifier", "nowhere-thing/flag"])
    assert result.exit_code == 1
    assert "classifier unavailable" in _text(result)
    assert "call register_classifier_provider" in _text(result)


def test_convert_reports_two_unavailable_providers_in_one_diagnosis(pdf_registry: Path) -> None:
    """Both seams failing names both in one run — no second install round-trip."""
    result = runner.invoke(app, ["convert", str(pdf_registry), "--classifier", "ghost-thing/flag", "--judge", "phantom-thing/j"])
    assert result.exit_code == 1
    lines = _unique_lines(result)
    header = lines.index("error: routing providers unavailable:")  # error-prefixed like every CLI failure
    assert lines[header + 1].startswith("  --classifier ghost-thing/flag: ")
    assert lines[header + 2].startswith("  --judge phantom-thing/j: ")
    assert len(lines) == header + 3  # the header plus one line per failure, nothing else
    assert "parsecraft.providers.ghost_thing" in lines[header + 1]  # the body names the module to install
    assert "parsecraft.providers.phantom_thing" in lines[header + 2]


def test_convert_single_provider_failure_keeps_the_single_line_shape(pdf_registry: Path) -> None:
    """One failing seam stays exactly the message it always was — no header, no bullets."""
    classifier_only = runner.invoke(app, ["convert", str(pdf_registry), "--classifier", "ghost-thing/flag"])
    assert classifier_only.exit_code == 1
    message = _single_message(classifier_only)
    assert message == f"error: classifier unavailable: {_single_body(classifier_only)}"
    assert "routing providers unavailable" not in _text(classifier_only)

    register_classifier_provider("cli-fake-classifier", _load_flagging_classifier)
    judge_only = runner.invoke(app, ["convert", str(pdf_registry), "--classifier", "cli-fake-classifier/flag", "--judge", "phantom-thing/j"])
    assert judge_only.exit_code == 1  # the classifier resolved; the judge is the only failure, so the shape is the old one
    assert _single_message(judge_only) == f"error: judge unavailable: {_single_body(judge_only)}"


def _load_flagging_classifier(spec: ClassifierSpec) -> PageOcrClassifier:
    return _FlaggingClassifier()


def test_convert_body_is_reused_verbatim_in_the_combined_diagnosis(pdf_registry: Path) -> None:
    """The bullets are the single-failure bodies, not a re-worded paraphrase."""
    single = runner.invoke(app, ["convert", str(pdf_registry), "--classifier", "ghost-thing/flag"])
    body = _single_body(single)
    combined = runner.invoke(app, ["convert", str(pdf_registry), "--classifier", "ghost-thing/flag", "--judge", "phantom-thing/j"])
    assert f"  --classifier ghost-thing/flag: {body}" in _text(combined)


def _single_body(result: Result) -> str:
    """The provider error body: the single message without its CLI and seam prefixes."""
    message = _single_message(result)
    for prefix in ("error: classifier unavailable: ", "error: judge unavailable: "):
        if message.startswith(prefix):
            return message.removeprefix(prefix)
    raise AssertionError(message)


def _single_message(result: Result) -> str:
    """The one ``error: …`` line of a single-failure run (asserts there is exactly one)."""
    messages = [line for line in _unique_lines(result) if line.startswith("error: ")]
    assert len(messages) == 1, messages
    return messages[0]


def _unique_lines(result: Result) -> list[str]:
    """CLI text lines, deduplicated: CliRunner can capture a stderr line in both streams."""
    return list(dict.fromkeys(_text(result).strip().splitlines()))


def test_convert_collects_a_spec_error_with_an_unavailable_provider(pdf_registry: Path) -> None:
    """A malformed spec is a caller error too: collect it, and the usage exit code wins."""
    result = runner.invoke(app, ["convert", str(pdf_registry), "--classifier", "BAD/provider", "--judge", "phantom-thing/j"])
    assert result.exit_code == 2  # a caller bug outranks environment state, as on the single-failure path
    text = _text(result)
    assert "error: routing providers unavailable:" in text
    assert "  --classifier BAD/provider: " in text
    assert "  --judge phantom-thing/j: " in text
    assert "parsecraft.providers.phantom_thing" in text  # the unavailability detail is not lost


def test_convert_judge_flag_reorders_candidates(pdf_registry: Path) -> None:
    """The resolved provider judge decides the lead — within the NATIVE contract."""
    register_judge_provider("cli-fake-judge", _load_reversing_judge)
    default = runner.invoke(app, ["convert", str(pdf_registry)])
    assert default.exit_code == 0
    assert "aaa native content" in default.output  # name order: aaa-native leads
    judged = runner.invoke(app, ["convert", str(pdf_registry), "--judge", "cli-fake-judge/j"])
    assert judged.exit_code == 0
    assert "native content" in judged.output  # the judge's reversed native lead


def test_convert_rejects_a_judge_that_leads_a_native_page_with_ocr(pdf_registry: Path) -> None:
    """A judge crossing the native/OCR boundary is a runtime judge failure, not a usage error.

    The native/OCR family invariant is the planner's contract; a provider
    judge that violates it is wrong (exit 1), not a caller typo (exit 2).
    """
    register_judge_provider("cli-ocr-first-judge", _load_ocr_leading_judge)
    result = runner.invoke(app, ["convert", str(pdf_registry), "--judge", "cli-ocr-first-judge/j"])
    assert result.exit_code == 1
    assert "extraction tier" in _text(result)


def test_convert_preference_reaches_the_resolved_judge(pdf_registry: Path) -> None:
    """The flag crosses into the seam: the loader is asked with the requested axis."""
    seen: list[RoutingPreference] = []

    def loader(spec: JudgeSpec, machine: MachineProfile | None = None, preference: RoutingPreference = RoutingPreference.BALANCED) -> RoutingJudge:
        seen.append(preference)
        return _ReversingJudge()

    register_judge_provider("cli-preference-judge", loader)
    result = runner.invoke(app, ["convert", str(pdf_registry), "--judge", "cli-preference-judge/j", "--preference", "quality"])
    assert result.exit_code == 0
    assert seen == [RoutingPreference.QUALITY]


def test_convert_preference_defaults_to_balanced(pdf_registry: Path) -> None:
    seen: list[RoutingPreference] = []

    def loader(spec: JudgeSpec, machine: MachineProfile | None = None, preference: RoutingPreference = RoutingPreference.BALANCED) -> RoutingJudge:
        seen.append(preference)
        return _ReversingJudge()

    register_judge_provider("cli-preference-default-judge", loader)
    result = runner.invoke(app, ["convert", str(pdf_registry), "--judge", "cli-preference-default-judge/j"])
    assert result.exit_code == 0
    assert seen == [RoutingPreference.BALANCED]


def test_convert_rejects_an_unknown_preference(pdf_registry: Path) -> None:
    """A StrEnum option means the CLI validates the axis for free (typer usage error)."""
    result = runner.invoke(app, ["convert", str(pdf_registry), "--preference", "extreme"])
    assert result.exit_code == 2
    assert "extreme" in _text(result)


def test_convert_preference_quality_flips_the_lead_within_a_family(
    registry: BackendRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End to end with no judge: the planner's own judge honours the flag.

    Two OCR candidates with different declared size and an OCR-intent page (text
    under the native threshold), so the pair really is the family the flag
    orders — and the executed backend's own content shows who led.
    """
    _register(registry, _descriptor("ocr-ovis", ("text/plain",), group="ocr-ovis", gpu=True, vram=6.0), content="ovis output")
    _register(registry, _descriptor("ocr-unlimited", ("text/plain",), group="ocr-unlimited", gpu=True, vram=4.0), content="unlimited output")
    monkeypatch.setattr(
        convert_module,
        "probe_environment",
        lambda: EnvironmentInfo(
            installed_extras=frozenset({"ocr-ovis", "ocr-unlimited"}),
            vram_budget_gb=8.0,
            gpu_usable=True,
            offline=True,
            ocr_backends=("ocr-ovis", "ocr-unlimited"),
        ),
    )
    source = str(_source_file(tmp_path, text="hi"))  # below NATIVE_MIN_TEXT_CHARS -> OCR intent
    balanced = runner.invoke(app, ["convert", source])
    quality = runner.invoke(app, ["convert", source, "--preference", "quality"])
    speed = runner.invoke(app, ["convert", source, "--preference", "speed"])
    assert balanced.exit_code == quality.exit_code == speed.exit_code == 0
    assert "unlimited output" in balanced.output  # smallest declared size first
    assert "unlimited output" in speed.output
    assert "ovis output" in quality.output  # largest declared size first


def _load_ocr_leading_judge(spec: JudgeSpec, machine: MachineProfile | None = None, preference: RoutingPreference = RoutingPreference.BALANCED) -> RoutingJudge:
    return _OcrLeadingJudge()


def test_convert_judge_error_specs_map_to_typed_exit_codes(pdf_registry: Path) -> None:
    bad_spec = runner.invoke(app, ["convert", str(pdf_registry), "--judge", "not-a-spec"])
    assert bad_spec.exit_code == 2
    assert "must look like" in _text(bad_spec)

    unavailable = runner.invoke(app, ["convert", str(pdf_registry), "--judge", "nowhere-thing/j"])
    assert unavailable.exit_code == 1
    assert "judge unavailable" in _text(unavailable)


def test_convert_backend_and_judge_are_mutually_exclusive(pdf_registry: Path) -> None:
    result = runner.invoke(app, ["convert", str(pdf_registry), "--backend", "pymupdf", "--judge", "cli-fake-judge/j"])
    assert result.exit_code == 2
    assert "mutually exclusive" in _text(result)


@pytest.fixture(autouse=True)
def _isolated_judge_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Convert resolves judge endpoints from files — never a real global config."""
    monkeypatch.setattr(cli_config, "global_config_path", lambda: tmp_path / "global" / "config.toml")


def test_convert_reads_the_default_judge_from_the_environment(pdf_registry: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No flag: ``PARSECRAFT_JUDGE_MODEL`` selects the decision model."""
    register_judge_provider("cli-env-judge", _load_reversing_judge)
    monkeypatch.setenv(endpoints.JUDGE_MODEL_ENV, "cli-env-judge/j")
    result = runner.invoke(app, ["convert", str(pdf_registry)])
    assert result.exit_code == 0
    assert "native content" in result.output  # the judge's reversed native lead


def test_convert_reads_the_default_judge_from_the_config_file(pdf_registry: Path, tmp_path: Path) -> None:
    """No flag and no env: the ``[judge]`` global section selects the model."""
    register_judge_provider("cli-file-judge", _load_reversing_judge)
    _write_global_config(tmp_path, '[judge]\nmodel = "cli-file-judge/j"\n')
    result = runner.invoke(app, ["convert", str(pdf_registry)])
    assert result.exit_code == 0
    assert "native content" in result.output


def test_convert_backend_conflicts_with_a_configured_default_judge(pdf_registry: Path, tmp_path: Path) -> None:
    """A configured default is still a chosen lead: ``--backend`` conflicts with it."""
    register_judge_provider("cli-file-judge", _load_reversing_judge)
    _write_global_config(tmp_path, '[judge]\nmodel = "cli-file-judge/j"\n')
    result = runner.invoke(app, ["convert", str(pdf_registry), "--backend", "pymupdf"])
    assert result.exit_code == 2
    assert "mutually exclusive" in _text(result)


def test_convert_reads_the_judge_from_the_config_file_option(pdf_registry: Path, tmp_path: Path) -> None:
    """``--config-file`` decides the judge, not only the ``config`` group (pc-8e6)."""
    register_judge_provider("cli-file-judge", _load_reversing_judge)
    project = _write_project_config(tmp_path, '[judge]\nmodel = "cli-file-judge/j"\n')
    result = runner.invoke(app, ["convert", str(pdf_registry), "--config-file", str(project)])
    assert result.exit_code == 0
    assert "aaa native content" not in result.output  # the judge's reordered lead


def test_convert_reads_the_timeout_from_the_config_file_option(deadline_source: tuple[Path, list[float | None]], tmp_path: Path) -> None:
    """The named file feeds the request deadline too, not only the judge (pc-8e6)."""
    source, seen = deadline_source
    project = _write_project_config(tmp_path, "timeout_s = 42.0\n")
    result = runner.invoke(app, ["convert", str(source), "--config-file", str(project)])
    assert result.exit_code == 0
    assert seen == [42.0]


def test_the_config_file_option_replaces_the_working_directory_file(
    deadline_source: tuple[Path, list[float | None]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The named file is the project layer; the working directory's file is not read."""
    source, seen = deadline_source
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parsecraft.toml").write_text("timeout_s = 1.0\n", encoding="utf-8")
    project = _write_project_config(tmp_path, "timeout_s = 42.0\n")
    result = runner.invoke(app, ["convert", str(source), "--config-file", str(project)])
    assert result.exit_code == 0
    assert seen == [42.0]


@pytest.fixture
def deadline_source(registry: BackendRegistry, tmp_path: Path) -> tuple[Path, list[float | None]]:
    """A PDF source and the deadlines its one eligible backend is handed (pc-8e6)."""
    seen: list[float | None] = []
    _register(registry, _descriptor("aaa-recorder", ("application/pdf",)), content="recorded", seen=seen)
    source = tmp_path / "doc.pdf"
    source.write_bytes(minimal_pdf([[_LONG_TEXT]]))
    return source, seen


def test_convert_reports_a_malformed_config_file(pdf_registry: Path, tmp_path: Path) -> None:
    """A broken project file ends the run with a clean message, not a traceback (pc-8e6)."""
    project = _write_project_config(tmp_path, "timeout_s = [\n")
    result = runner.invoke(app, ["convert", str(pdf_registry), "--config-file", str(project)])
    assert result.exit_code == 1
    assert "error:" in _text(result)


def test_one_configuration_feeds_routing_and_every_seam(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A consumer's layer set decides routing, the judge, its endpoint, the classifier and the deadline (pc-8e6)."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "parsecraft.toml").write_text('[routing]\nmax_passes = 9\n[judge]\nmodel = "zen/from-cwd"\n', encoding="utf-8")
    vault = tmp_path / "vault" / "parsecraft.toml"
    vault.parent.mkdir(parents=True, exist_ok=True)
    vault.write_text(
        'timeout_s = 42.0\n[routing]\nmax_passes = 2\n[judge]\nmodel = "zen/from-vault"\n'
        '[text_classifier]\nmodel = "stub/from-vault"\n'
        '[providers.zen]\nbase_url = "https://vault.invalid"\n',
        encoding="utf-8",
    )
    settings = cli_config.build_engine([vault]).load()
    assert settings.routing.max_passes == 2  # routing comes from the consumer's layer set
    with cli_config.config_scope(settings):
        assert endpoints.select_judge_spec(None) == "zen/from-vault"
        assert endpoints.select_text_classifier_spec() == "stub/from-vault"
        base_url, _ = endpoints.resolve_endpoint("zen", default_base_url=None, legacy_api_key_env=None)
        assert base_url == "https://vault.invalid"
        assert convert_module._effective_timeout_s(None) == 42.0


def _write_project_config(tmp_path: Path, text: str) -> Path:
    """Write a project-layer config file and return its path."""
    path = tmp_path / "project" / "parsecraft.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _load_reversing_judge(spec: JudgeSpec, machine: MachineProfile | None = None, preference: RoutingPreference = RoutingPreference.BALANCED) -> RoutingJudge:
    return _ReversingJudge()


def test_convert_judge_endpoint_flags_override_everything(pdf_registry: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI flags beat generic env beats the file section, per knob, at resolve time."""
    seen: dict[str, str | None] = {}

    def loader(
        spec: JudgeSpec,
        machine: MachineProfile | None = None,
        preference: RoutingPreference = RoutingPreference.BALANCED,
    ) -> RoutingJudge:
        seen["base_url"], seen["api_key"] = endpoints.resolve_endpoint(
            "cli-override-judge", default_base_url="https://default.invalid", legacy_api_key_env=None
        )
        return _ReversingJudge()

    register_judge_provider("cli-override-judge", loader)
    _write_global_config(
        tmp_path,
        '[providers.cli-override-judge]\nbase_url = "https://file.invalid"\napi_key = "${OVERRIDE_KEY}"\n',
    )
    monkeypatch.setenv("OVERRIDE_KEY", "file-key")
    monkeypatch.setenv(endpoints.JUDGE_BASE_URL_ENV, "https://env.invalid")
    monkeypatch.setenv(endpoints.JUDGE_API_KEY_ENV, "env-key")
    result = runner.invoke(
        app,
        [
            "convert",
            str(pdf_registry),
            "--judge",
            "cli-override-judge/j",
            "--judge-base-url",
            "https://cli.invalid",
            "--judge-api-key",
            "cli-key",
        ],
    )
    assert result.exit_code == 0
    assert seen == {"base_url": "https://cli.invalid", "api_key": "cli-key"}


def test_convert_total_pass_failure_is_not_an_empty_success(registry: BackendRegistry, tmp_path: Path) -> None:
    """Every pass failing is exit 1 with a diagnosis — never an empty document and exit 0.

    Regression pin for the defect the POLQA manual exposed: a PDF whose converter
    extra is missing (analyzer present, converter absent) used to convert into
    empty pages and report success.
    """
    _register(
        registry,
        _descriptor("native-text", ("text/plain",)),
        convert_error=DependencyUnavailableError("parsecraft.backends.native.text_impl", "text"),
    )
    source = str(_source_file(tmp_path))
    result = runner.invoke(app, ["convert", source])
    assert result.exit_code == 1
    text = _text(result)
    assert "produced no content" in text
    assert "dependency_missing in native-text" in text
    assert "install the 'text' extra" in text  # the extra is named
    assert "stub content" not in text  # and no document is rendered
    assert runner.invoke(app, ["convert", source, "--json"]).exit_code == 1  # same verdict as JSON


def test_convert_reports_the_no_content_failure_on_stderr(registry: BackendRegistry, tmp_path: Path) -> None:
    """The diagnosis reaches the console once — stdout stays empty, nothing is rendered."""
    _register(
        registry,
        _descriptor("native-text", ("text/plain",)),
        convert_error=DependencyUnavailableError("parsecraft.backends.native.text_impl", "text"),
    )
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path))])
    assert result.exit_code == 1
    assert "produced no content" in (result.stderr or "")
    assert "<!-- page 1 -->" not in result.output  # nothing was rendered: no page markers


def test_convert_partial_page_failure_stays_a_success(registry: BackendRegistry, tmp_path: Path) -> None:
    """A document with content AND a failed page is degraded, not failed: exit 0.

    Pages dispatch alone here (the stub is range-incapable), so page 2 forms its
    own group, fails, and keeps its per-page warning — while the document stays a
    successful conversion with page 1's content.
    """
    _register(
        registry,
        _descriptor("native-text", ("text/plain",)),
        content="page content",
        pages=2,
        fail_on_page=2,
    )
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path)), "--json"])
    assert result.exit_code == 0
    payload = cast("dict[str, object]", json.loads(result.output))
    assert cast("dict[str, object]", payload["metadata"])["page_count"] == 2
    pages = cast("list[dict[str, object]]", payload["pages"])
    assert cast("list[dict[str, object]]", pages[0]["blocks"])  # page 1 converted
    assert [d["code"] for d in cast("list[dict[str, object]]", pages[0]["diagnostics"])] == []
    assert [d["code"] for d in cast("list[dict[str, object]]", pages[1]["diagnostics"])] == ["pipeline-all-passes-failed"]
    assert payload["quality"] == []  # no document-level failure verdict


def test_judge_seam_is_not_gated_by_the_offline_constraint(registry: BackendRegistry, tmp_path: Path) -> None:
    """`offline` excludes model-asset backends; naming a judge IS the network opt-in.

    The `registry` fixture declares an offline host, so a resolved judge here can
    only mean the constraint never governed the seam (ADR-0004 decision 3).
    """
    resolved: list[str] = []

    def loader(spec: JudgeSpec, machine: MachineProfile | None = None, preference: RoutingPreference = RoutingPreference.BALANCED) -> RoutingJudge:
        resolved.append(spec.model)
        return DeterministicJudge()

    register_judge_provider("cli-offline-judge", loader)
    _register(registry, _descriptor("native-text", ("text/plain",)), content="native content")
    assert convert_module.probe_environment().offline is True  # the fixture's premise
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path)), "--judge", "cli-offline-judge/j"])
    assert result.exit_code == 0
    assert resolved == ["j"]


def test_no_judge_spec_resolves_no_provider(registry: BackendRegistry, tmp_path: Path) -> None:
    """No spec: the deterministic default plans, so nothing reaches a provider."""
    resolved: list[str] = []

    def loader(spec: JudgeSpec, machine: MachineProfile | None = None, preference: RoutingPreference = RoutingPreference.BALANCED) -> RoutingJudge:
        resolved.append(spec.provider)
        return _ExplodingJudge()  # any use of it fails the test loudly

    register_judge_provider("cli-unused-judge", loader)
    _register(registry, _descriptor("native-text", ("text/plain",)), content="native content")
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path))])
    assert result.exit_code == 0
    assert resolved == []


def test_text_classifier_spec_mirrors_the_backend_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """The key segment is what `resolve_text_classifier(None)` would consume."""
    monkeypatch.setattr(convert_module, "select_text_classifier_spec", lambda: "  stub-x/model  ")
    assert convert_module._text_classifier_spec() == "stub-x/model"
    monkeypatch.setattr(convert_module, "select_text_classifier_spec", lambda: None)
    assert convert_module._text_classifier_spec() is None


def test_text_classifier_spec_unreadable_config_keys_unusable(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unreadable config must not share the unconfigured key."""

    def _boom() -> str | None:
        raise JudgeError("config store offline")

    monkeypatch.setattr(convert_module, "select_text_classifier_spec", _boom)
    spec = convert_module._text_classifier_spec()
    assert spec is not None
    assert spec.startswith("unusable:")


def test_render_json_and_markdown(tmp_path: Path, registry: BackendRegistry) -> None:
    _register(registry, _descriptor("native-text", ("text/plain",)), content="render me")
    document = convert_module.convert_source(_source_file(tmp_path))
    assert "<!-- page 1 -->" in convert_module.render(document, as_json=False)
    assert "render me" in convert_module.render(document, as_json=False)
    as_json = cast("dict[str, object]", json.loads(convert_module.render(document, as_json=True)))
    assert "pages" in as_json


def test_convert_no_auto_pins_the_backend(tmp_path: Path, registry: BackendRegistry) -> None:
    """``--no-auto --backend X`` is a pin: a page X cannot serve fails loudly.

    Preference mode (``--auto --backend X``) may mix backends; a pinned run is
    only interpretable if every page used that backend, so it must not silently
    fall back (polqa-re).
    """
    _register(registry, _descriptor("native-text", ("text/plain",)))
    _register(registry, _descriptor("native-html", ("text/html",)))
    source = _source_file(tmp_path)

    pinned_ok = runner.invoke(app, ["convert", str(source), "--backend", "native-text", "--no-auto"])
    assert pinned_ok.exit_code == 0

    # native-html cannot serve text/plain: the pin fails instead of converting
    # the page with native-text behind the caller's back.
    pinned_bad = runner.invoke(app, ["convert", str(source), "--backend", "native-html", "--no-auto"])
    assert pinned_bad.exit_code == 1
    assert "pinned backend 'native-html'" in _text(pinned_bad)


def test_convert_backend_option_requires_a_backend(tmp_path: Path, registry: BackendRegistry) -> None:
    _register(registry, _descriptor("native-text", ("text/plain",)))
    result = runner.invoke(app, ["convert", str(_source_file(tmp_path)), "--backend-option", "effort=high"])
    assert result.exit_code == 2
    assert "--backend-option requires --backend" in _text(result)


def test_convert_backend_option_reaches_the_backend(tmp_path: Path, registry: BackendRegistry) -> None:
    """``--backend-option KEY=VALUE`` is parsed and threaded (and needs ``--backend``)."""
    _register(registry, _descriptor("native-text", ("text/plain",)))
    source = _source_file(tmp_path)
    ok = runner.invoke(app, ["convert", str(source), "--backend", "native-text", "--backend-option", "effort=high"])
    assert ok.exit_code == 0

    malformed = runner.invoke(app, ["convert", str(source), "--backend", "native-text", "--backend-option", "nonsense"])
    assert malformed.exit_code == 2
    assert "--backend-option expects KEY=VALUE" in _text(malformed)


def _source_file(tmp_path: Path, name: str = "doc.txt", text: str = _LONG_TEXT) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _inline_asset(asset_id: str) -> ExtractedAsset:
    """One asset with its payload inlined, the way a backend hands it over."""
    return ExtractedAsset(
        id=asset_id,
        kind=AssetKind.IMAGE,
        media_type="image/png",
        uri="data:image/png;base64," + base64.b64encode(b"\x89PNG pixels").decode("ascii"),
    )


def test_cache_command_rejects_an_unknown_action() -> None:
    """`cache clear` is the only positional action; anything else is a usage error."""
    result = runner.invoke(app, ["cache", "bogus"])
    assert result.exit_code == 2
    assert "unknown cache action" in _text(result)


def test_convert_timeout_s_zero_and_negative_are_usage_errors(pdf_registry: Path) -> None:
    """--timeout-s must be positive (mirrors --backend-option's exit-2 pattern)."""
    for value in ("0", "-5"):
        result = runner.invoke(app, ["convert", str(pdf_registry), "--timeout-s", value])
        assert result.exit_code == 2
        assert "--timeout-s must be positive" in _text(result)


@pytest.fixture
def pdf_registry(registry: BackendRegistry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A PDF source plus two native candidates and one OCR candidate (all PDF).

    An OCR backend is reported as runnable so ``allow_ocr`` derives ``True`` — the
    host shape in which an OCR route is reachable at all (``ocr_backends`` is the
    fact behind that flag, pc-r22). Two native candidates let a judge demonstrate
    re-ranking without crossing the NATIVE contract.
    """
    _register(registry, _descriptor("aaa-native", ("application/pdf",)), content="aaa native content")
    _register(registry, _descriptor("pymupdf", ("application/pdf",)), content="native content")
    _register(registry, _descriptor("ocr-stub", ("application/pdf",)), content="ocr content")
    monkeypatch.setattr(
        convert_module,
        "probe_environment",
        lambda: EnvironmentInfo(installed_extras=frozenset({"ocr-stub"}), vram_budget_gb=0.0, offline=False, ocr_backends=("ocr-stub",)),
    )
    path = tmp_path / "doc.pdf"
    path.write_bytes(minimal_pdf([[_LONG_TEXT]]))
    return path


def _descriptor(
    name: str,
    formats: tuple[str, ...],
    *,
    group: str | None = None,
    gpu: bool = False,
    vram: float | None = None,
    ranges: bool = False,
    multi: bool = False,
    accepted_options: tuple[str, ...] | None = None,
) -> BackendDescriptor:
    return BackendDescriptor(
        name=name,
        capabilities=BackendCapabilities(
            supported_formats=list(formats),
            supports_page_ranges=ranges,
            supports_multi_page=multi,
            gpu_requirement=1.0 if gpu else 0.0,
            estimated_vram_gb=vram,
            optional_dependency_group=group,
            accepted_options=accepted_options,
        ),
    )


def _register(
    registry: BackendRegistry,
    descriptor: BackendDescriptor,
    *,
    content: str = "stub content",
    fail: bool = False,
    pages: int = 1,
    convert_error: Exception | None = None,
    fail_on_page: int | None = None,
    seen: list[float | None] | None = None,
    assets: list[ExtractedAsset] | None = None,
    seen_options: list[dict[str, object]] | None = None,
) -> None:
    registry.register(
        descriptor.name,
        _StubFactory(
            descriptor,
            content=content,
            fail=fail,
            pages=pages,
            convert_error=convert_error,
            fail_on_page=fail_on_page,
            seen=seen,
            assets=assets,
            seen_options=seen_options,
        ),
    )


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> BackendRegistry:
    """An isolated registry plus a fixed offline environment probe."""
    instance = BackendRegistry()
    monkeypatch.setattr(convert_module, "default_registry", instance)
    monkeypatch.setattr(
        convert_module,
        "probe_environment",
        lambda: EnvironmentInfo(installed_extras=frozenset(), vram_budget_gb=0.0, offline=True),
    )
    return instance


def test_effective_timeout_s_prefers_the_flag(tmp_path: Path) -> None:
    """An explicit flag wins without consulting any config (pc-7aw)."""
    _write_global_config(tmp_path, "timeout_s = 9.0\n")
    assert convert_module._effective_timeout_s(30.0) == 30.0


def test_effective_timeout_s_falls_back_to_the_config_key(tmp_path: Path) -> None:
    """No flag: the ``timeout_s`` config key applies (pc-7aw)."""
    _write_global_config(tmp_path, "timeout_s = 9.0\n")
    assert convert_module._effective_timeout_s(None) == 9.0


def test_effective_timeout_s_defaults_to_no_deadline() -> None:
    """No flag and no key: requests stay unbounded, byte-identical to today."""
    assert convert_module._effective_timeout_s(None) is None


def test_effective_timeout_s_unreadable_config_fails_loudly(tmp_path: Path) -> None:
    """A corrupt global config fails loudly, matching the pre-existing pattern."""
    _write_global_config(tmp_path, "timeout_s = [\n")
    with pytest.raises(convert_module.ConvertError, match="cannot read timeout configuration"):
        convert_module._effective_timeout_s(None)


def test_effective_timeout_s_reads_the_run_scope(tmp_path: Path) -> None:
    """The deadline follows the run's layer set, not the default one (pc-8e6)."""
    project = tmp_path / "project" / "parsecraft.toml"
    project.parent.mkdir(parents=True, exist_ok=True)
    project.write_text("timeout_s = 42.0\n", encoding="utf-8")
    settings = cli_config.build_engine([project]).load()
    with cli_config.config_scope(settings):
        assert convert_module._effective_timeout_s(None) == 42.0


def _write_global_config(tmp_path: Path, text: str) -> None:
    path = tmp_path / "global" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _text(result: Result) -> str:
    return f"{result.output}{result.stderr or ''}"
