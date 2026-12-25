"""S3 test helpers: moto-backed storages and botocore errors (TESTING.md#harness-and-gates)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from txstore import BucketCannedACL, ObjectCannedACL, StorageS3


def expired_lock_body(owner: str = "ghost") -> bytes:
    """An S3 lock body whose ``expires_at`` passed a second ago, so any waiter may break it."""
    return json.dumps(
        {"owner": owner, "expires_at": (datetime.now(UTC) - timedelta(seconds=1)).isoformat()}
    ).encode("utf-8")


def client_error(code: str | None = None, status: int | None = None, op: str = "Op") -> ClientError:
    """A `ClientError` shaped like a botocore response.

    Args:
        code: ``Error.Code``; ``None`` leaves the ``Error`` block out, ``""`` keeps an empty code.
        status: ``ResponseMetadata.HTTPStatusCode``; ``None`` leaves the block out.
        op: Operation name botocore puts in the message.
    """
    response: dict[str, object] = {}
    if code is not None:
        response["Error"] = {"Code": code, "Message": code or "error"}
    if status is not None:
        response["ResponseMetadata"] = {"HTTPStatusCode": status}
    return ClientError(response, op)  # type: ignore[arg-type]


def tag_write_failures() -> list[Any]:
    """A refused and a lost late ``PutObjectTagging``, as `pytest.param`s for a ``failure``."""
    return [
        pytest.param(client_error("AccessDenied", 403, op="PutObjectTagging"), id="refused"),
        pytest.param(EndpointConnectionError(endpoint_url="https://s3.invalid"), id="lost"),
    ]


# Ten tags of 256 two-byte characters, the longest set S3 takes: 15,399 bytes encoded, over S3's
# 8 KB of request headers.
LONG_TAGS = [(f"k{i}", "é" * 256) for i in range(10)]


def tag_object(boto: Any, bucket: str, key: str, tags: list[tuple[str, str]]) -> None:
    """Replace the tags of `key` with `tags`, given as name and value pairs."""
    boto.put_object_tagging(
        Bucket=bucket,
        Key=key,
        Tagging={"TagSet": [{"Key": name, "Value": value} for name, value in tags]},
    )


def object_tags(boto: Any, bucket: str, key: str) -> list[tuple[str, str]]:
    """Return the tags of `key` as sorted name and value pairs."""
    tag_set = boto.get_object_tagging(Bucket=bucket, Key=key)["TagSet"]
    return sorted((tag["Key"], tag["Value"]) for tag in tag_set)


def set_default_acl(boto: Any, bucket: str, key: str) -> None:
    """Give `key` the ``private`` ACL S3 applies to an object sent none.

    moto 5.2 fails the ACL read of a multipart upload sent no ACL, so a later copy of it would.
    """
    boto.put_object_acl(Bucket=bucket, Key=key, ACL="private")


def bare_if_match_only(real: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a boto3 call to refuse a quoted ``IfMatch`` with 412, as Ceph RGW does.

    A bare value is re-quoted before the real call, so the test does not depend on how the S3
    server parses ``If-Match``.
    """

    def call(**kwargs: Any) -> Any:
        if_match = kwargs.get("IfMatch")
        if if_match is not None:
            if if_match.startswith('"'):
                raise client_error("PreconditionFailed", 412)
            kwargs["IfMatch"] = f'"{if_match}"'
        return real(**kwargs)

    return call


def quoted_if_match_only(real: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a boto3 call to reject an unquoted ``IfMatch`` as malformed with 400."""

    def call(**kwargs: Any) -> Any:
        if_match = kwargs.get("IfMatch")
        if if_match is not None and not if_match.startswith('"'):
            raise client_error("InvalidArgument", 400)
        return real(**kwargs)

    return call


def patch_head(
    monkeypatch: pytest.MonkeyPatch, boto: Any, edit: Callable[[dict[str, Any]], dict[str, Any]]
) -> None:
    """Make `boto.head_object` return `edit` of a copy of the real HEAD, as another endpoint's."""
    real = boto.head_object
    monkeypatch.setattr(boto, "head_object", lambda **kwargs: edit(dict(real(**kwargs))))


def is_public(storage: StorageS3, path: str) -> bool:
    """Run the production public-ACL probe on `path`."""
    return storage._is_public(storage._obj_full(path))


def s3_storage(
    endpoint: str,
    bucket: str,
    *,
    prefix: str | None = None,
    create_bucket: bool = False,
    bucket_acl: BucketCannedACL | None = None,
    default_acl: ObjectCannedACL | None = None,
    verify_public_acl: bool = False,
) -> StorageS3:
    """A `StorageS3` on the moto `endpoint` with the test credentials; probe off by default."""
    return StorageS3(
        endpoint=endpoint,
        bucket=bucket,
        access_token="testing",
        secret_token="testing",
        prefix=prefix,
        verify=False,
        create_bucket=create_bucket,
        bucket_acl=bucket_acl,
        default_acl=default_acl,
        verify_public_acl=verify_public_acl,
    )


@contextmanager
def s3_bucket(
    endpoint: str,
    *,
    name: str = "test",
    prefix: str | None = None,
    bucket_acl: BucketCannedACL | None = None,
    default_acl: ObjectCannedACL | None = None,
    verify_public_acl: bool = False,
) -> Iterator[StorageS3]:
    """A `s3_storage` on a fresh ``<name>-<hex>`` bucket, deleted on exit.

    The delete runs through a second instance on the same bucket: the autouse `monkeypatch`
    outlives a fixture built on this, so a test-wide patch of the yielded instance or its client
    is still active at exit and would otherwise skip or break the delete.
    """
    storage = s3_storage(
        endpoint,
        f"{name}-{uuid.uuid4().hex[:12]}",
        prefix=prefix,
        create_bucket=True,
        bucket_acl=bucket_acl,
        default_acl=default_acl,
        verify_public_acl=verify_public_acl,
    )
    cleanup = s3_storage(endpoint, storage.bucket)
    try:
        yield storage
    finally:
        cleanup.delete_bucket()
