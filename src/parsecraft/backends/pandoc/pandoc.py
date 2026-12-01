"""Light factory for the pandoc backend (heavy work in ``_impl``).

Discovery imports this module, never ``pypandoc`` itself; the heavy impl
loads through :func:`importlib.import_module` at instantiation.

**Pandoc's role is HTML.** It is the reference HTML→Markdown converter, and
its HTML reader is verified here (``pandoc --list-input-formats`` on 3.14 and
a real HTML page through this backend's own path). The office formats it could
also read are NOT its role any more: ``liteparse`` reads them natively (and
``docling``/``openpyxl`` read the ones they specialise in), and pandoc's own
office output is a lossy HTML projection — a DOCX table with merged cells
comes out as a raw ``<table>`` block, which is the "complete garbage" a
reader sees. So the office formats leave this list except ``docx``, which
stays as a **LAST RESORT** claim (:data:`PANDOC_LAST_RESORT_FORMATS`): a host
with neither LibreOffice nor the extras can still convert a DOCX here, a
caller who names this backend explicitly gets it, and a document whose native
readers all failed is still served. It never leads while another candidate
covers the format — routing reads the claim per format
(``routing/rules.format_is_last_resort``), the same way it reads the
per-format engine need.

``supported_formats`` lists only inputs verified against a **real pandoc
3.11 binary** on 2026-09-28 (generate + round-trip, ``pandoc --version``):

- ``html`` — the backend's role (verified 2026-12-01, pandoc 3.14);
- ``docx`` — the last-resort fallback (round-trip verified; the output is
  lossy, which is why it never leads);
- ``epub`` — full round-trip (epub wraps in section markup — lossy but
  present, documented in ``backends/pandoc/AGENTS.md``); no other backend
  claims it, so dropping it would drop the format.

Licence: the ``pypandoc`` wrapper is MIT; the pandoc **binary is
GPL-2.0-or-later** — optional extra + user's decision, ADR-0005.
"""

from __future__ import annotations

import importlib
from typing import Protocol, runtime_checkable

from parsecraft.backends.errors import BackendError
from parsecraft.backends.options import EXTRACT_IMAGES_OPTION
from parsecraft.backends.protocol import (
    BackendCapabilities,
    BackendConfig,
    BackendDescriptor,
    DocumentBackend,
)

#: Backend version (adapter code, not the pandoc release).
PANDOC_BACKEND_VERSION = "0.1.0"

#: Verified MIME inputs — see module docstring.
PANDOC_FORMATS: tuple[str, ...] = (
    "text/html",
    "application/epub+zip",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
)

#: The formats pandoc claims ONLY as a last resort. Its DOCX output is a lossy
#: HTML projection of the document (a table with merged cells comes out as a
#: raw ``<table>`` block), so a backend that reads the format natively owns it:
#: pandoc never leads while another candidate covers the format. It still
#: serves a host with neither LibreOffice nor the extras, a caller who names
#: it explicitly, and a document whose native readers all failed.
PANDOC_LAST_RESORT_FORMATS: tuple[str, ...] = ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",)

#: MIME → pandoc reader name (only verified readers; see docstring).
PANDOC_READERS: dict[str, str] = {
    "text/html": "html",
    "application/epub+zip": "epub",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
}

_IMPL_MODULE = "parsecraft.backends.pandoc._impl"

#: Backend option a caller may set through ``BackendConfig.options``
#: (``--backend-option extract_images=false``). The table lives HERE, in the
#: light module, because it is also the DECLARATION: the registry checks a
#: caller's keys against it before the backend is built (pc-23b), and the
#: adapter reads the same names. ``extract_images`` is ON by default: pandoc
#: names every image it meets in the output, so a conversion that did not
#: produce the payload would point at files that do not exist (pc-5ps).
PANDOC_OPTION_KEYS: tuple[str, ...] = (EXTRACT_IMAGES_OPTION,)

CAPABILITIES = BackendCapabilities(
    supported_formats=list(PANDOC_FORMATS),
    # Pandoc sources are one logical page (no layout/pagination).
    supports_page_ranges=False,
    supports_multi_page=False,
    estimated_vram_gb=None,
    optional_dependency_group=None,  # base dependency: no group to install
    convert_extra=None,  # ...so conversion crosses no extra boundary either
    model_asset=None,  # system binary — no model weights to pin
    # The binary is NOT a pip dependency (ADR-0005 d2), so the engine gate —
    # not an extra — is what keeps pandoc eligible only where it is installed.
    required_engine="pandoc",
    # The office format is a LAST-RESORT claim: pandoc's own output for it is
    # a lossy projection, so it never leads while a native reader covers it.
    last_resort_formats=list(PANDOC_LAST_RESORT_FORMATS),
    # One option of ours: the offline state is the pipeline's key, not a
    # caller option (pc-23b).
    accepted_options=PANDOC_OPTION_KEYS,
)

DESCRIPTOR = BackendDescriptor(
    name="pandoc",
    version=PANDOC_BACKEND_VERSION,
    capabilities=CAPABILITIES,
)


@runtime_checkable
class _ImplModule(Protocol):
    """Shape the light factory needs from the heavy impl module."""

    def create(self, config: BackendConfig) -> DocumentBackend:
        """Instantiate the backend — the sanctioned heavy-import boundary."""
        ...


class PandocFactory:
    """Light factory: resolves the heavy impl at instantiation, never before."""

    descriptor: BackendDescriptor = DESCRIPTOR

    def __call__(self, config: BackendConfig) -> DocumentBackend:
        try:
            module = importlib.import_module(_IMPL_MODULE)
        except ImportError as exc:
            msg = f"pypandoc is a base dependency but could not be imported ({exc}); the install is broken"
            raise BackendError(msg) from exc
        if not isinstance(module, _ImplModule):
            msg = f"impl module {_IMPL_MODULE!r} must expose create(config)"
            raise BackendError(msg)
        return module.create(config)


factory = PandocFactory()
