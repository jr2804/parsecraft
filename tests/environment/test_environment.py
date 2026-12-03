"""Environment probe: detected facts without hardware or network assumptions."""

from __future__ import annotations

import hashlib
import re
import tomllib
from collections.abc import Callable
from importlib.metadata import packages_distributions
from pathlib import Path
from subprocess import TimeoutExpired

import pytest
from pydantic import ValidationError

import parsecraft.assets.manager as manager_module
from parsecraft.assets.manager import AssetManager
from parsecraft.assets.models import AssetPin
from parsecraft.backends import registry as registry_module
from parsecraft.backends.protocol import (
    AssetFilePin,
    BackendCapabilities,
    BackendConfig,
    BackendDescriptor,
    DocumentBackend,
    ModelAssetDescriptor,
)
from parsecraft.backends.registry import default_registry
from parsecraft.environment import probe as probe_module
from parsecraft.environment.constraints import constraints_from_environment
from parsecraft.environment.models import EnvironmentInfo
from parsecraft.environment.probe import EXTRA_DECLARATIONS, EXTRA_IMPORTS, extra_present, probe_environment
from parsecraft.routing.models import RoutingConstraints, RoutingPreference
from parsecraft.routing.rules import is_hard_eligible

#: The one module the probe looks up outside the extras map (CUDA runtime check).
_TORCH = "torch"


# ── pc-m0k: the cached-assets fact ──────────────────────────────────

_ASSET_CONTENT = b"ocr-ovis-weights"
_ASSET_DIGEST = hashlib.sha256(_ASSET_CONTENT).hexdigest()


#: Map entries no requirement of the extra can prove, with the reason, as
#: ``(extra, module)`` pairs — a KNOWN defect (pc-5m9), not a licence to drift.
#: The contract test fails as soon as one of these starts resolving, so the
#: exemption cannot outlive the bug it records.


class _Completed:
    """Stand-in for ``subprocess.CompletedProcess`` (probe only reads these)."""

    def __init__(self, stdout: str, returncode: int = 0) -> None:
        self.stdout = stdout
        self.returncode = returncode


class _FakeFactory:
    """Entry-point factory stand-in: descriptor only — the probe never instantiates."""

    def __init__(self, descriptor: BackendDescriptor) -> None:
        self.descriptor = descriptor

    def __call__(self, config: BackendConfig) -> DocumentBackend:
        raise AssertionError(f"the probe must never build backends: {config.name}")


class _EntryPoint:
    def __init__(self, factory: _FakeFactory) -> None:
        self.name = factory.descriptor.name
        self._factory = factory

    def load(self) -> _FakeFactory:
        return self._factory


class _Spec:
    """Stand-in for ``importlib.machinery.ModuleSpec`` (the probe reads ``origin``)."""

    def __init__(self, origin: str | None) -> None:
        self.origin = origin


class _WritingDownloader:
    """Local stand-in for a fetcher: writes content matching the pin's digest."""

    @staticmethod
    def download(model_id: str, revision: str, filename: str, dest_dir: str) -> str:
        target = Path(dest_dir) / filename
        target.write_bytes(_ASSET_CONTENT)
        return str(target)


# ── GPU detection ───────────────────────────────────────────────────────────────


def test_probe_reports_zero_budget_without_a_gpu(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_smi(monkeypatch, error=FileNotFoundError("nvidia-smi"))
    _patch_entry_points(monkeypatch, [])
    assert probe_environment().vram_budget_gb == 0.0


def test_probe_reads_vram_from_nvidia_smi(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_smi(monkeypatch, stdout="8192 MiB\n")
    _patch_entry_points(monkeypatch, [])
    assert probe_environment().vram_budget_gb == 8.0


def test_probe_queries_exactly_the_documented_nvidia_smi_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def _fake_run(*args: object, **kwargs: object) -> _Completed:
        captured["args"] = args[0] if args else None
        captured["timeout"] = kwargs.get("timeout")
        return _Completed(stdout="512 MiB\n")

    monkeypatch.setattr(probe_module, "run", _fake_run)
    _patch_entry_points(monkeypatch, [])
    assert probe_environment().vram_budget_gb == 0.5
    assert captured["args"] == ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader"]
    assert captured["timeout"] == 10.0


@pytest.mark.parametrize(
    ("stdout", "returncode"),
    [
        ("garbage, no unit\n", 0),
        ("", 0),
        ("N/A\n", 1),
    ],
)
def test_probe_tolerates_malformed_nvidia_smi_output(
    monkeypatch: pytest.MonkeyPatch,
    stdout: str,
    returncode: int,
) -> None:
    _patch_smi(monkeypatch, stdout=stdout, returncode=returncode)
    _patch_entry_points(monkeypatch, [])
    assert probe_environment().vram_budget_gb == 0.0


def test_probe_tolerates_smi_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_smi(monkeypatch, error=TimeoutExpired(cmd="nvidia-smi", timeout=10.0))
    _patch_entry_points(monkeypatch, [])
    assert probe_environment().vram_budget_gb == 0.0


def test_cuda_runtime_note_reports_a_missing_torch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probe_module, "find_spec", lambda name: None)
    note = probe_module.cuda_runtime_note()
    assert note is not None
    assert "is not installed" in note


def test_cuda_runtime_note_reports_a_spec_without_an_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probe_module, "find_spec", lambda name: _Spec(None))
    note = probe_module.cuda_runtime_note()
    assert note is not None
    assert "cannot determine the installed torch" in note


