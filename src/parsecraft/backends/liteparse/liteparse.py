"""Light factory for the LiteParse backend (heavy work in ``_impl``).

Discovery imports this module, never ``liteparse`` itself; the heavy impl
loads through :func:`importlib.import_module` at instantiation.

``supported_formats`` lists only inputs verified against liteparse 2.14.7 on
2026-09-27: PDF and PNG/JPEG/TIFF parse. The office formats join them with a
2026-12-01 re-verification (a real LibreOffice 26.2.7.3 rendering each of
them): LiteParse converts a non-PDF office document to PDF with LibreOffice
and parses the PDF. That path needs the system LibreOffice, so those formats
declare it per format (:data:`LITEPARSE_FORMAT_ENGINES`) and routing drops
the backend for them on a host without it — the backend reads PDFs in-process
and must stay eligible there. ``.html`` and ``.epub`` are rejected by
liteparse itself (``unsupported file format``).
"""

from __future__ import annotations

import importlib
import shutil
from pathlib import Path
from typing import Protocol, runtime_checkable

from parsecraft.backends.errors import BackendError
from parsecraft.backends.options import EXTRACT_IMAGES_OPTION
from parsecraft.backends.protocol import (
    BackendCapabilities,
    BackendConfig,
    BackendDescriptor,
    DocumentBackend,
)

#: Backend version (adapter code, not the upstream parser).
LITEPARSE_BACKEND_VERSION = "0.1.0"

#: External engine the office formats need: LiteParse renders them to PDF with
#: LibreOffice before it parses anything. The name is generic on purpose —
#: routing compares it against the host's probed engines and special-cases no
#: backend name (ADR-0008 decision 13).
LIBREOFFICE_ENGINE = "libreoffice"

#: Where LiteParse itself looks for the launcher, in the order its native
#: module uses: ``soffice`` on PATH, the macOS application bundle, the Windows
#: install root. The probe's discovery MUST mirror this list, or the gate would
#: admit a backend whose own lookup fails (a false positive routes a page into
#: a pass that can only fail).
LIBREOFFICE_FALLBACKS: tuple[str, ...] = (
    "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    "/Applications/LibreOffice.app/Contents/MacOS/libreoffice",
    "C:\\Program Files\\Libreoffice\\program\\soffice.exe",
)

#: Verified MIME inputs (liteparse 2.14.7): PDF + PNG/JPEG/TIFF images, plus
#: the office formats re-verified against a real LibreOffice on 2026-12-01.
LITEPARSE_FORMATS: tuple[str, ...] = (
    "application/pdf",
    "image/jpeg",
    "image/png",
    "image/tiff",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.oasis.opendocument.text",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/rtf",
)

#: The formats LiteParse reaches through LibreOffice, and the engine they need.
#: A format-scoped engine, not a backend-level one: the same library reads a
#: PDF in-process and needs nothing but the Python dependency.
LITEPARSE_FORMAT_ENGINES: dict[str, str] = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": LIBREOFFICE_ENGINE,
    "application/vnd.oasis.opendocument.text": LIBREOFFICE_ENGINE,
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": LIBREOFFICE_ENGINE,
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": LIBREOFFICE_ENGINE,
    "application/rtf": LIBREOFFICE_ENGINE,
}

#: LiteParse constructor keywords a caller may set through ``BackendConfig.options``
#: (``--backend-option extract_vector_graphics=true`` and friends). Only these are
#: forwarded: the rest of the constructor surface is not ours to expose.
#:
#: ONE key of this table is the PROJECT's vocabulary and the rest are the
#: ENGINE's: ``extract_images`` is the shared figure-surface knob every backend
#: with a figure surface accepts (``backends.options.EXTRACT_IMAGES_OPTION``),
#: and it is the only switch that decides whether the images exist. The other
#: six are the engine's own constructor keys, forwarded verbatim, and they
#: answer different questions: ``image_mode`` controls the Markdown
#: presentation of the images (the engine states it is independent of the
#: extraction), ``extract_vector_graphics`` exposes the vector shapes and the
#: merged rules the TABLE reconstruction reads, and the rest shape the
#: engine's own parsing. So a caller cannot contradict the shared knob: with
#: ``extract_images=false`` there are no images, whatever the engine's own
#: keys say (pc-0xl).
#:
#: The shared knob is ON by default, because a document whose images are
#: dropped without saying so reads complete and is not (pc-a14). A caller turns
#: it off explicitly, and the adapter then says the images are missing.
#: The table lives HERE, in the light module, because it is also the
#: DECLARATION: the registry checks a caller's keys against it before the
#: backend is built (pc-23b), and the adapter reads the same names.
LITEPARSE_OPTION_KEYS: tuple[str, ...] = (
    "extract_text_metadata",
    "extract_vector_graphics",
    "extract_blocks",
    EXTRACT_IMAGES_OPTION,
    "image_mode",
    "keep_headers_footers",
    "preserve_small_text",
)

_IMPL_MODULE = "parsecraft.backends.liteparse._impl"

CAPABILITIES = BackendCapabilities(
    supported_formats=list(LITEPARSE_FORMATS),
    supports_page_ranges=True,
    supports_multi_page=True,
    estimated_vram_gb=None,
    optional_dependency_group=None,  # base dependency: no group to install
    convert_extra=None,  # ...so conversion crosses no extra boundary either
    model_asset=None,  # local library — no model weights to pin
    delegated_analysis=True,  # analyze() is liteparse's own inspection
    # The office formats are rendered by LibreOffice before they are parsed;
    # the PDF and image paths need nothing beyond the library.
    format_engines=dict(LITEPARSE_FORMAT_ENGINES),
    accepted_options=LITEPARSE_OPTION_KEYS,
)

DESCRIPTOR = BackendDescriptor(
    name="liteparse",
    version=LITEPARSE_BACKEND_VERSION,
    capabilities=CAPABILITIES,
)


@runtime_checkable
class _ImplModule(Protocol):
    """Shape the light factory needs from the heavy impl module (OCR-style seam)."""

    def create(self, config: BackendConfig) -> DocumentBackend:
        """Instantiate the backend — the sanctioned heavy-import boundary."""
        ...


class LiteparseFactory:
    """Light factory: resolves the heavy impl at instantiation, never before."""

    descriptor: BackendDescriptor = DESCRIPTOR

    def __call__(self, config: BackendConfig) -> DocumentBackend:
        try:
            module = importlib.import_module(_IMPL_MODULE)
        except ImportError as exc:
            msg = f"liteparse is a base dependency but could not be imported ({exc}); the install is broken"
            raise BackendError(msg) from exc
        if not isinstance(module, _ImplModule):
            msg = f"impl module {_IMPL_MODULE!r} must expose create(config)"
            raise BackendError(msg)
        return module.create(config)


factory = LiteparseFactory()


def find_libreoffice_cmd() -> str | None:
    """The LibreOffice launcher LiteParse itself would run, or ``None``.

    It mirrors LiteParse's own lookup order (PATH first, then the macOS
    application bundle and the Windows install root), because the gate and the
    backend must agree on what "installed" means: a probe that looked
    somewhere else would report an engine the backend cannot run (a false
    positive routes a page into a pass that can only fail).
    """
    found = shutil.which("soffice")
    if found is not None:
        return found
    for candidate in LIBREOFFICE_FALLBACKS:
        if Path(candidate).is_file():
            return candidate
    return None
