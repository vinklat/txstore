"""`txstore._s3_client.S3Client` against the in-process moto server."""

from __future__ import annotations

import hashlib
import io
import logging
import os
import uuid
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch
from urllib.parse import urlencode

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from botocore.loaders import create_loader
from helpers.s3 import (
    LONG_TAGS,
    bare_if_match_only,
    client_error,
    object_tags,
    patch_head,
    set_default_acl,
    tag_object,
    tag_write_failures,
)

from txstore import ObjectCannedACL, _s3_client
from txstore._s3_client import (
    S3Client,
    S3LateTagError,
    _bare_etag,
    _multipart_etag,
    canned_acl_from_grants,
    grants_all_users_read,
    is_s3_invalid_argument,
    is_s3_metadata_too_large,
    is_s3_precondition_failed,
    retry_bare_etag,
    s3_error_summary,
)

_ALL_USERS = "http://acs.amazonaws.com/groups/global/AllUsers"
_AUTH_USERS = "http://acs.amazonaws.com/groups/global/AuthenticatedUsers"


@pytest.fixture
def client(moto_server: str) -> S3Client:
    return S3Client(moto_server, "testing", "testing", verify=False)


@pytest.fixture
def bucket(client: S3Client) -> Iterator[str]:
    name = f"client-{uuid.uuid4().hex[:12]}"
    client.bucket_create(name)
    yield name
    if _bucket_exists(client, name):
        client.bucket_delete(name, delete_nonempty=True)


def _bucket_exists(client: S3Client, bucket: str) -> bool:
    try:
        client.bucket_head(bucket)
    except ClientError:
        return False
    return True


def _object_exists(client: S3Client, bucket: str, key: str) -> bool:
    try:
        client.object_head(bucket, key)
    except ClientError:
        return False
    return True


def _head(client: S3Client, bucket: str, key: str) -> dict[str, object]:
    return dict(client._client.head_object(Bucket=bucket, Key=key))


# Grants


@pytest.mark.parametrize(
    ("grants", "expected"),
    [
        pytest.param([], None, id="empty"),
        pytest.param(
            [{"Grantee": {"Type": "CanonicalUser", "ID": "x"}, "Permission": "FULL_CONTROL"}],
            None,
            id="owner-only",
        ),
        pytest.param(
            [{"Grantee": {"Type": "Group", "URI": _ALL_USERS}, "Permission": "READ"}],
            "public-read",
            id="public-read",
        ),
        pytest.param(
            [
                {"Grantee": {"Type": "Group", "URI": _ALL_USERS}, "Permission": "READ"},
                {"Grantee": {"Type": "Group", "URI": _ALL_USERS}, "Permission": "WRITE"},
            ],
            "public-read-write",
            id="public-read-write",
        ),
        pytest.param(
            [
                {"Grantee": {"Type": "Group", "URI": _ALL_USERS}, "Permission": "WRITE"},
                {"Grantee": {"Type": "Group", "URI": _ALL_USERS}, "Permission": "READ"},
            ],
            "public-read-write",
            id="public-read-write-reordered",
        ),
        pytest.param(
            [
                {"Grantee": {"Type": "Group", "URI": _AUTH_USERS}, "Permission": "READ"},
                {"Grantee": {"Type": "Group", "URI": _ALL_USERS}, "Permission": "READ"},
            ],
            "public-read",
            id="authenticated-then-public",
        ),
        pytest.param(
            [{"Grantee": {"Type": "Group", "URI": _AUTH_USERS}, "Permission": "READ"}],
            "authenticated-read",
            id="authenticated-read",
        ),
    ],
)
def test_canned_acl_from_grants(grants: list[dict[str, object]], expected: str | None) -> None:
    assert canned_acl_from_grants(grants) == expected  # type: ignore[arg-type]


_OWNER = {"Grantee": {"Type": "CanonicalUser", "ID": "x"}, "Permission": "FULL_CONTROL"}
_AUTH_READ = {"Grantee": {"Type": "Group", "URI": _AUTH_USERS}, "Permission": "READ"}


@pytest.mark.parametrize(
    ("grants", "expected"),
    [
        pytest.param(
            [_OWNER, {"Grantee": {"Type": "Group", "URI": _ALL_USERS}, "Permission": "READ"}],
            True,
            id="all-users-read",
        ),
        pytest.param(
            [
                {
                    "Grantee": {"Type": "Group", "URI": _ALL_USERS, "DisplayName": "AllUsers"},
                    "Permission": "READ",
                }
            ],
            True,
            id="extra-grantee-key",
        ),
        pytest.param(
            [_AUTH_READ, {"Grantee": {"Type": "Group", "URI": _ALL_USERS}, "Permission": "READ"}],
            True,
            id="after-another-group-grant",
        ),
        pytest.param(
            [{"Grantee": {"Type": "Group", "URI": _ALL_USERS}, "Permission": "WRITE"}],
            False,
            id="write-only",
        ),
        pytest.param([_OWNER, _AUTH_READ], False, id="no-all-users"),
    ],
)
def test_grants_all_users_read(grants: list[dict[str, object]], expected: bool) -> None:
    """An AllUsers READ grant is found in any position and with extra grantee keys; not WRITE."""
    assert grants_all_users_read(grants) is expected  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("verify", "passed"),
    [
        pytest.param(True, None, id="true"),
        pytest.param(False, False, id="false"),
        pytest.param(None, None, id="none"),
        pytest.param("", None, id="empty-string"),
        pytest.param(0, None, id="zero"),
    ],
)
def test_s3_client_passes_verify_to_boto3(verify: object, passed: bool | None) -> None:
    """Only False turns verification off; anything else reaches boto3 as None, its CA lookup."""
    with patch("txstore._s3_client.Session") as session:
        S3Client("https://s3.example.invalid", "ak", "sk", verify=verify)  # type: ignore[arg-type]
    assert session.return_value.resource.call_args.kwargs["verify"] is passed


def test_s3_client_shares_one_model_loader() -> None:
    """Each client's own session reuses one data loader, whose search path does not grow."""
    first = S3Client("https://s3.example.invalid", "ak", "sk")
    loader = _s3_client._shared_loader(None)
    paths = list(loader.search_paths)
    second = S3Client("https://s3.example.invalid", "ak", "sk")
    assert first._client._loader is second._client._loader is loader  # type: ignore[attr-defined]
    assert loader.search_paths == paths


def test_s3_client_honours_aws_data_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``AWS_DATA_PATH`` leads the search path, and clients with the same value share a loader."""
    monkeypatch.setenv("AWS_DATA_PATH", str(tmp_path))
    first = S3Client("https://s3.example.invalid", "ak", "sk")
    second = S3Client("https://s3.example.invalid", "ak", "sk")
    loader = first._client._loader  # type: ignore[attr-defined]
    assert loader.search_paths[0] == str(tmp_path)
    assert second._client._loader is loader  # type: ignore[attr-defined]
    assert loader is not _s3_client._shared_loader(None)


def test_s3_client_expands_aws_data_path_at_each_construction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A variable named in ``AWS_DATA_PATH`` is read again, even with its loader cached."""
    monkeypatch.setenv("AWS_DATA_PATH", "$TXSTORE_TEST_MODELS")
    monkeypatch.setenv("TXSTORE_TEST_MODELS", str(tmp_path / "a"))
    first = S3Client("https://s3.example.invalid", "ak", "sk")
    monkeypatch.setenv("TXSTORE_TEST_MODELS", str(tmp_path / "b"))
    second = S3Client("https://s3.example.invalid", "ak", "sk")
    loader = second._client._loader  # type: ignore[attr-defined]
    assert loader.search_paths[0] == str(tmp_path / "b")
    assert loader is not first._client._loader  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "data_path",
    [
        pytest.param(None, id="unset"),
        pytest.param("", id="empty"),
        pytest.param("$TXSTORE_TEST_MODELS/m" + os.pathsep + "~/models", id="expanded"),
    ],
)
def test_shared_loader_searches_what_botocore_would(
    monkeypatch: pytest.MonkeyPatch, data_path: str | None
) -> None:
    """The shared loader's search path equals the one botocore's own session loader gets."""
    monkeypatch.setenv("TXSTORE_TEST_MODELS", "/models")
    monkeypatch.setattr(_s3_client, "_LOADERS", {})
    assert (
        _s3_client._shared_loader(data_path).search_paths == create_loader(data_path).search_paths
    )


