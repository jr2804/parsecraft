"""The two kinds of analysis signal, and one owner for each.

An analyzer either HAS the page's text — it extracted it, and the signal
reports what it found — or it CANNOT count the text cheaply (a container
format: an office zip, a PDF's compressed streams), and the signal reports
a documented PROXY for the text: the source's byte length.

The proxy OVER-estimates (UTF-8 bytes >= characters), and that is the safe
direction: it keeps a text-bearing document on the native route instead of
escalating it to OCR. It cannot escalate anything either, because the
formats whose analyzers use it are the ones no OCR backend claims — the
office family and the text family have no OCR route at all.

The two builders are the ONE reader of that distinction: a backend that
measures says which kind it is, and the meaning of every field lives here
rather than in twelve hand-rolled constructions.

What the builders cannot align is the SAMPLE: two analyzers of the same
PDF count the text their own engine extracted (a markdown rendering, the
raw text layer, a PDFium extraction), so their numbers differ by tens of
percent. That is recorded in ``routing/AGENTS.md`` with the measurement,
because the threshold the router compares it against (40 characters) is
deliberately coarse: only a page in a narrow band around it can land
differently, and the page classifier's verdict is what settles that band.
"""

from __future__ import annotations

from parsecraft.ir.models import PageSignal


def proxy_signal(
    page_number: int,
    size_bytes: int,
    *,
    image_count: int = 0,
    blank: bool | None = None,
) -> PageSignal:
    """The signal of an analyzer that could not count the page's text.

    ``size_bytes`` is the source's byte length: a documented PROXY for the
    text, not a measurement of it. It over-estimates the characters, which
    is the safe direction (see the module docstring), and the analyzer says
    so by leaving the replacement-character ratio unknown.

    ``blank`` defaults to "the source is empty". An analyzer that can tell
    emptiness from emptiness-of-content (a text source it can strip) passes
    it; a container it cannot read does not.
    """
    is_blank = (size_bytes == 0) if blank is None else blank
    return PageSignal(
        page_number=page_number,
        has_native_text=not is_blank,
        text_chars=size_bytes,
        image_count=image_count,
        blank=is_blank,
        replacement_char_ratio=None,
    )


def measured_signal(
    page_number: int,
    text: str,
    *,
    image_count: int = 0,
    has_native_text: bool | None = None,
    blank: bool | None = None,
    replacement_char_ratio: float | None = None,
) -> PageSignal:
    """The signal of an analyzer that HAS the page's text.

    ``text_chars`` is the length of the text this analyzer extracted, in
    CHARACTERS. ``has_native_text`` and ``blank`` default to what the text
    says — a page of whitespace has no native text and is blank — and an
    analyzer that knows better (a page whose text layer exists but is
    unusable, a page that is blank but carries a picture) passes them.
    """
    characters = len(text)
    has_content = bool(text.strip())
    return PageSignal(
        page_number=page_number,
        has_native_text=has_content if has_native_text is None else has_native_text,
        text_chars=characters,
        image_count=image_count,
        blank=(not has_content and image_count == 0) if blank is None else blank,
        replacement_char_ratio=replacement_char_ratio,
    )
