"""Host probe: installed backends, importable extras, GPU VRAM, offline flag.

Detected facts only — no network, no torch/vLLM imports. The GPU comes from a
bounded ``nvidia-smi`` subprocess call plus a metadata read of the installed
torch build, extras from ``importlib.util.find_spec`` (which locates a module
without importing it), backends from a *fresh* ``BackendRegistry`` so the
process-wide default registry is never polluted.
"""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Callable, Collection
from importlib.util import find_spec
from pathlib import Path
from subprocess import TimeoutExpired, run

from parsecraft.assets.manager import AssetManager
from parsecraft.assets.models import AssetPin
from parsecraft.backends.liteparse.liteparse import LIBREOFFICE_ENGINE, find_libreoffice_cmd
from parsecraft.backends.ocr._models import TESSERACT_ENGINE, TESSERACT_ENV
from parsecraft.backends.ocr.tesseract import find_tesseract_cmd
from parsecraft.backends.protocol import BackendDescriptor, ModelAssetDescriptor
from parsecraft.backends.registry import BackendRegistry, declared_engines
from parsecraft.environment.models import EnvironmentInfo
from parsecraft.routing.rules import is_ocr

_ABSENT_CUDA_VALUES = frozenset({"None", "''", '""'})


#: Declared map: extra name -> import packages whose presence proves it installed.
#:
#: The module named here is the *import package the extra's requirement actually
#: installs*, which is not always the requirement's own name: the distribution
#: ``docling-rs`` imports as ``docling_rs``. Renaming or swapping a requirement
#: without revisiting this line makes the extra undetectable, and that failure is
#: silent and far away — eligibility drops the backend, so auto mode routes to a
#: sibling without a word and ``--no-auto --backend X`` reports "pinned backend X
#: is not eligible for this source" on a host where X is installed and working.
#: ``tests/environment/test_environment.py`` binds every mapped module to that
#: extra's own declared requirements so this drift cannot ship again.
EXTRA_IMPORTS: dict[str, tuple[str, ...]] = {
    "docling": ("docling_rs",),  # distribution `docling-rs`, not `docling` (pc-wl3.3)
    "marker": ("marker",),  # bring-your-own dependency (ADR-0006): no declared extra
    "ocr": ("transformers",),
    "surya": ("transformers",),
    "pymupdf": ("pymupdf",),
    "vllm": ("vllm",),
    "web": ("httpx", "trafilatura"),
    "word": ("undoc",),
}

#: Extra name -> the environment variable that DECLARES it, for an extra no import
#: can prove. Same shape and rule as :data:`ENGINE_DECLARATIONS` (ADR-0008 decision
#: 2): a declaration is honoured verbatim and never probed, keyed by the extra, and
#: nothing is special-cased by backend name.
#:
#: `mineru` is the case that forces this: the native MinerU2.5 rework (ADR-0007)
#: dropped the `mineru` wrapper package, and the extra now installs torch,
#: transformers and torchvision — EXACTLY the `surya` requirements and a subset of
#: `ocr`'s. Probing any of those modules would report the extra present on a host
#: that installed a sibling, and a false positive routes pages into a pass that can
#: only fail; probing the removed `mineru` package reported it absent on every host,
#: including the ones that installed it (pc-5m9). Composite extras are absent here
#: on purpose: a bundle (`pdf-full`) gates nothing, its contents each report
#: themselves.
EXTRA_DECLARATIONS: dict[str, str] = {"mineru": "PARSECRAFT_MINERU"}

#: Engine name -> the environment variable that DECLARES it. A declaration is
#: honoured verbatim and never probed (ADR-0008 decision 2): an operator who
#: points at an engine outside PATH gets it counted. Keyed by ENGINE name, not
#: backend name, so no backend is special-cased (decision 13). Pandoc is the
#: obvious future member; it is deliberately not wired here.
ENGINE_DECLARATIONS: dict[str, str] = {TESSERACT_ENGINE: TESSERACT_ENV}

#: Engine name -> that engine's own host discovery. The probe DELEGATES rather
#: than reimplementing, because eligibility and the executable a backend actually
#: runs must never disagree. This matters concretely: tesseract's discovery
#: includes a Windows install-root scan, and its installer lets a user decline
#: adding itself to PATH — a probe that knew only PATH would report a working
#: install as absent and silently exclude the backend on exactly the hosts
#: ADR-0008 targets. Absent entry = the generic PATH rule in
#: :func:`_engine_available`.
ENGINE_DISCOVERY: dict[str, Callable[[], str | None]] = {
    TESSERACT_ENGINE: find_tesseract_cmd,
    LIBREOFFICE_ENGINE: find_libreoffice_cmd,
}