# Buckets


def test_bucket_head_and_delete_nonempty(client: S3Client, bucket: str) -> None:
    client.object_put(bucket, "a/b.txt", b"x")
    assert _bucket_exists(client, bucket)
    client.bucket_delete(bucket, delete_nonempty=True)
    assert not _bucket_exists(client, bucket)


def test_bucket_delete_nonempty_refused_without_flag(client: S3Client, bucket: str) -> None:
    client.object_put(bucket, "a.txt", b"x")
    with pytest.raises(ClientError):
        client.bucket_delete(bucket)


def test_bucket_list_filters_by_prefix(client: S3Client, bucket: str) -> None:
    for key in ("a/1", "a/2", "b/1"):
        client.object_put(bucket, key, b"")
    assert sorted(client.bucket_list(bucket)) == ["a/1", "a/2", "b/1"]
    assert sorted(client.bucket_list(bucket, prefix="a/")) == ["a/1", "a/2"]


# Objects


def test_object_head_raises_for_a_missing_key(client: S3Client, bucket: str) -> None:
    """The client classifies nothing; `_s3_errors` owns what counts as not found."""
    with pytest.raises(ClientError):
        client.object_head(bucket, "missing")
    client.object_put(bucket, "present", b"x")
    client.object_head(bucket, "present")


def test_object_head_reraises_non_404(client: S3Client, monkeypatch: pytest.MonkeyPatch) -> None:
    denied = client_error("403", op="HeadObject")

    def head_object(**_: object) -> None:
        raise denied

    monkeypatch.setattr(client._client, "head_object", head_object)
    with pytest.raises(ClientError) as excinfo:
        client.object_head("any", "key")
    assert excinfo.value is denied


def test_put_get_round_trip(client: S3Client, bucket: str) -> None:
    client.object_put(bucket, "k", b"payload", metadata={"m": "1"}, acl="public-read")
    assert client.object_get_stream(bucket, "k").read() == b"payload"
    assert client.object_get_metadata(bucket, "k") == {"m": "1"}
    assert canned_acl_from_grants(client.object_get_acl(bucket, "k")) == "public-read"


def test_object_upload_streams_with_metadata_and_acl(client: S3Client, bucket: str) -> None:
    client.object_upload(io.BytesIO(b"x" * 1000), bucket, "up", metadata={"m": "2"}, acl="private")
    assert client.object_get_stream(bucket, "up").read() == b"x" * 1000
    assert client.object_get_metadata(bucket, "up") == {"m": "2"}
    assert canned_acl_from_grants(client.object_get_acl(bucket, "up")) is None


def test_object_delete_many_reports_deleted_keys(client: S3Client, bucket: str) -> None:
    client.object_put(bucket, "a", b"x")
    deleted, errors = client.object_delete_many(bucket, ["a", "never-existed"])
    assert (sorted(deleted), errors) == (["a", "never-existed"], [])
    assert not _object_exists(client, bucket, "a")


