"""Light factory for the Docling backend (heavy work in ``_impl``).

Discovery imports this module, never ``docling_rs`` itself; the heavy impl loads
through :func:`importlib.import_module` at instantiation.

``supported_formats`` lists only inputs **conversion-verified** against the
real engine, now docling.rs (PDF, HTML and DOCX re-verified 2026-10-31
through the real ``docling_rs`` package: a 9-page Word-generated report reads
10 433 chars and 11 headings through this backend's own CLI path, same as
under the Python engine). Legacy Word 97-2003 binary (``.doc``) joined them
2026-11-06 on the same evidence: two real OLE2 Word files - an English Word 95
document and a Chinese-language one carrying a heading, a numbered list and a
table - read natively by docling.rs 2.65.1 (4 and 8 items, 146 and 338 chars,
no LibreOffice and no models), and through this backend's own CLI path they
land as one page with 4 and 8 typed blocks (paragraph, list and table).
Markdown and plain text were verified under the
Python engine, but that claim is WITHDRAWN as of 2026-10-30: a 9 KiB
pipe-heavy Markdown file spins the marko table matcher with no timeout (CPU
spin over an hour, isolated repro via plain ``DocumentConverter``); the same
marko path serves plain text, so both types route to the dependency-free
native family instead (``native-markdown`` / ``native-text``). The guard is
kept unchanged until it is retested against the Rust engine. The legacy binary
trio's other two members (``.ppt`` / ``.xls``) joined the claim 2026-12-01 on
real files (docling.rs 2.89.1, measured through this backend's own CLI path
under CPU emulation - this host has no AVX2; the engine, the wheel and the
parse path are the real ones): a real legacy deck lands as one page with a
heading and a paragraph (24 chars), and two real legacy spreadsheets land as
one page each carrying a table (a four-row Chinese province table with a
header row and three data rows; a two-table workbook) - read natively in Rust,
no LibreOffice and no models. The library also registers pptx/xlsx/odt/ods/odp/
rtf and the image formats, but those stay deliberately undeclared until they
are verified the same way - the same contract LiteParse follows.

DOCX arrived here because a consumer's Word sources had only two candidates, both
broken for them: pandoc converts Word but drops every table (0 tables in that same
9-page guide), and PyMuPDF's office importer ignores the page-range contract (it
returned all 9 pages for a one-page request). docling.rs reads Word natively in Rust (no
LibreOffice; verified by pointing the retired ``DOCLING_LIBREOFFICE_CMD``
variable at garbage), and the
consumer already installs ``parsecraft[docling]``.

DOC arrived for the same reason one layer down: the engine could already read
legacy Word, but the suffix map had no entry for it, so ``media_type_for()``
refused the source before any backend was asked - the discovery table was the
only blocker, and a vault carrying legacy Word had no route at all.
"""

from __future__ import annotations

import importlib
from typing import Protocol, runtime_checkable

from parsecraft.backends.docling.host import ensure_engine_importable
from parsecraft.backends.errors import BackendError, DependencyUnavailableError
from parsecraft.backends.options import EXTRACT_IMAGES_OPTION
from parsecraft.backends.protocol import (
    BackendCapabilities,
    BackendConfig,
    BackendDescriptor,
    DocumentBackend,
)

#: Backend version (adapter code, not the upstream library).
DOCLING_BACKEND_VERSION = "0.2.0"

_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_DOC = "application/msword"
_PPT = "application/vnd.ms-powerpoint"
_XLS = "application/vnd.ms-excel"

#: Conversion-verified MIME inputs (PDF/HTML/DOCX: docling.rs 2.55.4,
#: 2026-10-31 through the real package - see the module docstring). DOC
#: (legacy Word 97-2003 binary) was added 2026-11-06, also conversion-verified,
#: and the legacy binary trio's other two members (``.ppt`` / ``.xls``) on
#: 2026-12-01 (docling.rs 2.89.1, real legacy files).
#: Markdown and plain text
#: are deliberately ABSENT (withdrawn 2026-10-30): both reach docling's marko
#: table matcher, which spins without timeout on pipe-heavy content, so they
#: route to ``native-markdown`` / ``native-text`` instead.
DOCLING_FORMATS: tuple[str, ...] = (
    "application/pdf",
    "text/html",
    _DOC,
    _DOCX,
    _PPT,
    _XLS,
)

#: ``DocumentConverter`` keywords this adapter forwards from
#: ``BackendConfig.options`` (``--backend-option do_ocr=false`` and friends).
#: Only these are forwarded — a curated subset, not the ~80-key constructor
#: surface, so the documented contract stays small and upstream additions do
#: not silently become our API (same rule as the liteparse option table).
#: The value is the type the option must coerce to. The table lives HERE, in
#: the light module, because its keys are also the DECLARATION the registry
#: checks a caller's keys against before the backend is built (pc-23b).
DOCLING_OPTION_KEYS: dict[str, type] = {
    "do_ocr": bool,
    "do_table_structure": bool,
    "force_full_page_ocr": bool,
    "keep_picture_images": bool,
    "do_picture_classification": bool,
    "do_code_enrichment": bool,
    "do_formula_enrichment": bool,
    "images_scale": float,
    "ocr_lang": str,
    # The SHARED figure-surface knob: the same name every backend with a
    # figure surface accepts (``backends.options.EXTRACT_IMAGES_OPTION``).
    # It is ours to read, not the engine's - the adapter drops the picture
    # assets and says so.
    EXTRACT_IMAGES_OPTION: bool,
}

_EXTRA = "docling"
_IMPL_MODULE = "parsecraft.backends.docling._impl"

CAPABILITIES = BackendCapabilities(
    supported_formats=list(DOCLING_FORMATS),
    supports_page_ranges=True,
    supports_multi_page=True,
    estimated_vram_gb=None,
    optional_dependency_group=_EXTRA,
    convert_extra=_EXTRA,
    # No bundled asset: the ONNX layout models are a manual one-time fetch via
    # docling_rs.download_models() (about 1.4 GB measured) — never shipped with
    # the package and never downloaded implicitly by this backend.
    model_asset=None,
    # docling.rs OCRs images and text-free pages on its own (OCR models are part
    # of the same one-time model fetch), so a scanned page can be routed here.
    ocr_capable=True,
    accepted_options=tuple(DOCLING_OPTION_KEYS),
)

DESCRIPTOR = BackendDescriptor(
    name="docling",
    version=DOCLING_BACKEND_VERSION,
    capabilities=CAPABILITIES,
)


@runtime_checkable
class _ImplModule(Protocol):
    """Shape the light factory needs from the heavy impl module (OCR-style seam)."""

    def create(self, config: BackendConfig) -> DocumentBackend:
        """Instantiate the backend — the sanctioned heavy-import boundary."""
        ...


class DoclingFactory:
    """Light factory: resolves the heavy impl at instantiation, never before."""

    descriptor: BackendDescriptor = DESCRIPTOR

    def __call__(self, config: BackendConfig) -> DocumentBackend:
        # The engine's import can kill the process outright on a host whose
        # CPU lacks the feature the wheel needs (pc-uvd). The check runs the
        # import in a CHILD, so the crash happens there and arrives here as a
        # typed error the executor can route away from.
        ensure_engine_importable()
        try:
            module = importlib.import_module(_IMPL_MODULE)
        except ImportError as exc:
            raise DependencyUnavailableError(exc.name or "docling", _EXTRA) from exc
        if not isinstance(module, _ImplModule):
            msg = f"impl module {_IMPL_MODULE!r} must expose create(config)"
            raise BackendError(msg)
        return module.create(config)


factory = DoclingFactory()
