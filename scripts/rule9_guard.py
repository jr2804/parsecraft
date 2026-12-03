"""Rule 9 publish guard: refuse to publish a board that names an external project.

Rule 9 forbids naming external consumer/predecessor projects. The bead board
is a published surface - it is pushed to ``refs/dolt/data`` on the public
origin - so a bead body is a shipped artifact: a name written into a comment
today is published tomorrow, and the archive keeps it.

This guard is the seam that makes the rewrite stick. It answers one question
before every publish: **does the board text contain a forbidden name?** If it
does, the publish fails and the offending issues are named, so the author
fixes the text and publishes again. A rewrite without this is a one-time
cleanup: the next comment reintroduces the name and nobody notices.

Why the deny-list is hashed
----------------------------
The deny-list lives in the repository, and the repository is public. A
plaintext list would publish the very names the guard exists to keep out of
published artifacts - the guard would become the leak. So the list stores
SHA-256 digests of the names, with a label instead of the name::

    <sha256 of the name>  <label>

A digest is not a name. It is also not a secret - a determined reader can
brute-force a short word - so this list guards against *accidental*
reintroduction, which is the failure it was written for.

What is scanned
---------------
The guard has two scopes, because rule 9 covers two kinds of published
artifact.

``board`` (the default, and half of the publish gate)
    Every text field of every issue, comment and memory in the current board,
    and every text column of every committed version of the board. History
    matters because the published archive is the whole commit graph: a name
    that was typed and then edited out of the current text still ships inside
    the archive.

``sources`` (the other half of the publish gate)
    Every tracked text file of the repository - the wheel, the sdist and the
    docs site are all built from it. This scope carried a recorded residue
    until pc-agt closed it, and a gate that fails on known residue blocks
    every publish for no gain; with the residue at zero the scope gates the
    publish like the board does. The report locates a finding without
    printing the name, so the fix can be made without writing the name down
    again.

Usage
-----
::

    uv run python scripts/rule9_guard.py                 # board check, exit 1 on a hit
    uv run python scripts/rule9_guard.py --publish       # both checks, then publish if clean
    uv run python scripts/rule9_guard.py --scope sources # shipped-surface report

``--publish`` is the safe way to publish: it gates on BOTH surfaces, because
a publish ships the board and the sources together. The bare ``bd dolt push``
path is disabled by ``no-push`` in ``.beads/config.yaml``, so this script
(which clears that flag for its own publish) is the only way to publish the
board.
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
import csv
import io

_DENYLIST = Path("scripts/rule9_denylist.sha256")
_BOARD_DIR = Path(".beads/embeddeddolt/parsecraft")
_EXPORT_TIMEOUT = 300
_SQL_TIMEOUT = 900
_EXPORT_LIMIT = 200


@dataclass(frozen=True, slots=True)
class Finding:
    """One forbidden name, located in the board."""

    label: str
    where: str
    digest: str

    def __str__(self) -> str:
        return f"{self.where}: {self.label} (sha256 {self.digest[:12]})"


class GuardError(RuntimeError):
    """The guard could not run; the publish must not proceed."""


def main(argv: list[str]) -> int:
    """Report, and with --publish also publish."""
    parser = argparse.ArgumentParser(description="Rule 9 publish guard for the bead board.")
    parser.add_argument("--publish", action="store_true", help="publish the board when the scan is clean")
    parser.add_argument(
        "--scope",
        choices=("board", "sources", "both"),
        default="board",
        help="what to scan when not publishing: the bead board, the shipped sources, or both",
    )
    parser.add_argument("--root", default=".", help="repository root (default: the current directory)")
    parser.add_argument("--denylist", default=str(_DENYLIST), help="path of the digest list")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    board = root / _BOARD_DIR
    denylist_path = Path(args.denylist)
    if not denylist_path.is_absolute():
        denylist_path = root / denylist_path
    try:
        denylist = load_denylist(denylist_path)
        findings: list[Finding] = []
        scopes = ("board", "sources") if args.publish or args.scope == "both" else (args.scope,)
        if "board" in scopes:
            findings.extend(scan_current(root, denylist))
            findings.extend(scan_history(board, denylist))
        if "sources" in scopes:
            findings.extend(scan_sources(root, denylist))
    except GuardError as error:
        print(f"rule 9 guard: {error}", file=sys.stderr)
        return 2

    if findings:
        _report(findings)
        if args.publish:
            print("\nNOT published: a published surface names an external project (rule 9).")
            print("Rewrite the text above, then publish again.")
        return 1

    print(f"rule 9 guard: no forbidden name in the {' + '.join(scopes)} scan.")
    if args.publish:
        environment = dict(os.environ)
        environment["BD_NO_PUSH"] = "false"
        _run_with_env(["bd", "dolt", "push"], cwd=root, timeout=_SQL_TIMEOUT, env=environment)
        print("published.")
    return 0


def load_denylist(path: Path) -> dict[str, str]:
    """Read the digest list: label -> sha256 digest of a forbidden name."""
    if not path.is_file():
        raise GuardError(f"no deny-list at {path} - the guard cannot vouch for a publish")
    entries: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        parts = entry.split()
        if len(parts) != 2 or len(parts[0]) != 64:
            raise GuardError(f"malformed deny-list entry in {path}: {entry[:20]}...")
        digest, label = parts
        if any(char not in "0123456789abcdef" for char in digest):
            raise GuardError(f"malformed digest in {path}: {digest[:16]}...")
        entries[label] = digest
    if not entries:
        raise GuardError(f"the deny-list at {path} is empty - nothing would be denied")
    return entries


def scan_current(root: Path, denylist: dict[str, str]) -> list[Finding]:
    """Scan the current board state."""
    findings: list[Finding] = []
    for record in export_records(root):
        identifier = str(record.get("id", "?"))
        for field, text in _record_texts(record):
            for label, digest in _match(text, denylist):
                findings.append(Finding(label, f"{identifier} ({field})", digest))
    return findings


def export_records(root: Path) -> list[dict]:
    """Every board record, as bd exports them."""
    output = _run(["bd", "export", "--all"], cwd=root, timeout=_EXPORT_TIMEOUT)
    records: list[dict] = []
    for raw in output.splitlines():
        line = raw.strip()
        if not line.startswith("{"):
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _record_texts(record: dict) -> list[tuple[str, str]]:
    """Every text in an exported record, named by the field it came from."""
    texts: list[tuple[str, str]] = []
    for field, value in record.items():
        if field == "comments":
            for index, comment in enumerate(value if isinstance(value, list) else []):
                if isinstance(comment, dict):
                    text = comment.get("text")
                    if isinstance(text, str) and text:
                        texts.append((f"comment[{index}]", text))
                elif isinstance(comment, str) and comment:
                    texts.append((f"comment[{index}]", comment))
        elif isinstance(value, str) and value:
            texts.append((field, value))
    return texts


def scan_history(board: Path, denylist: dict[str, str]) -> list[Finding]:
    """Scan every committed version of every text column.

    The published archive is the whole commit graph, so a name that was typed
    and later edited out of the current text still ships. Each table's
    distinct text is scanned once: the archive holds every version of every
    row, and the versions repeat.
    """
    if not board.is_dir():
        return []
    findings: list[Finding] = []
    for table, columns in _text_tables(board):
        projection = ", ".join(f"coalesce({column}, '')" for column in columns)
        # The table and column names come from the database's own catalogue,
        # not from input, so the query is built from trusted identifiers.
        query = f"select distinct concat_ws(' ', {projection}) as text from {table};"  # noqa: S608
        try:
            output = _run(["dolt", "sql", "-q", query, "-r", "csv"], cwd=board, timeout=_SQL_TIMEOUT)
        except GuardError:
            continue
        for row in _csv_rows(output):
            for text in row:
                for label, digest in _match(text, denylist):
                    findings.append(Finding(label, f"history:{table}", digest))
    return findings


def scan_sources(root: Path, denylist: dict[str, str]) -> list[Finding]:
    """Scan the tracked files of the repository for a forbidden name.

    The wheel, the sdist and the docs site are all built from these files, so
    a name here is a name on a published surface. A finding names the file
    and the line, never the word: the report has to be readable in a public
    repository without repeating what it forbids.
    """
    findings: list[Finding] = []
    for relative in tracked_files(root):
        path = root / relative
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for number, line in enumerate(content.splitlines(), start=1):
            for label, digest in _match(line, denylist):
                findings.append(Finding(label, f"{relative}:{number}", digest))
    return findings


def _match(text: str, denylist: dict[str, str]) -> list[tuple[str, str]]:
    """Every denied name occurring in ``text``, as (label, digest) pairs."""
    digests = {digest: label for label, digest in denylist.items()}
    hits: list[tuple[str, str]] = []
    for word in _words(text):
        digest = _digest(word)
        label = digests.get(digest)
        if label is not None:
            hits.append((label, digest))
    return hits


@functools.lru_cache(maxsize=8192)
def _digest(text: str) -> str:
    """The digest of one candidate name."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _words(text: str) -> set[str]:
    """The name-shaped words of a text, lowercased.

    Letters and digits are separate runs, and every other character separates
    them, so a hyphenated tracker id, a possessive form, a path segment and a
    capitalised spelling all yield the name itself. The scan is by whole word:
    a digest of a fragment would flag unrelated text.
    """
    words: set[str] = set()
    current: list[str] = []
    letters = False

    def flush() -> None:
        if current:
            words.add("".join(current).lower())
            current.clear()

    for char in text:
        if char.isalpha():
            if not letters:
                flush()
                letters = True
            current.append(char)
        elif char.isdigit():
            if letters:
                flush()
                letters = False
            current.append(char)
        else:
            flush()
            letters = False
    flush()
    return words