def test_object_delete_many_reports_per_key_errors(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    response = {
        "Deleted": [{"Key": "a"}],
        "Errors": [{"Key": "b", "Code": "AccessDenied", "Message": "denied"}],
    }
    monkeypatch.setattr(client._client, "delete_objects", lambda **_: response)

    assert client.object_delete_many(bucket, ["a", "b"]) == (
        ["a"],
        [("b", "AccessDenied: denied")],
    )


def test_object_conditional_writes_and_reads(client: S3Client, bucket: str) -> None:
    etag = client.object_put_if_absent(bucket, "lock", b"one", "private")
    with pytest.raises(ClientError):
        client.object_put_if_absent(bucket, "lock", b"two", "private")

    body, read_etag = client.object_get_with_etag(bucket, "lock")
    assert (body, read_etag) == (b"one", etag)

    new_etag = client.object_put_if_match(bucket, "lock", b"three", "private", etag)
    assert client.object_get_with_etag(bucket, "lock") == (b"three", new_etag)
    with pytest.raises(ClientError):
        client.object_put_if_match(bucket, "lock", b"four", "private", etag)


@pytest.mark.parametrize("name", ["put_object", "delete_object"])
def test_conditional_put_and_delete_fall_back_to_the_bare_etag(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """An endpoint matching ``IfMatch`` only on the bare ETag still takes the write."""
    etag = client.object_put_if_absent(bucket, "lock", b"one", None)
    real = bare_if_match_only(getattr(client._client, name))
    forms: list[str] = []

    def record(**kwargs: Any) -> Any:
        forms.append(kwargs["IfMatch"])
        return real(**kwargs)

    monkeypatch.setattr(client._client, name, record)
    if name == "put_object":
        client.object_put_if_match(bucket, "lock", b"two", None, etag)
        assert client.object_get_with_etag(bucket, "lock")[0] == b"two"
    else:
        client.object_delete_if_match(bucket, "lock", etag)
        assert not _object_exists(client, bucket, "lock")
    assert forms == [etag, etag.strip('"')]


def test_object_delete_is_idempotent(client: S3Client, bucket: str) -> None:
    client.object_put(bucket, "k", b"x")
    client.object_delete(bucket, "k")
    client.object_delete(bucket, "k")
    assert not _object_exists(client, bucket, "k")


def test_object_put_with_acl_sets_the_canned_acl(client: S3Client, bucket: str) -> None:
    client.object_put(bucket, "k", b"x", acl="public-read")
    assert canned_acl_from_grants(client.object_get_acl(bucket, "k")) == "public-read"


# Metadata rewrites


def _put_with_headers(client: S3Client, bucket: str, key: str) -> None:
    client._s3.Object(bucket, key).put(
        Body=b"body",
        Metadata={"a": "1", "b": "2"},
        ContentType="text/plain",
        CacheControl="max-age=60",
        ACL="public-read",
    )


def _rewrite(
    client: S3Client,
    bucket: str,
    key: str,
    transform: Callable[[Mapping[str, str]], Mapping[str, str]],
    acl: ObjectCannedACL | None = None,
) -> None:
    """Rewrite `key` with the one candidate `transform` gives."""
    client.object_rewrite_metadata(bucket, key, lambda meta: (transform(meta),), acl)


def _spy(monkeypatch: pytest.MonkeyPatch, client: S3Client, name: str) -> list[dict[str, object]]:
    """Record the keyword arguments of every `name` call on the boto client, then make it."""
    calls: list[dict[str, object]] = []
    real = getattr(client._client, name)

    def spy(**kwargs: object) -> object:
        calls.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(client._client, name, spy)
    return calls


# The single and the multipart copy, of a copy or a metadata rewrite.
_COPY_PATHS = [pytest.param(False, id="single"), pytest.param(True, id="multipart")]


def _copy_path(monkeypatch: pytest.MonkeyPatch, multipart: bool) -> None:
    """Route a small object through the multipart copy; one part may be under 5 MiB."""
    if multipart:
        monkeypatch.setattr(_s3_client, "LARGE_OBJECT_THRESHOLD", 1)


def test_rewrite_merges_and_keeps_headers_and_acl(client: S3Client, bucket: str) -> None:
    _put_with_headers(client, bucket, "k")
    _rewrite(client, bucket, "k", lambda meta: {**meta, "b": "20", "c": "3"})
    assert client.object_get_metadata(bucket, "k") == {"a": "1", "b": "20", "c": "3"}
    head = _head(client, bucket, "k")
    assert head["ContentType"] == "text/plain"
    assert head["CacheControl"] == "max-age=60"
    assert canned_acl_from_grants(client.object_get_acl(bucket, "k")) == "public-read"
    assert client.object_get_stream(bucket, "k").read() == b"body"


def test_rewrite_replaces_the_whole_metadata(client: S3Client, bucket: str) -> None:
    _put_with_headers(client, bucket, "k")
    _rewrite(client, bucket, "k", lambda _: {"c": "3"})
    assert client.object_get_metadata(bucket, "k") == {"c": "3"}
    assert _head(client, bucket, "k")["ContentType"] == "text/plain"
    assert canned_acl_from_grants(client.object_get_acl(bucket, "k")) == "public-read"


def test_rewrite_explicit_acl_wins(client: S3Client, bucket: str) -> None:
    _put_with_headers(client, bucket, "k")
    _rewrite(client, bucket, "k", lambda meta: meta, acl="private")
    assert canned_acl_from_grants(client.object_get_acl(bucket, "k")) is None


@pytest.mark.parametrize(
    ("acl", "acl_reads"),
    [pytest.param(None, 1, id="kept"), pytest.param("private", 0, id="explicit")],
)
def test_copy_source_reads_the_acl_only_to_keep_it(
    client: S3Client,
    bucket: str,
    monkeypatch: pytest.MonkeyPatch,
    acl: ObjectCannedACL | None,
    acl_reads: int,
) -> None:
    _put_with_headers(client, bucket, "k")
    heads = _spy(monkeypatch, client, "head_object")
    grants = _spy(monkeypatch, client, "get_object_acl")
    src = client.object_copy_source(bucket, "k", acl)
    assert (len(heads), len(grants)) == (1, acl_reads)
    assert src.write_acl == (acl or "public-read")


def test_rewrite_keeps_expires_storage_class_and_redirect(client: S3Client, bucket: str) -> None:
    expires = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
    client._client.put_object(
        Bucket=bucket,
        Key="k",
        Body=b"x",
        Expires=expires,
        StorageClass="STANDARD_IA",
        WebsiteRedirectLocation="/elsewhere",
    )
    _rewrite(client, bucket, "k", lambda _: {"a": "1"})
    head = _head(client, bucket, "k")
    assert head["Expires"] == expires
    assert head["StorageClass"] == "STANDARD_IA"
    assert head["WebsiteRedirectLocation"] == "/elsewhere"


@pytest.mark.parametrize("storage_class", ["STANDARD", "GLACIER", "DEEP_ARCHIVE"])
@pytest.mark.parametrize("multipart", _COPY_PATHS)
def test_rewrite_sends_no_default_or_archive_storage_class(
    client: S3Client,
    bucket: str,
    monkeypatch: pytest.MonkeyPatch,
    multipart: bool,
    storage_class: str,
) -> None:
    """A restored archive object is not archived again, which would leave it unreadable.

    moto's HEAD names no class, so the HEAD is patched → [STORAGE.md](STORAGE.md#s3-copies).
    """
    _copy_path(monkeypatch, multipart)
    client.object_put(bucket, "k", b"x")
    patch_head(monkeypatch, client._client, lambda head: {**head, "StorageClass": storage_class})
    writes = _spy(monkeypatch, client, "create_multipart_upload" if multipart else "copy_object")
    _rewrite(client, bucket, "k", lambda _: {"a": "1"})
    assert ["StorageClass" in call for call in writes] == [False]


def test_rewrite_keeps_the_sse_kms_key(client: S3Client, bucket: str) -> None:
    client._client.put_object(
        Bucket=bucket,
        Key="k",
        Body=b"x",
        ServerSideEncryption="aws:kms",
        SSEKMSKeyId="own-key",
        BucketKeyEnabled=True,
    )
    _rewrite(client, bucket, "k", lambda _: {"a": "1"})
    head = _head(client, bucket, "k")
    assert head["ServerSideEncryption"] == "aws:kms"
    assert str(head["SSEKMSKeyId"]).endswith("own-key")
    assert head["BucketKeyEnabled"] is True


def test_rewrite_is_conditional_on_the_head_etag(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.object_put(bucket, "k", b"x")
    src = client.object_copy_source(bucket, "k")
    copies = _spy(monkeypatch, client, "copy_object")
    _rewrite(client, bucket, "k", lambda _: {"a": "1"})
    assert [call["CopySourceIfMatch"] for call in copies] == [src.etag]
    assert [call["IfMatch"] for call in copies] == [src.etag]


@pytest.mark.parametrize("multipart", [False, True], ids=["single", "multipart"])
def test_rewrite_falls_back_to_the_bare_etag(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch, multipart: bool
) -> None:
    """An endpoint matching ``IfMatch`` only on the bare ETag still takes the rewrite; the copy
    source condition stays quoted, and a multipart retry resends only the completion."""
    client.object_put(bucket, "k", b"body", metadata={"a": "1"})
    etag = str(_head(client, bucket, "k")["ETag"])
    if multipart:
        monkeypatch.setattr(_s3_client, "LARGE_OBJECT_THRESHOLD", 1)
    name = "complete_multipart_upload" if multipart else "copy_object"
    monkeypatch.setattr(client._client, name, bare_if_match_only(getattr(client._client, name)))
    sent = _spy(monkeypatch, client, name)
    parts = _spy(monkeypatch, client, "upload_part_copy")
    _rewrite(client, bucket, "k", lambda meta: {**meta, "b": "2"})

    assert [call["IfMatch"] for call in sent] == [etag, etag.strip('"')]
    # Indexed, so a missing guard fails: both copies when single, the one part when multipart.
    guarded = parts if multipart else sent
    assert [call["CopySourceIfMatch"] for call in guarded] == [etag] * (1 if multipart else 2)
    assert client.object_get_metadata(bucket, "k") == {"a": "1", "b": "2"}


def test_rewrite_tries_the_next_candidate_on_the_same_source(
    client: S3Client,
    bucket: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A candidate over the size limit gives way to the next: one HEAD, one ACL read, one ETag."""
    client.object_put(bucket, "k", b"x", metadata={"old": "1"})
    heads = _spy(monkeypatch, client, "head_object")
    acls = _spy(monkeypatch, client, "get_object_acl")
    real = client._client.copy_object
    copies: list[dict[str, Any]] = []

    def refuse_first(**kwargs: Any) -> Any:
        copies.append(kwargs)
        if len(copies) == 1:
            raise client_error("MetadataTooLarge", status=400)
        return real(**kwargs)

    monkeypatch.setattr(client._client, "copy_object", refuse_first)
    with caplog.at_level(logging.WARNING, logger="txstore._s3_client"):
        client.object_rewrite_metadata(
            bucket, "k", lambda meta: ({**meta, "new": "2"}, {"new": "2"})
        )

    assert (len(heads), len(acls)) == (1, 1)
    assert [call["Metadata"] for call in copies] == [{"old": "1", "new": "2"}, {"new": "2"}]
    assert len({call["IfMatch"] for call in copies}) == 1
    assert "exceeds the S3 limit; replacing it with keys ['new']" in caplog.text
    assert client.object_get_metadata(bucket, "k") == {"new": "2"}


@pytest.mark.parametrize(
    ("error", "copies"),
    [
        pytest.param(client_error("MetadataTooLarge", status=400), 2, id="last-too-large"),
        pytest.param(client_error("AccessDenied", 403), 1, id="other-error-raised"),
    ],
)
def test_rewrite_raises_what_no_candidate_survives(
    client: S3Client,
    bucket: str,
    monkeypatch: pytest.MonkeyPatch,
    error: ClientError,
    copies: int,
) -> None:
    """Only ``MetadataTooLarge`` before the last candidate moves on; anything else is raised."""
    client.object_put(bucket, "k", b"x", metadata={"old": "1"})
    copy = Mock(side_effect=error)
    monkeypatch.setattr(client._client, "copy_object", copy)

    with pytest.raises(ClientError) as raised:
        client.object_rewrite_metadata(bucket, "k", lambda meta: (meta, {}))

    assert raised.value is error
    assert copy.call_count == copies
    assert client.object_get_metadata(bucket, "k") == {"old": "1"}


@pytest.mark.parametrize(
    ("field", "missing"),
    [
        pytest.param("ETag", "ETag", id="etag"),
        pytest.param("ContentLength", "content length", id="size"),
    ],
)
def test_copy_source_refuses_a_head_without_etag_or_size(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch, field: str, missing: str
) -> None:
    """The copy needs both, so the source fails before it spends an ACL read."""
    client.object_put(bucket, "k", b"x")
    patch_head(
        monkeypatch, client._client, lambda head: {k: v for k, v in head.items() if k != field}
    )
    grants = _spy(monkeypatch, client, "get_object_acl")
    with pytest.raises(OSError, match=f"returned no {missing}"):
        client.object_copy_source(bucket, "k")
    assert grants == []


def test_metadata_keys_read_lowercase_from_an_endpoint_that_keeps_their_case(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AWS lowercases keys; an endpoint that keeps their case reads and rewrites the same."""
    client.object_put(bucket, "k", b"x")
    patch_head(monkeypatch, client._client, lambda head: {**head, "Metadata": {"Mixed-Case": "1"}})
    assert client.object_get_metadata(bucket, "k") == {"mixed-case": "1"}
    assert client.object_copy_source(bucket, "k").metadata == {"mixed-case": "1"}


def test_a_large_copy_writes_the_metadata_keys_lowercase(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The multipart upload is given the HEAD's keys lowercased, as a rewrite's are."""
    _large_object(client, bucket, monkeypatch)
    patch_head(monkeypatch, client._client, lambda head: {**head, "Metadata": {"Mixed-Case": "1"}})
    created = _spy(monkeypatch, client, "create_multipart_upload")
    client.object_copy(bucket, "big", "dst")
    assert [call["Metadata"] for call in created] == [{"mixed-case": "1"}]


def test_large_object_metadata_rewrite_uses_multipart_copy(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At or above the threshold the rewrite copies ranges; moto requires 5 MiB parts."""
    part = 5 * _s3_client.MIB
    monkeypatch.setattr(_s3_client, "LARGE_OBJECT_THRESHOLD", 1)
    monkeypatch.setattr(_s3_client, "MULTIPART_COPY_PART_SIZE", part)
    body = bytes(range(256)) * (part * 2 // 256) + b"tail"
    client._s3.Object(bucket, "big").put(
        Body=body,
        Metadata={"a": "1"},
        ContentType="application/x-big",
        ACL="public-read",
        StorageClass="STANDARD_IA",
    )
    src = client.object_copy_source(bucket, "big")
    calls = _spy(monkeypatch, client, "upload_part_copy")
    completes = _spy(monkeypatch, client, "complete_multipart_upload")
    _rewrite(client, bucket, "big", lambda meta: {**meta, "b": "2"})
    assert [call["CopySourceRange"] for call in calls] == [
        f"bytes=0-{part - 1}",
        f"bytes={part}-{2 * part - 1}",
        f"bytes={2 * part}-{len(body) - 1}",
    ]
    assert {call["CopySourceIfMatch"] for call in calls} == {src.etag}
    assert [call["IfMatch"] for call in completes] == [src.etag]
    assert client.object_get_metadata(bucket, "big") == {"a": "1", "b": "2"}
    assert client.object_get_stream(bucket, "big").read() == body
    head = _head(client, bucket, "big")
    assert head["ContentType"] == "application/x-big"
    assert head["StorageClass"] == "STANDARD_IA"
    assert canned_acl_from_grants(client.object_get_acl(bucket, "big")) == "public-read"


@pytest.mark.parametrize(
    ("size", "part_size"),
    [
        pytest.param(5 * _s3_client.GIB, 256 * _s3_client.MIB, id="threshold"),
        pytest.param(10_000 * 256 * _s3_client.MIB, 256 * _s3_client.MIB, id="at-part-limit"),
        pytest.param(10_000 * 256 * _s3_client.MIB + 1, 256 * _s3_client.MIB + 1, id="over"),
        # S3's largest object: ceil(5 TiB / 10,000) bytes per range.
        pytest.param(5 * 1024 * _s3_client.GIB, 549_755_814, id="5-tib"),
    ],
)
def test_multipart_copy_ranges_grow_to_fit_the_part_limit(size: int, part_size: int) -> None:
    """S3 refuses part 10,001, so a source above 10,000 default ranges gets larger ones."""
    assert _s3_client._copy_part_size(size) == part_size
    assert -(-size // part_size) <= _s3_client.MULTIPART_MAX_PARTS


def test_multipart_copy_over_the_part_limit_copies_larger_ranges(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the limit patched to two parts, a three-range source is copied in two."""
    part = 5 * _s3_client.MIB
    monkeypatch.setattr(_s3_client, "LARGE_OBJECT_THRESHOLD", 1)
    monkeypatch.setattr(_s3_client, "MULTIPART_COPY_PART_SIZE", part)
    monkeypatch.setattr(_s3_client, "MULTIPART_MAX_PARTS", 2)
    body = b"x" * (part * 2) + b"tail"
    client.object_put(bucket, "big", body)
    calls = _spy(monkeypatch, client, "upload_part_copy")
    client.object_copy(bucket, "big", "dst")
    half = (len(body) + 1) // 2
    assert [call["CopySourceRange"] for call in calls] == [
        f"bytes=0-{half - 1}",
        f"bytes={half}-{len(body) - 1}",
    ]
    assert client.object_get_stream(bucket, "dst").read() == body


# Both large-object operations share one multipart routine; a copy completes unconditionally.
_LARGE_OPS = [
    pytest.param(
        lambda client, bucket: _rewrite(client, bucket, "big", lambda meta: {**meta, "b": "2"}),
        id="rewrite",
    ),
    pytest.param(lambda client, bucket: client.object_copy(bucket, "big", "dst"), id="copy"),
]
_LargeOp = Callable[[S3Client, str], object]


def _large_object(client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Seed `big` and route it through the multipart routine; one part may be under 5 MiB."""
    monkeypatch.setattr(_s3_client, "LARGE_OBJECT_THRESHOLD", 1)
    client.object_put(bucket, "big", b"x" * 10, metadata={"a": "1"})


def _assert_untouched(client: S3Client, bucket: str) -> None:
    """No upload is left, the source keeps its metadata, and no copy landed."""
    assert client._client.list_multipart_uploads(Bucket=bucket).get("Uploads", []) == []
    assert client.object_get_metadata(bucket, "big") == {"a": "1"}
    assert not _object_exists(client, bucket, "dst")


def _raising(error: Exception) -> Callable[..., None]:
    def call(**_: object) -> None:
        raise error

    return call


@pytest.mark.parametrize("op", _LARGE_OPS)
def test_multipart_copy_aborts_when_a_part_returns_no_etag(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch, op: _LargeOp
) -> None:
    """A malformed part response raises an OSError, which callers wrap as a boto3 failure."""
    _large_object(client, bucket, monkeypatch)
    monkeypatch.setattr(client._client, "upload_part_copy", lambda **_: {"CopyPartResult": {}})
    with pytest.raises(OSError, match="returned no ETag"):
        op(client, bucket)
    _assert_untouched(client, bucket)


@pytest.mark.parametrize("op", _LARGE_OPS)
@pytest.mark.parametrize("status", ["500", "412"])
def test_multipart_copy_aborts_on_part_failure(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch, status: str, op: _LargeOp
) -> None:
    """A 412 is a part whose source changed after the HEAD; it aborts like any failure."""
    _large_object(client, bucket, monkeypatch)
    boom = client_error(status, op="UploadPartCopy")
    monkeypatch.setattr(client._client, "upload_part_copy", _raising(boom))
    with pytest.raises(ClientError) as info:
        op(client, bucket)
    assert info.value is boom
    _assert_untouched(client, bucket)


@pytest.mark.parametrize("op", _LARGE_OPS)
def test_multipart_copy_aborts_on_completion_failure(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch, op: _LargeOp
) -> None:
    """The copy's unconditional completion sits inside the abort as the rewrite's does."""
    _large_object(client, bucket, monkeypatch)
    boom = client_error("500", op="CompleteMultipartUpload")
    monkeypatch.setattr(client._client, "complete_multipart_upload", _raising(boom))
    with pytest.raises(ClientError) as info:
        op(client, bucket)
    assert info.value is boom
    _assert_untouched(client, bucket)


@pytest.mark.parametrize("op", _LARGE_OPS)
def test_multipart_copy_raises_the_part_failure_when_the_abort_fails(
    client: S3Client,
    bucket: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    op: _LargeOp,
) -> None:
    _large_object(client, bucket, monkeypatch)
    boom = client_error("500", op="UploadPartCopy")
    monkeypatch.setattr(client._client, "upload_part_copy", _raising(boom))
    monkeypatch.setattr(
        client._client,
        "abort_multipart_upload",
        _raising(client_error("503", op="AbortMultipartUpload")),
    )
    with caplog.at_level(logging.WARNING), pytest.raises(ClientError) as info:
        op(client, bucket)
    assert info.value is boom
    assert "Abort of multipart copy" in caplog.text


@pytest.mark.parametrize("op", _LARGE_OPS)
def test_multipart_copy_raises_a_tag_read_failure_before_the_upload(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch, op: _LargeOp
) -> None:
    """Tags it could not read are not dropped silently: nothing is copied."""
    _large_object(client, bucket, monkeypatch)
    denied = client_error("AccessDenied", 403, op="GetObjectTagging")
    monkeypatch.setattr(client._client, "get_object_tagging", _raising(denied))
    creates = _spy(monkeypatch, client, "create_multipart_upload")
    with pytest.raises(ClientError) as info:
        op(client, bucket)
    assert info.value is denied
    assert creates == []
    _assert_untouched(client, bucket)


# Tag characters a ``Tagging`` value has to encode: space, `=`, `/`, `+`, non-ASCII; sorted.
_TAGS = [("a b", "x=y"), ("město", "žluť"), ("path", "/c+d")]


@pytest.mark.parametrize(
    "tagged", [pytest.param(True, id="tagged"), pytest.param(False, id="none")]
)
def test_large_object_rewrite_keeps_tags(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch, tagged: bool
) -> None:
    """A multipart upload starts untagged, so the tags are read and passed again."""
    monkeypatch.setattr(_s3_client, "LARGE_OBJECT_THRESHOLD", 1)
    client._client.put_object(
        Bucket=bucket, Key="big", Body=b"x" * 10, Tagging=urlencode(_TAGS if tagged else [])
    )
    tag_writes = _spy(monkeypatch, client, "put_object_tagging")
    _rewrite(client, bucket, "big", lambda meta: {**meta, "b": "2"})
    assert object_tags(client._client, bucket, "big") == (_TAGS if tagged else [])
    assert len(tag_writes) == tagged


# Each large-object operation with the key it writes.
_LARGE_TARGETS = [
    pytest.param(*op.values, key, id=op.id)
    for op, key in zip(_LARGE_OPS, ("big", "dst"), strict=True)
]


@pytest.mark.parametrize(("op", "key"), _LARGE_TARGETS)
@pytest.mark.parametrize(
    "tags", [pytest.param(_TAGS, id="short"), pytest.param(LONG_TAGS, id="long")]
)
def test_multipart_copy_writes_the_tags_after_the_completion(
    client: S3Client,
    bucket: str,
    monkeypatch: pytest.MonkeyPatch,
    op: _LargeOp,
    key: str,
    tags: list[tuple[str, str]],
) -> None:
    """moto takes any header size, so the request that carried the tags is checked."""
    _large_object(client, bucket, monkeypatch)
    tag_object(client._client, bucket, "big", tags)
    creates = _spy(monkeypatch, client, "create_multipart_upload")
    tag_writes = _spy(monkeypatch, client, "put_object_tagging")
    op(client, bucket)
    assert object_tags(client._client, bucket, key) == tags
    assert "Tagging" not in creates[0]
    assert [call["Key"] for call in tag_writes] == [key]


@pytest.mark.parametrize(("op", "key"), _LARGE_TARGETS)
@pytest.mark.parametrize("failure", tag_write_failures())
def test_multipart_copy_raises_a_late_tag_write_failure_with_the_object_untagged(
    client: S3Client,
    bucket: str,
    monkeypatch: pytest.MonkeyPatch,
    op: _LargeOp,
    key: str,
    failure: Exception,
) -> None:
    """The completed copy or rewrite stays, without the tags; nothing is left to abort."""
    _large_object(client, bucket, monkeypatch)
    tag_object(client._client, bucket, "big", LONG_TAGS)
    monkeypatch.setattr(client._client, "put_object_tagging", _raising(failure))
    with pytest.raises(S3LateTagError) as info:
        op(client, bucket)
    assert info.value.__cause__ is failure
    assert client._client.list_multipart_uploads(Bucket=bucket).get("Uploads", []) == []
    assert object_tags(client._client, bucket, key) == []


@pytest.mark.parametrize(("op", "key"), _LARGE_TARGETS)
def test_a_late_tag_write_that_landed_with_its_response_lost_raises_with_the_tags_kept(
    client: S3Client,
    bucket: str,
    monkeypatch: pytest.MonkeyPatch,
    op: _LargeOp,
    key: str,
) -> None:
    """A lost response does not prove the tags missing: the call raises, and they stay."""
    _large_object(client, bucket, monkeypatch)
    tag_object(client._client, bucket, "big", LONG_TAGS)
    real = client._client.put_object_tagging
    lost = EndpointConnectionError(endpoint_url="https://s3.invalid")

    def landed_then_lost(**kwargs: Any) -> None:
        real(**kwargs)
        raise lost

    monkeypatch.setattr(client._client, "put_object_tagging", landed_then_lost)
    with pytest.raises(S3LateTagError) as info:
        op(client, bucket)
    assert info.value.__cause__ is lost
    assert object_tags(client._client, bucket, key) == LONG_TAGS


# A completion response lost after it landed: botocore's retries exhausted, or a resent completion
# refused once the first had replaced the ETag its `IfMatch` named.
_LOST_COMPLETIONS = [
    pytest.param(EndpointConnectionError(endpoint_url="https://s3.invalid"), id="lost"),
    pytest.param(client_error("PreconditionFailed", 412, op="CompleteMultipartUpload"), id="412"),
]


@pytest.mark.parametrize(("op", "key"), _LARGE_TARGETS)
@pytest.mark.parametrize("failure", _LOST_COMPLETIONS)
def test_a_completion_that_landed_with_its_response_lost_writes_the_tags(
    client: S3Client,
    bucket: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    op: _LargeOp,
    key: str,
    failure: Exception,
) -> None:
    """The upload is gone, so it completed: aborting it and raising would drop the tags."""
    _large_object(client, bucket, monkeypatch)
    tag_object(client._client, bucket, "big", _TAGS)
    real = client._client.complete_multipart_upload

    def landed_then_failing(**kwargs: Any) -> None:
        real(**kwargs)
        raise failure

    monkeypatch.setattr(client._client, "complete_multipart_upload", landed_then_failing)
    aborts = _spy(monkeypatch, client, "abort_multipart_upload")
    with caplog.at_level(logging.WARNING):
        op(client, bucket)
    assert aborts == []
    assert object_tags(client._client, bucket, key) == _TAGS
    assert "completed though its completion failed" in caplog.text


@pytest.mark.parametrize("op", _LARGE_OPS)
@pytest.mark.parametrize(
    "head_failure",
    [
        pytest.param(client_error("AccessDenied", 403, op="HeadObject"), id="refused"),
        pytest.param(EndpointConnectionError(endpoint_url="https://s3.invalid"), id="lost"),
    ],
)
def test_a_completion_failure_whose_head_fails_aborts(
    client: S3Client,
    bucket: str,
    monkeypatch: pytest.MonkeyPatch,
    op: _LargeOp,
    head_failure: Exception,
) -> None:
    """A HEAD that cannot tell counts as not landed, so the upload is aborted as before."""
    _large_object(client, bucket, monkeypatch)
    boom = client_error("500", op="CompleteMultipartUpload")
    heads: list[object] = []

    def head(**kwargs: object) -> None:
        heads.append(kwargs)
        raise head_failure

    with monkeypatch.context() as m:

        def failing(**_: object) -> None:
            # The upload reads as gone, so only the HEAD can tell whether it landed.
            gone = client_error("NoSuchUpload", 404, op="ListParts")
            m.setattr(client._client, "list_parts", _raising(gone))
            m.setattr(client._client, "head_object", head)
            raise boom

        m.setattr(client._client, "complete_multipart_upload", failing)
        with pytest.raises(ClientError) as info:
            op(client, bucket)
    assert info.value is boom
    assert len(heads) == 1
    _assert_untouched(client, bucket)


def test_multipart_etag_is_the_md5_of_the_part_md5s_with_the_part_count() -> None:
    parts: list[Any] = [
        {"PartNumber": 1, "ETag": '"' + hashlib.md5(b"a").hexdigest() + '"'},
        {"PartNumber": 2, "ETag": '"' + hashlib.md5(b"b").hexdigest() + '"'},
    ]
    digests = hashlib.md5(b"a").digest() + hashlib.md5(b"b").digest()
    assert _multipart_etag(parts) == f'"{hashlib.md5(digests).hexdigest()}-2"'


def test_multipart_etag_of_a_part_etag_that_is_not_hex_is_none() -> None:
    """Under SSE-C, for one, a part ETag need not be hex, so no landed upload can be proven."""
    assert _multipart_etag([{"PartNumber": 1, "ETag": '"not-hex"'}]) is None


def _abort_then_complete(client: S3Client, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every completion meet an upload another client aborted after its last part."""
    real = client._client.complete_multipart_upload

    def aborted(**kwargs: Any) -> object:
        client._client.abort_multipart_upload(
            Bucket=kwargs["Bucket"], Key=kwargs["Key"], UploadId=kwargs["UploadId"]
        )
        return real(**kwargs)

    monkeypatch.setattr(client._client, "complete_multipart_upload", aborted)


@pytest.mark.parametrize("op", _LARGE_OPS)
@pytest.mark.parametrize("tagged", [False, True], ids=["untagged", "tagged"])
def test_a_completion_of_an_upload_aborted_elsewhere_raises(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch, op: _LargeOp, tagged: bool
) -> None:
    """Its completion fails as a lost response's can, but nothing landed: no success claimed."""
    _large_object(client, bucket, monkeypatch)
    if tagged:
        tag_object(client._client, bucket, "big", _TAGS)
    _abort_then_complete(client, monkeypatch)
    with pytest.raises(ClientError):
        op(client, bucket)
    _assert_untouched(client, bucket)


def test_an_aborted_rewrite_of_a_key_rewritten_from_the_same_bytes_raises(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same bytes in the same ranges make the same ETag, so the metadata decides."""
    _large_object(client, bucket, monkeypatch)
    _rewrite(client, bucket, "big", lambda meta: {**meta, "b": "2"})
    set_default_acl(client._client, bucket, "big")
    _abort_then_complete(client, monkeypatch)
    with pytest.raises(ClientError, match="CompleteMultipartUpload"):
        _rewrite(client, bucket, "big", lambda meta: {**meta, "c": "3"})
    assert client.object_get_metadata(bucket, "big") == {"a": "1", "b": "2"}


@pytest.mark.parametrize("op", _LARGE_OPS)
def test_a_failed_completion_over_a_destination_that_already_matched_raises(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch, op: _LargeOp
) -> None:
    """A repeat makes the ETag and metadata already there, but its upload is still pending."""
    _large_object(client, bucket, monkeypatch)
    op(client, bucket)
    set_default_acl(client._client, bucket, "big")
    boom = client_error("500", op="CompleteMultipartUpload")
    monkeypatch.setattr(client._client, "complete_multipart_upload", _raising(boom))
    with pytest.raises(ClientError) as info:
        op(client, bucket)
    assert info.value is boom
    assert client._client.list_multipart_uploads(Bucket=bucket).get("Uploads", []) == []


def test_a_failed_acl_only_rewrite_keeps_the_old_acl_and_raises(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unchanged metadata cannot tell the rewrite apart from the one before it."""
    _large_object(client, bucket, monkeypatch)
    _rewrite(client, bucket, "big", dict, acl="public-read")
    monkeypatch.setattr(
        client._client,
        "complete_multipart_upload",
        _raising(client_error("500", op="CompleteMultipartUpload")),
    )
    with pytest.raises(ClientError, match="CompleteMultipartUpload"):
        _rewrite(client, bucket, "big", dict, acl="private")
    assert grants_all_users_read(client.object_get_acl(bucket, "big"))
    assert client._client.list_multipart_uploads(Bucket=bucket).get("Uploads", []) == []


def test_a_gone_upload_whose_part_etags_are_not_hex_has_not_landed(
    client: S3Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No multipart ETag can be computed, so a HEAD without one proves nothing."""
    monkeypatch.setattr(
        client._client,
        "list_parts",
        _raising(client_error("NoSuchUpload", 404, op="ListParts")),
    )
    monkeypatch.setattr(client._client, "head_object", lambda **_: {"Metadata": {"a": "1"}})
    parts: list[Any] = [{"PartNumber": 1, "ETag": '"not-hex"'}]
    assert not client._completion_landed("b", "k", "upload", parts, {"a": "1"})


@pytest.mark.parametrize("op", _LARGE_OPS)
def test_a_failed_completion_whose_part_etags_are_not_hex_aborts(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch, op: _LargeOp
) -> None:
    """Without a multipart ETag to compare, the upload is aborted before `ListParts` is asked."""
    _large_object(client, bucket, monkeypatch)
    real_part = client._client.upload_part_copy

    def part_not_hex(**kwargs: Any) -> Any:
        response = real_part(**kwargs)
        response["CopyPartResult"]["ETag"] = '"not-hex"'
        return response

    monkeypatch.setattr(client._client, "upload_part_copy", part_not_hex)
    boom = client_error("500", op="CompleteMultipartUpload")
    monkeypatch.setattr(client._client, "complete_multipart_upload", _raising(boom))
    asked = _spy(monkeypatch, client, "list_parts")
    with pytest.raises(ClientError) as info:
        op(client, bucket)
    assert info.value is boom
    assert asked == []
    _assert_untouched(client, bucket)


def test_an_acl_only_rewrite_of_an_upload_aborted_elsewhere_raises(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The metadata is unchanged, so only the ETag tells the old object from the upload."""
    _large_object(client, bucket, monkeypatch)
    _abort_then_complete(client, monkeypatch)
    with pytest.raises(ClientError, match="CompleteMultipartUpload"):
        _rewrite(client, bucket, "big", dict, acl="public-read")
    assert not grants_all_users_read(client.object_get_acl(bucket, "big"))


@pytest.mark.parametrize("op", _LARGE_OPS)
@pytest.mark.parametrize(
    "list_failure",
    [
        pytest.param(client_error("AccessDenied", 403, op="ListParts"), id="refused"),
        pytest.param(EndpointConnectionError(endpoint_url="https://s3.invalid"), id="lost"),
    ],
)
def test_a_failed_completion_whose_list_parts_fails_raises(
    client: S3Client,
    bucket: str,
    monkeypatch: pytest.MonkeyPatch,
    op: _LargeOp,
    list_failure: Exception,
) -> None:
    """Without ``ListParts`` no upload can be shown gone, so even one that landed raises."""
    _large_object(client, bucket, monkeypatch)
    real = client._client.complete_multipart_upload
    boom = client_error("500", op="CompleteMultipartUpload")

    def landed_then_failing(**kwargs: Any) -> None:
        real(**kwargs)
        raise boom

    monkeypatch.setattr(client._client, "complete_multipart_upload", landed_then_failing)
    monkeypatch.setattr(client._client, "list_parts", _raising(list_failure))
    aborts = _spy(monkeypatch, client, "abort_multipart_upload")
    with pytest.raises(ClientError) as info:
        op(client, bucket)
    assert info.value is boom
    assert len(aborts) == 1


# Each large-object operation with the key it writes and the tags a retry after a failed late tag
# write gives it: a copy reads its tagged source again, a rewrite the object it left untagged.
_LARGE_RETRIES = [
    pytest.param(*op.values, key, tags, id=op.id)
    for op, key, tags in zip(_LARGE_OPS, ("big", "dst"), ([], LONG_TAGS), strict=True)
]


@pytest.mark.parametrize(("op", "key", "retried_tags"), _LARGE_RETRIES)
def test_a_retry_after_a_late_tag_failure_reads_its_source_again(
    client: S3Client,
    bucket: str,
    monkeypatch: pytest.MonkeyPatch,
    op: _LargeOp,
    key: str,
    retried_tags: list[tuple[str, str]],
) -> None:
    _large_object(client, bucket, monkeypatch)
    tag_object(client._client, bucket, "big", LONG_TAGS)
    denied = client_error("AccessDenied", 403, op="PutObjectTagging")
    with monkeypatch.context() as m:
        m.setattr(client._client, "put_object_tagging", _raising(denied))
        with pytest.raises(S3LateTagError):
            op(client, bucket)
    set_default_acl(client._client, bucket, "big")

    op(client, bucket)

    assert object_tags(client._client, bucket, key) == retried_tags


# Copies


@pytest.mark.parametrize("multipart", _COPY_PATHS)
@pytest.mark.parametrize(("acl", "expected"), [("public-read", "public-read"), ("private", None)])
def test_object_copy_carries_group_acl(
    client: S3Client,
    bucket: str,
    monkeypatch: pytest.MonkeyPatch,
    acl: ObjectCannedACL,
    expected: str | None,
    multipart: bool,
) -> None:
    _copy_path(monkeypatch, multipart)
    client.object_put(bucket, "src", b"data", metadata={"m": "1"}, acl=acl)
    writes = _spy(monkeypatch, client, "create_multipart_upload" if multipart else "copy_object")
    client.object_copy(bucket, "src", "dst")
    assert client.object_get_stream(bucket, "dst").read() == b"data"
    assert client.object_get_metadata(bucket, "dst") == {"m": "1"}
    assert [call.get("ACL") for call in writes] == [expected]


@pytest.mark.parametrize(
    ("multipart", "acl", "expected"),
    [
        pytest.param(False, "public-read", "public-read", id="single-public"),
        pytest.param(False, "private", None, id="single-private"),
        pytest.param(True, "public-read", "public-read", id="multipart-public"),
        pytest.param(
            True,
            "private",
            None,
            id="multipart-private",
            marks=pytest.mark.xfail(
                raises=ClientError,
                strict=True,
                reason="moto 5.2 fails the ACL read of a multipart upload sent no ACL",
            ),
        ),
    ],
)
def test_object_copy_lands_with_the_group_acl(
    client: S3Client,
    bucket: str,
    monkeypatch: pytest.MonkeyPatch,
    multipart: bool,
    acl: ObjectCannedACL,
    expected: str | None,
) -> None:
    """Read back from the copy's grants; the request each copy sent is checked above."""
    _copy_path(monkeypatch, multipart)
    client.object_put(bucket, "src", b"data", acl=acl)
    client.object_copy(bucket, "src", "dst")
    assert canned_acl_from_grants(client.object_get_acl(bucket, "dst")) == expected


@pytest.mark.parametrize("multipart", _COPY_PATHS)
@pytest.mark.parametrize(("acl", "expected"), [("public-read", "public-read"), ("private", None)])
def test_object_copy_returns_the_acl_it_copied_with(
    client: S3Client,
    bucket: str,
    monkeypatch: pytest.MonkeyPatch,
    acl: ObjectCannedACL,
    expected: str | None,
    multipart: bool,
) -> None:
    _copy_path(monkeypatch, multipart)
    client.object_put(bucket, "src", b"data", acl=acl)
    assert client.object_copy(bucket, "src", "dst") == expected


@pytest.mark.parametrize("multipart", _COPY_PATHS)
def test_object_copy_with_an_explicit_acl_skips_the_grant_read(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch, multipart: bool
) -> None:
    _copy_path(monkeypatch, multipart)
    client.object_put(bucket, "src", b"data", acl="private")
    with monkeypatch.context() as m:
        m.setattr(client, "object_get_acl", lambda *_: pytest.fail("grant read"))
        assert client.object_copy(bucket, "src", "dst", acl="public-read") == "public-read"
    assert canned_acl_from_grants(client.object_get_acl(bucket, "dst")) == "public-read"


@pytest.mark.parametrize("multipart", _COPY_PATHS)
def test_object_copy_keeps_tags(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch, multipart: bool
) -> None:
    _copy_path(monkeypatch, multipart)
    client._client.put_object(Bucket=bucket, Key="src", Body=b"x" * 10, Tagging=urlencode(_TAGS))
    client.object_copy(bucket, "src", "dst")
    assert object_tags(client._client, bucket, "dst") == _TAGS


@pytest.mark.parametrize("multipart", _COPY_PATHS)
def test_object_copy_keeps_metadata_and_content_headers(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch, multipart: bool
) -> None:
    """A multipart upload starts empty, so the metadata and content headers are passed again."""
    _copy_path(monkeypatch, multipart)
    expires = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
    client._client.put_object(
        Bucket=bucket,
        Key="src",
        Body=b"body",
        Metadata={"a": "1"},
        ContentType="text/plain",
        ContentDisposition="attachment",
        CacheControl="max-age=60",
        Expires=expires,
    )
    client.object_copy(bucket, "src", "dst")
    assert client.object_get_metadata(bucket, "dst") == {"a": "1"}
    assert client.object_get_stream(bucket, "dst").read() == b"body"
    head = _head(client, bucket, "dst")
    assert head["ContentType"] == "text/plain"
    assert head["ContentDisposition"] == "attachment"
    assert head["CacheControl"] == "max-age=60"
    assert head["Expires"] == expires


@pytest.mark.parametrize("multipart", _COPY_PATHS)
def test_object_copy_keeps_storage_headers(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch, multipart: bool
) -> None:
    """moto keeps no bucket-key flag from a multipart upload, so the request is checked."""
    _copy_path(monkeypatch, multipart)
    writes = _spy(monkeypatch, client, "create_multipart_upload" if multipart else "copy_object")
    client._client.put_object(
        Bucket=bucket,
        Key="src",
        Body=b"x",
        StorageClass="STANDARD_IA",
        WebsiteRedirectLocation="/elsewhere",
        ServerSideEncryption="aws:kms",
        SSEKMSKeyId="own-key",
        BucketKeyEnabled=True,
    )
    client.object_copy(bucket, "src", "dst")
    head = _head(client, bucket, "dst")
    assert head["StorageClass"] == "STANDARD_IA"
    assert head["WebsiteRedirectLocation"] == "/elsewhere"
    assert head["ServerSideEncryption"] == "aws:kms"
    assert str(head["SSEKMSKeyId"]).endswith("own-key")
    assert [call["BucketKeyEnabled"] for call in writes] == [True]


@pytest.mark.parametrize("storage_class", ["STANDARD", "GLACIER", "DEEP_ARCHIVE"])
@pytest.mark.parametrize("multipart", _COPY_PATHS)
def test_object_copy_sends_no_default_or_archive_storage_class(
    client: S3Client,
    bucket: str,
    monkeypatch: pytest.MonkeyPatch,
    multipart: bool,
    storage_class: str,
) -> None:
    """The copy takes the endpoint default, so a restored archive source is not archived again."""
    _copy_path(monkeypatch, multipart)
    client.object_put(bucket, "src", b"x")
    patch_head(monkeypatch, client._client, lambda head: {**head, "StorageClass": storage_class})
    writes = _spy(monkeypatch, client, "create_multipart_upload" if multipart else "copy_object")
    client.object_copy(bucket, "src", "dst")
    assert ["StorageClass" in call for call in writes] == [False]


def test_object_copy_is_conditional_on_the_head_etag(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.object_put(bucket, "src", b"x")
    etag = _head(client, bucket, "src")["ETag"]
    copies = _spy(monkeypatch, client, "copy_object")
    client.object_copy(bucket, "src", "dst")
    assert [call["CopySourceIfMatch"] for call in copies] == [etag]
    assert "IfMatch" not in copies[0]


def test_large_object_copy_parts_are_conditional_and_its_completion_is_not(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the source is guarded: the copy may overwrite its destination."""
    _copy_path(monkeypatch, multipart=True)
    client.object_put(bucket, "src", b"x" * 10)
    etag = _head(client, bucket, "src")["ETag"]
    parts = _spy(monkeypatch, client, "upload_part_copy")
    completes = _spy(monkeypatch, client, "complete_multipart_upload")
    client.object_copy(bucket, "src", "dst")
    assert [call["CopySourceIfMatch"] for call in parts] == [etag]
    assert [call["Key"] for call in completes] == ["dst"]
    assert "IfMatch" not in completes[0]
    assert client.object_get_stream(bucket, "dst").read() == b"x" * 10


def test_object_copy_raises_a_refused_source_condition(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source changed since the HEAD (412) is raised, not copied; moto does not refuse it."""
    client.object_put(bucket, "src", b"x")
    refused = client_error("PreconditionFailed", 412, op="CopyObject")
    monkeypatch.setattr(client._client, "copy_object", _raising(refused))
    with pytest.raises(ClientError) as info:
        client.object_copy(bucket, "src", "dst")
    assert info.value is refused
    assert not _object_exists(client, bucket, "dst")


def test_object_copy_below_the_threshold_sends_one_head_and_no_tag_read(
    client: S3Client, bucket: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One HEAD reads the source; `CopyObject` carries the tags itself, so none are read."""
    client.object_put(bucket, "src", b"x")
    calls = {
        name: _spy(monkeypatch, client, name)
        for name in ("head_object", "copy_object", "get_object_tagging")
    }
    client.object_copy(bucket, "src", "dst", acl="private")
    assert {name: len(made) for name, made in calls.items()} == {
        "head_object": 1,
        "copy_object": 1,
        "get_object_tagging": 0,
    }


# Classifiers, the summary, and the ETag-form retry


# --- summary -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exc", "summary"),
    [
        (client_error("PreconditionFailed", 412), "412 PreconditionFailed"),
        (client_error("", 412), "412 ?"),
        (client_error("SlowDown"), "? SlowDown"),
        (client_error(), "? ?"),
    ],
    ids=["status-and-code", "status-only", "code-only", "neither"],
)
def test_s3_error_summary_names_status_and_code(exc: ClientError, summary: str) -> None:
    assert s3_error_summary(exc) == summary


# --- precondition failed ------------------------------------------------------------------------


@pytest.mark.parametrize("code", ["412", "PreconditionFailed"])
def test_precondition_accepts_every_refused_write_code(code: str) -> None:
    assert is_s3_precondition_failed(client_error(code)) is True


def test_precondition_accepts_a_412_status_whatever_the_code_says() -> None:
    """Relaxed on purpose: a vendor-specific 412 must still retry, not abort."""
    assert is_s3_precondition_failed(client_error("SomeVendorCode", status=412)) is True


def test_precondition_rejects_an_unrelated_failure() -> None:
    assert is_s3_precondition_failed(client_error("AccessDenied", status=403)) is False


# --- invalid argument ---------------------------------------------------------------------------


def test_invalid_argument_accepts_its_code() -> None:
    assert is_s3_invalid_argument(client_error("InvalidArgument", status=400)) is True


@pytest.mark.parametrize(
    ("code", "status"),
    [("RequestTimeout", 400), ("ExpiredToken", 400), ("", 400), ("PreconditionFailed", 412)],
    ids=["request-timeout", "expired-token", "bare-400", "precondition"],
)
def test_invalid_argument_rejects_other_failures(code: str, status: int) -> None:
    assert is_s3_invalid_argument(client_error(code, status=status)) is False


@pytest.mark.parametrize(
    ("code", "expected"),
    [("MetadataTooLarge", True), ("AccessDenied", False), ("", False)],
    ids=["too-large", "other-code", "no-code"],
)
def test_metadata_too_large_matches_only_its_code(code: str, expected: bool) -> None:
    assert is_s3_metadata_too_large(client_error(code, status=400)) is expected


def test_the_client_classifiers_reject_a_missing_key() -> None:
    missing = client_error("NoSuchKey", status=404)

    assert (
        is_s3_precondition_failed(missing),
        is_s3_invalid_argument(missing),
        is_s3_metadata_too_large(missing),
    ) == (False, False, False)


# --- ETag-form retry -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("etag", "bare"),
    [('"abc"', "abc"), ("abc", None), ("", None), ('"', None), ('""', None), ('"*"', None)],
    ids=["quoted", "unquoted", "empty", "lone-quote", "empty-quoted", "wildcard"],
)
def test_bare_etag_strips_only_surrounding_quotes(etag: str, bare: str | None) -> None:
    assert _bare_etag(etag) == bare


@pytest.mark.parametrize(
    ("etag", "error", "sent"),
    [
        ('"abc"', client_error("PreconditionFailed", 412), ['"abc"', "abc"]),
        ("abc", client_error("PreconditionFailed", 412), ["abc"]),
        ('""', client_error("PreconditionFailed", 412), ['""']),
        ('"abc"', client_error("ConditionalRequestConflict", 409), ['"abc"']),
        ('"abc"', client_error("NoSuchKey", 404), ['"abc"']),
    ],
    ids=[
        "quoted-412-retried-bare",
        "unquoted-412-once",
        "empty-quoted-412-once",
        "quoted-409-not-retried",
        "quoted-404-not-retried",
    ],
)
def test_retry_bare_etag_retries_only_a_412_on_a_quoted_etag(
    etag: str, error: ClientError, sent: list[str]
) -> None:
    forms: list[str] = []

    def refuse(form: str) -> None:
        forms.append(form)
        raise error

    with pytest.raises(ClientError) as raised:
        retry_bare_etag(refuse, etag)
    assert raised.value is error
    assert forms == sent


@pytest.mark.parametrize(
    ("code", "status", "keeps_first"),
    [
        ("InvalidArgument", 400, True),
        ("RequestTimeout", 400, False),
        ("SlowDown", 503, False),
        ("NoSuchKey", 404, False),
    ],
    ids=["bare-400-keeps-412", "bare-other-400-raised", "bare-503-raised", "bare-404-raised"],
)
def test_retry_bare_etag_failure(code: str, status: int, keeps_first: bool) -> None:
    """``InvalidArgument`` on the bare retry means the endpoint wants the quoted form, so the first
    412 stands; any other failure of the retry, another 400 included, is raised."""
    refused = client_error("PreconditionFailed", 412)
    retry_error = client_error(code, status)
    errors = [refused, retry_error]
    forms: list[str] = []

    def refuse(form: str) -> None:
        forms.append(form)
        raise errors[len(forms) - 1]

    with pytest.raises(ClientError) as raised:
        retry_bare_etag(refuse, '"abc"')
    assert raised.value is (refused if keeps_first else retry_error)
    assert raised.value.__context__ is None
    assert forms == ['"abc"', "abc"]
