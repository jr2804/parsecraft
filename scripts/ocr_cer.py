"""OCR raster quality gate: CER per (fixture, dpi, backend).

WHY THIS EXISTS
---------------
The shipped raster contract is 300 dpi (``RASTER_DPI``). On an 8 GiB card
four of the five OCR backends cannot finish one A4 page at that resolution
(pc-da0), and lowering it trades recognition accuracy for memory. That
trade is unmeasurable as things stand: nothing in the repo scores OCR
output against a known-good text, so whoever changes the default first
would be picking a number that makes the OOM go away.

This script is the measurement. It rasterizes a real page at each dpi,
runs each OCR backend, and scores the output against a hand-authored truth
with the character error rate.

THE COMPARISON CONTRACT
-----------------------
1. Both sides are normalized by the SAME function, whose steps are a CLOSED
   list (:data:`NORMALIZATION_STEPS`) - see the adversarial test that pins
   it. The steps, in order:

   - ``nfkc`` - NFKC is the principled ligature answer (fi becomes fi by
     standard, no per-symbol allowlist), and it costs nothing on these
     fixtures.
   - ``dehyphenate`` - a letter-hyphen-newline-letter joins into one word,
     as one explicit rule rather than scattered fixes.
   - ``drop-soft-characters`` - U+FFFD and the Private Use Area are deleted
     from BOTH sides: they are glyphs with no Unicode identity, and
     penalising a backend for not inventing one is what would tempt the
     loosening this contract exists to prevent.
   - ``collapse-whitespace`` - whitespace runs collapse to one space and the
     ends are stripped.

2. The score is the CER: the edit distance over the truth's length, with
   deletions (truth text the candidate lost) and insertions (text the
   candidate added) reported separately - a character-count delta says
   whether text was LOST or noise was added, and only the split says which.

3. Acceptance is RELATIVE: ``CER(candidate dpi) <= CER(baseline dpi) +
   margin`` for a backend that ran both. That answers the question the
   change poses without making an absolute accuracy claim this host
   cannot support.

THE TRUTH
----------
The truth is a hand-authored text file per fixture, reviewed once against
the rendered page, never regenerated from a parser. The native text layer
is not a usable truth source: on the same pages, the two extractors this
project ships disagree by 30% in line structure, so deriving truth from
one makes the gate measure agreement-with-that-extractor.

A fixture whose licence permits redistribution carries its truth in
``tests/fixtures/truth/`` (committed). One whose licence does not keeps
its truth local, beside the document it belongs to, and the committed
directory carries only its SHA-256 pin - so the measurement is
reproducible and the truth cannot drift silently, without redistributing
the text.

USAGE
-----
::

    uv run python scripts/ocr_cer.py --fixtures nist-p4 --dpis 300 150 \\
        --backends ocr-qianfan --out .tmp/pc-6kf/cer.json

This is an opt-in, LIVE measurement: it needs the OCR models and a GPU.
It is never part of ``mise all``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import unicodedata
from array import array
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic

from parsecraft.backends import default_registry
from parsecraft.backends.ocr import _common as ocr_common
from parsecraft.backends.protocol import BackendConfig, ConversionRequest, SourceDocument
from parsecraft.backends.registry import BackendRegistry
from parsecraft.ir.models import PageRange

_REPO_ROOT = Path(__file__).resolve().parent.parent
_TRUTH_DIR = _REPO_ROOT / "tests" / "fixtures" / "truth"
_DOWNLOAD_DIR = _REPO_ROOT / "tests" / "downloads"

#: The resolution the shipped contract uses; the baseline of the relative
#: acceptance rule.
BASELINE_DPI = 300

#: The default acceptance margin, in CER points. Two points is generous
#: enough to absorb a genuine quality change at the noise floor of a
#: ~3000-character truth, and small enough to catch a real regression.
DEFAULT_MARGIN = 0.02


# ── the closed normalization list ───────────────────────────────────────────

#: A letter-hyphen-newline-letter. The letter class is Unicode-aware and
#: excludes digits, so "3-4" is never joined.
_DEHYPHENATION = re.compile(r"(?<=[^\W\d_])-\r?\n(?=[^\W\d_])")

#: U+FFFD (the replacement character) and the Private Use Area.
_SOFT_CHARACTERS = re.compile("[�-]")

#: Every whitespace run.
_WHITESPACE = re.compile(r"\s+")


def _nfkc(text: str) -> str:
    """NFKC: the principled ligature answer, no per-symbol allowlist."""
    return unicodedata.normalize("NFKC", text)


def _dehyphenate(text: str) -> str:
    """Join a letter-hyphen-newline-letter into one word."""
    return _DEHYPHENATION.sub("", text)


def _drop_soft_characters(text: str) -> str:
    """Delete U+FFFD and the Private Use Area from both sides."""
    return _SOFT_CHARACTERS.sub("", text)


def _collapse_whitespace(text: str) -> str:
    """Collapse whitespace runs to one space and strip the ends."""
    return _WHITESPACE.sub(" ", text).strip()


#: The CLOSED list of normalization steps, in the order they run. The
#: adversarial test asserts this exact list: widening it must fail a test
#: whose name says so, so the next person justifies the widening in the
#: diff instead of slipping it in.
NORMALIZATION_STEPS: tuple[tuple[str, Callable[[str], str]], ...] = (
    ("nfkc", _nfkc),
    ("dehyphenate", _dehyphenate),
    ("drop-soft-characters", _drop_soft_characters),
    ("collapse-whitespace", _collapse_whitespace),
)


# ── the score ───────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class CerScore:
    """One candidate scored against one truth.

    ``deletions`` are truth characters the candidate lost, ``insertions``
    are characters the candidate added, ``substitutions`` are characters it
    replaced. The three together are the edit distance.
    """

    distance: int
    deletions: int
    insertions: int
    substitutions: int
    truth_length: int

    @property
    def cer(self) -> float:
        """The character error rate: the edit distance over the truth's length."""
        if self.truth_length == 0:
            return 0.0
        return self.distance / self.truth_length


