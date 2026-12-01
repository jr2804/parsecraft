"""Light factory for the ``word`` backend (heavy work in ``_impl``).

Discovery imports this module, never ``undoc`` itself; the heavy impl loads
through :func:`importlib.import_module` at instantiation.

**The ``word`` backend is the light, office-native path.** It reads the whole
office family in-process — no system binary, no JVM, no model weights, no
network — so a headless container converts an office document without
LibreOffice:

- the OOXML forms (``.docx``, ``.xlsx``, ``.pptx``) and the legacy binary
  forms (``.doc``, ``.xls``, ``.ppt``), including Word 97-2003 and the Word
  6/95 era, which the OOXML-only readers cannot open at all;
- typed structure, not a flat text dump: paragraphs, headings, lists, tables
  with their merge spans, footnotes, and the document's images as real assets
  — a figure standing where the paragraph that holds it stands, so the IR
  reads in the document's own order.

It is deliberately the **preferred** reader for these formats when the extra
is installed (``routing/rules.PREFERRED_BACKENDS_BY_FORMAT``): a native
in-process reader beats a converter that renders the document through
LibreOffice first, and it beats a heavier parser when the caller asked for a
lightweight one. The rule is a RANKING fact, not an eligibility fact — a
caller who names another backend still gets that backend.

``supported_formats`` lists only inputs **conversion-verified** against the
real engine on 2026-12-01 (undoc 0.29.0, through this backend's own path):
the user's real 2.6 MB Word document (paragraphs, two tables, eleven images),
seven real legacy ``.doc`` files (Word 97-2003 plus a Word 95 file with
cp1251 Cyrillic), a generated ``.xlsx`` (two sheets, a header row, mixed
cells), a generated ``.pptx`` (two slides, a bullet, a speaker note), and
real legacy ``.xls`` and ``.ppt`` files. Every format was measured on a real
file before it was declared (pc-f7f).

Licence: undoc is MIT; the wheel bundles native libraries for the common
platforms and loads them through ``ctypes``.
"""

from __future__ import annotations

import importlib
from typing import Protocol, runtime_checkable

from parsecraft.backends.errors import BackendError, DependencyUnavailableError, UnsupportedHostError
from parsecraft.backends.options import EXTRACT_IMAGES_OPTION
from parsecraft.backends.protocol import (
    BackendCapabilities,
    BackendConfig,
    BackendDescriptor,
    DocumentBackend,
)

#: Backend version (adapter code, not the undoc release).
WORD_BACKEND_VERSION = "0.1.0"

#: The extra that installs the engine, and the import package that proves it.
WORD_EXTRA = "word"
_WORD_MODULE = "undoc"

#: Verified MIME inputs (undoc 0.29.0, 2026-12-01 — see the module docstring).
#: The OOXML forms and their legacy binary twins: a Word document in both
#: generations, a spreadsheet in both, a deck in both.
WORD_FORMATS: tuple[str, ...] = (
    "application/msword",
    "application/vnd.ms-excel",
    "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
)

#: Backend option a caller may set through ``BackendConfig.options``
#: (``--backend-option extract_images=false``). The table lives HERE, in the
#: light module, because it is also the DECLARATION: the registry checks a
#: caller's keys against it before the backend is built (pc-23b), and the
#: adapter reads the same names. ``extract_images`` is ON by default: a
#: document whose images are dropped without saying so reads complete and is
#: not (pc-a14). A caller who switches it off gets the page's
#: ``images-not-extracted`` WARNING diagnostic — the images the engine
#: counted but did not deliver are named, never dropped silently.
WORD_OPTION_KEYS: tuple[str, ...] = (EXTRACT_IMAGES_OPTION,)

_IMPL_MODULE = "parsecraft.backends.word._impl"

CAPABILITIES = BackendCapabilities(
    supported_formats=list(WORD_FORMATS),
    # A document section is a page here: a slide, a worksheet, or a Word
    # layout section. The engine reports them, so the range is honored.
    supports_page_ranges=True,
    supports_multi_page=True,
    estimated_vram_gb=None,
    optional_dependency_group=WORD_EXTRA,
    convert_extra=WORD_EXTRA,
    model_asset=None,  # a parser library — no model weights to pin
    # The engine reads the bytes in-process: no system binary, no model.
    delegated_analysis=False,
    accepted_options=WORD_OPTION_KEYS,
)

DESCRIPTOR = BackendDescriptor(
    name="word",
    version=WORD_BACKEND_VERSION,
    capabilities=CAPABILITIES,
)


@runtime_checkable
class _ImplModule(Protocol):
    """Shape the light factory needs from the heavy impl module."""

    def create(self, config: BackendConfig) -> DocumentBackend:
        """Instantiate the backend — the sanctioned heavy-import boundary."""
        ...


class WordFactory:
    """Light factory: resolves the heavy impl at instantiation, never before."""

    descriptor: BackendDescriptor = DESCRIPTOR

    def __call__(self, config: BackendConfig) -> DocumentBackend:
        try:
            module = importlib.import_module(_IMPL_MODULE)
        except ImportError as exc:
            raise DependencyUnavailableError(_WORD_MODULE, WORD_EXTRA) from exc
        except OSError as exc:
            # The engine loads its native library at IMPORT time, so a platform
            # the wheel bundles no build for (Linux aarch64) fails here and not
            # in a conversion. The extra IS installed, so the message must not
            # send the operator to install what they already have.
            raise UnsupportedHostError(_WORD_MODULE, str(exc)) from exc
        if not isinstance(module, _ImplModule):
            msg = f"impl module {_IMPL_MODULE!r} must expose create(config)"
            raise BackendError(msg)
        return module.create(config)


factory = WordFactory()
