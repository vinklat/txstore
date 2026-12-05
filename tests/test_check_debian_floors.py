"""`scripts/check_debian_floors.py`: requirement checks against a faked version lookup."""

from __future__ import annotations

import importlib.util
import sys
import types
from importlib.metadata import PackageNotFoundError
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "check_debian_floors.py"


def _load() -> types.ModuleType:
    name = "check_debian_floors"
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, _PATH)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


check_debian_floors = _load()

_INSTALLED = {"botocore": "1.43.60", "requests": "2.31.0"}


def _version_of(name: str) -> str:
    try:
        return _INSTALLED[name]
    except KeyError:
        raise PackageNotFoundError(name) from None


@pytest.mark.parametrize(
    ("requirement", "failed"),
    [
        pytest.param("botocore>=1.43.54,<2", [], id="within"),
        pytest.param("requests>=2.32,<3", ["requests 2.31.0 <3,>=2.32"], id="below-floor"),
        pytest.param("botocore<1.43", ["botocore 1.43.60 <1.43"], id="above-ceiling"),
        pytest.param("pyxattr>=0.8", ["pyxattr missing >=0.8"], id="missing"),
        pytest.param('pytest>=99; extra == "test"', [], id="extra-skipped"),
    ],
)
def test_check_debian_floors_check(requirement: str, failed: list[str]) -> None:
    assert check_debian_floors.check([requirement], _version_of) == failed