# ── the fixtures ────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Fixture:
    """One measurement fixture: a document, a page range, and its truth.

    ``pages`` is the 1-based inclusive page range of the document that the
    truth covers. ``truth`` is the truth file's name, resolved in the
    committed truth directory first and in the local download directory
    second (for a fixture whose licence forbids redistribution).
    """

    id: str
    document: str
    pages: tuple[int, int]
    truth: str


def score(truth: str, candidate: str) -> CerScore:
    """Score a candidate against the truth, both normalized identically."""
    left = normalize(truth)
    right = normalize(candidate)
    distance, deletions, insertions, substitutions = _edit_script(left, right)
    return CerScore(
        distance=distance,
        deletions=deletions,
        insertions=insertions,
        substitutions=substitutions,
        truth_length=len(left),
    )


def normalize(text: str) -> str:
    """Normalize one side of the comparison with the closed list."""
    for _name, step in NORMALIZATION_STEPS:
        text = step(text)
    return text


def _edit_script(left: str, right: str) -> tuple[int, int, int, int]:
    """The minimal edit script between two strings.

    Wagner-Fischer with the full table, so the backtrack can report
    deletions and insertions separately instead of only their sum.
    """
    if not left:
        return len(right), 0, len(right), 0
    if not right:
        return len(left), len(left), 0, 0
    columns = len(right)
    table: list[array] = [array("H", range(columns + 1))]
    for i, left_char in enumerate(left, start=1):
        row = array("H", [i])
        row.extend(b"\x00" * columns)
        previous = table[-1]
        for j, right_char in enumerate(right, start=1):
            cost = 0 if left_char == right_char else 1
            row[j] = min(previous[j] + 1, row[j - 1] + 1, previous[j - 1] + cost)
        table.append(row)
    deletions = insertions = substitutions = 0
    i, j = len(left), columns
    while i > 0 or j > 0:
        if i > 0 and j > 0 and table[i][j] == table[i - 1][j - 1] + (0 if left[i - 1] == right[j - 1] else 1):
            if left[i - 1] != right[j - 1]:
                substitutions += 1
            i -= 1
            j -= 1
        elif i > 0 and table[i][j] == table[i - 1][j] + 1:
            deletions += 1
            i -= 1
        else:
            insertions += 1
            j -= 1
    return table[len(left)][columns], deletions, insertions, substitutions


#: The measurement fixtures. The pages are dense PROSE on real A4 pages:
#: the raster cost of a page is its AREA, so a prose page costs what the
#: OOM measurement cost, while a page of tables would add reading-order
#: noise that a character comparison cannot see.
FIXTURES: tuple[Fixture, ...] = (
    Fixture("nist-p4", "nist-sp-800-53r5", (4, 4), "nist-sp-800-53r5-p4.txt"),
    Fixture("nist-p6", "nist-sp-800-53r5", (6, 6), "nist-sp-800-53r5-p6.txt"),
    Fixture("nist-p18", "nist-sp-800-53r5", (18, 18), "nist-sp-800-53r5-p18.txt"),
)


