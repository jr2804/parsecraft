"""The declared option surface: what a backend accepts, and what it rejects.

Every backend declares the constructor option keys it accepts (pc-23b), so an
option the backend does not know is an error instead of a silent no-op the
caller reads as success. The tests here pin three things: every built-in
backend declares, every declared key is accepted while its one-letter-short
typo is not, and a backend that declares nothing stays permissive so a
third-party backend keeps working.
"""

from __future__ import annotations

import importlib
import tomllib
from pathlib import Path

import pytest

from parsecraft.backends import BackendCapabilities, BackendConfig, BackendDescriptor, BackendError, BackendRegistry, DocumentBackend, default_registry
from parsecraft.backends.options import RESERVED_OPTION_KEYS, validate_options
from parsecraft.backends.registry import ENTRY_POINT_GROUP

_ROOT = Path(__file__).resolve().parents[2]
_BOGUS_KEY = "__definitely_not_an_option__"


def test_every_built_in_backend_declares_its_option_surface() -> None:
    """A backend that declares nothing is permissive, so silence would be the default.

    The built-ins must not be that backend: a new adapter without a declaration
    would silently drop every option it is given, which is the hole this bead
    closes.
    """
    for name, target in _project_entry_points().items():
        module_path, _, attribute = target.partition(":")
        module = importlib.import_module(module_path)
        factory = getattr(module, attribute)
        accepted = factory.descriptor.capabilities.accepted_options
        assert accepted is not None, f"{name} must declare the option keys it accepts"


def test_the_declared_backends_are_the_ones_the_registry_serves() -> None:
    """The declaration travels with the descriptor the registry hands out."""
    declared = _declared_backends()
    served = {descriptor.name: descriptor.capabilities.accepted_options for descriptor in default_registry.list_backends()}
    for name, accepted in declared.items():
        assert served.get(name) == accepted, name


def test_a_declared_option_is_accepted_and_its_typo_is_not() -> None:
    """One letter short is the typo users actually make.

    A table that never matches is exactly how liteparse's hole stayed
    invisible, so the typo has to be rejected AND the real key accepted.
    """
    for backend, accepted in _declared_backends().items():
        for key in accepted:
            assert key in accepted
            validate_options(backend, accepted, {key: True})  # the real key: no error
            typo = key[:-1]
            assert typo not in accepted, f"{typo!r} is itself a declared key"
            with pytest.raises(BackendError, match="unknown option"):
                validate_options(backend, accepted, {typo: True})


def test_an_unknown_option_raises_through_registry_create() -> None:
    """The library path fails too: the CLI must not be the only guard."""
    for backend in _declared_backends():
        with pytest.raises(BackendError) as raised:
            default_registry.create(backend, BackendConfig(name=backend, options={_BOGUS_KEY: True}))
        assert backend in str(raised.value)
        assert _BOGUS_KEY in str(raised.value)


def test_the_reserved_pipeline_key_is_accepted_by_every_backend() -> None:
    """The executor injects ``offline`` into every map, so every backend tolerates it."""
    for backend, accepted in _declared_backends().items():
        validate_options(backend, accepted, {"offline": True})


def _declared_backends() -> dict[str, tuple[str, ...]]:
    """Every built-in backend and the option keys it declares."""
    declared: dict[str, tuple[str, ...]] = {}
    for name, target in _project_entry_points().items():
        module_path, _, attribute = target.partition(":")
        module = importlib.import_module(module_path)
        factory = getattr(module, attribute)
        accepted = factory.descriptor.capabilities.accepted_options
        if accepted is not None:
            declared[name] = tuple(accepted)
    return declared


def _project_entry_points() -> dict[str, str]:
    """The project's OWN backend entry points, read from pyproject."""
    raw = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return dict(raw["project"]["entry-points"][ENTRY_POINT_GROUP])


def test_a_backend_that_declares_nothing_stays_permissive() -> None:
    """A third-party backend keeps working until it declares its own surface."""
    validate_options("third-party", None, {_BOGUS_KEY: True})


def test_the_registry_validates_before_the_factory_runs() -> None:
    """The error must not cost a model load: validation comes first."""
    calls: list[BackendConfig] = []

    class _Factory:
        descriptor = BackendDescriptor(
            name="declared",
            capabilities=BackendCapabilities(supported_formats=["text/plain"], accepted_options=("known",)),
        )

        def __call__(self, config: BackendConfig) -> DocumentBackend:
            calls.append(config)
            msg = "the factory must not run for an unknown option"
            raise AssertionError(msg)

    registry = BackendRegistry()
    registry.register("declared", _Factory())
    with pytest.raises(BackendError, match="unknown option 'unknown'"):
        registry.create("declared", BackendConfig(name="declared", options={"unknown": True}))
    assert calls == []


def test_the_reserved_keys_are_the_pipeline_ones() -> None:
    """One owner for the reserved set: the executor injects exactly these."""
    assert "offline" in RESERVED_OPTION_KEYS
    assert len(RESERVED_OPTION_KEYS) == 1
