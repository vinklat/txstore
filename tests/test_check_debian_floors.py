"""`scripts/check_debian_floors.py`: requirement checks against a faked version lookup."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError

import pytest
from helpers.scripts import load_script

check_debian_floors = load_script("check_debian_floors")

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


@pytest.mark.parametrize(
    ("requirements", "status", "output"),
    [
        pytest.param(["botocore>=1.43.54,<2"], 0, "floors: OK", id="within"),
        pytest.param(["requests>=2.32,<3"], 1, "requests 2.31.0 <3,>=2.32", id="below-floor"),
        pytest.param(None, 1, "lists no requirements", id="no-metadata"),
        pytest.param([], 1, "lists no requirements", id="empty-metadata"),
    ],
)
def test_check_debian_floors_main(
    requirements: list[str] | None,
    status: int,
    output: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Missing requirement metadata fails rather than passing as "floors: OK"."""
    monkeypatch.setattr(check_debian_floors, "requires", lambda _name: requirements)
    monkeypatch.setattr(check_debian_floors, "version", _version_of)
    assert check_debian_floors.main() == status
    assert output in capsys.readouterr().out
