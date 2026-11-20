"""Contract tests for the rule 9 publish guard (`scripts/rule9_guard.py`).

The guard is the only thing standing between a comment that names an external
project and a public archive that carries it. Two properties matter, and they
pull in opposite directions: the guard must **catch** a name (a guard that
never fires is worse than none, because it is trusted), and it must **not**
fire on the generic wording the rewrite produced (a guard that fires on
"the predecessor project" blocks every publish and gets switched off).

Both are pinned here, so neither can rot.

The tests never write a forbidden name down
--------------------------------------------
This file ships in the sdist, and so does the guard it tests. A test that
spelled the names out would put them back on the very surface the guard
protects - so the names are never written here. The behaviour is pinned
against a *synthetic* name and a deny-list built from it, and the real
deny-list is pinned structurally (digests, labels, no plaintext). The
shipped surface is pinned by the test at the bottom, which fails if ANY
shipped file carries a name.
"""

from __future__ import annotations

import hashlib
import importlib.util
import shutil
from pathlib import Path
from types import ModuleType

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _ROOT / "scripts" / "rule9_guard.py"
_DENYLIST = _ROOT / "scripts" / "rule9_denylist.sha256"

# A synthetic name and the deny-list built from it. Nothing here is a real
# project; the point is the mechanism, not the word.
_SYNTHETIC = "consumername"
_SYNTHETIC_LABEL = "synthetic-project"
_OTHER_SYNTHETIC = "predecessorname"


def test_the_denylist_ships_digests_and_never_the_names() -> None:
    """The repo is public, so a plaintext list would publish what it forbids."""
    text = _DENYLIST.read_text(encoding="utf-8")
    entries = 0
    for line in text.splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        digest, label = entry.split()
        assert len(digest) == 64
        assert all(char in "0123456789abcdef" for char in digest)
        assert label.replace("-", "").isalpha()
        entries += 1
    assert entries >= 2, "rule 9 covers a consumer project and a predecessor project"


def test_the_denylist_has_no_duplicate_digests() -> None:
    """Two labels for one name would report the same finding twice."""
    denylist = _denylist()
    assert len(set(denylist.values())) == len(denylist)


def test_a_name_in_any_inflection_is_caught() -> None:
    """The rewrite had to handle every shape the names appear in."""
    module = _module()
    denylist = _synthetic_denylist(_SYNTHETIC, _OTHER_SYNTHETIC)
    for text in (
        _SYNTHETIC,
        _SYNTHETIC.capitalize(),
        _SYNTHETIC.upper(),
        f"{_SYNTHETIC}-1",
        f"{_SYNTHETIC}'s",
        f"{_SYNTHETIC}-shaped",
        f"src/{_SYNTHETIC}/core/",
        _OTHER_SYNTHETIC,
        f"{_OTHER_SYNTHETIC}-1",
        f"test_convert_uses_the_{_OTHER_SYNTHETIC}_call_shape",
        f"a comment mentioning {_OTHER_SYNTHETIC} in passing",
    ):
        assert module._match(text, denylist), f"{text!r} was not caught"


def test_the_generic_wording_the_rewrite_produced_is_not_caught() -> None:
    """The replacement text must not block the publish it enables."""
    module = _module()
    denylist = _synthetic_denylist(_SYNTHETIC, _OTHER_SYNTHETIC)
    for text in (
        "the consumer",
        "the predecessor project",
        "the predecessor's library",
        "the consumer's ingest",
        "PREDECESSOR BEHAVIOUR CONTRACT",
        "consumer-style aliases",
    ):
        assert not module._match(text, denylist), f"{text!r} was wrongly flagged"


def test_a_name_embedded_in_a_longer_word_is_not_a_match() -> None:
    """The scan is by whole word: a fragment would flag unrelated text."""
    module = _module()
    denylist = _synthetic_denylist(_SYNTHETIC, _OTHER_SYNTHETIC)
    for text in (f"{_SYNTHETIC}ish", f"{_OTHER_SYNTHETIC}ville", "snotherville"):
        assert not module._match(text, denylist), f"{text!r} was wrongly flagged"


def test_the_generic_wording_is_not_caught_by_the_shipped_denylist_either() -> None:
    """The shipped deny-list must not deny the wording the rewrite produced."""
    module = _module()
    denylist = _denylist()
    for text in ("the consumer", "the predecessor project", "the predecessor's library"):
        assert not module._match(text, denylist), f"{text!r} was wrongly flagged"


def test_a_missing_denylist_fails_closed_rather_than_allowing_everything() -> None:
    """A guard with no deny-list must not certify a publish."""
    module = _module()
    with pytest.raises(module.GuardError):
        module.load_denylist(_ROOT / "scripts" / "no-such-denylist.sha256")