# ── the measurement ─────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Row:
    """One measurement: a fixture, a dpi, a backend, and its score."""

    fixture: str
    dpi: int
    backend: str
    elapsed_s: float
    characters: int
    score: CerScore | None = None
    failure: str | None = None

    @property
    def ok(self) -> bool:
        """Whether the backend produced text to score."""
        return self.score is not None


@dataclass
class Report:
    """The measurement report: the rows, the verdict, and the margin."""

    rows: list[Row] = field(default_factory=list)
    baseline_dpi: int = BASELINE_DPI
    margin: float = DEFAULT_MARGIN

    def to_json(self) -> dict[str, object]:
        """The report as JSON, with the verdict per (fixture, backend)."""
        return {
            "baseline_dpi": self.baseline_dpi,
            "margin": self.margin,
            "rows": [
                {
                    "fixture": row.fixture,
                    "dpi": row.dpi,
                    "backend": row.backend,
                    "elapsed_s": round(row.elapsed_s, 3),
                    "characters": row.characters,
                    "cer": None if row.score is None else round(row.score.cer, 6),
                    "deletions": None if row.score is None else row.score.deletions,
                    "insertions": None if row.score is None else row.score.insertions,
                    "substitutions": None if row.score is None else row.score.substitutions,
                    "failure": row.failure,
                }
                for row in self.rows
            ],
            "verdict": self.verdict(),
        }

    def verdict(self) -> list[dict[str, object]]:
        """The relative acceptance, per (fixture, backend) that ran both dpis."""
        verdicts: list[dict[str, object]] = []
        by_key: dict[tuple[str, str], dict[int, Row]] = {}
        for row in self.rows:
            by_key.setdefault((row.fixture, row.backend), {})[row.dpi] = row
        for (fixture, backend), rows in sorted(by_key.items()):
            baseline = rows.get(self.baseline_dpi)
            if baseline is None or baseline.score is None:
                continue
            for dpi, row in sorted(rows.items()):
                if dpi == self.baseline_dpi or row.score is None:
                    continue
                verdicts.append(
                    {
                        "fixture": fixture,
                        "backend": backend,
                        "dpi": dpi,
                        "baseline_cer": round(baseline.score.cer, 6),
                        "candidate_cer": round(row.score.cer, 6),
                        "delta": round(row.score.cer - baseline.score.cer, 6),
                        "accepted": row.score.cer <= baseline.score.cer + self.margin,
                    }
                )
        return verdicts


# ── the command ─────────────────────────────────────────────────────────────


def main(argv: Sequence[str] | None = None) -> int:
    """Run the measurement and write the report."""
    parser = argparse.ArgumentParser(description="OCR raster quality gate: CER per (fixture, dpi, backend).")
    parser.add_argument("--fixtures", nargs="+", default=[f.id for f in FIXTURES], help="fixture ids (default: all)")
    parser.add_argument("--dpis", nargs="+", type=int, default=[BASELINE_DPI], help="raster resolutions (default: the shipped one)")
    parser.add_argument("--backends", nargs="+", default=["ocr-qianfan"], help="OCR backend names")
    parser.add_argument("--baseline-dpi", type=int, default=BASELINE_DPI, help="the resolution the others are compared against")
    parser.add_argument("--margin", type=float, default=DEFAULT_MARGIN, help="the accepted CER increase over the baseline")
    parser.add_argument("--download-dir", type=Path, default=_DOWNLOAD_DIR, help="where the corpus documents live")
    parser.add_argument("--truth-dir", type=Path, default=_TRUTH_DIR, help="where the committed truths live")
    parser.add_argument("--out", type=Path, default=None, help="write the JSON report here")
    args = parser.parse_args(argv)

    known = {fixture.id: fixture for fixture in FIXTURES}
    selected = [known[name] for name in args.fixtures if name in known]
    missing = [name for name in args.fixtures if name not in known]
    if missing:
        print(f"unknown fixture(s): {', '.join(missing)}", file=sys.stderr)
        return 2

    report = Report(baseline_dpi=args.baseline_dpi, margin=args.margin)
    for fixture in selected:
        truth = resolve_truth(fixture, args.truth_dir, args.download_dir)
        document = args.download_dir / f"{fixture.document}.pdf"
        if not document.exists():
            print(f"missing document {document} - run the corpus download first", file=sys.stderr)
            return 2
        for dpi in args.dpis:
            for backend in args.backends:
                row = measure(
                    fixture,
                    dpi,
                    backend,
                    truth,
                    document,
                    baseline_dpi=args.baseline_dpi,
                    margin=args.margin,
                )
                report.rows.append(row)
                _print_row(row)

    payload = report.to_json()
    print(json.dumps(payload["verdict"], indent=2))
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return 0