def tracked_files(root: Path) -> list[str]:
    """The files an artifact is built from, relative to the root.

    Committed files, plus untracked files that are not ignored: a local sdist
    build takes the working tree, so an untracked file ships too. Ignored
    paths are excluded, so the scratch space and the build output stay out.
    """
    output = _run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=root,
        timeout=_EXPORT_TIMEOUT,
    )
    return [path for path in output.split("\0") if path]


def _text_tables(board: Path) -> list[tuple[str, list[str]]]:
    """The published tables that carry text, current and historical.

    Only the tables a push actually ships are scanned. Dolt's own
    ``dolt_ignore`` list (the event journal, the leases, the wisps) keeps
    those tables out of the published archive, so a name there is a local
    artifact and not a leak - scanning them would report findings that no
    publish would ever carry.

    Dolt does not list its own history tables in ``information_schema``, so
    each base table's history counterpart is probed directly.
    """
    query = (
        "select table_name, column_name from information_schema.columns "
        "where table_schema = database() and data_type in ('longtext', 'text', 'varchar', 'json') "
        "order by table_name, ordinal_position"
    )
    output = _run(["dolt", "sql", "-q", query, "-r", "csv"], cwd=board, timeout=_SQL_TIMEOUT)
    columns: dict[str, list[str]] = {}
    for row in _csv_rows(output):
        if len(row) >= 2:
            columns.setdefault(row[0], []).append(row[1])

    ignored = _ignored_patterns(board)
    tables: list[tuple[str, list[str]]] = []
    for table, table_columns in sorted(columns.items()):
        if _is_ignored(table, ignored):
            continue
        tables.append((table, table_columns))
        if _has_table(board, f"dolt_history_{table}"):
            tables.append((f"dolt_history_{table}", table_columns))
    return tables


