"""GPU tier: OCR adapters against real weights on a CUDA host (opt-in only).

Runs only with ``pytest --run-gpu`` (``mise run test-corpus``-style gating),
inside the isolated ``.venv-gpu`` environment — never the shared ``.venv``.
Every case converts page 1 of a real PDF from ``tests/downloads/`` and asserts
typed IR comes back, not tensors.

Version matrix, re-measured on 2026-10-31 (RTX 2070 8 GB, transformers 5.22.1):
all five cases run on the shared ``transformers>=5.17,<6`` window —
``ocr-ovis`` / ``ocr-qianfan`` / ``ocr-surya`` load upstream code, and
``ocr-tele`` / ``ocr-unlimited`` load the vendored modeling in
``backends/ocr/_vendored`` (pc-4u7.36), so no second environment is needed.
The older split (tele/unlimited on 4.57.x "custom remote code") was the
pre-vendoring arrangement and is recorded in the pc-5gf smoke run; the
tele and unlimited rows both passed here, tele in 207 s and unlimited in
122 s.
A warm run takes a few minutes (model loads); the first run downloads weights.
"""

from __future__ import annotations

import gc
import importlib
import importlib.metadata
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from parsecraft.backends.ocr._models import MEASURED_VRAM_GB as _MEASURED_VRAM_GB
from parsecraft.backends.ocr.ovis import factory as ovis_factory
from parsecraft.backends.ocr.qianfan import factory as qianfan_factory
from parsecraft.backends.ocr.surya import factory as surya_factory
from parsecraft.backends.ocr.tele import factory as tele_factory
from parsecraft.backends.ocr.unlimited import factory as unlimited_factory
from parsecraft.backends.protocol import (
    BackendConfig,
    ConversionRequest,
    DocumentBackend,
    SourceDocument,
)
from parsecraft.ir.models import FailureCode, PageRange

#: (backend name, light factory, required transformers major — from pc-5gf runs).
_GPU_CASES: tuple[tuple[str, Callable[[BackendConfig], DocumentBackend], int], ...] = (
    # All five run on the unified window (pc-4u7.36): ovis/qianfan/surya load
    # upstream modeling; tele/unlimited load the vendored modeling in
    # backends/ocr/_vendored — no trust_remote_code.
    ("ocr-ovis", ovis_factory, 5),
    ("ocr-surya", surya_factory, 5),
    ("ocr-tele", tele_factory, 5),
    ("ocr-qianfan", qianfan_factory, 5),
    ("ocr-unlimited", unlimited_factory, 5),
)

#: Generation caps: small enough for the laptop GPU budget, long enough to prove shape.
_MAX_NEW_TOKENS: dict[str, int] = {
    "ocr-ovis": 256,
    "ocr-surya": 256,  # HTML output proves shape without exhausting the 8 GB budget
    "ocr-tele": 128,
    "ocr-qianfan": 64,
    "ocr-unlimited": 700,
}


#: The backends whose measured envelope refuses a full-resolution page on a
#: card the size of the measured one (pc-da0): they must say so with a typed
#: failure, not with an out-of-memory kill.
_ENVELOPE_REFUSING = ("ocr-ovis", "ocr-surya", "ocr-tele")

#: The typed failures a refusal may carry. Both are routable: the executor
#: moves to the next candidate on either.
_TYPED_FAILURES = (FailureCode.GPU_INSUFFICIENT, FailureCode.BACKEND_ERROR)

pytestmark = pytest.mark.gpu


def test_gpu_environment_is_reported(gpu_report: str) -> None:
    """Record the hardware the smoke run actually used (evidence, not a guess)."""
    torch = importlib.import_module("torch")
    print(f"GPU: {gpu_report}; torch {torch.__version__}; transformers {importlib.metadata.version('transformers')}")
    assert "MiB" in gpu_report


@pytest.fixture(autouse=True)
def _release_vram_between_gpu_tests() -> Iterator[None]:
    """One model resident at a time (8 GB ceiling): drop weights + cached blocks
    after every GPU test so the NEXT case's `device_map="auto"` sees real free
    VRAM (a full session's retained cache otherwise pushes later loads into
    meta/CPU offload — 'Cannot copy out of meta tensor').
    """
    yield
    gc.collect()
    torch_module = sys.modules.get("torch")
    if torch_module is not None and torch_module.cuda.is_available():
        torch_module.cuda.empty_cache()


