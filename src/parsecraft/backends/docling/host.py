"""Can this host import the docling.rs engine at all?

The ``docling-rs`` wheels carry AVX2 instructions. On an x86-64 CPU without
them, importing the engine terminates the process with SIGILL — an
uncatchable signal, so nothing in-process can see it coming: the whole CLI
dies with exit 132 and no message (measured 2026-11-06 on a Celeron J6413:
sse4_2, no avx/avx2/fma; the same wheel converts normally once the CPU
features are present).

The only portable way to see it coming is to look from the outside: the
engine is imported in a CHILD process, and the child's exit status says
whether it survived. Nothing here needs CPUID assembly (there is no stdlib
for it), and the parent is never at risk — a signal that kills the child
cannot reach the parent.

The child imports exactly what the parent is about to import, so a child
that survives is a promise the parent's own import keeps: the probe
measures the same code path the crash happens on, not a cheaper
approximation of it.

The cost is one child import per process (the engine's own initialisation —
about a second on an ordinary host). The verdict is cached for the process,
so a library caller pays it once and a CLI run pays it once.
"""

from __future__ import annotations

import functools
import importlib.util
import signal
import subprocess
import sys
from enum import StrEnum

from parsecraft.backends.errors import UnsupportedHostError

#: The engine module the ``docling`` extra installs.
ENGINE_MODULE = "docling_rs"

#: How long the child may take before the probe gives up. An import that
#: hangs is a different failure and must not hold the CLI hostage.
_PROBE_TIMEOUT_S = 120.0

#: What the wheels need of the CPU. Named in the error so an operator knows
#: what to look for; the OBSERVED fact is the signal, this sentence is the
#: requirement it satisfies.
_CPU_REQUIREMENT = "the docling-rs wheels need a CPU with AVX2"


class HostSupport(StrEnum):
    """What this host can do with the engine."""

    UNPROBED = "unprobed"
    SUPPORTED = "supported"
    UNSUPPORTED_CPU = "unsupported-cpu"


def ensure_engine_importable() -> None:
    """Raise :class:`UnsupportedHostError` when this host cannot import the engine.

    The crash this watches for happens in the CHILD; the parent only ever
    sees its exit status.
    """
    if _host_support() is HostSupport.UNSUPPORTED_CPU:
        raise UnsupportedHostError(
            ENGINE_MODULE,
            f"{_CPU_REQUIREMENT} — the engine's import terminated with SIGILL on this host",
        )


def reset_verdict() -> None:
    """Forget the cached verdict — the seam tests re-probe through."""
    _host_support.cache_clear()


#: The verdict for this process. Cached because the answer cannot change
#: while the process lives: the CPU and the installed wheel do not change
#: under it.
@functools.cache
def _host_support() -> HostSupport:
    """Ask once what this host can do with the engine."""
    return _probe()


def _probe() -> HostSupport:
    """Ask a child process whether the engine imports here."""
    if importlib.util.find_spec(ENGINE_MODULE) is None:
        # Not installed: the parent's own import raises the typed
        # missing-extra error, which is the better message. No child needed.
        return HostSupport.SUPPORTED
    status = _child_import_status()
    if status == -signal.SIGILL:
        return HostSupport.UNSUPPORTED_CPU
    return HostSupport.SUPPORTED


def _child_import_status() -> int | None:
    """The child's exit status, or None when the probe could not run.

    ``None`` means "the probe did not answer" — no interpreter, a timeout, a
    spawn failure. The parent then imports the engine itself and lets the
    real error speak; a probe that cannot run is never a verdict.
    """
    try:
        result = subprocess.run(  # noqa: S603 - the running interpreter, fixed argv, no shell
            [sys.executable, "-c", f"import {ENGINE_MODULE}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_PROBE_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.returncode