def test_an_empty_denylist_fails_closed(tmp_path: Path) -> None:
    """An empty list denies nothing, which is the opposite of a guard."""
    module = _module()
    empty = tmp_path / "empty.sha256"
    empty.write_text("# comments only\n", encoding="utf-8")
    with pytest.raises(module.GuardError):
        module.load_denylist(empty)


def test_the_source_scan_locates_a_line_without_printing_the_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The report names a file and a line, never the word it forbids."""
    module = _module()
    denylist = _synthetic_denylist(_SYNTHETIC)
    offender = tmp_path / "notes.md"
    offender.write_text(f"a line\nanother line about {_SYNTHETIC}\n", encoding="utf-8")

    def one_file(root: Path) -> list[str]:
        return ["notes.md"]

    monkeypatch.setattr(module, "tracked_files", one_file)
    findings = module.scan_sources(tmp_path, denylist)
    assert len(findings) == 1
    assert findings[0].where == "notes.md:2"
    assert findings[0].label == "synthetic-0"
    assert _SYNTHETIC not in str(findings[0])


def _synthetic_denylist(*names: str) -> dict[str, str]:
    """A deny-list built from names the test invents."""
    return {f"synthetic-{index}": hashlib.sha256(name.encode()).hexdigest() for index, name in enumerate(names)}


def test_no_shipped_file_carries_a_name() -> None:
    """The shipped surface must not carry a name at all.

    pc-8g5 recorded a residue budget for four files; pc-agt rewrote them and
    closed the budget. The assertion is absolute now - not "no new file" but
    "no file" - because a name in the sdist is a name on a published
    surface, and the guard's own source and this test file ship too.
    """
    if shutil.which("git") is None:
        pytest.skip("git is needed to list the shipped files")
    module = _module()
    findings = module.scan_sources(_ROOT, _denylist())
    where = sorted(finding.where for finding in findings)
    assert not where, f"rule 9 leak at {where}"


def test_publishing_gates_on_both_published_surfaces(monkeypatch: pytest.MonkeyPatch) -> None:
    """One push ships the board AND the sources, so the gate must cover both.

    The sources scope used to be a report only, because it carried a known
    residue. With the residue closed it gates the publish like the board
    does - otherwise a name in a shipped file would reach the archive while
    the guard reported a clean scan.
    """
    module = _module()
    scanned: list[str] = []
    pushed: list[list[str]] = []

    def fake_current(root: Path, denylist: dict[str, str]) -> list[object]:
        scanned.append("board")
        return []

    def fake_history(board: Path, denylist: dict[str, str]) -> list[object]:
        return []

    def fake_sources(root: Path, denylist: dict[str, str]) -> list[object]:
        scanned.append("sources")
        return []

    def fake_push(args: list[str], cwd: Path, timeout: int, env: dict[str, str]) -> str:
        pushed.append(args)
        return ""

    monkeypatch.setattr(module, "scan_current", fake_current)
    monkeypatch.setattr(module, "scan_history", fake_history)
    monkeypatch.setattr(module, "scan_sources", fake_sources)
    monkeypatch.setattr(module, "_run_with_env", fake_push)
    assert module.main(["--publish"]) == 0
    assert scanned == ["board", "sources"]
    assert pushed == [["bd", "dolt", "push"]]


def test_a_source_finding_blocks_the_publish(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gate refuses, so the name cannot ride out on the next push."""
    module = _module()
    pushed: list[list[str]] = []

    def fake_current(root: Path, denylist: dict[str, str]) -> list[object]:
        return []

    def fake_history(board: Path, denylist: dict[str, str]) -> list[object]:
        return []

    def fake_sources(root: Path, denylist: dict[str, str]) -> list[object]:
        return [module.Finding(label="synthetic-0", where="notes.md:2", digest="0" * 64)]

    def fake_push(args: list[str], cwd: Path, timeout: int, env: dict[str, str]) -> str:
        pushed.append(args)
        return ""

    monkeypatch.setattr(module, "scan_current", fake_current)
    monkeypatch.setattr(module, "scan_history", fake_history)
    monkeypatch.setattr(module, "scan_sources", fake_sources)
    monkeypatch.setattr(module, "_run_with_env", fake_push)
    assert module.main(["--publish"]) == 1
    assert pushed == []


def _denylist() -> dict[str, str]:
    return _module().load_denylist(_DENYLIST)


def _module() -> ModuleType:
    """Load the guard by path: `scripts/` is not an importable package."""
    spec = importlib.util.spec_from_file_location("_rule9_guard", _SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