_OFFLINE_ENV = "PARSECRAFT_OFFLINE"
_OFFLINE_TRUE_VALUES = frozenset({"1", "true", "yes"})
#: Shared truthiness for operator declarations (offline, declared extras): the same
#: spellings a shell user types, and the same ones `PARSECRAFT_OFFLINE` accepts.
_DECLARED_TRUE_VALUES = _OFFLINE_TRUE_VALUES
_NVIDIA_SMI_QUERY = ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader"]
_SMI_TIMEOUT_S = 10.0
_MIB_PER_GIB = 1024
_MIB_PATTERN = re.compile(r"(\d+)\s*MiB")
_TORCH_MODULE = "torch"
_TORCH_VERSION_FILE = "version.py"
#: ``cuda: Optional[str] = None`` (CPU wheel) or ``cuda = '12.6'`` (CUDA wheel).
_TORCH_CUDA_PATTERN = re.compile(r"^cuda(?:\s*:\s*[\w\[\]\. ]+)?\s*=\s*(.+)$", re.MULTILINE)


class _NoFetch:
    """The probe never downloads: a structural downloader that fails loudly."""

    @staticmethod
    def download(model_id: str, revision: str, filename: str, dest_dir: str) -> str:
        raise AssertionError("the environment probe never downloads assets")


def probe_environment() -> EnvironmentInfo:
    """Detect this host's routing-relevant facts — offline, deterministic.

    Never imports torch/vLLM and never touches the network: the offline state
    is operator-declared via ``PARSECRAFT_OFFLINE``, not probed. The GPU facts
    are hardware *and* runtime: ``vram_budget_gb`` is nvidia-smi's total, and
    ``gpu_usable`` is true only when the installed torch build has CUDA support.
    """
    registry = BackendRegistry()  # fresh instance: the default registry stays untouched
    descriptors = registry.list_backends()
    backends = tuple(sorted(descriptor.name for descriptor in descriptors))
    groups = (descriptor.capabilities.optional_dependency_group for descriptor in descriptors)
    installed = frozenset(group for group in groups if group is not None and extra_present(group))
    vram_budget_gb = _detect_vram_gb()
    # The CUDA-runtime question is answered UNCONDITIONALLY - also on hosts
    # without nvidia-smi (macOS, GPU-less CI): it is part of the environment's
    # description, and short-circuiting it would make the probe result depend
    # on the host's GPU presence rather than the installed torch build.
    cuda_note = cuda_runtime_note()
    # Both levels count: the backend-level engine covers every format the
    # backend claims, and a format-scoped engine covers the formats it names
    # (the backend needs it for SOME of them, so the host has to have it
    # before that backend can answer those sources). The vocabulary is the
    # registry's own — the same set the configuration validator accepts
    # (``backends.declared_engines``), so a name the rules require can never
    # be refused by the configuration (issue #11).
    required_engines = declared_engines(descriptors)
    required_assets = [d.capabilities.model_asset for d in descriptors if d.capabilities.model_asset is not None]
    engines = _detect_engines(required_engines)
    return EnvironmentInfo(
        backends=backends,
        installed_extras=installed,
        vram_budget_gb=vram_budget_gb,
        gpu_usable=vram_budget_gb > 0 and cuda_note is None,
        offline=_declared_offline(),
        engines=engines,
        cached_assets=_detect_cached_assets(required_assets),
        ocr_backends=_detect_ocr_backends(descriptors, installed, engines),
    )


def cuda_runtime_note() -> str | None:
    """``None`` when a CUDA-capable runtime is installed, else *why* it is not.

    Reads the installed torch build's own metadata file (``version.py``, which
    records ``cuda = None`` for a CPU-only wheel) — a millisecond-scale lookup
    that never imports torch, so probing stays cheap on hosts that will not use
    it. ``importlib.metadata.version('torch')`` cannot answer this: it drops the
    ``+cpu`` local tag. An unreadable or silent file is reported, not guessed.
    """
    spec = find_spec(_TORCH_MODULE)
    if spec is None:
        return f"{_TORCH_MODULE} is not installed (install a CUDA build to use GPU backends)"
    origin = spec.origin
    if origin is None:
        return f"cannot determine the installed {_TORCH_MODULE} build ({origin!r} origin)"
    version_file = Path(origin).parent / _TORCH_VERSION_FILE
    try:
        text = version_file.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"cannot read {version_file} to determine the CUDA runtime: {exc}"
    match = _TORCH_CUDA_PATTERN.search(text)
    if match is None:
        return f"{_TORCH_MODULE} does not declare a CUDA version in {version_file.name}"
    if match.group(1).strip() in _ABSENT_CUDA_VALUES:
        return f"the installed {_TORCH_MODULE} build has no CUDA support"
    return None


