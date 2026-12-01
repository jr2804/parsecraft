"""The OCR raster quality gate (`scripts/ocr_cer.py`): the contract, pinned.

Two things are pinned here, and both are contracts rather than behaviour:

- **The normalization list is closed.** Widening it changes what the gate
  measures, so the list is asserted exactly: a step added to the script
  fails a test whose NAME says the list is closed, and the diff has to
  justify it.
- **The normalizer behaves on adversarial input.** The inputs are the
  hazards measured on the real fixtures - end-of-line hyphenation, a
  ligature, the replacement character, a private-use codepoint, a
  non-breaking space, a multi-space run - because a normalizer that
  handles only clean text is a normalizer that has never been tested.

The scorer is pinned the same way: the CER is the edit distance over the
truth's length, and deletions and insertions are reported separately,
because a character-count delta cannot tell lost text from added noise.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import ModuleType

import pytest

from parsecraft.backends.ocr import _common as ocr_common
from parsecraft.backends.protocol import (
    AnalysisResult,
    BackendCapabilities,
    BackendConfig,
    BackendDescriptor,
    BackendRef,
    BackendResult,
    ConversionRequest,
    SourceDocument,
)
from parsecraft.backends.registry import BackendRegistry
from parsecraft.ir.models import ChunkKind, PageResult, StructuredChunk
from tests.fixtures.scripts import load_script

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "ocr_cer.py"


# ── the closed list ─────────────────────────────────────────────────────────


def test_the_normalization_list_is_closed() -> None:
    """Widening the list changes what the gate measures: it must be justified.

    The four steps are the comparison contract of pc-tv1. A fifth step
    fails THIS test, whose name says the list is closed.
    """
    module = _module()
    assert tuple(name for name, _step in module.NORMALIZATION_STEPS) == (
        "nfkc",
        "dehyphenate",
        "drop-soft-characters",
        "collapse-whitespace",
    )


# ── the normalizer, on the hazards the fixtures actually carry ──────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # A letter-hyphen-newline-letter joins into one word.
        ("exam-\nple", "example"),
        ("exam-\r\nple", "example"),
        # A digit is not a letter: "3-4" is a range, not a broken word.
        ("page 3-\n4", "page 3- 4"),
        # NFKC is the ligature answer: no per-symbol allowlist.
        ("ﬁle", "file"),
        # A non-breaking space becomes an ordinary space under NFKC.
        ("a b", "a b"),
        # U+FFFD and the Private Use Area are deleted from BOTH sides.
        ("a�b", "ab"),
        ("ab", "ab"),
        # Whitespace runs collapse to one space, and the ends are stripped.
        ("a   b", "a b"),
        ("  a b  ", "a b"),
        ("a\n\nb", "a b"),
    ],
)
def test_the_normalizer_handles_the_measured_hazards(raw: str, expected: str) -> None:
    """Each hazard is normalized the same way on both sides of the comparison."""
    module = _module()
    assert module.normalize(raw) == expected


def test_both_sides_are_normalized_identically() -> None:
    """The same text, differently laid out, normalizes to the same string.

    This is what makes the comparison safe against the extractors' line
    structure: the truth and the OCR output may disagree about where the
    lines break, and must not disagree about the words.
    """
    module = _module()
    truth = "The quick brown fox\njumps over the lazy dog."
    candidate = "The quick brown fox jumps over the lazy dog."
    assert module.normalize(truth) == module.normalize(candidate)


# ── the score ───────────────────────────────────────────────────────────────


def test_an_identical_candidate_scores_zero() -> None:
    module = _module()
    result = module.score("hello world", "hello world")
    assert result.cer == 0.0
    assert result.distance == 0
    assert result.deletions == 0
    assert result.insertions == 0


def test_a_missing_character_is_a_deletion_not_an_insertion() -> None:
    """Lost text and added noise are different failures, and the split says which."""
    module = _module()
    result = module.score("hello world", "hello wrld")
    assert result.distance == 1
    assert result.deletions == 1
    assert result.insertions == 0
    assert result.substitutions == 0
    assert result.cer == pytest.approx(1 / 11)


def test_an_added_character_is_an_insertion() -> None:
    module = _module()
    result = module.score("hello world", "hello worldx")
    assert result.distance == 1
    assert result.deletions == 0
    assert result.insertions == 1
    assert result.substitutions == 0


def test_a_swapped_pair_is_two_substitutions_not_an_insertion() -> None:
    """The minimal script is what the score reports, not a convenient one."""
    module = _module()
    result = module.score("the cat sat", "the sat cat")
    assert result.distance == 2
    assert result.deletions == 0
    assert result.insertions == 0
    assert result.substitutions == 2


def test_a_replaced_character_is_a_substitution() -> None:
    module = _module()
    result = module.score("hello world", "hello worle")
    assert result.distance == 1
    assert result.deletions == 0
    assert result.insertions == 0
    assert result.substitutions == 1


def test_the_cer_is_the_distance_over_the_truth_length() -> None:
    module = _module()
    result = module.score("abcdefghij", "abc")
    assert result.distance == 7
    assert result.cer == pytest.approx(0.7)


def test_an_empty_truth_scores_without_dividing_by_zero() -> None:
    module = _module()
    result = module.score("", "abc")
    assert result.distance == 3
    assert result.insertions == 3
    assert result.cer == 0.0


def test_an_empty_candidate_scores_the_whole_truth_as_deleted() -> None:
    module = _module()
    result = module.score("abc", "")
    assert result.distance == 3
    assert result.deletions == 3
    assert result.cer == pytest.approx(1.0)


def test_a_candidate_within_the_margin_is_accepted() -> None:
    module = _module()
    report = module.Report(rows=[_row(module, 300, 0.10), _row(module, 150, 0.11)], margin=0.02)
    verdict = report.verdict()
    assert len(verdict) == 1
    assert verdict[0]["accepted"] is True
    assert verdict[0]["delta"] == pytest.approx(0.01)


def test_a_candidate_beyond_the_margin_is_rejected() -> None:
    module = _module()
    report = module.Report(rows=[_row(module, 300, 0.10), _row(module, 150, 0.20)], margin=0.02)
    verdict = report.verdict()
    assert verdict[0]["accepted"] is False


def test_a_backend_that_ran_one_dpi_only_is_not_verdicted() -> None:
    """The rule is relative: a single dpi has nothing to be compared against."""
    module = _module()
    report = module.Report(rows=[_row(module, 300, 0.10)], margin=0.02)
    assert report.verdict() == []


def test_a_failed_backend_is_not_verdicted() -> None:
    module = _module()
    failed = module.Row(fixture="f", dpi=150, backend="b", elapsed_s=1.0, characters=0, failure="OutOfMemoryError")
    report = module.Report(rows=[_row(module, 300, 0.10), failed], margin=0.02)
    assert report.verdict() == []


# ── the relative acceptance rule ────────────────────────────────────────────


def _row(module: ModuleType, dpi: int, cer: float) -> object:
    """A scored row, for the verdict."""
    return module.Row(
        fixture="f",
        dpi=dpi,
        backend="b",
        elapsed_s=1.0,
        characters=100,
        score=module.CerScore(
            distance=int(cer * 100),
            deletions=0,
            insertions=0,
            substitutions=0,
            truth_length=100,
        ),
    )


# ── the truth ───────────────────────────────────────────────────────────────


def test_a_committed_truth_is_read_from_the_truth_directory(tmp_path: Path) -> None:
    module = _module()
    fixture = module.Fixture("f", "doc", (1, 1), "f.txt")
    (tmp_path / "f.txt").write_text("the truth\n", encoding="utf-8")
    assert module.resolve_truth(fixture, tmp_path, tmp_path / "downloads") == "the truth\n"


def test_a_local_truth_is_read_when_the_committed_one_is_absent(tmp_path: Path) -> None:
    """A fixture whose licence forbids redistribution keeps its truth local."""
    module = _module()
    fixture = module.Fixture("f", "doc", (1, 1), "f.txt")
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    (downloads / "f.txt").write_text("the truth\n", encoding="utf-8")
    assert module.resolve_truth(fixture, tmp_path, downloads) == "the truth\n"


def test_a_local_truth_must_match_its_committed_pin(tmp_path: Path) -> None:
    """The text stays out of the repository, but a truth that drifted cannot pass."""
    module = _module()

    fixture = module.Fixture("f", "doc", (1, 1), "f.txt")
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    (downloads / "f.txt").write_text("the truth\n", encoding="utf-8")
    digest = hashlib.sha256(b"the truth\n").hexdigest()
    (tmp_path / "f.txt.sha256").write_text(f"{digest}  f.txt\n", encoding="utf-8")

    assert module.resolve_truth(fixture, tmp_path, downloads) == "the truth\n"

    (downloads / "f.txt").write_text("a different truth\n", encoding="utf-8")
    with pytest.raises(ValueError, match="does not match its committed pin"):
        module.resolve_truth(fixture, tmp_path, downloads)


def test_a_local_truth_matches_its_pin_across_line_endings(tmp_path: Path) -> None:
    """A truth written with CRLF matches a pin computed from LF.

    The pin is a statement about the truth's CONTENT, and the scorer compares
    line-wise — it never sees the platform's line endings. A gate that
    refused a CRLF truth would refuse every Windows operator's local truth
    for a difference the measurement does not contain.
    """
    module = _module()

    fixture = module.Fixture("f", "doc", (1, 1), "f.txt")
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    (downloads / "f.txt").write_bytes(b"the truth\r\n")
    digest = hashlib.sha256(b"the truth\n").hexdigest()
    (tmp_path / "f.txt.sha256").write_text(f"{digest}  f.txt\n", encoding="utf-8")

    assert module.resolve_truth(fixture, tmp_path, downloads) == "the truth\n"


def test_a_missing_truth_is_an_error(tmp_path: Path) -> None:
    module = _module()
    fixture = module.Fixture("f", "doc", (1, 1), "f.txt")
    with pytest.raises(FileNotFoundError):
        module.resolve_truth(fixture, tmp_path, tmp_path / "downloads")


# ── the fixtures the gate ships ─────────────────────────────────────────────


def test_every_shipped_fixture_has_a_truth_file() -> None:
    """A fixture whose truth was never authored cannot be measured."""
    module = _module()
    truth_dir = _ROOT / "tests" / "fixtures" / "truth"
    for fixture in module.FIXTURES:
        committed = truth_dir / fixture.truth
        local = _ROOT / "tests" / "downloads" / fixture.truth
        assert committed.exists() or local.exists(), f"no truth for fixture {fixture.id!r}"


def test_the_fixtures_are_dense_prose_pages() -> None:
    """A page of tables would add reading-order noise a character comparison cannot see."""
    module = _module()
    for fixture in module.FIXTURES:
        assert fixture.pages[0] == fixture.pages[1], "a fixture spans one page"
        assert fixture.pages[0] > 1, "the cover page carries no prose"


# ── the measurement itself ──────────────────────────────────────────────────


def test_a_measurement_scores_the_backend_output(tmp_path: Path) -> None:
    """The plumbing: the fixture's pages, the dpi, and the score.

    A stub backend stands in for a real one, so the measurement path is
    covered without the models and the GPU the live run needs.
    """
    module = _module()

    class _Stub:
        name = "cer-stub"
        capabilities = BackendCapabilities(supported_formats=["application/pdf"])

        @staticmethod
        def analyze(source: SourceDocument) -> AnalysisResult:
            return AnalysisResult(source_hash="0" * 64, page_count=1, signals=[], diagnostics=[])

        @staticmethod
        def convert(request: ConversionRequest) -> BackendResult:
            page = PageResult(
                page_number=request.page_range.start if request.page_range else 1,
                blocks=[
                    StructuredChunk(
                        id="c1",
                        kind=ChunkKind.PARAGRAPH,
                        content="The quick brown fox.",
                        page_number=request.page_range.start if request.page_range else 1,
                        reading_order=0,
                    )
                ],
            )
            return BackendResult(backend=BackendRef(name="stub", version="0"), pages=[page], elapsed_s=0.1)

    class _StubFactory:
        descriptor = BackendDescriptor(
            name="cer-stub",
            version="0",
            capabilities=BackendCapabilities(supported_formats=["application/pdf"]),
        )

        def __call__(self, config: BackendConfig) -> _Stub:
            return _Stub()

    registry = BackendRegistry()
    registry.register("cer-stub", _StubFactory())
    fixture = module.Fixture("f", "doc", (3, 4), "f.txt")
    (tmp_path / "f.txt").write_text("The quick brown fox.\n", encoding="utf-8")
    document = tmp_path / "doc.pdf"
    document.write_bytes(b"%PDF-1.7 stub")

    row = module.measure(
        fixture,
        150,
        "cer-stub",
        module.resolve_truth(fixture, tmp_path, tmp_path),
        document,
        registry=registry,
    )

    assert row.ok
    assert row.score is not None
    assert row.score.cer == 0.0
    assert row.characters == len("The quick brown fox.")
    assert row.fixture == "f"
    assert row.dpi == 150


def test_a_measurement_restores_the_shipped_dpi(tmp_path: Path) -> None:
    """The measurement may try another resolution; the contract must survive it."""
    module = _module()

    shipped = ocr_common.RASTER_DPI
    fixture = module.Fixture("f", "doc", (1, 1), "f.txt")
    document = tmp_path / "doc.pdf"
    document.write_bytes(b"%PDF-1.7 stub")

    module.measure(fixture, 150, "no-such-backend", "", document)

    assert shipped == ocr_common.RASTER_DPI


def _module() -> ModuleType:
    """Load the script by path: `scripts/` is not an importable package."""
    return load_script("_ocr_cer", _SCRIPT)
