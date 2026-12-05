"""Shared pytest fixtures. Harness rules → TESTING.md."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from helpers import backends
from helpers.backends import backend_unavailable
from helpers.s3 import s3_bucket

from txstore import StorageS3

# Variables that change `make_storage` / `HistoryRetention.from_env` resolution.
_TXSTORE_VARS = (
    "TXSTORE_VERIFY_SSL",
    "TXSTORE_S3_ACCESS",
    "TXSTORE_S3_SECRET",
    "TXSTORE_S3_DEFAULT_ACL",
    "TXSTORE_S3_BUCKET_ACL",
    "TXSTORE_HISTORY_KEEP",
    "TXSTORE_HISTORY_MAX_AGE_DAYS",
)


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register ``--strict-backends``: a missing backend leg fails instead of skipping."""
    parser.addoption(
        "--strict-backends",
        action="store_true",
        help="fail, rather than skip, a test whose backend (moto server, xattrs) is missing",
    )


def pytest_configure(config: pytest.Config) -> None:
    """Hand the ``--strict-backends`` flag to the skip helper."""
    backends.STRICT = bool(config.getoption("--strict-backends"))


# Variables that pick botocore's profile or the CA store of either backend → CONFIG.md#tls-trust.
_PROFILE_AND_CA_VARS = (
    "AWS_PROFILE",
    "AWS_DEFAULT_PROFILE",
    "AWS_CA_BUNDLE",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
)
# Unset, botocore falls back to the files under ``~/.aws``.
_AWS_FILE_VARS = ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE")
# Set, it puts the caller's service model directories ahead of botocore's own.
_AWS_DATA_PATH_VAR = "AWS_DATA_PATH"
# Set, they turn on botocore's client-side monitoring, whose port is read at construction.
_AWS_CSM_VARS = ("AWS_CSM_ENABLED", "AWS_CSM_PORT", "AWS_CSM_HOST", "AWS_CSM_CLIENT_ID")
# Set, they route boto3 and requests through an outbound proxy, even to 127.0.0.1.
_PROXY_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)


@pytest.fixture(autouse=True)
def _isolate_txstore_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with no ``TXSTORE_*`` variable set, whatever the caller's shell holds."""
    for name in _TXSTORE_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _isolate_aws_and_ca_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test in us-east-1 with no AWS profile, files, data path, CA bundle, or proxy."""
    for name in (*_PROFILE_AND_CA_VARS, _AWS_DATA_PATH_VAR, *_AWS_CSM_VARS, *_PROXY_VARS):
        monkeypatch.delenv(name, raising=False)
    for name in _AWS_FILE_VARS:
        monkeypatch.setenv(name, os.devnull)
    # The moto server creates buckets in the default region; the caller's would break them.
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")


@pytest.fixture(scope="session")
def moto_server() -> Iterator[str]:
    """Spin up a single in-process ``moto`` server for the whole session.

    Yields:
        Endpoint URL (``http://127.0.0.1:<port>``) suitable for passing to
        ``StorageS3`` as its ``endpoint`` argument.
    """
    try:
        import moto.server as moto_server_module
    except ImportError:
        backend_unavailable("moto.server is not installed")
    server = moto_server_module.ThreadedMotoServer(port=0, verbose=False)
    server.start()
    assert server._server is not None
    port = server._server.socket.getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.stop()


@pytest.fixture
def storage_public_verify(moto_server: str) -> Iterator[StorageS3]:
    """A fresh bucket with a public default ACL and the post-PUT public probe on."""
    with s3_bucket(
        moto_server, bucket_acl="public-read", default_acl="public-read", verify_public_acl=True
    ) as s:
        yield s
