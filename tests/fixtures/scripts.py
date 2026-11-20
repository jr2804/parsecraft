"""Load a repository script by path, the way Python imports a module.

`scripts/` (and `.config/mise/scripts/`) are not importable packages, so the
tests that exercise them load them from their path. The module MUST be
registered in ``sys.modules`` BEFORE it executes: ``@dataclass`` resolves a
class's annotations through ``sys.modules[cls.__module__]``, so a module that
is only half-loaded raises ``AttributeError: 'NoneType' object has no
attribute '__dict__'`` from ``dataclasses``. Python 3.14 made that lookup
unconditional for a slotted dataclass, but the recipe is correct on every
version — a module imported by hand is registered in ``sys.modules`` too.

One owner for the recipe, so the next script-backed test cannot forget it.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType


def load_script(name: str, path: Path) -> ModuleType:
    """Import the script at ``path`` under ``name`` and return the module.

    The module stays in ``sys.modules``, as a normal import would leave it,
    so a second call with the same name returns the same module. A script
    that raises while executing is removed again, so a later call retries
    instead of handing out a half-initialised module.
    """
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path} as {name!r}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[name]
        raise
    return module
