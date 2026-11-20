"""The docling host check: an engine that cannot be imported must not kill the process.

The crash this guards is a SIGILL — an uncatchable signal, so the guard has to
watch it from OUTSIDE (a child process) rather than catch it. The tests use a
real child that dies of a real SIGILL, because a faked status would not prove
the mechanism.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from parsecraft.backends.docling import docling as docling_module
from parsecraft.backends.docling import host as host_module
from parsecraft.backends.errors import DependencyUnavailableError, UnsupportedHostError
from parsecraft.backends.protocol import BackendConfig

_POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="SIGILL is a POSIX signal")


@pytest.fixture(autouse=True)
def _fresh_verdict() -> None:
    """Every test starts from an unprobed host."""
    host_module.reset_verdict()


@_POSIX_ONLY
def test_a_child_that_dies_of_sigill_becomes_a_typed_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The crash arrives as a typed error, not as a dead process."""
    name = _crashing_module(tmp_path)
    _install_on_path(monkeypatch, tmp_path, name)
    monkeypatch.setattr(host_module, "ENGINE_MODULE", name)

    with pytest.raises(UnsupportedHostError) as caught:
        host_module.ensure_engine_importable()

    assert "cannot run on this host" in str(caught.value)
    assert "AVX2" in str(caught.value)
    assert caught.value.module == name


@_POSIX_ONLY
def test_the_typed_error_says_the_extra_is_installed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The message must not claim the extra is missing — it IS installed."""
    name = _crashing_module(tmp_path)
    _install_on_path(monkeypatch, tmp_path, name)
    monkeypatch.setattr(host_module, "ENGINE_MODULE", name)

    with pytest.raises(UnsupportedHostError) as caught:
        host_module.ensure_engine_importable()

    message = str(caught.value)
    assert "is not installed" not in message
    assert "install the" not in message


def _crashing_module(directory: Path) -> str:
    """Write a module that dies of SIGILL on import; return its name."""
    (directory / "crashy_engine.py").write_text(
        "import os\nimport signal\n\nos.kill(os.getpid(), signal.SIGILL)\n",
        encoding="utf-8",
    )
    return "crashy_engine"


def _install_on_path(monkeypatch: pytest.MonkeyPatch, directory: Path, name: str) -> None:
    """Make ``name`` importable in this process AND in a child of it."""
    monkeypatch.syspath_prepend(str(directory))
    monkeypatch.setenv("PYTHONPATH", str(directory))


def test_a_child_that_survives_leaves_the_host_supported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_module, "ENGINE_MODULE", "json")

    host_module.ensure_engine_importable()  # no raise


def test_an_engine_that_is_not_installed_is_never_probed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The parent's own import reports a missing extra better than a child would."""
    monkeypatch.setattr(host_module, "ENGINE_MODULE", "parsecraft_no_such_engine")

    def _no_child(*args: object, **kwargs: object) -> None:
        msg = "the probe must not run for an engine that is not installed"
        raise AssertionError(msg)

    monkeypatch.setattr(host_module.subprocess, "run", _no_child)

    host_module.ensure_engine_importable()  # no raise


def test_a_probe_that_cannot_run_is_not_a_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    """A probe with no answer lets the real import speak; it never forbids."""
    monkeypatch.setattr(host_module, "ENGINE_MODULE", "json")

    def _no_spawn(*args: object, **kwargs: object) -> None:
        raise OSError("no interpreter here")

    monkeypatch.setattr(host_module.subprocess, "run", _no_spawn)

    host_module.ensure_engine_importable()  # no raise


def test_a_probe_that_times_out_is_not_a_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_module, "ENGINE_MODULE", "json")

    def _hang(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd="python", timeout=1)

    monkeypatch.setattr(host_module.subprocess, "run", _hang)

    host_module.ensure_engine_importable()  # no raise


def test_the_verdict_is_cached_for_the_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """One child per process: a library caller pays the import once."""
    monkeypatch.setattr(host_module, "ENGINE_MODULE", "json")
    calls: list[object] = []

    def _count(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args=["python"], returncode=0, stdout="", stderr="")

    monkeypatch.setattr(host_module.subprocess, "run", _count)

    host_module.ensure_engine_importable()
    host_module.ensure_engine_importable()

    assert len(calls) == 1


def test_the_factory_refuses_before_it_imports_the_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """The heavy module is never reached on a host that cannot run the engine."""
    imported: list[str] = []

    def _refuse() -> None:
        msg = "the engine cannot run here"
        raise UnsupportedHostError("docling_rs", msg)

    monkeypatch.setattr(docling_module, "ensure_engine_importable", _refuse)

    def _record(name: str) -> None:
        imported.append(name)

    monkeypatch.setattr(docling_module.importlib, "import_module", _record)

    with pytest.raises(UnsupportedHostError):
        docling_module.factory(BackendConfig(name="docling"))

    assert imported == []


def test_a_missing_extra_still_reports_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    """The probe passes; the import is what reports a missing extra."""
    monkeypatch.setattr(docling_module, "ensure_engine_importable", lambda: None)

    def _missing(name: str) -> None:
        raise ImportError("No module named 'docling_rs'", name="docling_rs")

    monkeypatch.setattr(docling_module.importlib, "import_module", _missing)

    with pytest.raises(DependencyUnavailableError) as caught:
        docling_module.factory(BackendConfig(name="docling"))

    assert "docling" in str(caught.value)
