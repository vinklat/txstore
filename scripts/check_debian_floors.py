"""Check txstore's runtime requirements against the installed distributions.

The Debian job installs txstore with `--no-deps`, so nothing else checks its floors and ceilings
against what apt installed → SETUP.md#dependency-policy. Not `pip check`: Debian pairs boto3 with a
newer botocore than boto3's own metadata allows, which it would flag.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterable
from importlib.metadata import PackageNotFoundError, requires, version

from packaging.requirements import Requirement


def check(requirements: Iterable[str], version_of: Callable[[str], str]) -> list[str]:
    """Return one line per requirement the installed version does not meet; extras are skipped.

    Args:
        requirements: Requirement strings, as `importlib.metadata.requires` returns them.
        version_of: Installed version of a distribution; raises `PackageNotFoundError` if absent.
    """
    failed = []
    for line in requirements:
        req = Requirement(line)
        if req.marker is not None and not req.marker.evaluate({"extra": ""}):
            continue
        try:
            installed = version_of(req.name)
        except PackageNotFoundError:
            failed.append(f"{req.name} missing {req.specifier}")
            continue
        if not req.specifier.contains(installed, prereleases=True):
            failed.append(f"{req.name} {installed} {req.specifier}")
    return failed


def main() -> int:
    requirements = requires("txstore")
    if not requirements:
        print("txstore's metadata lists no requirements to check")
        return 1
    failed = check(requirements, version)
    if failed:
        print("Installed versions outside txstore's requirements:", *failed, sep="\n")
        return 1
    print("floors: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
