# OCR ground truth

One hand-authored text file per measurement fixture: the page's own text,
reviewed once against the rendered page, never regenerated from a parser.

## Why a hand-authored file and not the extracted text

The native text layer is not a usable truth source. On the same pages, the
two extractors this project ships disagree by ~30% in line structure, so a
truth derived from one of them makes the gate measure agreement-with-that-
extractor: a backend that segments like the truth's extractor scores better
than one that does not, regardless of accuracy. Whichever extractor is
chosen silently becomes the definition of correct, and a later dependency
bump moves the gate without touching the gate.

These files were authored by reading the rendered page and checking it
against the extracted text, with two independent extractors (pypdfium2 and
pypdf) as a second pair of eyes. Where the extractors and the page
disagreed, the page won — the one case here is the hyphen in
"cost-effective", which pypdfium2 renders as U+FFFE, a glyph with no
Unicode identity.

The files carry **no header**: the normalizer compares the file's whole
content, so a comment would be measured as text.

## What is in a truth file

Everything the page carries: the running header, the horizontal rule, the
page number, the footer, and the prose. A rule is read by any OCR as dashes
or as nothing, so it is a constant error in every run — the gate's verdict
is RELATIVE (the CER at a candidate dpi against the CER at the shipped
one), and a constant error cancels out of it.

## Licence

A fixture whose licence permits redistribution carries its truth here. One
whose licence does not keeps its truth **local**, beside the document it
belongs to (`tests/downloads/`), and this directory carries only its
SHA-256 pin (`<name>.txt.sha256`): the measurement stays reproducible and a
truth that drifted cannot pass silently, without redistributing the text.

The pin is the digest of the truth's **text**, with the line endings
normalized — not of the raw bytes. A truth kept local on Windows carries
CRLF while the pin was computed from LF, and the scorer compares line-wise:
it never sees that difference, so the pin must not refuse a truth for it.

The corpus manifest (`tests/fixtures/sources.toml`) states the licence of
each document. The fixtures here are NIST SP 800-53 Rev. 5 — a US Government
work, not copyrighted in the US (17 U.S.C. §105).

## The measurement

`scripts/ocr_cer.py` scores an OCR backend's output against these files.
It is opt-in and live: it needs the OCR models and a GPU, and it is never
part of `mise all`.