def resolve_truth(fixture: Fixture, truth_dir: Path = _TRUTH_DIR, download_dir: Path = _DOWNLOAD_DIR) -> str:
    """The fixture's truth text, from the committed file or the local one.

    A local truth file is checked against the committed SHA-256 pin when
    one exists: the text stays out of the repository, but a truth that
    drifted cannot pass silently.
    """
    committed = truth_dir / fixture.truth
    if committed.exists():
        return committed.read_text(encoding="utf-8")
    local = download_dir / fixture.truth
    if not local.exists():
        msg = f"no truth for fixture {fixture.id!r}: neither {committed} nor {local} exists"
        raise FileNotFoundError(msg)
    pin = truth_dir / f"{fixture.truth}.sha256"
    if pin.exists():
        expected = pin.read_text(encoding="utf-8").split()[0]
        actual = _truth_digest(local)
        if actual != expected:
            msg = f"the truth for fixture {fixture.id!r} does not match its committed pin: {actual} != {expected}"
            raise ValueError(msg)
    return local.read_text(encoding="utf-8")


def _truth_digest(path: Path) -> str:
    """The SHA-256 of a truth file's TEXT — its line endings normalized.

    The pin is a statement about the CONTENT of the truth, not about the
    bytes the platform happened to write: a truth kept local on Windows
    carries CRLF, while the committed pin was computed from LF. The scorer
    compares line-wise and never sees the difference, so the digest must not
    refuse a truth for it — a gate that failed every Windows operator's
    local truth would be a gate nobody could run there.
    """
    return hashlib.sha256(path.read_text(encoding="utf-8").encode("utf-8")).hexdigest()


def measure(
    fixture: Fixture,
    dpi: int,
    backend: str,
    truth: str,
    document_path: Path,
    *,
    registry: BackendRegistry | None = None,
    baseline_dpi: int = BASELINE_DPI,
    margin: float = DEFAULT_MARGIN,
) -> Row:
    """Run one backend on one fixture at one dpi and score the output.

    The raster resolution is set by patching the OCR family's own module
    constant for the duration of the call: the resolution is a shipped
    contract, and a measurement must be able to try another one.

    The registry is a parameter so a caller (a test) can measure against its
    own set of backends without touching the process-wide one.
    """
    if registry is None:
        registry = default_registry

    started = monotonic()
    source_bytes = document_path.read_bytes()
    original_dpi = ocr_common.RASTER_DPI
    ocr_common.RASTER_DPI = dpi
    try:
        backend_instance = registry.create(backend, BackendConfig(name=backend))
        result = backend_instance.convert(
            ConversionRequest(
                source=SourceDocument(uri=document_path.resolve().as_uri(), content=source_bytes),
                page_range=PageRange(start=fixture.pages[0], end=fixture.pages[1]),
            )
        )
    except Exception as exc:  # a backend that cannot run here is a row, not a crash
        return Row(
            fixture=fixture.id,
            dpi=dpi,
            backend=backend,
            elapsed_s=monotonic() - started,
            characters=0,
            failure=f"{type(exc).__name__}: {exc}",
        )
    finally:
        ocr_common.RASTER_DPI = original_dpi
    elapsed = monotonic() - started
    if result.failures:
        detail = "; ".join(f"{failure.code.value}: {failure.detail}" for failure in result.failures)
        return Row(
            fixture=fixture.id,
            dpi=dpi,
            backend=backend,
            elapsed_s=elapsed,
            characters=0,
            failure=detail,
        )
    text = "".join(block.content for page in result.pages for block in page.blocks)
    return Row(
        fixture=fixture.id,
        dpi=dpi,
        backend=backend,
        elapsed_s=elapsed,
        characters=len(text),
        score=score(truth, text),
    )


def _print_row(row: Row) -> None:
    """One line per measurement."""
    if row.score is None:
        print(f"{row.fixture:12} {row.dpi:>4} dpi  {row.backend:14} FAILED  {row.failure}")
        return
    print(
        f"{row.fixture:12} {row.dpi:>4} dpi  {row.backend:14} "
        f"CER {row.score.cer:.4f}  -{row.score.deletions} +{row.score.insertions} ~{row.score.substitutions}  "
        f"{row.elapsed_s:.1f}s  {row.characters} chars"
    )


if __name__ == "__main__":
    raise SystemExit(main())
