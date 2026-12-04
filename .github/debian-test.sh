#!/bin/sh
# Run the test suite on Debian's packaged dependencies → SETUP.md#dependency-policy.
# Every dependency comes from apt; pip installs only txstore itself, with no index.
set -eu

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends \
    python3 python3-venv python3-hatchling python3-packaging \
    python3-boto3 python3-botocore python3-requests python3-urllib3 \
    python3-pyxattr python3-moto python3-flask python3-flask-cors python3-responses \
    python3-pytest >/dev/null

python3 --version
python3 -m venv --system-site-packages /tmp/venv
/tmp/venv/bin/pip install --quiet --no-deps --no-index --no-build-isolation .

# --no-deps skips txstore's floors, so check them against what apt installed. Not `pip check`:
# Debian pairs boto3 with a newer botocore than boto3's own metadata allows, which it would flag.
/tmp/venv/bin/python - <<'EOF'
import sys
from importlib.metadata import requires, version

from packaging.requirements import Requirement

failed = []
for line in requires("txstore") or []:
    req = Requirement(line)
    if req.marker is not None and not req.marker.evaluate({"extra": ""}):
        continue
    installed = version(req.name)
    if not req.specifier.contains(installed, prereleases=True):
        failed.append(f"{req.name} {installed} {req.specifier}")
if failed:
    sys.exit("Debian versions below txstore's floors:\n" + "\n".join(failed))
print("floors: OK")
EOF

/tmp/venv/bin/python -m pytest -q -rs -p no:cacheprovider -o addopts=""