def test_cuda_runtime_note_is_none_for_a_cuda_build(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _install_fake_torch(monkeypatch, tmp_path, "__version__ = '2.14.0'\ncuda: Optional[str] = '12.6'\n")
    assert probe_module.cuda_runtime_note() is None


@pytest.mark.parametrize("value", ["None", "''", '""'])
def test_cuda_runtime_note_explains_a_cpu_only_build(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: str) -> None:
    _install_fake_torch(monkeypatch, tmp_path, f"__version__ = '2.13.0+cpu'\ncuda: Optional[str] = {value}\n")
    note = probe_module.cuda_runtime_note()
    assert note is not None
    assert "has no CUDA support" in note


def test_cuda_runtime_note_reports_an_unreadable_version_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _install_fake_torch(monkeypatch, tmp_path, version_py=None)
    note = probe_module.cuda_runtime_note()
    assert note is not None
    assert "cannot read" in note


def test_cuda_runtime_note_reports_a_build_that_declares_no_cuda_version(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_fake_torch(monkeypatch, tmp_path, "__version__ = '2.14.0'\n")
    note = probe_module.cuda_runtime_note()
    assert note is not None
    assert "does not declare a CUDA version" in note


def test_probe_marks_the_gpu_unusable_when_torch_is_a_cpu_build(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_smi(monkeypatch, stdout="8192 MiB\n")
    _patch_entry_points(monkeypatch, [])
    _install_fake_torch(monkeypatch, tmp_path, "cuda: Optional[str] = None\n")
    environment = probe_environment()
    assert environment.vram_budget_gb == 8.0  # hardware fact stays visible
    assert environment.gpu_usable is False


def test_probe_marks_the_gpu_usable_for_a_cuda_build(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_smi(monkeypatch, stdout="8192 MiB\n")
    _patch_entry_points(monkeypatch, [])
    _install_fake_torch(monkeypatch, tmp_path, "cuda = '12.6'\n")
    environment = probe_environment()
    assert (environment.vram_budget_gb, environment.gpu_usable) == (8.0, True)


def test_probe_is_not_usable_without_a_visible_gpu(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_smi(monkeypatch, error=FileNotFoundError("nvidia-smi"))
    _patch_entry_points(monkeypatch, [])
    _install_fake_torch(monkeypatch, tmp_path, "cuda = '12.6'\n")
    environment = probe_environment()
    assert (environment.vram_budget_gb, environment.gpu_usable) == (0.0, False)


# ── CUDA runtime usability (hardware present vs runtime able) ───────────────


def _install_fake_torch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, version_py: str | None) -> str:
    """Put a ``torch`` package with the given ``version.py`` where find_spec looks."""
    package = tmp_path / _TORCH
    package.mkdir(exist_ok=True)
    origin = package / "__init__.py"
    origin.write_text("", encoding="utf-8")
    if version_py is not None:
        (package / "version.py").write_text(version_py, encoding="utf-8")
    monkeypatch.setattr(probe_module, "find_spec", lambda name: _Spec(str(origin)) if name == _TORCH else None)
    return str(origin)


# ── Backends and extras ─────────────────────────────────────────────────────────


def test_probe_lists_backends_sorted_from_the_entry_point_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    groups = _patch_entry_points(
        monkeypatch,
        [_descriptor("ocr-zeta"), _descriptor("native-alpha")],
    )
    environment = probe_environment()
    assert environment.backends == ("native-alpha", "ocr-zeta")
    assert groups == [registry_module.ENTRY_POINT_GROUP]


@pytest.mark.parametrize(
    ("group", "available_modules", "expected_present"),
    [
        ("ocr", {"transformers"}, True),
        ("ocr", set(), False),
        ("pymupdf", {"pymupdf"}, True),
        ("pymupdf", set(), False),
    ],
)
def test_probe_detects_extras_through_their_import_packages(
    monkeypatch: pytest.MonkeyPatch,
    group: str,
    available_modules: set[str],
    expected_present: bool,
) -> None:
    _patch_entry_points(monkeypatch, [_descriptor("some-backend", group)])
    _patch_find_spec(monkeypatch, available_modules)
    environment = probe_environment()
    assert (group in environment.installed_extras) is expected_present


def test_probe_never_calls_find_spec_for_unknown_groups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_entry_points(monkeypatch, [_descriptor("future-backend", "brand-new-extra")])
    looked_up = _patch_find_spec(monkeypatch, {"anything"})
    environment = probe_environment()
    assert environment.installed_extras == frozenset()
    # The only lookup is the CUDA-runtime probe (torch), never the unknown extra:
    assert looked_up == [_TORCH]


def test_probe_skips_descriptors_without_a_dependency_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_entry_points(monkeypatch, [_descriptor("native-text")])
    looked_up = _patch_find_spec(monkeypatch, set())
    environment = probe_environment()
    assert environment.backends == ("native-text",)
    assert environment.installed_extras == frozenset()
    assert looked_up == [_TORCH]  # only the CUDA-runtime probe


def test_extra_imports_map_covers_the_declared_ocr_and_pdf_groups() -> None:
    for group in ("ocr", "pymupdf"):
        assert group in EXTRA_IMPORTS
        assert EXTRA_IMPORTS[group]


def test_probe_reports_the_ocr_backends_the_installed_extras_can_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """pc-r22: installing ``[ocr]`` must permit OCR, which an ``ocr-`` prefix denied.

    The shipped extras are ``ocr`` and ``surya``; a predicate looking for an
    ``ocr-`` extra prefix matched neither, so ``allow_ocr`` was False in a venv
    whose five OCR backends were installed and working.
    """
    _patch_entry_points(
        monkeypatch,
        [_descriptor("ocr-ovis", "ocr"), _descriptor("native-text")],
    )
    _patch_find_spec(monkeypatch, {"transformers"})
    environment = probe_environment()

    assert environment.installed_extras == frozenset({"ocr"})
    assert environment.ocr_backends == ("ocr-ovis",)
    assert constraints_from_environment(environment).allow_ocr is True


def test_probe_reports_an_ocr_backend_whose_engine_is_present(monkeypatch: pytest.MonkeyPatch) -> None:
    """An engine-backed harness needs no extra: its engine is its dependency."""
    _patch_entry_points(monkeypatch, [_descriptor("ocr-tesseract", required_engine="tesseract")])
    _patch_find_spec(monkeypatch, set())
    monkeypatch.setitem(probe_module.ENGINE_DISCOVERY, "tesseract", lambda: "C:/Program Files/Tesseract/tesseract.exe")
    environment = probe_environment()

    assert environment.ocr_backends == ("ocr-tesseract",)
    assert constraints_from_environment(environment).allow_ocr is True


def test_an_engine_no_ocr_backend_declares_does_not_permit_ocr(monkeypatch: pytest.MonkeyPatch) -> None:
    """pc-r22's other half: pandoc on PATH made OCR permitted with no OCR backend.

    The engine set stays informative (a parser may declare pandoc), but it is not
    a licence to run OCR: only an OCR-family backend that could use it counts.
    """
    _patch_entry_points(monkeypatch, [_descriptor("native-pandoc", "pandoc-extra", required_engine="pandoc")])
    _patch_find_spec(monkeypatch, set())
    _patch_which(monkeypatch, {"pandoc"})
    environment = probe_environment()

    assert environment.engines == frozenset({"pandoc"})
    assert environment.ocr_backends == ()
    assert constraints_from_environment(environment).allow_ocr is False


# ── Engines (ADR-0008 decision 13) ────────────────────────────────────────────


def test_probe_delegates_to_the_engine_own_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """The probe asks the engine's own discovery, never a private reimplementation.

    Delegation is what keeps routing eligibility and the executable a backend
    actually runs from disagreeing — see ``ENGINE_DISCOVERY``.
    """
    _patch_entry_points(monkeypatch, [_descriptor("ocr-tesseract", required_engine="tesseract")])
    asked = _patch_engine_discovery(monkeypatch, {"tesseract"}, found="/opt/tess/bin/tesseract")

    environment = probe_environment()

    assert environment.engines == frozenset({"tesseract"})
    assert asked == ["tesseract"]


def test_probe_honours_an_engine_declaration_without_probing_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """A declaration is honoured verbatim (decision 2), so discovery never decides it."""
    _patch_entry_points(monkeypatch, [_descriptor("ocr-tesseract", required_engine="tesseract")])
    asked = _patch_engine_discovery(monkeypatch, {"tesseract"}, found=None)
    monkeypatch.setenv("PARSECRAFT_TESSERACT", "/opt/tesseract/bin/tesseract")

    environment = probe_environment()

    assert environment.engines == frozenset({"tesseract"})
    assert asked == []


def test_probe_omits_a_required_engine_the_host_lacks(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_entry_points(monkeypatch, [_descriptor("ocr-tesseract", required_engine="tesseract")])
    _patch_engine_discovery(monkeypatch, {"tesseract"}, found=None)
    monkeypatch.delenv("PARSECRAFT_TESSERACT", raising=False)

    assert probe_environment().engines == frozenset()


def test_probe_asks_about_no_engine_when_no_backend_requires_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fact is probed on demand only: nothing declares one, nothing is looked up."""
    _patch_entry_points(monkeypatch, [_descriptor("native-text"), _descriptor("pymupdf")])
    asked = _patch_engine_discovery(monkeypatch, {"tesseract"}, found="/usr/bin/tesseract")

    assert probe_environment().engines == frozenset()
    assert asked == []


def test_probe_probes_the_engine_not_the_backend_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """Generic by construction: any backend declaring an engine is probed for it."""
    _patch_entry_points(monkeypatch, [_descriptor("some-future-thing", required_engine="tesseract")])
    asked = _patch_engine_discovery(monkeypatch, {"tesseract"}, found="/usr/bin/tesseract")

    assert probe_environment().engines == frozenset({"tesseract"})
    assert asked == ["tesseract"]


def test_probe_falls_back_to_path_for_an_engine_without_its_own_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """An engine nobody wrote discovery for still gets the generic PATH answer."""
    _patch_entry_points(monkeypatch, [_descriptor("future-backend", required_engine="ghost-engine")])
    looked_up = _patch_which(monkeypatch, {"ghost-engine"})

    assert probe_environment().engines == frozenset({"ghost-engine"})
    assert looked_up == ["ghost-engine"]


def test_the_probe_asks_about_a_format_scoped_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """The engine vocabulary is the registry's own, at BOTH levels (issue #11).

    A backend that needs a binary for ONE of its formats declares it in the
    format-scoped map, and the host must have it before that backend can
    answer those sources — so the probe looks for it. The set it looks for is
    the same set the configuration validator accepts, which is what keeps the
    two from drifting apart.
    """
    _patch_entry_points(monkeypatch, [_descriptor("office-like", format_engines={"application/pdf": "libreoffice"})])
    asked = _patch_engine_discovery(monkeypatch, {"libreoffice"}, found="/usr/bin/soffice")

    assert probe_environment().engines == frozenset({"libreoffice"})
    assert asked == ["libreoffice"]


def test_probe_reports_each_required_engine_once(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_entry_points(
        monkeypatch,
        [_descriptor("ocr-one", required_engine="tesseract"), _descriptor("ocr-two", required_engine="tesseract")],
    )
    asked = _patch_engine_discovery(monkeypatch, {"tesseract"}, found="/usr/bin/tesseract")

    assert probe_environment().engines == frozenset({"tesseract"})
    assert asked == ["tesseract"]


def test_every_declared_extra_is_detectable() -> None:
    """The extras contract, in both directions and against pyproject itself.

    A declared extra with no import map is undetectable — the planner would
    never see it installed. The converse is intentionally softer: an
    ``EXTRA_IMPORTS`` key outside ``pyproject`` is a *bring-your-own
    dependency group* (pc-u4g: ``marker``), declared by a backend descriptor
    instead of an installable extra, and must name a group some registered
    descriptor actually declares.
    """
    declared = set(_declared_extras())
    assert declared, "pyproject declares no extras — the reader is wrong"
    composites = _composite_extras(_declared_requirements())
    assert declared <= set(EXTRA_IMPORTS) | set(EXTRA_DECLARATIONS) | composites
    assert all(EXTRA_IMPORTS[group] for group in EXTRA_IMPORTS)  # every map entry is useful
    undeclared = set(EXTRA_IMPORTS) - declared
    descriptor_groups = {
        descriptor.capabilities.optional_dependency_group
        for descriptor in default_registry.list_backends()
        if descriptor.capabilities.optional_dependency_group is not None
    }
    assert undeclared <= descriptor_groups, f"unattributed import maps: {sorted(undeclared - descriptor_groups)}"


def _declared_extras() -> tuple[str, ...]:
    """Extra names from pyproject.toml (the single source of truth)."""
    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    return tuple(data["project"]["optional-dependencies"])


def test_declared_extras_are_unprovable_by_construction() -> None:
    """A declared extra must be one no import could prove, or the map is lying twice.

    ``mineru`` is declared because its requirements are exactly ``surya``'s: the same
    torch/transformers/torchvision stack, so any module probe reports the wrong extra
    (a false negative on its own host, a false positive on a sibling's). If somebody
    later gives the extra a distinctive requirement, this test sends the probe back to
    ``EXTRA_IMPORTS`` — the declaration cannot quietly outlive the reason for it.
    """
    assert not set(EXTRA_IMPORTS) & set(EXTRA_DECLARATIONS), "an extra is detected or declared, never both"
    composite = _composite_extras(_declared_requirements())
    for extra in EXTRA_DECLARATIONS:
        assert extra in composite, f"{extra!r} declares requirements no sibling shares: import-probe it instead"


def _composite_extras(requirements: dict[str, tuple[str, ...]]) -> set[str]:
    """Extras that only bundle requirements other extras already declare.

    ``pdf-full`` is the live case: it adds no distribution of its own, so no import
    can prove it. It also gates nothing — no backend declares it as its dependency
    group — so the map does not have to name it (its contents report themselves).
    """
    named = {extra: {_requirement_name(line) for line in lines} for extra, lines in requirements.items()}
    return {extra for extra, own in named.items() if not own - set().union(*(other for name, other in named.items() if name != extra))}


def test_a_declared_extra_is_installed_only_by_its_own_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    """The declaration is the only source of truth: no probe, no leakage between extras."""
    for extra, variable in EXTRA_DECLARATIONS.items():
        monkeypatch.delenv(variable, raising=False)
        assert extra_present(extra) is False
        monkeypatch.setenv(variable, "1")
        assert extra_present(extra) is True
        monkeypatch.delenv(variable, raising=False)

    monkeypatch.setenv("PARSECRAFT_MINERU", "true")
    assert "mineru" in probe_environment().installed_extras


def test_extra_imports_maps_every_extra_to_a_module_its_requirements_install() -> None:
    """The map's module must be one the extra's OWN requirements can install (pc-wl3.3).

    ``EXTRA_IMPORTS`` names an import package, and an import package is not
    always the distribution's name: ``parsecraft[docling]`` installs the
    distribution ``docling-rs``, which imports as ``docling_rs``. When a
    distribution is renamed or swapped and the map is not revisited, the extra
    becomes undetectable — and that failure is silent and remote: eligibility
    drops the backend, so auto mode routes to a sibling without a word while a
    ``--no-auto --backend X`` pin claims X is ineligible on the very host where
    it is installed and working.

    The link is established through the installed metadata
    (``packages_distributions``), so a rename is caught by the name change and
    a swap is caught by the provider change — no hand-maintained second table.
    """
    requirements = _declared_requirements()
    providers = packages_distributions()
    for extra, modules in EXTRA_IMPORTS.items():
        declared = requirements.get(extra)
        if declared is None:
            continue  # bring-your-own dependency group (ADR-0006): no requirements to bind to
        distributions = {_requirement_name(line) for line in declared}
        for module in modules:
            installed_as = {_canonical(name) for name in providers.get(module, ())}
            provable = _canonical(module) in distributions or bool(installed_as & distributions)
            assert provable, (
                f"EXTRA_IMPORTS[{extra!r}] names {module!r}, which no requirement of that extra installs "
                f"({sorted(distributions)}): the extra is undetectable, so its backend is silently ineligible"
            )


def _declared_requirements() -> dict[str, tuple[str, ...]]:
    """Extra name -> its requirement lines, straight from pyproject.toml."""
    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    return {name: tuple(lines) for name, lines in data["project"]["optional-dependencies"].items()}


def _requirement_name(requirement: str) -> str:
    """The distribution name a PEP 508 requirement line installs (markers stripped)."""
    match = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", requirement.strip())
    assert match is not None, requirement
    return _canonical(match.group(0))


def _canonical(name: str) -> str:
    """PEP 503 normalisation — `docling-rs`, `docling_rs`, `docling.rs` are one dist."""
    return re.sub(r"[-_.]+", "-", name).lower()


# ── Offline flag and determinism ────────────────────────────────────────────────


@pytest.mark.parametrize("value", ["1", "true", "TRUE", " yes "])
def test_offline_flag_is_operator_declared(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("PARSECRAFT_OFFLINE", value)
    _patch_entry_points(monkeypatch, [])
    assert probe_environment().offline is True


@pytest.mark.parametrize("value", ["", "0", "no", "maybe"])
def test_offline_defaults_to_false(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("PARSECRAFT_OFFLINE", value)
    _patch_entry_points(monkeypatch, [])
    assert probe_environment().offline is False


def test_probe_is_deterministic_for_identical_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_entry_points(monkeypatch, [_descriptor("ocr", "ocr-ovis")])
    _patch_find_spec(monkeypatch, {"transformers"})
    _patch_smi(monkeypatch, stdout="8192 MiB\n")
    monkeypatch.setenv("PARSECRAFT_OFFLINE", "1")
    assert probe_environment() == probe_environment()


def _descriptor(
    name: str,
    group: str | None = None,
    required_engine: str | None = None,
    format_engines: dict[str, str] | None = None,
) -> BackendDescriptor:
    return BackendDescriptor(
        name=name,
        capabilities=BackendCapabilities(
            optional_dependency_group=group,
            required_engine=required_engine,
            format_engines=format_engines or {},
        ),
    )


def _patch_which(monkeypatch: pytest.MonkeyPatch, found: set[str]) -> list[str]:
    """Fake ``shutil.which``; returns the engine names that were looked up."""
    looked_up: list[str] = []

    def _fake_which(name: str) -> str | None:
        looked_up.append(name)
        return f"/usr/bin/{name}" if name in found else None

    monkeypatch.setattr(probe_module.shutil, "which", _fake_which)
    return looked_up


def _patch_engine_discovery(monkeypatch: pytest.MonkeyPatch, engines: set[str], *, found: str | None) -> list[str]:
    """Fake per-engine discovery; returns the engine names it was asked about.

    The probe's contract is the DELEGATION order, so that is what these tests
    pin. Whether a given engine is found on a given host is the engine module's
    own business and is tested there — the two are deliberately separate,
    because a PATH stub cannot exercise tesseract's Windows install-root scan
    and a Windows host never reaches its PATH branch (memory #1127).
    """
    asked: list[str] = []

    def _discover_for(engine: str) -> Callable[[], str | None]:
        def _discover() -> str | None:
            asked.append(engine)
            return found

        return _discover

    monkeypatch.setattr(probe_module, "ENGINE_DISCOVERY", {engine: _discover_for(engine) for engine in engines})
    return asked


def _patch_find_spec(monkeypatch: pytest.MonkeyPatch, present: set[str]) -> list[str]:
    """Fake ``find_spec``; returns the module names that were looked up."""
    looked_up: list[str] = []

    def _fake_find_spec(name: str) -> object:
        looked_up.append(name)
        return object() if name in present else None

    monkeypatch.setattr(probe_module, "find_spec", _fake_find_spec)
    return looked_up


def test_environment_info_is_frozen() -> None:
    environment = EnvironmentInfo()
    with pytest.raises(ValidationError):  # noqa: PT011 — pydantic raises ValidationError
        environment.vram_budget_gb = 4.0  # ty: ignore[invalid-assignment]


def test_constraints_fill_every_field_from_detected_facts() -> None:
    constraints = constraints_from_environment(_environment())
    assert isinstance(constraints, RoutingConstraints)
    assert constraints.installed_extras == {"ocr", "pdf"}
    assert constraints.vram_budget_gb == 8.0
    assert constraints.offline is True
    assert constraints.allow_ocr is True  # derived: an OCR extra is detected
    assert constraints.formats == set()
    assert constraints.max_passes == 1
    assert constraints.engines == frozenset({"tesseract"})


def test_constraints_pass_plan_inputs_through() -> None:
    constraints = constraints_from_environment(
        _environment(),
        formats=("pdf", "md"),
        allow_ocr=False,
        max_passes=3,
        preference=RoutingPreference.QUALITY,
    )
    assert constraints.formats == {"pdf", "md"}
    assert constraints.allow_ocr is False
    assert constraints.max_passes == 3
    assert constraints.preference is RoutingPreference.QUALITY


def test_constraints_default_to_the_balanced_preference() -> None:
    assert constraints_from_environment(_environment()).preference is RoutingPreference.BALANCED


def test_allow_ocr_derivation_and_override() -> None:
    """An explicit value always wins over the derivation (both directions)."""
    no_ocr = _environment(installed_extras=frozenset(set()), engines=frozenset(), ocr_backends=())
    assert constraints_from_environment(no_ocr).allow_ocr is False
    assert constraints_from_environment(no_ocr, allow_ocr=True).allow_ocr is True
    ocr_present = _environment(ocr_backends=("ocr-tele",))
    assert constraints_from_environment(ocr_present).allow_ocr is True
    assert constraints_from_environment(ocr_present, allow_ocr=False).allow_ocr is False


def test_a_runnable_ocr_backend_permits_ocr_on_a_host_with_no_engine() -> None:
    """Decision 12: an OCR backend that can run here is enough on a base-only host.

    The fact is ``ocr_backends`` — a registered OCR-family backend whose own
    dependency group is installed or whose required engine is usable — not a list
    of extra names and not a list of programs the host happens to carry (pc-r22).
    """
    base_only = _environment(installed_extras=frozenset(set()), engines=frozenset(), ocr_backends=("ocr-tesseract",))

    assert constraints_from_environment(base_only).allow_ocr is True
    # ...and the same host with no runnable OCR backend is back to the honest answer:
    assert constraints_from_environment(_environment(installed_extras=frozenset(set()), engines=frozenset(), ocr_backends=())).allow_ocr is False


def test_an_unrelated_engine_does_not_permit_ocr() -> None:
    """pc-r22: pandoc on PATH made ``allow_ocr`` true while no OCR backend could run.

    An engine counts only through a backend that declares it, so the flag stays a
    capability fact rather than "this host has some binaries".
    """
    pandoc_only = _environment(installed_extras=frozenset(), engines=frozenset({"pandoc"}), ocr_backends=())

    assert constraints_from_environment(pandoc_only).allow_ocr is False


def test_an_explicit_allow_ocr_still_overrides_the_runnable_fact() -> None:
    """An operator banning OCR wins even where a runnable backend would permit it."""
    banned = _environment(installed_extras=frozenset({"ocr"}), engines=frozenset({"tesseract"}), ocr_backends=("ocr-tele",))

    assert constraints_from_environment(banned, allow_ocr=False).allow_ocr is False


def test_permitting_ocr_cannot_admit_a_backend_whose_engine_is_missing() -> None:
    """The derivation is permissive; decision 13's gate is what makes it safe.

    ``allow_ocr=True`` only stops OCR backends being excluded wholesale. The
    backend still has to clear ``is_hard_eligible``, where a declared engine
    absent from the host's set drops it — so no page is routed into a family that
    cannot run. This test pins that composition, since the two rules live in
    different modules.
    """
    host = _environment(
        installed_extras=frozenset(set()),
        engines=frozenset({"some-other-engine"}),
        ocr_backends=("ocr-tesseract",),
    )
    constraints = constraints_from_environment(host)
    backend = BackendDescriptor(
        name="ocr-tesseract",
        capabilities=BackendCapabilities(supported_formats=["application/pdf"], required_engine="tesseract"),
    )

    assert constraints.allow_ocr is True  # permissive...
    assert is_hard_eligible(backend, constraints) is False  # ...but never eligible without its engine


def test_probe_lists_verified_cached_assets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """pc-m0k: the probe reports "model_id@revision" for assets verified in the cache."""
    monkeypatch.setattr(manager_module, "default_cache_dir", lambda: tmp_path)
    _prime_verified_cache(tmp_path)
    _patch_smi(monkeypatch, error=FileNotFoundError("nvidia-smi"))
    _patch_entry_points(monkeypatch, [_asset_descriptor()])

    assert probe_environment().cached_assets == frozenset({"acme/model@abc123"})


def test_probe_counts_a_corrupted_cache_as_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail-safe: content changed since verification -> the asset counts as absent."""
    monkeypatch.setattr(manager_module, "default_cache_dir", lambda: tmp_path)
    pin = _prime_verified_cache(tmp_path)
    revision_dir = tmp_path / "acme--model" / pin.descriptor.model_revision
    (revision_dir / "weights.bin").write_bytes(b"corrupted payload")
    _patch_smi(monkeypatch, error=FileNotFoundError("nvidia-smi"))
    _patch_entry_points(monkeypatch, [_asset_descriptor()])

    assert probe_environment().cached_assets == frozenset()


def _prime_verified_cache(tmp_path: Path) -> AssetPin:
    """Build a managed cache holding one verified revision of the fixture asset."""
    manager = AssetManager(cache_dir=tmp_path, downloader=_WritingDownloader())
    descriptor = _asset_descriptor().capabilities.model_asset
    assert descriptor is not None  # the fixture always declares one
    pin = AssetPin(
        descriptor=descriptor,
        filenames=["weights.bin"],
        expected_sha256={"weights.bin": _ASSET_DIGEST},
    )
    manager.ensure(pin)  # local fake fetch + checksum verification + marker write
    return pin


def _asset_descriptor() -> BackendDescriptor:
    """A backend whose model asset carries a one-file integrity manifest."""
    return BackendDescriptor(
        name="ocr-ovis",
        capabilities=BackendCapabilities(
            supported_formats=["application/pdf"],
            model_asset=ModelAssetDescriptor(
                model_id="acme/model",
                model_revision="abc123",
                model_license="apache-2.0",
                code_license="apache-2.0",
                asset_license="cc-by-4.0",
                file_pins=(AssetFilePin(path="weights.bin", sha256=_ASSET_DIGEST),),
            ),
        ),
    )


def test_the_probe_downloader_never_fetches() -> None:
    """The probe's structural downloader fails loudly if verification ever fetches."""
    with pytest.raises(AssertionError, match="never downloads"):
        probe_module._NoFetch.download("acme/model", "abc123", "weights.bin", "somewhere")


def test_probe_skips_assets_without_an_integrity_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    """No file_pins -> nothing to verify -> absent (fail-safe), never a validation error."""
    descriptor = BackendDescriptor(
        name="ocr-manifestless",
        capabilities=BackendCapabilities(
            supported_formats=["application/pdf"],
            model_asset=ModelAssetDescriptor(
                model_id="acme/manifestless",
                model_revision="r1",
                model_license="apache-2.0",
                code_license="apache-2.0",
                asset_license="cc-by-4.0",
            ),
        ),
    )
    _patch_smi(monkeypatch, error=FileNotFoundError("nvidia-smi"))
    _patch_entry_points(monkeypatch, [descriptor])

    assert probe_environment().cached_assets == frozenset()


def _patch_entry_points(monkeypatch: pytest.MonkeyPatch, descriptors: list[BackendDescriptor]) -> list[str]:
    """Install fake entry points; returns every group the registry asked for."""
    points = [_EntryPoint(_FakeFactory(descriptor)) for descriptor in descriptors]
    requested: list[str] = []

    def _fake_entry_points(*, group: str) -> list[_EntryPoint]:
        requested.append(group)
        return points

    monkeypatch.setattr(registry_module, "entry_points", _fake_entry_points)
    return requested


def _patch_smi(
    monkeypatch: pytest.MonkeyPatch,
    *,
    stdout: str = "",
    returncode: int = 0,
    error: Exception | None = None,
) -> None:
    def _fake_run(*_args: object, **_kwargs: object) -> _Completed:
        if error is not None:
            raise error
        return _Completed(stdout=stdout, returncode=returncode)

    monkeypatch.setattr(probe_module, "run", _fake_run)


def test_constraints_reject_invalid_plan_inputs() -> None:
    with pytest.raises(ValidationError):
        constraints_from_environment(_environment(), max_passes=0)


def test_constraints_engines_override_and_backend_options() -> None:
    """``engines=`` overrides the probed set without re-probing; ``backend_options``
    reach the constraints (and therefore the cache key) verbatim.
    """
    derived = constraints_from_environment(_environment())
    assert derived.engines == frozenset({"tesseract"})  # the probe's answer

    restricted = constraints_from_environment(_environment(), engines=())
    assert restricted.engines == frozenset()  # caller restriction wins

    with_options = constraints_from_environment(_environment(), backend_options={"mineru": {"effort": "high", "parse_mode": "auto"}})
    assert with_options.backend_options == {"mineru": {"effort": "high", "parse_mode": "auto"}}
    assert constraints_from_environment(_environment()).backend_options == {}


# ── Bridge into RoutingConstraints ──────────────────────────────────────────────


def _environment(**overrides: object) -> EnvironmentInfo:
    base: dict[str, object] = {
        "backends": ("ocr-ovis",),
        "installed_extras": frozenset({"ocr", "pdf"}),
        "vram_budget_gb": 8.0,
        "offline": True,
        "engines": frozenset({"tesseract"}),
        "ocr_backends": ("ocr-ovis",),
    }
    base.update(overrides)
    return EnvironmentInfo.model_validate(base)