@pytest.mark.parametrize(("name", "factory", "required_major"), _GPU_CASES)
def test_adapter_converts_a_real_page_on_gpu(
    name: str,
    factory: Callable[[BackendConfig], DocumentBackend],
    required_major: int,
    gpu_report: str,
    real_page_png: bytes,
) -> None:
    installed = _installed_transformers_major()
    if installed != required_major:
        pytest.skip(f"{name} is verified on transformers {required_major}.x, installed is {installed}.x (version matrix from the pc-5gf smoke run)")
    options = {"max_pages_per_call": 1} if name == "ocr-unlimited" else {}
    backend = factory(BackendConfig(name=name, options=options))
    source = SourceDocument(uri="file:///gpu-page.png", content=real_page_png)
    result = backend.convert(ConversionRequest(source=source, page_range=PageRange(start=1, end=1), max_context_tokens=_MAX_NEW_TOKENS[name]))
    assert result.failures == [], f"{name} typed failures: {[(f.code, f.detail) for f in result.failures]}"
    assert [page.page_number for page in result.pages] == [1]
    content = result.pages[0].blocks[0].content
    assert content.strip(), f"{name} returned an empty page"
    assert not content.startswith("<|im_start|>"), f"{name} echoed the chat template (strip broken)"
    assert result.backend.model_id

    torch = importlib.import_module("torch")
    print(f"{name}: {len(content)} chars; VRAM peak {torch.cuda.max_memory_allocated() // 2**20} MiB on {gpu_report}")


@pytest.mark.parametrize(("name", "factory", "required_major"), _GPU_CASES)
def test_a_real_page_at_the_shipped_resolution_either_converts_or_fails_typed(
    name: str,
    factory: Callable[[BackendConfig], DocumentBackend],
    required_major: int,
    gpu_report: str,
    real_page_pdf: bytes,
) -> None:
    """pc-da0: a real page at the shipped 300 dpi raster converts or fails TYPED.

    The out-of-memory kill of the 2026-10-31 run is not an acceptable
    outcome: a backend that cannot finish the page within the host's VRAM
    budget says so with a typed failure, which the planner routes away from,
    and the run ends with a page or with a diagnosis — never with a dead
    process and a stack trace.
    """
    if _installed_transformers_major() != required_major:
        pytest.skip(f"{name} is verified on transformers {required_major}.x")
    torch = importlib.import_module("torch")
    budget_gb = torch.cuda.get_device_properties(0).total_memory / 2**30
    options = {"max_pages_per_call": 1} if name == "ocr-unlimited" else {}
    backend = factory(BackendConfig(name=name, options=options))
    source = SourceDocument(uri="file:///gpu-page.pdf", content=real_page_pdf)

    result = backend.convert(
        ConversionRequest(
            source=source,
            page_range=PageRange(start=1, end=1),
            max_context_tokens=_MAX_NEW_TOKENS[name],
            vram_budget_gb=budget_gb,
        )
    )

    codes = {failure.code for failure in result.failures}
    assert codes <= set(_TYPED_FAILURES), f"{name} failed with an untyped failure: {[(f.code, f.detail) for f in result.failures]}"
    if codes:
        assert not result.pages, f"{name} reported a failure and a page at the same time"
    else:
        assert [page.page_number for page in result.pages] == [1]
        assert result.pages[0].blocks[0].content.strip()
    if budget_gb <= _MEASURED_VRAM_GB and name in _ENVELOPE_REFUSING:
        # The envelope says this page does not fit this card: the refusal is
        # the admission decision, and it must arrive before the model runs.
        assert codes == {FailureCode.GPU_INSUFFICIENT}, f"{name} was admitted to a page it cannot finish: {codes}"
    print(f"{name}: {len(result.pages)} pages, failures {sorted(code.value for code in codes)}, budget {budget_gb:.2f} GiB on {gpu_report}")


def _installed_transformers_major() -> int:
    """Major version of transformers in THIS environment (metadata only, no import)."""
    return int(importlib.metadata.version("transformers").split(".", 1)[0])


@pytest.fixture(scope="module")
def gpu_report() -> str:
    """CUDA device summary; skips cleanly when the host has no GPU."""
    torch = importlib.import_module("torch")
    if not torch.cuda.is_available():
        pytest.skip("CUDA is not available on this host")
    properties = torch.cuda.get_device_properties(0)
    return f"{properties.name} / {properties.total_memory // 2**20} MiB"


@pytest.fixture(scope="module")
def real_page_png() -> bytes:
    """Render page 1 of the first PDF in tests/downloads at 150 dpi."""
    pdfs = sorted(Path("tests/downloads").glob("*.pdf"))
    if not pdfs:
        pytest.skip("no PDF in tests/downloads — see tests/fixtures/sources.toml for the local step")
    pymupdf = importlib.import_module("pymupdf")
    document = pymupdf.open(stream=pdfs[0].read_bytes(), filetype="pdf")
    try:
        return document.load_page(0).get_pixmap(dpi=150).tobytes("png")
    finally:
        document.close()


@pytest.fixture(scope="module")
def real_page_pdf() -> bytes:
    """The first PDF in tests/downloads, whole: the page is rasterized by the
    backend at the shipped resolution, which is what the admission is about.
    """
    pdfs = sorted(Path("tests/downloads").glob("*.pdf"))
    if not pdfs:
        pytest.skip("no PDF in tests/downloads — see tests/fixtures/sources.toml for the local step")
    return pdfs[0].read_bytes()
