"""Load a module from ``scripts/``, which is not an importable package (TESTING.md)."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def load_script(name: str) -> types.ModuleType:
    """Import ``scripts/<name>.py`` afresh as module `name`, registered in `sys.modules`."""
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod
