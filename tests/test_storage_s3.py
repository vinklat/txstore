"""Contract test for `StorageS3` against an in-process moto S3 server.

Required cases → `TESTING.md#required-coverage`.
"""

from __future__ import annotations

import io
import logging
import socket
import traceback
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import boto3.session
import pytest
from botocore.exceptions import (
    ClientError,
    ConfigParseError,
    EndpointConnectionError,
    InvalidConfigError,
    InvalidRegionError,
    ProfileNotFound,
    ResponseStreamingError,
    SSLError,
)
from botocore.response import StreamingBody
from helpers.s3 import (
    bare_if_match_only,
    client_error,
    expired_lock_body,
    is_public,
    patch_head,
    quoted_if_match_only,
    s3_bucket,
    s3_storage,
)
from helpers.storage import HISTORY_FILENAME, LOCK_FILENAME, FailingStream, Pipe
from urllib3.exceptions import ProtocolError
from urllib3.exceptions import SSLError as Urllib3SSLError

from txstore import (
    ObjectOperation,
    StorageException,
    StorageNotFoundException,
    StorageNull,
    StorageS3,
    StorageTooLargeException,
    StorageType,
    Timestamp,
    TransactionHistory,
    TransactionModel,
    calc_digests,
    maybe_transaction,
    parse_bucket_acl,
    parse_object_acl,
)


@pytest.fixture
def storage(moto_server: str) -> Iterator[StorageS3]:
    with s3_bucket(moto_server, bucket_acl="public-read") as s:
        yield s


def _put(s: StorageS3, path: str, data: bytes) -> None:
    """Convenience wrapper: put a regular object on a verify-public-acl=False fixture."""
    s.put(path, data)


# --------------------------------------------------------------------------- #
# Init / type
# --------------------------------------------------------------------------- #


def test_storage_s3_get_type(storage: StorageS3) -> None:
    assert storage.get_type() is StorageType.s3


def test_storage_s3_repr_contains_endpoint(storage: StorageS3) -> None:
    r = repr(storage)
    assert storage.endpoint in r
    assert storage.bucket in r


def test_storage_s3_drops_endpoint_userinfo_on_direct_construction(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.DEBUG, logger="txstore.storage_s3"):
        storage = StorageS3(
            "https://u:hunter2@s3.example.invalid", "b", "ak", "sk", verify_public_acl=False
        )
    assert storage.endpoint == "https://s3.example.invalid"
    assert "s3.example.invalid" in repr(storage)
    assert "hunter2" not in repr(storage) + caplog.text


def test_storage_s3_keeps_the_endpoint_path_parameters() -> None:
    storage = StorageS3(
        "https://s3.example.invalid/p;v=1", "b", "ak", "sk", verify_public_acl=False
    )
    assert storage.endpoint == "https://s3.example.invalid/p;v=1"


@pytest.mark.parametrize(
    "endpoint",
    ["https://u:p@[hunter2]/x", "https://u:hunter2\uff20x@s3.example.invalid"],
    ids=["bracketed-host", "nfkc"],
)
def test_storage_s3_refuses_an_endpoint_that_does_not_parse_without_naming_it(
    endpoint: str,
) -> None:
    with pytest.raises(ValueError, match="authority does not parse") as raised:
        StorageS3(endpoint, "b", "ak", "sk", verify_public_acl=False)
    assert "hunter2" not in "".join(traceback.format_exception_only(raised.value))
    assert raised.value.__context__ is None


@pytest.mark.parametrize("endpoint", ["https://", "https://u:hunter2@:9000"], ids=["empty", "port"])
def test_storage_s3_refuses_an_endpoint_without_host(endpoint: str) -> None:
    """Refused before botocore, whose `ValueError` would name the endpoint → STORAGE.md."""
    with pytest.raises(StorageException, match="Invalid S3 endpoint") as raised:
        StorageS3(endpoint, "b", "ak", "sk", verify_public_acl=False)
    assert "hunter2" not in str(raised.value)


@pytest.mark.parametrize(
    "endpoint", ["https://s3.example.invalid/?tok=hunter2", "https://s3.example.invalid#hunter2"]
)
def test_storage_s3_refuses_an_endpoint_with_a_query_or_fragment(endpoint: str) -> None:
    """botocore would echo the endpoint, query included, in every connection error."""
    with pytest.raises(ValueError, match="query or fragment") as raised:
        StorageS3(endpoint, "b", "ak", "sk", verify_public_acl=False)
    assert "hunter2" not in str(raised.value)


def _offline_storage(**kwargs: Any) -> StorageS3:
    """A `StorageS3` that is built but never sends a request."""
    return StorageS3("https://s3.example.invalid", "b", "ak", "sk", **kwargs)


def _tls_verify(storage: StorageS3) -> bool | str:
    """The verify value botocore's HTTP session sends every request with.

    Reads botocore internals on purpose: no public attribute exposes the resolved CA store, and
    this is what catches a botocore upgrade that changes the lookup → CONFIG.md#tls-trust. Certifi
    shows as True: botocore picks it later, per request.
    """
    verify: bool | str = storage._s3_client._client._endpoint.http_session._verify  # type: ignore[attr-defined]
    return verify


def _use_aws_config(text: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point botocore at an AWS config file holding `text`."""
    config = tmp_path / "aws-config"
    config.write_text(text)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))


def _use_aws_env(
    env: dict[str, str], config: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Set `env` and, when given, an AWS config file holding `config`."""
    if config is not None:
        _use_aws_config(config, tmp_path, monkeypatch)
    for name, value in env.items():
        monkeypatch.setenv(name, value)


_PROFILES = "[default]\nca_bundle = /default.pem\n[profile corp]\nca_bundle = /corp.pem\n"


@pytest.mark.parametrize(
    ("env", "config", "expected"),
    [
        pytest.param({}, None, True, id="certifi"),
        pytest.param({"AWS_CA_BUNDLE": "/aws.pem"}, None, "/aws.pem", id="aws-ca-bundle"),
        pytest.param(
            {"REQUESTS_CA_BUNDLE": "/requests.pem"}, None, "/requests.pem", id="requests-ca-bundle"
        ),
        pytest.param({}, _PROFILES, "/default.pem", id="config-ca-bundle"),
        pytest.param(
            {"AWS_CA_BUNDLE": "/aws.pem", "REQUESTS_CA_BUNDLE": "/requests.pem"},
            None,
            "/aws.pem",
            id="aws-over-requests",
        ),
        pytest.param({"AWS_CA_BUNDLE": "/aws.pem"}, _PROFILES, "/aws.pem", id="aws-over-config"),
        pytest.param(
            {"REQUESTS_CA_BUNDLE": "/requests.pem"},
            _PROFILES,
            "/default.pem",
            id="config-over-requests",
        ),
        pytest.param({"AWS_PROFILE": "corp"}, _PROFILES, "/corp.pem", id="aws-profile"),
        pytest.param(
            {"AWS_PROFILE": "default", "AWS_DEFAULT_PROFILE": "corp"},
            _PROFILES,
            "/corp.pem",
            id="default-profile-over-profile",
        ),
        pytest.param(
            {"CURL_CA_BUNDLE": "/curl.pem", "SSL_CERT_FILE": "/ssl.pem"},
            None,
            True,
            id="curl-and-ssl-cert-file-ignored",
        ),
    ],
)
def test_storage_s3_follows_the_botocore_ca_lookup(
    env: dict[str, str],
    config: str | None,
    expected: bool | str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The S3 CA lookup order, with static keys → CONFIG.md#tls-trust."""
    _use_aws_env(env, config, tmp_path, monkeypatch)
    assert _tls_verify(_offline_storage()) == expected


def test_storage_s3_verify_false_outranks_a_ca_bundle_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """botocore reads the CA bundle variables only for None, so False stays off."""
    monkeypatch.setenv("AWS_CA_BUNDLE", "/aws.pem")
    assert _tls_verify(_offline_storage(verify=False)) is False


def test_storage_s3_reads_the_aws_config_file_on_each_construction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An edit to the config file reaches the next construction → CONFIG.md#tls-trust."""
    _use_aws_config("[default]\nca_bundle = /first.pem\n", tmp_path, monkeypatch)
    assert _tls_verify(_offline_storage()) == "/first.pem"
    _use_aws_config("[default]\nca_bundle = /second.pem\n", tmp_path, monkeypatch)
    assert _tls_verify(_offline_storage()) == "/second.pem"


@pytest.mark.parametrize("verify", [True, False], ids=["verify", "no-verify"])
@pytest.mark.parametrize(
    ("env", "config", "cause"),
    [
        pytest.param(
            {"AWS_PROFILE": "txstore-missing"}, None, ProfileNotFound, id="unknown-profile"
        ),
        pytest.param({}, "not an ini file\n", ConfigParseError, id="unparseable-config"),
        pytest.param(
            {"AWS_DEFAULT_REGION": "us east 1"}, None, InvalidRegionError, id="invalid-region"
        ),
        pytest.param(
            {"AWS_CSM_ENABLED": "true", "AWS_CSM_PORT": "not-a-port"},
            None,
            ValueError,
            id="invalid-csm-port",
        ),
    ],
)
def test_storage_s3_refuses_a_bad_aws_environment(
    env: dict[str, str],
    config: str | None,
    cause: type[Exception],
    verify: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chained, not raw, whatever `verify` is → STORAGE.md#construction."""
    _use_aws_env(env, config, tmp_path, monkeypatch)
    with pytest.raises(StorageException, match="Error configuring S3 client") as raised:
        _offline_storage(verify=verify)
    assert isinstance(raised.value.__cause__, cause)


_EMPTY_CA_BUNDLES = [
    pytest.param({"AWS_CA_BUNDLE": ""}, None, id="empty-aws-ca-bundle"),
    pytest.param({"AWS_CA_BUNDLE": "  "}, None, id="blank-aws-ca-bundle"),
    pytest.param({"REQUESTS_CA_BUNDLE": ""}, None, id="empty-requests-ca-bundle"),
    pytest.param({}, "[default]\nca_bundle =\n", id="empty-config-ca-bundle"),
    pytest.param(
        {"AWS_CA_BUNDLE": "", "REQUESTS_CA_BUNDLE": "/requests.pem"},
        None,
        id="empty-aws-over-requests",
    ),
]


@pytest.mark.parametrize(("env", "config"), _EMPTY_CA_BUNDLES)
def test_storage_s3_refuses_an_empty_ca_bundle_when_verifying(
    env: dict[str, str], config: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first setting wins even when empty → STORAGE.md#construction.

    Guards the botocore floor → pyproject.toml.
    """
    _use_aws_env(env, config, tmp_path, monkeypatch)
    with pytest.raises(StorageException, match="Error configuring S3 client") as raised:
        _offline_storage()
    assert isinstance(raised.value.__cause__, InvalidConfigError)


@pytest.mark.parametrize(("env", "config"), _EMPTY_CA_BUNDLES)
def test_storage_s3_ignores_an_empty_ca_bundle_without_verifying(
    env: dict[str, str], config: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With `verify_ssl` false botocore looks up no CA setting → CONFIG.md#tls-trust."""
    _use_aws_env(env, config, tmp_path, monkeypatch)
    assert _tls_verify(_offline_storage(verify=False)) is False


@pytest.fixture
def tcp_listener() -> Iterator[int]:
    """A local port that accepts TCP connections and never answers."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        yield server.getsockname()[1]


def test_storage_s3_wraps_a_ca_bundle_path_that_does_not_resolve(
    tcp_listener: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """botocore opens the bundle at a new HTTPS connection → STORAGE.md#construction."""
    monkeypatch.setenv("AWS_CA_BUNDLE", str(tmp_path / "missing.pem"))
    storage = StorageS3(f"https://127.0.0.1:{tcp_listener}", "b", "ak", "sk")
    with pytest.raises(StorageException, match="Error reading S3 object") as raised:
        storage.get("k")
    assert isinstance(raised.value.__cause__, SSLError)


def test_storage_s3_constructor_wraps_a_ca_bundle_path_that_does_not_resolve(
    tcp_listener: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``create_bucket`` sends the constructor's request → STORAGE.md#construction."""
    monkeypatch.setenv("AWS_CA_BUNDLE", str(tmp_path / "missing.pem"))
    with pytest.raises(StorageException, match="Error checking S3 bucket") as raised:
        StorageS3(f"https://127.0.0.1:{tcp_listener}", "b", "ak", "sk", create_bucket=True)
    assert isinstance(raised.value.__cause__, SSLError)


def test_storage_s3_neither_reads_nor_changes_the_default_boto3_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """→ CONFIG.md#tls-trust."""
    default = boto3.session.Session(region_name="eu-west-1")
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", default)
    storage = _offline_storage()
    assert storage._s3_client._client.meta.region_name == "us-east-1"
    assert boto3.DEFAULT_SESSION is default


# --------------------------------------------------------------------------- #
# put / get / exists
# --------------------------------------------------------------------------- #


def test_storage_s3_put_then_get_roundtrip(storage: StorageS3) -> None:
    _put(storage, "foo.txt", b"hello")
    assert storage.get("foo.txt") == b"hello"
    assert storage.exists("foo.txt")


def test_storage_s3_exists_false_for_missing(storage: StorageS3) -> None:
    assert not storage.exists("missing.txt")


@pytest.mark.parametrize("prefix", [None, "a"], ids=["unprefixed", "prefixed"])
@pytest.mark.parametrize("in_transaction", [False, True], ids=["plain", "transaction"])
@pytest.mark.parametrize("path", ["", "pool/", "pool//", "pool/.", "pool/.."])
@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda s, path: s.get(path), id="get"),
        pytest.param(lambda s, path: s.get_stream(path), id="get_stream"),
        pytest.param(lambda s, path: s.get_metadata(path), id="get_metadata"),
        pytest.param(lambda s, path: s.get_digests(path), id="get_digests"),
        pytest.param(lambda s, path: s.verify_public(path), id="verify_public"),
        pytest.param(lambda s, path: s.copy(path, "dst"), id="copy"),
        pytest.param(lambda s, path: s.transfer(path, StorageNull(), "dst"), id="transfer"),
    ],
)
def test_storage_s3_a_folder_marker_names_no_object(
    moto_server: str,
    prefix: str | None,
    in_transaction: bool,
    path: str,
    call: Callable[[StorageS3, str], object],
) -> None:
    """Reads agree with `exists`, even where a marker key would answer → STORAGE.md."""
    with s3_bucket(moto_server, prefix=prefix) as storage:
        if marker := storage._obj_full(path):
            storage._s3_client.object_put(storage.bucket, marker, b"MARKER")
        if in_transaction:
            storage.transaction_begin()
        assert not storage.exists(path)
        with pytest.raises(StorageNotFoundException, match="names no object"):
            call(storage, path)


@pytest.mark.parametrize("prefix", [None, "a"], ids=["unprefixed", "prefixed"])
def test_storage_s3_listings_leave_out_folder_markers(moto_server: str, prefix: str | None) -> None:
    """Every listed path reads, and a commit leaves the markers alone → STORAGE.md#storage-abi."""
    with s3_bucket(moto_server, prefix=prefix) as storage:
        storage.put("pool/x", b"x")
        markers = {key for path in ("", "pool/", "pool//") if (key := storage._obj_full(path))}
        for key in markers:
            storage._s3_client.object_put(storage.bucket, key, b"MARKER")
        assert storage.list() == ["pool/x"]
        assert storage.list_sizes() == {"pool/x": 1}

        storage.transaction_begin()
        storage.put("pool/y", b"yy")
        assert storage.list_sizes() == {"pool/x": 1, "pool/y": 2}
        assert {path: len(storage.get(path)) for path in storage.list()} == storage.list_sizes()
        storage.transaction_commit()

        assert sorted(storage.list()) == ["pool/x", "pool/y"]
        assert markers <= {key for key, _ in storage._s3_client.bucket_list(storage.bucket)}


def test_storage_s3_get_missing_raises(storage: StorageS3) -> None:
    with pytest.raises(StorageNotFoundException, match="not found"):
        storage.get("missing.txt")
    assert storage.metrics.read_errors_total == 1


def test_storage_s3_get_stream_missing_raises_not_found(storage: StorageS3) -> None:
    with pytest.raises(StorageNotFoundException, match="not found"):
        storage.get_stream("missing.txt")
    assert storage.metrics.read_errors_total == 1


def test_storage_s3_metrics_on_put_and_get(storage: StorageS3) -> None:
    _put(storage, "a.bin", b"abcd")
    storage.get("a.bin")
    assert storage.metrics.write_objects_total == 1
    assert storage.metrics.write_bytes == 4
    assert storage.metrics.read_objects_total == 1
    assert storage.metrics.read_bytes == 4


# --------------------------------------------------------------------------- #
# put_stream / get_stream
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("seekable", [True, False], ids=["seekable", "pipe"])
def test_storage_s3_put_stream_counts_the_written_bytes(storage: StorageS3, seekable: bool) -> None:
    body = b"x" * 5000
    stream = io.BytesIO(body) if seekable else Pipe(body)

    storage.put_stream("s.bin", stream)  # type: ignore[arg-type]

    assert storage.metrics.write_bytes == 5000
    assert storage.get("s.bin") == body


def test_storage_s3_put_stream_counts_only_the_unread_rest(storage: StorageS3) -> None:
    stream = io.BytesIO(b"headbody")
    stream.read(4)

    storage.put_stream("s.bin", stream)

    assert storage.metrics.write_bytes == 4
    assert storage.get("s.bin") == b"body"


def test_storage_s3_put_stream_then_get_stream(storage: StorageS3) -> None:
    storage.put_stream("s.bin", io.BytesIO(b"streamed"))
    stream = storage.get_stream("s.bin")
    assert stream.read() == b"streamed"


class _BrokenBody(io.BytesIO):
    """A response body whose connection drops mid-read, as botocore reports it."""

    def read(self, size: int | None = -1) -> bytes:
        raise ResponseStreamingError(error=ProtocolError("Connection broken"))


@pytest.mark.parametrize(
    "read",
    [lambda s: s.get("a.txt"), lambda s: s.get_stream("a.txt").read(4)],
    ids=["get", "get_stream"],
)
def test_storage_s3_maps_a_body_read_failure(
    storage: StorageS3, read: Callable[[StorageS3], bytes]
) -> None:
    """→ STORAGE.md#storage-abi: a read error on the body is a `StorageException`."""
    _put(storage, "a.txt", b"data")
    with (
        patch.object(storage._s3_client, "object_get_stream", return_value=_BrokenBody()),
        pytest.raises(StorageException, match="Error reading S3 object a.txt") as excinfo,
    ):
        read(storage)
    assert isinstance(excinfo.value.__cause__, ResponseStreamingError)
    assert storage.metrics.read_errors_total == 1


def test_storage_s3_get_stream_does_not_seek(storage: StorageS3) -> None:
    _put(storage, "a.txt", b"data")
    with storage.get_stream("a.txt") as fp:
        assert not fp.seekable()
        with pytest.raises(io.UnsupportedOperation):
            fp.seek(0)
        with pytest.raises(io.UnsupportedOperation):
            fp.tell()
        with pytest.raises(io.UnsupportedOperation):
            fp.fileno()


# --------------------------------------------------------------------------- #
# list
# --------------------------------------------------------------------------- #


def test_storage_s3_list_returns_only_regular_keys(storage: StorageS3) -> None:
    _put(storage, "a.txt", b"a")
    _put(storage, "sub/b.txt", b"b")
    assert set(storage.list()) == {"a.txt", "sub/b.txt"}


def test_storage_s3_list_with_prefix(moto_server: str) -> None:
    with s3_bucket(moto_server, prefix="repo/factory") as s:
        s.put("a.txt", b"a")
        assert set(s.list()) == {"a.txt"}
        assert s.get("a.txt") == b"a"


def test_storage_s3_prefix_sees_no_sibling_prefix_keys(storage: StorageS3) -> None:
    def at(prefix: str) -> StorageS3:
        return s3_storage(storage.endpoint, storage.bucket, prefix=prefix)

    pkg, pkg2 = at("pkg"), at("pkg2")
    pkg.put("a.deb", b"a")
    storage.put("pkgfoo.txt", b"x")
    with maybe_transaction(pkg2):
        pkg2.put("b.deb", b"b")
        pkg2.put("b.deb", b"c")

    assert pkg.list() == ["a.deb"]
    assert pkg.list_sizes() == {"a.deb": 1}
    assert pkg.hidden_objects() == []
    assert pkg.find_orphaned_footmarks([]) == []


def test_storage_s3_prefix_trailing_slash_reaches_the_same_keys(storage: StorageS3) -> None:
    """`dir/` and `dir` name one key space, so neither sees the other's footmarks as orphans."""
    plain = s3_storage(storage.endpoint, storage.bucket, prefix="dir")
    slashed = s3_storage(storage.endpoint, storage.bucket, prefix="dir/")
    with maybe_transaction(slashed):
        slashed.put("a.txt", b"a")
        slashed.put("a.txt", b"b")

    assert slashed.prefix == "dir"
    assert plain.list() == ["a.txt"]
    assert plain.get("a.txt") == b"b"
    assert plain.find_orphaned_footmarks([]) == slashed.find_orphaned_footmarks([])


@pytest.mark.parametrize("prefix", [None, "repo"])
@pytest.mark.parametrize("staged", [False, True])
def test_storage_s3_list_sizes_sends_the_listing_requests_of_list(
    storage: StorageS3, prefix: str | None, staged: bool
) -> None:
    """Sizes come from one paginated listing → STORAGE.md#storage-abi."""
    rooted = s3_storage(storage.endpoint, storage.bucket, prefix=prefix)
    expected = {f"d/{i}.deb": i for i in range(5)}
    for path, size in expected.items():
        rooted.put(path, b"x" * size)
    if staged:
        rooted.transaction_begin()
        rooted.put("d/0.deb", b"staged")
        expected["d/0.deb"] = 6
    events = rooted._s3_client._client.meta.events
    sent: list[str] = []

    def two_keys_a_page(params: dict[str, Any], **_: Any) -> None:
        params["MaxKeys"] = 2

    def record(model: Any, **_: Any) -> None:
        sent.append(model.name)

    events.register("before-parameter-build.s3.ListObjects", two_keys_a_page)
    events.register("before-call.s3", record)

    assert sorted(rooted.list()) == sorted(expected)
    listing = sent.copy()
    sent.clear()

    assert rooted.list_sizes() == expected
    assert sent == listing
    assert len(sent) >= 3  # Paginated.
    assert set(sent) == {"ListObjects"}


@pytest.mark.parametrize("prefix", ["", "/", "//"])
def test_storage_s3_empty_prefix_is_the_bucket_root(storage: StorageS3, prefix: str) -> None:
    """An empty or slash-only prefix is no prefix, not keys starting with `/`."""
    rooted = s3_storage(storage.endpoint, storage.bucket, prefix=prefix)
    rooted.put("a.txt", b"a")

    assert rooted.prefix is None
    assert storage.list() == ["a.txt"]


@pytest.mark.parametrize("prefix", ["/x", "a//b"])
def test_storage_s3_prefix_with_an_empty_segment_raises(moto_server: str, prefix: str) -> None:
    with pytest.raises(ValueError, match="empty segment"):
        s3_storage(moto_server, "test", prefix=prefix)


# --------------------------------------------------------------------------- #
# delete / copy / move
# --------------------------------------------------------------------------- #


def test_storage_s3_delete_removes_object(storage: StorageS3) -> None:
    _put(storage, "d.txt", b"x")
    storage.delete("d.txt")
    assert not storage.exists("d.txt")


def test_storage_s3_copy_creates_destination(storage: StorageS3) -> None:
    _put(storage, "src.txt", b"data")
    storage.copy("src.txt", "dst.txt")
    assert storage.get("dst.txt") == b"data"
    assert storage.exists("src.txt")


# --------------------------------------------------------------------------- #
# mkdir / rmdir / format
# --------------------------------------------------------------------------- #


def test_storage_s3_mkdir_rmdir_noop(storage: StorageS3) -> None:
    # These are no-ops on S3 but must not raise.
    storage.mkdir("anything")
    storage.rmdir("anything")


def test_storage_s3_format_recreates_bucket(storage: StorageS3) -> None:
    _put(storage, "before.txt", b"x")
    storage.format()
    assert storage.list() == []


@pytest.mark.parametrize(
    ("call", "op"),
    [
        pytest.param(StorageS3.format, "format", id="format"),
        pytest.param(StorageS3.delete_bucket, "delete bucket", id="delete"),
    ],
)
def test_storage_s3_format_and_delete_bucket_refuse_a_prefix(
    moto_server: str, call: Callable[[StorageS3], None], op: str
) -> None:
    """The bucket holds keys outside the prefix, which a delete would take with it."""
    with s3_bucket(moto_server, prefix="a") as prefixed:
        sibling = s3_storage(moto_server, prefixed.bucket, prefix="b")
        sibling.put("y.txt", b"y")
        with pytest.raises(StorageException, match=f"Refusing to {op} .* prefixed storage"):
            call(prefixed)
        assert sibling.get("y.txt") == b"y"


# --------------------------------------------------------------------------- #
# ACL preservation across `copy()` and `put`
# --------------------------------------------------------------------------- #
#
# `S3Client.object_copy` maps the source's group grants to a canned ACL on the
# destination, or applies the sidecar's ACL inside a transaction
# → STORAGE.md#s3-acl-rules. The first test locks the public-read carry-over;
# the second guards against spuriously granting public-read when the source is
# private.


def test_copy_preserves_public_read_acl(storage: StorageS3) -> None:
    storage.put("src.txt", b"data", acl="public-read")
    storage.copy("src.txt", "dst.txt")
    assert is_public(storage, "dst.txt")


def test_copy_source_without_public_acl_does_not_grant_public(moto_server: str) -> None:
    # Use a private bucket (no `bucket_acl="public-read"`) so objects do not
    # inherit a public grant by default.
    with s3_bucket(moto_server) as s:
        s.put("src.txt", b"data")
        assert not is_public(s, "src.txt")
        s.copy("src.txt", "dst.txt")
        assert not is_public(s, "dst.txt")


@pytest.mark.parametrize(
    ("put_acl", "add_acl", "logged"),
    [
        pytest.param("public-read", None, "public-read", id="kept-group-acl"),
        pytest.param("private", None, "none sent", id="no-group-acl"),
        pytest.param("private", "public-read", "public-read", id="explicit"),
    ],
)
def test_add_metadata_logs_the_acl_the_rewrite_sends(
    moto_server: str,
    caplog: pytest.LogCaptureFixture,
    put_acl: str,
    add_acl: str | None,
    logged: str,
) -> None:
    # A private bucket, so a private object has no group canned ACL to send (issue #24).
    with s3_bucket(moto_server) as s:
        s.put("a.txt", b"x", acl=put_acl)
        with caplog.at_level(logging.DEBUG, logger="txstore.storage_s3"):
            s.add_metadata("a.txt", {"k": "v"}, acl=add_acl)
    messages = [r.getMessage() for r in caplog.records if r.name == "txstore.storage_s3"]
    assert messages == [
        "S3 add metadata keys ['k'] to a.txt...",
        f"S3 rewrite metadata of a.txt (acl={logged})...",
    ]


def test_put_records_acl_in_sidecar_inside_a_transaction(storage: StorageS3) -> None:
    storage.transaction_begin()
    storage.put("a.txt", b"x", acl="bucket-owner-full-control")
    put_key = storage._add_footmark(storage._obj_full("a.txt"), ObjectOperation.PUT)
    assert storage._acls.get(put_key) == "bucket-owner-full-control"


def test_put_without_an_acl_inside_a_transaction_records_nothing(storage: StorageS3) -> None:
    storage.transaction_begin()
    storage.put("a.txt", b"x", acl=None)
    assert storage._acls == {}


def test_put_outside_a_transaction_leaves_the_sidecar_empty(storage: StorageS3) -> None:
    storage.put("a.txt", b"x", acl="public-read")
    assert storage._acls.get(storage._obj_full("a.txt")) is None


def test_reserved_write_inside_a_transaction_leaves_the_sidecar_empty(storage: StorageS3) -> None:
    """A reserved write bypasses the overlay, so it carries no per-transaction ACL."""
    storage.transaction_begin()
    storage._obj_put_reserved(HISTORY_FILENAME, b"[]")
    assert storage._acls.get(storage._obj_full(HISTORY_FILENAME)) is None


def test_transaction_begin_clears_the_sidecar(storage: StorageS3) -> None:
    storage.transaction_begin()
    storage.put("a.txt", b"x", acl="public-read")
    storage.transaction_commit()
    storage.transaction_begin()
    assert storage._acls.get(storage._obj_full("a.txt")) is None


def test_verify_public_passes_for_a_public_object(storage_public_verify: StorageS3) -> None:
    storage_public_verify.put("pub.txt", b"x")
    storage_public_verify.verify_public("pub.txt")


def test_verify_public_in_a_transaction_probes_the_staged_write(storage: StorageS3) -> None:
    """The committed original is private; the staged public write is what gets checked."""
    storage.put("a.txt", b"old", acl="private")
    storage.transaction_begin()
    storage.put("a.txt", b"new", acl="public-read")
    storage.verify_public("a.txt")
    storage.transaction_discard()
    with pytest.raises(StorageException, match="has not public ACL"):
        storage.verify_public("a.txt")


def test_verify_public_raises_for_a_path_marked_for_deletion(storage: StorageS3) -> None:
    storage.put("a.txt", b"x", acl="public-read")
    storage.transaction_begin()
    storage.delete("a.txt")
    with pytest.raises(StorageException, match="marked for deletion"):
        storage.verify_public("a.txt")


def test_verify_public_raises_for_a_private_object(storage: StorageS3) -> None:
    storage.put("priv.txt", b"x", acl="private")
    with pytest.raises(StorageException, match="has not public ACL"):
        storage.verify_public("priv.txt")


def test_verify_public_of_a_missing_key_is_not_found(storage: StorageS3) -> None:
    """A missing key answers as `get_metadata` does, at once → STORAGE.md#s3-acl-rules."""
    with pytest.raises(StorageNotFoundException, match="not found"):
        storage.verify_public("missing.txt")


def test_put_with_a_non_public_acl_skips_the_public_probe(
    storage_public_verify: StorageS3,
) -> None:
    """Only a `public-read` / `public-read-write` write is probed → STORAGE.md#s3-acl-rules."""
    storage_public_verify.put("priv.txt", b"x", acl="private")
    assert storage_public_verify.get("priv.txt") == b"x"
    assert storage_public_verify.metrics.write_errors_total == 0


def test_put_that_is_not_public_raises_and_counts_a_write_error(
    storage_public_verify: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner_only = [{"Grantee": {"Type": "CanonicalUser", "ID": "o"}, "Permission": "FULL_CONTROL"}]
    monkeypatch.setattr(
        storage_public_verify._s3_client, "object_get_acl", lambda _bucket, _key: owner_only
    )
    with pytest.raises(StorageException, match="has not public ACL"):
        storage_public_verify.put("pub.txt", b"x")
    assert storage_public_verify.metrics.write_errors_total == 1


@pytest.mark.parametrize(
    ("code", "match"),
    [("NoSuchKey", "pub.txt: object vanished after write"), ("AccessDenied", "Error reading ACL")],
)
def test_put_whose_public_probe_fails_is_a_backend_error(
    storage_public_verify: StorageS3, monkeypatch: pytest.MonkeyPatch, code: str, match: str
) -> None:
    """A put names its object, so a 404 probe is no missing object → STORAGE.md#s3-acl-rules."""
    calls: list[str] = []

    def refuse(_bucket: str, key: str) -> object:
        calls.append(key)
        raise client_error(code)

    monkeypatch.setattr(storage_public_verify._s3_client, "object_get_acl", refuse)
    with pytest.raises(StorageException, match=match) as raised:
        storage_public_verify.put("pub.txt", b"x")
    assert type(raised.value) is StorageException
    assert calls == ["pub.txt"]


def test_put_in_a_transaction_probes_the_staged_footmark(storage_public_verify: StorageS3) -> None:
    """The original is untouched until commit, so probing it would check the wrong object."""
    model = storage_public_verify.transaction_begin()
    probed: list[str] = []
    real = storage_public_verify._s3_client.object_get_acl

    def spy(bucket: str, key: str) -> Any:
        probed.append(key)
        return real(bucket, key)

    with patch.object(storage_public_verify._s3_client, "object_get_acl", side_effect=spy):
        storage_public_verify.put("pub.txt", b"x")
    staged = storage_public_verify._add_footmark(
        storage_public_verify._obj_full("pub.txt"), ObjectOperation.PUT
    )
    assert probed == [staged]
    assert model.footmarks[ObjectOperation.PUT.value] in staged
    storage_public_verify.transaction_discard()


@pytest.mark.parametrize(
    "error",
    [
        # A dropped connection in a caller's own HTTP body: not a backend error.
        ProtocolError("Connection broken: IncompleteRead"),
        ValueError("caller stream bug"),
        StorageException("source read failed"),
    ],
    ids=["urllib3", "other", "storage"],
)
def test_put_stream_wraps_a_failing_source_and_counts_one_write_error(
    storage: StorageS3, error: Exception
) -> None:
    with pytest.raises(StorageException) as raised:
        storage.put_stream("out.bin", FailingStream(error=error))  # type: ignore[arg-type]
    assert storage.metrics.write_errors_total == 1
    assert not storage.exists("out.bin")
    if isinstance(error, StorageException):
        assert raised.value is error


def test_create_bucket_is_a_no_op_when_the_bucket_exists(storage: StorageS3) -> None:
    storage.put("keep.txt", b"x")
    storage.create_bucket()
    assert storage.get("keep.txt") == b"x"


def test_delete_bucket_is_a_no_op_when_the_bucket_is_missing(storage: StorageS3) -> None:
    storage.delete_bucket()
    assert storage.exists_bucket() is False
    storage.delete_bucket()


# --------------------------------------------------------------------------- #
# _obj_exists error handling (classifiers → tests/test_s3_errors.py)
# --------------------------------------------------------------------------- #


def test_obj_exists_404_returns_false(storage: StorageS3, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        storage._s3_client,
        "object_head",
        lambda b, k: (_ for _ in ()).throw(client_error("404")),
    )
    assert storage._obj_exists("any.txt") is False


def test_obj_exists_http_404_without_code_returns_false(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        storage._s3_client,
        "object_head",
        lambda b, k: (_ for _ in ()).throw(client_error("", status=404)),
    )
    assert storage._obj_exists("any.txt") is False


def test_obj_exists_nosuchkey_returns_false(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        storage._s3_client,
        "object_head",
        lambda b, k: (_ for _ in ()).throw(client_error("NoSuchKey")),
    )
    assert storage._obj_exists("any.txt") is False


def test_obj_exists_notfound_returns_false(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        storage._s3_client,
        "object_head",
        lambda b, k: (_ for _ in ()).throw(client_error("NotFound")),
    )
    assert storage._obj_exists("any.txt") is False


def test_obj_get_reserved_returns_none_only_for_a_missing_key(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused read is a failure, never an absent history file."""
    assert storage._obj_get_reserved(".transactions.json") is None
    exc = client_error("AccessDenied", status=403)
    monkeypatch.setattr(
        storage._s3_client, "object_get_with_etag", lambda b, k: (_ for _ in ()).throw(exc)
    )
    with pytest.raises(StorageException, match="Error reading S3 object") as exc_info:
        storage._obj_get_reserved(".transactions.json")
    assert exc_info.value.__cause__ is exc


@pytest.mark.parametrize("read", [StorageS3.get, StorageS3.get_metadata])
def test_a_5xx_with_a_not_found_code_is_a_failed_read_not_a_missing_object(
    storage: StorageS3, read: Callable[[StorageS3, str], object]
) -> None:
    storage.put("a.txt", b"x")
    exc = client_error("NoSuchKey", status=503)
    with (
        patch.object(storage._s3_client, "object_get_stream", side_effect=exc),
        patch.object(storage._s3_client, "object_get_metadata", side_effect=exc),
        pytest.raises(StorageException, match="Error reading S3 object") as raised,
    ):
        read(storage, "a.txt")
    assert type(raised.value) is StorageException


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(Urllib3SSLError("broken body"), id="tls-passed-through"),
        pytest.param(ProtocolError("broken body"), id="protocol-translated"),
    ],
)
def test_obj_get_reserved_maps_a_failure_in_the_body(storage: StorageS3, exc: Exception) -> None:
    """botocore passes urllib3's `SSLError` through, unlike its timeouts and protocol errors."""
    body = StreamingBody(Mock(read=Mock(side_effect=exc)), content_length=2)
    with (
        patch.object(
            storage._s3_client._client, "get_object", return_value={"Body": body, "ETag": '"e"'}
        ),
        pytest.raises(StorageException, match="Error reading S3 object .*broken body") as raised,
    ):
        storage._obj_get_reserved(".transactions.json")
    cause = raised.value.__cause__
    assert isinstance(cause, ResponseStreamingError)
    assert cause.kwargs["error"] is exc


def test_obj_exists_treats_a_missing_bucket_as_a_failure(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`NoSuchBucket` is not a missing key: reporting it as absent would hide a misconfiguration."""
    exc = client_error("NoSuchBucket", status=404)
    monkeypatch.setattr(storage._s3_client, "object_head", lambda b, k: (_ for _ in ()).throw(exc))
    with pytest.raises(StorageException, match="Error checking S3 object") as exc_info:
        storage._obj_exists("any.txt")
    assert type(exc_info.value) is StorageException
    assert exc_info.value.__cause__ is exc


@pytest.mark.parametrize(
    "exc",
    [client_error("NoSuchBucket", status=404), client_error("", status=404)],
    ids=["no-such-bucket", "bare-404"],
)
def test_exists_bucket_false_when_the_bucket_is_missing(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, exc: ClientError
) -> None:
    monkeypatch.setattr(storage._s3_client, "bucket_head", lambda b: (_ for _ in ()).throw(exc))
    assert storage.exists_bucket() is False


def test_obj_exists_access_denied_raises(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    exc = client_error("AccessDenied")
    monkeypatch.setattr(storage._s3_client, "object_head", lambda b, k: (_ for _ in ()).throw(exc))
    with pytest.raises(StorageException, match="Error checking S3 object") as exc_info:
        storage._obj_exists("any.txt")
    assert type(exc_info.value) is StorageException
    assert exc_info.value.__cause__ is exc


def test_obj_exists_internal_error_raises(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    exc = client_error("InternalError")
    monkeypatch.setattr(storage._s3_client, "object_head", lambda b, k: (_ for _ in ()).throw(exc))
    with pytest.raises(StorageException, match="Error checking S3 object") as exc_info:
        storage._obj_exists("any.txt")
    assert type(exc_info.value) is StorageException
    assert exc_info.value.__cause__ is exc


@pytest.mark.parametrize(
    "error",
    [ConnectionError("network gone"), EndpointConnectionError(endpoint_url="http://s3")],
    ids=["os-error", "botocore-error"],
)
def test_obj_exists_wraps_a_non_client_error(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    monkeypatch.setattr(
        storage._s3_client, "object_head", lambda b, k: (_ for _ in ()).throw(error)
    )
    with pytest.raises(StorageException, match="Error checking S3 object") as exc_info:
        storage._obj_exists("any.txt")
    assert exc_info.value.__cause__ is error


# --------------------------------------------------------------------------- #
# delete-in-txn regression: non-404 from object_head must surface
# --------------------------------------------------------------------------- #


def test_delete_in_txn_surfaces_non_404_errors(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AccessDenied from object_head must raise StorageException, not drop the PUT footmark."""
    _put(storage, "foo.txt", b"original")
    txn = storage.transaction_begin()
    del txn

    exc = client_error("AccessDenied")
    monkeypatch.setattr(storage._s3_client, "object_head", lambda b, k: (_ for _ in ()).throw(exc))
    with pytest.raises(StorageException, match="Error checking S3 object") as exc_info:
        storage.delete("foo.txt")
    # Not a `StorageNotFoundException`: AccessDenied must never read as a missing object.
    assert type(exc_info.value) is StorageException
    assert exc_info.value.__cause__ is exc


# --------------------------------------------------------------------------- #
# Transaction history ACL
# --------------------------------------------------------------------------- #


def test_transaction_history_save_is_private_with_public_default(
    storage_public_verify: StorageS3,
) -> None:
    """History must stay private even when default_acl is public-read + verify on."""
    history = TransactionHistory(storage_public_verify)
    model = TransactionModel(1, Timestamp.from_json("2026-01-01T00:00:00Z"))
    history.append(model)
    assert history.load() == [model]
    assert not is_public(storage_public_verify, HISTORY_FILENAME)


@pytest.fixture
def storage_with_default_acl(
    moto_server: str, request: pytest.FixtureRequest
) -> Iterator[StorageS3]:
    """A `StorageS3` with ``default_acl=request.param``; ``None`` is what `NO_ACL` maps to."""
    with s3_bucket(moto_server, default_acl=request.param) as s:
        yield s


@pytest.mark.parametrize(
    ("storage_with_default_acl", "reserved_acl"),
    [
        (None, None),
        ("public-read", "private"),
        ("private", "private"),
        ("bucket-owner-full-control", "bucket-owner-full-control"),
    ],
    ids=["no-acl", "public-read", "private", "bucket-owner-full-control"],
    indirect=["storage_with_default_acl"],
)
def test_storage_s3_writes_carry_no_acl_under_no_acl_and_reserved_objects_the_reserved_acl(
    storage_with_default_acl: StorageS3, reserved_acl: str | None
) -> None:
    """`NO_ACL` sends no ACL on any write: object, commit copy, lock, or history.

    A bucket that enforces bucket-owner ownership refuses every ACL but
    `bucket-owner-full-control`, so that default is kept on reserved objects, and an explicit
    `private` on the lock made transactions fail where plain puts worked
    (STORAGE.md#s3-acl-rules). An expired lock is seeded so the take-over write is checked
    too; moto does not enforce bucket-owner ownership, so the ACL reaching boto is asserted.
    """
    storage = storage_with_default_acl
    default_acl = storage._default_acl
    storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())

    boto = storage._s3_client._client
    with (
        patch.object(boto, "put_object", wraps=boto.put_object) as put,
        patch.object(boto, "copy_object", wraps=boto.copy_object) as copy,
        maybe_transaction(storage),
    ):
        storage.put("a.txt", b"x")
        footmark = storage._add_footmark(storage._obj_full("a.txt"), ObjectOperation.PUT)

    def put_acls(key: str) -> list[str | None]:
        return [c.kwargs.get("ACL") for c in put.call_args_list if c.kwargs["Key"] == key]

    assert put_acls(footmark) == [default_acl]
    assert put_acls(storage._obj_full(HISTORY_FILENAME)) == [reserved_acl]
    lock_key = storage._obj_full(LOCK_FILENAME)
    take_overs = [
        c for c in put.call_args_list if c.kwargs["Key"] == lock_key and "IfMatch" in c.kwargs
    ]
    assert take_overs, "the expired lock was never taken over"
    assert set(put_acls(lock_key)) == {reserved_acl}
    commits = [c for c in copy.call_args_list if c.kwargs["Key"] == storage._obj_full("a.txt")]
    assert [c.kwargs.get("ACL") for c in commits] == [default_acl]


# --- parse_bucket_acl


@pytest.mark.parametrize(
    "value",
    ["authenticated-read", "private", "public-read", "public-read-write"],
)
def test_parse_bucket_acl_accepts_valid_values(value: str) -> None:
    assert parse_bucket_acl(value) == value


@pytest.mark.parametrize("value", ["public-write", "foo", "", "Public-Read"])
def test_parse_bucket_acl_rejects_invalid_values(value: str) -> None:
    with pytest.raises(ValueError, match="invalid S3"):
        parse_bucket_acl(value)


# --- parse_object_acl


@pytest.mark.parametrize(
    "value",
    [
        "authenticated-read",
        "aws-exec-read",
        "bucket-owner-full-control",
        "bucket-owner-read",
        "private",
        "public-read",
        "public-read-write",
    ],
)
def test_parse_object_acl_accepts_valid_values(value: str) -> None:
    assert parse_object_acl(value) == value


@pytest.mark.parametrize("value", ["public-write", "foo", "", "Private"])
def test_parse_object_acl_rejects_invalid_values(value: str) -> None:
    with pytest.raises(ValueError, match="invalid S3"):
        parse_object_acl(value)


@pytest.mark.parametrize("acl", ["0640", "none", "public-write"])
@pytest.mark.parametrize(
    ("existing", "call"),
    [
        pytest.param(False, lambda s, acl: s.put("k", b"x", acl=acl), id="put"),
        pytest.param(True, lambda s, acl: s.add_metadata("k", {"m": "v"}, acl=acl), id="metadata"),
    ],
)
def test_a_per_call_acl_that_is_no_canned_acl_fails_before_any_request(
    storage: StorageS3, existing: bool, call: Callable[[StorageS3, str], None], acl: str
) -> None:
    """Refused locally as `ValueError`, never as a late server-side `StorageException`."""
    if existing:
        storage.put("k", b"x")
    writes_before = storage.metrics.write_objects_total
    with pytest.raises(ValueError, match="invalid S3 object ACL"):
        call(storage, acl)
    assert storage.metrics.write_objects_total == writes_before
    assert storage.exists("k") is existing


# --------------------------------------------------------------------------- #
# Metadata rewrites
# --------------------------------------------------------------------------- #


def _fail_rewrites(
    monkeypatch: pytest.MonkeyPatch, storage: StorageS3, *errors: Exception | None
) -> list[dict[str, str]]:
    """Make the next rewrites raise `errors` in turn, None letting one through; record each.

    Returns:
        The metadata every rewrite was asked to write, failed or not.
    """
    client = storage._s3_client
    real = client.object_rewrite_metadata
    pending = list(errors)
    written: list[dict[str, str]] = []

    def rewrite(src: Any, metadata: dict[str, str], **kwargs: Any) -> None:
        written.append(dict(metadata))
        error = pending.pop(0) if pending else None
        if error is not None:
            raise error
        real(src, metadata, **kwargs)

    monkeypatch.setattr(client, "object_rewrite_metadata", rewrite)
    return written


def test_add_metadata_replaces_metadata_that_would_exceed_the_limit(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The fallback reuses the source: one HEAD and one ACL read, one rewrite that lands."""
    storage.put("a.txt", b"x", metadata={"old": "1"})
    written = _fail_rewrites(monkeypatch, storage, client_error("MetadataTooLarge", status=400))
    boto = storage._s3_client._client
    with (
        patch.object(boto, "head_object", side_effect=boto.head_object) as heads,
        patch.object(boto, "get_object_acl", side_effect=boto.get_object_acl) as acls,
        caplog.at_level(logging.WARNING),
    ):
        storage.add_metadata("a.txt", {"new": "2"})

    assert written == [{"old": "1", "new": "2"}, {"new": "2"}]
    assert (heads.call_count, acls.call_count) == (1, 1)
    assert storage.get_metadata("a.txt") == {"new": "2"}
    assert "exceeds the S3 limit" in caplog.text


def test_add_metadata_replaces_metadata_that_would_exceed_the_limit_on_a_multipart_rewrite(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """At or above the threshold the upload start refuses the merge, so nothing is aborted; the
    fallback reuses the source and keeps the tags."""
    monkeypatch.setattr("txstore._s3_client.LARGE_OBJECT_THRESHOLD", 1)
    storage.put("a.txt", b"x", metadata={"old": "1"})
    boto = storage._s3_client._client
    tags: list[Any] = [{"Key": "k", "Value": "v"}]
    boto.put_object_tagging(Bucket=storage.bucket, Key="a.txt", Tagging={"TagSet": tags})
    real = boto.create_multipart_upload
    started: list[dict[str, str]] = []

    def refuse_first(**kwargs: Any) -> Any:
        started.append(dict(kwargs["Metadata"]))
        if len(started) == 1:
            raise client_error("MetadataTooLarge", status=400)
        return real(**kwargs)

    with (
        patch.object(boto, "create_multipart_upload", side_effect=refuse_first),
        patch.object(boto, "head_object", side_effect=boto.head_object) as heads,
        patch.object(boto, "get_object_acl", side_effect=boto.get_object_acl) as acls,
        patch.object(
            boto, "abort_multipart_upload", side_effect=boto.abort_multipart_upload
        ) as aborts,
        caplog.at_level(logging.WARNING),
    ):
        storage.add_metadata("a.txt", {"new": "2"})

    assert started == [{"old": "1", "new": "2"}, {"new": "2"}]
    assert (heads.call_count, acls.call_count, aborts.call_count) == (1, 1, 0)
    assert storage.get_metadata("a.txt") == {"new": "2"}
    assert boto.get_object_tagging(Bucket=storage.bucket, Key="a.txt")["TagSet"] == tags
    assert "exceeds the S3 limit" in caplog.text


def test_add_metadata_replacing_rewrite_applies_the_acl(
    moto_server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fallback rewrite applies the caller's `acl` as the merge does; the bucket is private."""
    with s3_bucket(moto_server) as storage:
        storage.put("a.txt", b"x", metadata={"old": "1"})
        _fail_rewrites(monkeypatch, storage, client_error("MetadataTooLarge", status=400))

        storage.add_metadata("a.txt", {"new": "2"}, acl="public-read")

        assert storage.get_metadata("a.txt") == {"new": "2"}
        assert is_public(storage, "a.txt")


def test_add_metadata_keeps_metadata_when_the_replacing_rewrite_fails(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage.put("a.txt", b"x", metadata={"old": "1"})
    _fail_rewrites(
        monkeypatch,
        storage,
        client_error("MetadataTooLarge", status=400),
        client_error("SlowDown", status=503),
    )

    with pytest.raises(StorageException, match="Error writing metadata a.txt"):
        storage.add_metadata("a.txt", {"new": "2"})

    assert storage.get_metadata("a.txt") == {"old": "1"}


def test_add_metadata_fails_when_the_object_changes_before_the_replacing_rewrite(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fallback rewrite keeps the first attempt's ETag condition, so it refuses a new write."""
    storage.put("a.txt", b"x", metadata={"old": "1"})
    _enforce_etag_conditions(monkeypatch, storage)
    client = storage._s3_client
    real = client.object_rewrite_metadata
    written: list[dict[str, str]] = []

    def rewrite(src: Any, metadata: dict[str, str], **kwargs: Any) -> None:
        written.append(dict(metadata))
        if len(written) == 1:
            storage.put("a.txt", b"y", metadata={"other": "2"})
            raise client_error("MetadataTooLarge", status=400)
        real(src, metadata, **kwargs)

    monkeypatch.setattr(client, "object_rewrite_metadata", rewrite)

    with pytest.raises(StorageException, match="a.txt: .*changed during") as exc_info:
        storage.add_metadata("a.txt", {"new": "2"})

    assert isinstance(exc_info.value.__cause__, ClientError)
    assert len(written) == 2
    assert storage.get_metadata("a.txt") == {"other": "2"}


def test_add_metadata_keeps_metadata_on_any_other_error(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage.put("a.txt", b"x", metadata={"old": "1"})
    denied = client_error("AccessDenied", status=403)
    written = _fail_rewrites(monkeypatch, storage, denied)

    with pytest.raises(StorageException, match="Error writing metadata a.txt") as exc_info:
        storage.add_metadata("a.txt", {"new": "2"})

    assert exc_info.value.__cause__ is denied
    assert len(written) == 1
    assert storage.get_metadata("a.txt") == {"old": "1"}


_METADATA_VERBS = [
    pytest.param(
        lambda s: s.add_metadata("a.txt", {"new": "2"}), "Error writing metadata", id="add"
    ),
    pytest.param(lambda s: s.delete_metadata("a.txt"), "Error deleting metadata", id="clear"),
    pytest.param(
        lambda s: s.delete_metadata_fields("a.txt", ["old"]),
        "Error deleting metadata",
        id="fields",
    ),
]


@pytest.mark.parametrize(("call", "message"), _METADATA_VERBS)
def test_a_head_without_etag_fails_the_metadata_rewrite(
    storage: StorageS3,
    monkeypatch: pytest.MonkeyPatch,
    call: Callable[[StorageS3], object],
    message: str,
) -> None:
    """Without an ETag the copy cannot be conditional, so every verb refuses and writes nothing."""
    storage.put("a.txt", b"x", metadata={"old": "1"})
    patch_head(
        monkeypatch,
        storage._s3_client._client,
        lambda head: {k: v for k, v in head.items() if k != "ETag"},
    )

    with pytest.raises(StorageException, match=f"{message} a.txt: .*returned no ETag") as exc_info:
        call(storage)

    assert isinstance(exc_info.value.__cause__, OSError)
    assert storage.get_metadata("a.txt") == {"old": "1"}


# Each copy verb with whether its source survives it.
_COPY_VERBS_SOURCE_KEPT = [
    pytest.param(lambda s: s.copy("a.txt", "b.txt"), True, id="copy"),
    pytest.param(lambda s: s.move("a.txt", "b.txt"), False, id="move"),
]
_COPY_VERBS = [pytest.param(verb.values[0], id=verb.id) for verb in _COPY_VERBS_SOURCE_KEPT]


@pytest.mark.parametrize("call", _COPY_VERBS)
@pytest.mark.parametrize(
    ("field", "missing"), [("ETag", "ETag"), ("ContentLength", "content length")]
)
def test_an_incomplete_head_fails_the_copy_before_any_write(
    storage: StorageS3,
    monkeypatch: pytest.MonkeyPatch,
    call: Callable[[StorageS3], object],
    field: str,
    missing: str,
) -> None:
    """A move's delete leg never runs, so its source survives."""
    storage.put("a.txt", b"x")
    with monkeypatch.context() as m:
        patch_head(
            m,
            storage._s3_client._client,
            lambda head: {k: v for k, v in head.items() if k != field},
        )
        with pytest.raises(StorageException, match=f"a.txt -> b.txt: .*returned no {missing}"):
            call(storage)

    assert storage.get("a.txt") == b"x"
    assert not storage.exists("b.txt")


@pytest.mark.parametrize("call", _COPY_VERBS)
@pytest.mark.parametrize(
    "refusing",
    [pytest.param("copy_object", id="single"), pytest.param("upload_part_copy", id="part")],
)
def test_a_copy_refused_by_its_source_condition_names_the_changed_source(
    storage: StorageS3,
    monkeypatch: pytest.MonkeyPatch,
    call: Callable[[StorageS3], object],
    refusing: str,
) -> None:
    """A part refused by `CopySourceIfMatch` fails the copy as the single copy does."""
    storage.put("a.txt", b"x")
    client = storage._s3_client._client
    refused = client_error("PreconditionFailed", 412)
    with monkeypatch.context() as m:
        if refusing == "upload_part_copy":
            m.setattr("txstore._s3_client.LARGE_OBJECT_THRESHOLD", 1)
        m.setattr(client, refusing, lambda **_: (_ for _ in ()).throw(refused))
        with pytest.raises(
            StorageException, match="a.txt -> b.txt: S3 source a.txt changed"
        ) as info:
            call(storage)

    assert info.value.__cause__ is not None
    assert info.value.__cause__.__cause__ is refused
    assert storage.get("a.txt") == b"x"
    assert not storage.exists("b.txt")
    assert client.list_multipart_uploads(Bucket=storage.bucket).get("Uploads", []) == []


@pytest.mark.parametrize("large", [False, True], ids=["single", "multipart"])
def test_copy_onto_itself_sends_no_copy_and_keeps_the_tags(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, large: bool
) -> None:
    """S3 refuses a plain copy onto itself, and a large one would rewrite the object."""
    if large:
        monkeypatch.setattr("txstore._s3_client.LARGE_OBJECT_THRESHOLD", 1)
    storage.put("a.txt", b"x")
    boto = storage._s3_client._client
    tags: list[Any] = [{"Key": "k", "Value": "v"}]
    boto.put_object_tagging(Bucket=storage.bucket, Key="a.txt", Tagging={"TagSet": tags})

    with (
        patch.object(boto, "copy_object") as single,
        patch.object(boto, "create_multipart_upload") as multipart,
    ):
        storage.copy("a.txt", "a.txt")

    single.assert_not_called()
    multipart.assert_not_called()
    assert boto.get_object_tagging(Bucket=storage.bucket, Key="a.txt")["TagSet"] == tags


def test_a_move_whose_upload_was_aborted_elsewhere_keeps_its_source(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A completion that met an upload another client aborted copied nothing: no delete."""
    monkeypatch.setattr("txstore._s3_client.LARGE_OBJECT_THRESHOLD", 1)
    storage.put("a.txt", b"x")
    boto = storage._s3_client._client
    real = boto.complete_multipart_upload

    def aborted(**kwargs: Any) -> object:
        boto.abort_multipart_upload(
            Bucket=kwargs["Bucket"], Key=kwargs["Key"], UploadId=kwargs["UploadId"]
        )
        return real(**kwargs)

    monkeypatch.setattr(boto, "complete_multipart_upload", aborted)
    with pytest.raises(StorageException):
        storage.move("a.txt", "b.txt")
    assert storage.get("a.txt") == b"x"
    assert not storage.exists("b.txt")


def test_a_copy_that_landed_then_met_a_changed_source_reports_the_refusal(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resend refused after the first copy landed: the destination holds the HEAD's version.

    → [ROADMAP.md](ROADMAP.md#known-deviations).
    """
    storage.put("a.txt", b"src")
    storage.put("b.txt", b"dst")
    boto = storage._s3_client._client
    real = boto.copy_object

    def landed_then_refused(**kwargs: Any) -> object:
        real(**kwargs)
        raise client_error("PreconditionFailed", 412, op="CopyObject")

    monkeypatch.setattr(boto, "copy_object", landed_then_refused)
    with pytest.raises(StorageException, match="changed during copy"):
        storage.copy("a.txt", "b.txt")
    assert storage.get("b.txt") == b"src"


@pytest.mark.parametrize(("call", "source_kept"), _COPY_VERBS_SOURCE_KEPT)
@pytest.mark.parametrize(
    ("large", "copied"),
    [
        pytest.param(False, "new", id="single-new-metadata"),
        pytest.param(True, "old", id="multipart-head-metadata-deviation"),
    ],
)
def test_a_source_change_that_keeps_the_etag_passes_the_copy_guard(
    storage: StorageS3,
    monkeypatch: pytest.MonkeyPatch,
    call: Callable[[StorageS3], object],
    source_kept: bool,
    large: bool,
    copied: str,
) -> None:
    """New metadata on the same content keeps the ETag, so `CopySourceIfMatch` cannot see it.

    The single copy reads the current metadata itself; the multipart copy sends what the HEAD
    read → [ROADMAP.md](ROADMAP.md#known-deviations).
    """
    if large:
        monkeypatch.setattr("txstore._s3_client.LARGE_OBJECT_THRESHOLD", 1)
    storage.put("a.txt", b"x", metadata={"v": "old"})
    client = storage._s3_client
    boto = client._client
    for name in ("copy_object", "upload_part_copy"):
        real = getattr(boto, name)

        def guarded(real: Any = real, **kwargs: Any) -> Any:
            # moto ignores the source condition; refuse as S3 would, by ETag alone.
            source = kwargs["CopySource"]
            if kwargs["CopySourceIfMatch"] != boto.head_object(**source)["ETag"]:
                raise client_error("PreconditionFailed", 412)
            return real(**kwargs)

        monkeypatch.setattr(boto, name, guarded)
    read_source = client.object_copy_source

    def read_then_change_metadata(*args: Any, **kwargs: Any) -> Any:
        src = read_source(*args, **kwargs)
        client.object_put(storage.bucket, "a.txt", b"x", metadata={"v": "new"})
        return src

    monkeypatch.setattr(client, "object_copy_source", read_then_change_metadata)

    call(storage)

    assert storage.get_metadata("b.txt") == {"v": copied}
    # A move deletes the changed source unconditionally.
    assert storage.exists("a.txt") is source_kept


def test_a_commit_copy_refused_by_its_source_condition_keeps_the_step_context(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage.transaction_begin()
    storage.put("a.txt", b"x")
    refused = client_error("PreconditionFailed", 412)
    monkeypatch.setattr(
        storage._s3_client._client, "copy_object", lambda **_: (_ for _ in ()).throw(refused)
    )

    with pytest.raises(StorageException, match=r"Failed to commit PUT .* changed during copy"):
        storage.transaction_commit()

    assert storage.in_transaction()


def _enforce_etag_conditions(
    monkeypatch: pytest.MonkeyPatch,
    storage: StorageS3,
    during_copy: Callable[[], None] | None = None,
) -> None:
    """Refuse a copy or completion whose ETag condition no longer holds, as S3 does.

    moto ignores ``CopySourceIfMatch`` and ``IfMatch``, so without this a rewrite of a changed
    object would succeed. `during_copy` runs inside the single copy, after its source check and
    before its destination check, as a write landing while S3 copies would.
    """
    boto = storage._s3_client._client

    def refuse_unless(etag: str | None, bucket: str, key: str, op: str) -> None:
        if etag != boto.head_object(Bucket=bucket, Key=key)["ETag"]:
            raise client_error("PreconditionFailed", status=412, op=op)

    for name, op in (("copy_object", "CopyObject"), ("upload_part_copy", "UploadPartCopy")):
        real = getattr(boto, name)

        def guarded(real: Any = real, op: str = op, **kwargs: Any) -> Any:
            assert "CopySourceIfMatch" in kwargs, f"{op} sent no CopySourceIfMatch"
            source = kwargs["CopySource"]
            refuse_unless(kwargs["CopySourceIfMatch"], source["Bucket"], source["Key"], op)
            if op == "CopyObject":
                assert "IfMatch" in kwargs, "CopyObject sent no IfMatch"
                if during_copy is not None:
                    during_copy()
                refuse_unless(kwargs["IfMatch"], kwargs["Bucket"], kwargs["Key"], op)
            return real(**kwargs)

        monkeypatch.setattr(boto, name, guarded)
    complete = boto.complete_multipart_upload

    def guarded_complete(**kwargs: Any) -> Any:
        assert "IfMatch" in kwargs, "CompleteMultipartUpload sent no IfMatch"
        refuse_unless(kwargs["IfMatch"], kwargs["Bucket"], kwargs["Key"], "CompleteMultipartUpload")
        return complete(**kwargs)

    monkeypatch.setattr(boto, "complete_multipart_upload", guarded_complete)


# Only `IfMatch` requests change: moto ignores the header, so the wrapper decides the 412.
_IF_MATCH_REQUESTS = ("copy_object", "complete_multipart_upload")


def _if_match_endpoint(
    monkeypatch: pytest.MonkeyPatch,
    storage: StorageS3,
    endpoint: Callable[[Callable[..., Any]], Callable[..., Any]],
) -> list[str]:
    """Put `endpoint` in front of every `IfMatch` request; return the ``IfMatch`` values sent."""
    boto = storage._s3_client._client
    sent: list[str] = []
    for name in _IF_MATCH_REQUESTS:
        inner = endpoint(getattr(boto, name))

        def call(inner: Callable[..., Any] = inner, **kwargs: Any) -> Any:
            sent.append(kwargs["IfMatch"])
            return inner(**kwargs)

        monkeypatch.setattr(boto, name, call)
    return sent


@pytest.mark.parametrize(
    ("endpoint", "forms"),
    [
        pytest.param(bare_if_match_only, ["quoted", "bare"], id="bare-etag-only"),
        pytest.param(quoted_if_match_only, ["quoted"], id="quoted-etag-only"),
    ],
)
@pytest.mark.parametrize(
    "large", [pytest.param(False, id="copy"), pytest.param(True, id="multipart")]
)
def test_metadata_rewrite_takes_the_etag_form_the_endpoint_matches(
    storage: StorageS3,
    monkeypatch: pytest.MonkeyPatch,
    endpoint: Callable[[Callable[..., Any]], Callable[..., Any]],
    forms: list[str],
    large: bool,
) -> None:
    """A 412 on the quoted ``IfMatch`` is retried bare, as Ceph RGW needs; nothing else is.

    The ETag conditions are enforced, so this is also the control case: an unchanged object
    passes every condition.
    """
    if large:
        monkeypatch.setattr("txstore._s3_client.LARGE_OBJECT_THRESHOLD", 1)
    storage.put("a.txt", b"x", metadata={"old": "1"})
    etag = storage._s3_client.object_head(storage.bucket, "a.txt")["ETag"]
    _enforce_etag_conditions(monkeypatch, storage)
    sent = _if_match_endpoint(monkeypatch, storage, endpoint)

    storage.add_metadata("a.txt", {"new": "2"})

    assert sent == [{"quoted": etag, "bare": etag.strip('"')}[form] for form in forms]
    assert storage.get_metadata("a.txt") == {"old": "1", "new": "2"}


_ENDPOINTS = [("both-forms", lambda real: real), ("bare-etag-only", bare_if_match_only)]
_WRITE_TIMINGS = [
    ("copy", False, "copy"),
    ("copy-commit", False, "during"),
    ("multipart", True, "copy"),
    ("multipart-commit", True, "complete"),
]


@pytest.mark.parametrize(
    ("endpoint", "large", "write_before"),
    [
        pytest.param(endpoint, large, write_before, id=f"{timing}-{endpoint_id}")
        for endpoint_id, endpoint in _ENDPOINTS
        for timing, large, write_before in _WRITE_TIMINGS
        # A part copy refused for its source never reaches the `IfMatch` completion, so the
        # endpoint's ETag form cannot change that case.
        if (endpoint_id, timing) != ("bare-etag-only", "multipart")
    ],
)
@pytest.mark.parametrize(("call", "message"), _METADATA_VERBS)
def test_a_concurrent_write_fails_the_metadata_rewrite(
    storage: StorageS3,
    monkeypatch: pytest.MonkeyPatch,
    large: bool,
    write_before: str,
    call: Callable[[StorageS3], object],
    message: str,
    endpoint: Callable[[Callable[..., Any]], Callable[..., Any]],
) -> None:
    """The copy's read and write and the multipart commit carry the HEAD's ETag.

    A write before the copy, while it runs, or before the commit is kept; the retry with the bare
    ETag names the version the HEAD read, so it is refused too.
    """
    if large:
        monkeypatch.setattr("txstore._s3_client.LARGE_OBJECT_THRESHOLD", 1)
    storage.put("a.txt", b"x", metadata={"old": "1"})
    client = storage._s3_client

    def concurrent_write() -> None:
        client.object_put(storage.bucket, "a.txt", b"y", metadata={"other": "2"})

    _enforce_etag_conditions(
        monkeypatch, storage, during_copy=concurrent_write if write_before == "during" else None
    )
    if write_before == "copy":
        read_source = client.object_copy_source

        def read_then_write(*args: Any, **kwargs: Any) -> Any:
            src = read_source(*args, **kwargs)
            concurrent_write()
            return src

        monkeypatch.setattr(client, "object_copy_source", read_then_write)
    elif write_before == "complete":
        complete = client._client.complete_multipart_upload

        def write_then_complete(**kwargs: Any) -> Any:
            concurrent_write()
            return complete(**kwargs)

        monkeypatch.setattr(client._client, "complete_multipart_upload", write_then_complete)
    _if_match_endpoint(monkeypatch, storage, endpoint)

    with pytest.raises(StorageException, match=f"{message} a.txt: .*changed during") as exc_info:
        call(storage)

    assert type(exc_info.value) is StorageException
    cause = exc_info.value.__cause__
    assert isinstance(cause, ClientError)
    assert cause.response["ResponseMetadata"]["HTTPStatusCode"] == 412
    assert storage.get_metadata("a.txt") == {"other": "2"}
    assert storage.get("a.txt") == b"y"
    assert client._client.list_multipart_uploads(Bucket=storage.bucket).get("Uploads", []) == []


def test_add_metadata_merges_keys_case_insensitively(storage: StorageS3) -> None:
    storage.put("a.txt", b"x")
    storage.add_metadata("a.txt", {"foo": "1"})
    storage.add_metadata("a.txt", {"Foo": "2"})
    assert storage.get_metadata("a.txt") == {"foo": "2"}


def test_add_metadata_keeps_the_last_of_keys_differing_in_case(storage: StorageS3) -> None:
    """Whatever the stored keys, the later of two input keys that differ only in case wins."""
    storage.put("a.txt", b"x", metadata={"foo": "0"})
    storage.add_metadata("a.txt", {"Foo": "1", "foo": "2"})
    assert storage.get_metadata("a.txt") == {"foo": "2"}


def test_delete_metadata_fields_matches_keys_case_insensitively(storage: StorageS3) -> None:
    storage.put("a.txt", b"x", metadata={"content-hash": "h", "keep": "k"})
    storage.delete_metadata_fields("a.txt", ["Content-Hash"])
    assert storage.get_metadata("a.txt") == {"keep": "k"}


# --------------------------------------------------------------------------- #
# Error mapping: every boto3 failure surfaces as StorageException
# --------------------------------------------------------------------------- #


_DENIED = client_error("AccessDenied", status=403)
_DOWN = EndpointConnectionError(endpoint_url="http://s3")


@pytest.mark.parametrize("error", [_DENIED, _DOWN], ids=["client-error", "connection"])
@pytest.mark.parametrize(
    ("client_method", "call", "message", "metric"),
    [
        pytest.param(
            "object_get_stream", lambda s: s.get("a.txt"), "Error reading", "read", id="get"
        ),
        pytest.param(
            "object_get_stream",
            lambda s: s.get_stream("a.txt"),
            "Error reading",
            "read",
            id="get_stream",
        ),
        pytest.param(
            "object_get_metadata",
            lambda s: s.get_metadata("a.txt"),
            "Error reading S3 object metadata",
            None,
            id="get_metadata",
        ),
        pytest.param(
            "object_upload",
            lambda s: s.put("b.txt", b"x"),
            "Error writing S3 object",
            "write",
            id="put",
        ),
        pytest.param(
            "object_rewrite_metadata",
            lambda s: s.delete_metadata("a.txt"),
            "Error deleting metadata",
            None,
            id="delete_metadata",
        ),
        pytest.param(
            "object_copy_source",
            lambda s: s.add_metadata("a.txt", {"k": "v"}),
            "Error writing metadata",
            None,
            id="add_metadata-head",
        ),
        pytest.param(
            "object_rewrite_metadata",
            lambda s: s.add_metadata("a.txt", {"k": "v"}),
            "Error writing metadata",
            None,
            id="add_metadata",
        ),
        pytest.param("bucket_list", lambda s: s.list(), "Error listing S3 bucket", None, id="list"),
        pytest.param(
            "bucket_list",
            lambda s: s.list_sizes(),
            "Error listing S3 bucket",
            None,
            id="list_sizes",
        ),
        pytest.param(
            "object_head",
            lambda s: s.exists("a.txt"),
            "Error checking S3 object",
            None,
            id="exists",
        ),
        # `delete` probes the object before deleting it, so both calls are failure points.
        pytest.param(
            "object_head",
            lambda s: s.delete("a.txt"),
            "Error checking S3 object",
            None,
            id="delete-head",
        ),
        pytest.param(
            "object_delete",
            lambda s: s.delete("a.txt"),
            "Failed to delete a.txt",
            None,
            id="delete",
        ),
        # `copy` prepares its source before copying, so both calls are failure points.
        pytest.param(
            "object_copy_source",
            lambda s: s.copy("a.txt", "b.txt"),
            "Failed to copy a.txt -> b.txt",
            None,
            id="copy-head",
        ),
        pytest.param(
            "object_copy_from",
            lambda s: s.copy("a.txt", "b.txt"),
            "Failed to copy a.txt -> b.txt",
            None,
            id="copy",
        ),
        pytest.param(
            "object_copy_from",
            lambda s: s.move("a.txt", "b.txt"),
            "Failed to copy a.txt -> b.txt",
            None,
            id="move",
        ),
        pytest.param(
            "object_rewrite_metadata",
            lambda s: s.delete_metadata_fields("a.txt", ["k"]),
            "Error deleting metadata",
            None,
            id="delete_metadata_fields",
        ),
        pytest.param(
            "object_get_acl",
            lambda s: s.verify_public("a.txt"),
            "Error reading ACL",
            None,
            id="verify_public",
        ),
        pytest.param(
            "bucket_head",
            lambda s: s.exists_bucket(),
            "Error checking S3 bucket",
            None,
            id="exists_bucket",
        ),
        # `create_bucket` checks the bucket first, so both calls are failure points.
        pytest.param(
            "bucket_head",
            lambda s: s.create_bucket(),
            "Error checking S3 bucket",
            None,
            id="create_bucket-head",
        ),
        pytest.param(
            "bucket_delete",
            lambda s: s.delete_bucket(),
            "Error deleting S3 bucket",
            None,
            id="delete_bucket",
        ),
    ],
)
def test_storage_s3_maps_a_backend_failure(
    storage: StorageS3,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    client_method: str,
    call: Callable[[StorageS3], object],
    message: str,
    metric: str | None,
) -> None:
    storage.put("a.txt", b"x")
    # The ACL probe retries a connection error with back-off; the wait proves nothing here.
    monkeypatch.setattr("txstore._s3_acl.time.sleep", lambda _: None)
    # Scoped, so the fixture's bucket delete runs on the real client.
    with monkeypatch.context() as patched:
        patched.setattr(
            storage._s3_client, client_method, lambda *_, **__: (_ for _ in ()).throw(error)
        )
        with pytest.raises(StorageException, match=message) as exc_info:
            call(storage)

    assert type(exc_info.value) is StorageException
    assert exc_info.value.__cause__ is error
    errors = storage.metrics.dump()
    assert errors["read_errors_total"] == (1 if metric == "read" else 0)
    assert errors["write_errors_total"] == (1 if metric == "write" else 0)


def test_create_bucket_maps_a_bucket_create_failure(storage: StorageS3) -> None:
    """The matrix fails the existence check; this reaches the create call itself."""
    storage.delete_bucket()
    with (
        patch.object(storage._s3_client, "bucket_create", side_effect=_DENIED),
        pytest.raises(StorageException, match="Error creating S3 bucket") as raised,
    ):
        storage.create_bucket()
    assert raised.value.__cause__ is _DENIED


def test_storage_s3_capped_transfer_leaves_no_object(storage: StorageS3) -> None:
    """→ STORAGE.md#storage-abi: a source over `max_size` writes nothing at the destination."""
    _put(storage, "big.bin", b"x" * 100)
    with pytest.raises(StorageTooLargeException):
        storage.transfer("big.bin", storage, "copy.bin", max_size=10)
    assert not storage.exists("copy.bin")
    assert storage.metrics.write_errors_total == 1


def test_storage_s3_get_digests_reads_the_object(storage: StorageS3) -> None:
    """→ STORAGE.md#digests: digests without a sink storage."""
    body = b"digest me"
    _put(storage, "d.bin", body)
    assert storage.get_digests("d.bin") == calc_digests(body)


def test_storage_s3_get_caps_the_size(storage: StorageS3) -> None:
    """→ STORAGE.md#storage-abi: at the cap the object is read, one byte over it is refused."""
    _put(storage, "cap.bin", b"abcd")
    assert storage.get("cap.bin", max_size=4) == b"abcd"
    with pytest.raises(StorageTooLargeException, match="cap.bin is larger than 3 bytes"):
        storage.get("cap.bin", max_size=3)
    assert storage.metrics.read_errors_total == 1