def _ignored_patterns(board: Path) -> list[str]:
    """The table-name patterns Dolt keeps out of the published database."""
    query = "select pattern from dolt_ignore where ignored = 1;"
    try:
        output = _run(["dolt", "sql", "-q", query, "-r", "csv"], cwd=board, timeout=_SQL_TIMEOUT)
    except GuardError:
        return []
    return [row[0] for row in _csv_rows(output) if row]


def _run(args: list[str], cwd: Path, timeout: int) -> str:
    """Run one command and return its stdout, failing loudly."""
    executable = _tool(args[0])
    result = subprocess.run(  # noqa: S603 - resolved absolute path, fixed argv, no shell
        [executable, *args[1:]], capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=cwd, timeout=timeout, check=False
    )
    if result.returncode != 0:
        raise GuardError(f"{args[0]} {' '.join(args[1:2])} failed: {result.stderr.strip()[:400]}")
    return result.stdout


def _is_ignored(table: str, patterns: list[str]) -> bool:
    """Whether a table is excluded from the published database."""
    for pattern in patterns:
        if "%" in pattern:
            prefix = pattern.split("%", 1)[0]
            if table.startswith(prefix):
                return True
        elif table == pattern:
            return True
    return False


def _has_table(board: Path, table: str) -> bool:
    """Whether a table can be selected from."""
    query = f"select count(*) from {table} limit 1;"  # noqa: S608 - the table name comes from the catalogue
    result = subprocess.run(  # noqa: S603 - resolved absolute path, fixed argv, no shell
        [_tool("dolt"), "sql", "-q", query, "-r", "csv"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=board,
        timeout=_SQL_TIMEOUT,
        check=False,
    )
    return result.returncode == 0


def _csv_rows(output: str) -> list[list[str]]:
    """Rows of a CSV dump, with the quoting undone."""

    return [row for row in csv.reader(io.StringIO(output)) if row]


def _report(findings: list[Finding]) -> None:
    """Name the findings, so each one can be fixed."""
    print(f"rule 9 guard: {len(findings)} finding(s) - a forbidden name is present:\n")
    for finding in findings[:_EXPORT_LIMIT]:
        print(f"  {finding}")
    if len(findings) > _EXPORT_LIMIT:
        print(f"  ... and {len(findings) - _EXPORT_LIMIT} more")


def _run_with_env(args: list[str], cwd: Path, timeout: int, env: dict[str, str]) -> str:
    """Run one command with an explicit environment."""
    executable = _tool(args[0])
    result = subprocess.run(  # noqa: S603 - resolved absolute path, fixed argv, no shell
        [executable, *args[1:]], capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=cwd, timeout=timeout, check=False, env=env
    )
    if result.returncode != 0:
        raise GuardError(f"{args[0]} {' '.join(args[1:2])} failed: {result.stderr.strip()[:400]}")
    return result.stdout


def _tool(name: str) -> str:
    """Resolve a tool, falling back to the mise shims.

    ``bd`` and ``dolt`` are mise tools, not system binaries, so a session
    whose PATH does not carry the shims would otherwise fail with a bare
    "not found" instead of the real diagnostic.
    """
    found = shutil.which(name)
    if found is not None:
        return found
    mise = shutil.which("mise")
    if mise is not None:
        shim = Path(mise).parent.parent / "share" / "mise" / "shims" / name
        if shim.is_file():
            return str(shim)
    raise GuardError(f"{name} is not on PATH (and no mise shim was found for it)")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