def extra_present(group: str) -> bool:
    """Whether an extra is installed: a declaration if it has one, else every import resolves.

    Declared groups are unprovable by construction (see :data:`EXTRA_DECLARATIONS`),
    so the declaration is the only source of truth for them — never a fallback that
    could disagree with a successful probe.
    """
    declared = EXTRA_DECLARATIONS.get(group)
    if declared is not None:
        return os.environ.get(declared, "").strip().lower() in _DECLARED_TRUE_VALUES
    modules = EXTRA_IMPORTS.get(group)
    if modules is None:  # unknown group is not detectable — extend EXTRA_IMPORTS
        return False
    return all(find_spec(module) is not None for module in modules)


def _declared_offline() -> bool:
    """Operator-declared offline flag; connectivity is never probed."""
    return os.environ.get(_OFFLINE_ENV, "").strip().lower() in _OFFLINE_TRUE_VALUES


def _detect_engines(required: Collection[str]) -> frozenset[str]:
    """Which of the *required* engines this host can actually use.

    Only engines some registered backend declares are probed, so the cost is
    paid only for facts somebody asked for. Presence is the engine's own
    discovery — see :func:`_engine_available`.
    """
    return frozenset(name for name in required if _engine_available(name))


def _detect_ocr_backends(
    descriptors: Collection[BackendDescriptor],
    installed: Collection[str],
    engines: Collection[str],
) -> tuple[str, ...]:
    """The registered OCR-family backends whose dependencies this host satisfies.

    Asked of the descriptors rather than of extra names (pc-r22): the OCR family
    is ``is_ocr`` — a name/dependency-group fact the router already owns — and a
    member can run here when the dependency group it declares is installed or the
    external engine it requires is usable. Extra names cannot answer this at all:
    the shipped extras are ``ocr`` and ``surya``, while the predicate in use asked
    for an ``ocr-`` prefix that no extra carries, so installing ``[ocr]`` never
    permitted OCR and an unrelated engine (pandoc) did.

    Deliberately narrow where it must be: an engine only counts through a backend
    that declares it, so the answer stays a capability fact rather than a list of
    programs this host happens to have.
    """
    runnable = set[str]()
    for descriptor in descriptors:
        if not is_ocr(descriptor):
            continue
        capabilities = descriptor.capabilities
        group = capabilities.optional_dependency_group
        if (group is not None and group in installed) or (capabilities.required_engine is not None and capabilities.required_engine in engines):
            runnable.add(descriptor.name)
    return tuple(sorted(runnable))


def _detect_cached_assets(assets: Collection[ModelAssetDescriptor]) -> frozenset[str]:
    """Which of the *declared* model assets are verified present in the cache (pc-m0k).

    Same economy as engines: only assets some registered backend declares are
    checked. Verification is the pc-u4q marker semantics via
    ``AssetManager.is_verified`` — a pure cache read with no download and no
    re-hash; an unverifiable asset (missing, foreign, or half-written marker,
    or no per-file manifest at all) counts as absent (fail-safe).
    """
    manager = AssetManager(offline=True, downloader=_NoFetch())  # the probe verifies, never fetches
    verified = set[str]()
    for asset in assets:
        if not asset.file_pins:
            continue  # no integrity manifest -> nothing to verify -> absent
        pin = AssetPin(
            descriptor=asset,
            filenames=[file_pin.path for file_pin in asset.file_pins],
            expected_sha256={file_pin.path: file_pin.sha256 for file_pin in asset.file_pins},
        )
        if manager.is_verified(pin):
            verified.add(f"{asset.model_id}@{asset.model_revision}")
    return frozenset(verified)


def _engine_available(name: str) -> bool:
    """Whether one required engine is usable on this host.

    Declaration first and never probed (ADR-0008 decision 2), then the engine's
    own discovery when it declares one, else a PATH lookup — a generic question
    that needs no per-engine knowledge.
    """
    if os.environ.get(ENGINE_DECLARATIONS.get(name, ""), "").strip():
        return True
    discovery = ENGINE_DISCOVERY.get(name)
    if discovery is not None:
        return discovery() is not None
    return shutil.which(name) is not None


def _detect_vram_gb() -> float:
    """First NVIDIA GPU's total VRAM in GiB; missing/failing nvidia-smi → 0.0."""
    try:
        # Fixed argv, no shell, bounded timeout — nothing untrusted reaches the exec.
        completed = run(  # noqa: S603 - trusted local interpreter, fixed argv, no shell
            _NVIDIA_SMI_QUERY,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_SMI_TIMEOUT_S,
            check=False,
        )
    except (OSError, TimeoutExpired):
        return 0.0
    if completed.returncode != 0:
        return 0.0
    return _parse_vram_gb(completed.stdout)


def _parse_vram_gb(stdout: str) -> float:
    """First ``<n> MiB`` total in the CSV output; malformed/empty → 0.0."""
    for line in stdout.splitlines():
        match = _MIB_PATTERN.search(line)
        if match is not None:
            return int(match.group(1)) / _MIB_PER_GIB
    return 0.0
