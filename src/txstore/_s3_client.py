"""boto3 wrapper with the S3 operations `StorageS3` needs, its copy protocol included.

ACL arguments are `ObjectCannedACL` names: `StorageS3` parses the plain strings the `Storage` ABI
passes before they reach this module.

One `S3Client` per `StorageS3` instance holds a boto3 S3 service resource and exposes bucket and
object calls by name. Errors surface as boto3 raises them (`ClientError`, `BotoCoreError`), plus
an `OSError` for a HEAD without an ETag or content length or a malformed multipart response;
callers catch `S3_BACKEND_ERRORS` and map them to `StorageException`
→ [EXCEPTIONS.md](EXCEPTIONS.md#storage-exceptions).

Every request conditional on an ETag (``IfMatch``) goes through `retry_bare_etag`, so a caller
never picks the ETag form → [STORAGE.md](STORAGE.md#s3-conditional-writes). The classifiers that
retry and the metadata rewrite need live here too, so this module stays a leaf.

Copies and metadata rewrites start from one HEAD of the source (`CopySource`), whose ETag every
copy request is conditional on, and from the canned ACL to set, which a separate read the ETag does
not cover supplies when no ACL is given. Every copy resets the storage headers unless they are
passed again; a metadata rewrite, a copy onto itself with ``MetadataDirective="REPLACE"``, also
resets the content headers. Objects at or above `LARGE_OBJECT_THRESHOLD` exceed the single-request
copy limit and are copied with a multipart copy → [STORAGE.md](STORAGE.md#s3-copies).
"""

from __future__ import annotations

import functools
import hashlib
import logging
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import IO, TYPE_CHECKING, Any, Final, Literal, TypedDict

import botocore.session
from boto3.s3.transfer import TransferConfig
from boto3.session import Session
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from botocore.loaders import Loader, create_loader

if TYPE_CHECKING:
    from botocore.response import StreamingBody
    from mypy_boto3_s3.client import S3Client as BotoS3Client
    from mypy_boto3_s3.service_resource import S3ServiceResource
    from mypy_boto3_s3.type_defs import (
        CompletedPartTypeDef,
        CopySourceTypeDef,
        GrantTypeDef,
        HeadObjectOutputTypeDef,
        ObjectIdentifierTypeDef,
        TagTypeDef,
    )

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

BucketCannedACL = Literal["authenticated-read", "private", "public-read", "public-read-write"]
ObjectCannedACL = Literal[
    "authenticated-read",
    "aws-exec-read",
    "bucket-owner-full-control",
    "bucket-owner-read",
    "private",
    "public-read",
    "public-read-write",
]

# Everything an `S3Client` call raises for a backend failure, so every caller wraps the same set;
# a caller that classifies `ClientError` first re-raises the rest inside `s3_errors`.
S3_BACKEND_ERRORS: Final = (ClientError, BotoCoreError, OSError)

KIB = 1024
MIB = KIB * KIB
GIB = MIB * KIB

# Single-request CopyObject accepts objects below 5 GiB.
LARGE_OBJECT_THRESHOLD = 5 * GIB
# Part size of a multipart copy; small enough to finish within the read timeout.
MULTIPART_COPY_PART_SIZE = 256 * MIB
# Most parts S3 accepts in one multipart upload.
MULTIPART_MAX_PARTS = 10_000

_TIMEOUT_S = 60
_POOL_SIZE = 10
_TOTAL_MAX_ATTEMPTS = 3

_UPLOAD_CONCURRENCY = 10
_UPLOAD_PART_SIZE = 50 * MIB
_UPLOAD_MULTIPART_THRESHOLD = 100 * MIB

_S3_PRECONDITION_CODES = frozenset({"412", "PreconditionFailed"})
_S3_METADATA_TOO_LARGE_CODES = frozenset({"MetadataTooLarge"})
_S3_INVALID_ARGUMENT_CODES = frozenset({"InvalidArgument"})


def s3_code_and_status(exc: ClientError) -> tuple[str, int | None]:
    """Return the botocore ``Error.Code`` (``""`` when absent) and the HTTP status of *exc*."""
    code = exc.response.get("Error", {}).get("Code") or ""
    return code, exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")


def s3_error_summary(exc: ClientError) -> str:
    """Return ``"<status> <code>"`` for *exc*, e.g. ``"412 PreconditionFailed"``.

    A missing status or code reads as ``?``.
    """
    code, http = s3_code_and_status(exc)
    return f"{http if http is not None else '?'} {code or '?'}"


def is_s3_precondition_failed(exc: ClientError) -> bool:
    """Return True iff *exc* is a refused conditional write (HTTP 412).

    Accepts the status whatever ``Code`` says → `txstore._s3_errors.is_s3_not_found`.
    """
    code, http = s3_code_and_status(exc)
    return code in _S3_PRECONDITION_CODES or http == 412


def is_s3_invalid_argument(exc: ClientError) -> bool:
    """Return True iff *exc* rejects a request argument, as s3s does a header it cannot parse.

    Matches the code only: other 400s, such as ``RequestTimeout`` or ``ExpiredToken``, are
    transient or unrelated to the request's headers.
    """
    code, _ = s3_code_and_status(exc)
    return code in _S3_INVALID_ARGUMENT_CODES


def is_s3_metadata_too_large(exc: ClientError) -> bool:
    """Return True iff *exc* refuses a metadata write over the S3 size limit."""
    code, _ = s3_code_and_status(exc)
    return code in _S3_METADATA_TOO_LARGE_CODES


def _bare_etag(etag: str) -> str | None:
    """Return *etag* without its surrounding double quotes, or ``None`` when it has none.

    An empty or ``"*"`` quoted ETag has no bare form: an empty ``If-Match`` that an endpoint
    ignores, or the wildcard ``If-Match: *``, would match any version and make the retry
    unconditional.
    """
    if len(etag) > 2 and etag[0] == etag[-1] == '"' and etag != '"*"':
        return etag[1:-1]
    return None


def retry_bare_etag[T](call: Callable[[str], T], etag: str) -> T:
    """Run the conditional *call* against *etag*, retrying a 412 once with the bare ETag.

    Ceph RGW matches ``If-Match`` only against the bare ETag, while S3 responses return it
    quoted. Both forms name the same version, so the retry cannot match a peer's newer write.
    s3s-based servers such as RustFS rejected an unquoted ``If-Match`` at header parsing with 400
    ``InvalidArgument`` (rustfs/rustfs#1458); the first 412 then stands, so a lost race stays a
    lost race → [STORAGE.md](STORAGE.md#s3-conditional-writes).

    Raises:
        ClientError: Any non-412 failure at once; the first 412 when the retry is refused with
            ``InvalidArgument``; else the failure of the retry.
    """
    bare = _bare_etag(etag)
    try:
        return call(etag)
    except ClientError as exc:
        if bare is None or not is_s3_precondition_failed(exc):
            raise
        refused = exc
    # Outside the handlers, so neither failure carries the other as its context.
    try:
        return call(bare)
    except ClientError as exc:
        if not is_s3_invalid_argument(exc):
            raise
        logger.debug("Unquoted If-Match %s refused: %s", bare, s3_error_summary(exc))
    raise refused


class _SearchPaths(list[str]):
    """A loader search path that ignores a path it already holds.

    Each boto3 session appends its resource model directory to its loader's search path, so a
    loader shared by many sessions would otherwise grow by one entry per session.
    """

    def append(self, path: str) -> None:
        if path not in self:
            super().append(path)


# One botocore data loader per expanded search path for every session: a session's own loader
# parses the S3 service model again, about 50 ms and 12 MB per construction; the model files do not
# change within a process.
_LOADERS: Final[dict[tuple[str, ...], Loader]] = {}


def _shared_loader(data_path: str | None) -> Loader:
    """Return the loader shared by every session with the search path `data_path` expands to.

    Args:
        data_path: The session's ``data_path`` (``AWS_DATA_PATH`` or the config file), whose
            ``os.pathsep``-separated directories precede the default model directories.
    """
    # botocore's own factory expands `data_path` against the current environment and adds the
    # default directories; it parses no model, so it runs on every call to key the cache.
    search_paths = tuple(create_loader(data_path).search_paths)
    loader = _LOADERS.get(search_paths)
    if loader is None:
        # Only the search path list is swapped for one that ignores repeated session appends.
        paths = _SearchPaths(search_paths)
        loader = _LOADERS.setdefault(
            search_paths, Loader(extra_search_paths=paths, include_default_search_paths=False)
        )
    return loader


class _AclArgs(TypedDict, total=False):
    """The ``ACL`` keyword of a boto object write; absent means no ACL header."""

    ACL: ObjectCannedACL


def _acl_args(acl: ObjectCannedACL | None) -> _AclArgs:
    """Return ``{"ACL": acl}``, or no keyword when *acl* is None so no ACL header is sent."""
    return {} if acl is None else {"ACL": acl}


# HEAD response fields passed again under the same name → [STORAGE.md](STORAGE.md#s3-copies).
# Content headers: a `REPLACE` copy resets them; a `COPY` one keeps them.
_CONTENT_HEADERS: tuple[str, ...] = (
    "ContentType",
    "ContentEncoding",
    "ContentDisposition",
    "ContentLanguage",
    "CacheControl",
    "Expires",
)
# Storage headers: every copy resets them.
_STORAGE_HEADERS: tuple[str, ...] = (
    "WebsiteRedirectLocation",
    "ServerSideEncryption",
    "SSEKMSKeyId",
    "BucketKeyEnabled",
)
# A HEAD omits the default class; one passed explicitly would only repeat it.
_DEFAULT_STORAGE_CLASS = "STANDARD"
# A copy in an archive class is archived again, so the next copy of it, a commit or revert
# included, fails until it is restored; such a copy takes the endpoint's default class instead.
_ARCHIVE_STORAGE_CLASSES: frozenset[str] = frozenset({"GLACIER", "DEEP_ARCHIVE"})


def _picked(head: Mapping[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
    """Return the fields `names` of a HEAD response that it carries."""
    return {name: head[name] for name in names if head.get(name) is not None}


def _content_headers(head: Mapping[str, Any]) -> dict[str, Any]:
    """Return the copy parameters that keep the content headers of a HEAD response."""
    return _picked(head, _CONTENT_HEADERS)


def _storage_headers(head: Mapping[str, Any]) -> dict[str, Any]:
    """Return the copy parameters that keep the storage headers and class of a HEAD response.

    Neither the default class nor an archive class is passed on
    → [STORAGE.md](STORAGE.md#s3-copies).
    """
    params = _picked(head, _STORAGE_HEADERS)
    storage_class = head.get("StorageClass")
    if (
        storage_class
        and storage_class != _DEFAULT_STORAGE_CLASS
        and storage_class not in _ARCHIVE_STORAGE_CLASSES
    ):
        params["StorageClass"] = storage_class
    return params


def _no_op() -> None:
    """Do nothing; the default `on_send` of a copy."""


def _lower_keys(metadata: Mapping[str, str]) -> dict[str, str]:
    """Return `metadata` with lowercase keys, as S3 stores and returns them."""
    return {k.lower(): v for k, v in metadata.items()}


@dataclass(frozen=True)
class CopySource:
    """An object's HEAD and the canned ACL to set: what a copy or metadata rewrite carries over.

    `S3Client.object_copy_source` builds it only from a HEAD that carries an ETag and a content
    length. Tags are not in it: `S3Client._multipart_copy` reads them with one more request,
    which the ETag condition does not cover → [ROADMAP.md](ROADMAP.md#known-deviations).

    Attributes:
        bucket: Bucket.
        key: Object key.
        etag: ETag every copy request is conditional on.
        size: Content length; decides between a single and a multipart copy.
        metadata: User metadata, keys lowercase.
        content_headers: Copy parameters that keep the content headers → `_CONTENT_HEADERS`.
        storage_headers: Copy parameters that keep the storage headers and a storage class
            that is neither the default nor an archive class → `_storage_headers`.
        write_acl: Canned ACL the copy sets, or None for none: the explicit one, else the group
            canned ACL read by a separate `GetObjectAcl` when the source is built, which the
            ETag condition does not cover.
    """

    bucket: str
    key: str
    etag: str
    size: int
    metadata: Mapping[str, str]
    content_headers: Mapping[str, Any]
    storage_headers: Mapping[str, Any]
    write_acl: ObjectCannedACL | None


class _SourceArgs(TypedDict):
    """The source of a copy request and its ETag condition."""

    CopySource: CopySourceTypeDef
    CopySourceIfMatch: str


def _source_args(src: CopySource) -> _SourceArgs:
    """Return the source of a copy request, conditional on the ETag its HEAD read."""
    return {"CopySource": {"Bucket": src.bucket, "Key": src.key}, "CopySourceIfMatch": src.etag}


def _copy_args(src: CopySource) -> dict[str, Any]:
    """Return what every copy resets and so passes again from `src`: storage headers and ACL."""
    return {**src.storage_headers, **_acl_args(src.write_acl)}


def _multipart_etag(parts: list[CompletedPartTypeDef]) -> str | None:
    """Return the ETag S3 gives a completed upload of `parts`, or None if one is not hex.

    The MD5 of the parts' binary MD5s, then ``-`` and the part count, quoted as S3 sends it.
    """
    try:
        digests = b"".join(bytes.fromhex(part["ETag"].strip('"')) for part in parts)
    except ValueError:
        return None
    return f'"{hashlib.md5(digests, usedforsecurity=False).hexdigest()}-{len(parts)}"'


def _new_object_args(src: CopySource, metadata: Mapping[str, str]) -> dict[str, Any]:
    """Return `metadata` and the `src` fields of a write that starts its object anew.

    A ``REPLACE`` copy and a multipart upload keep no content headers either, so they are passed
    again on top of `_copy_args` → [STORAGE.md](STORAGE.md#s3-copies). Tags are not included: a
    ``REPLACE`` copy keeps them and `S3Client._multipart_copy` adds them.
    """
    return {"Metadata": dict(metadata), **src.content_headers, **_copy_args(src)}


def _copy_part_size(size: int) -> int:
    """Return the range size of a multipart copy of `size` bytes.

    `MULTIPART_COPY_PART_SIZE`, grown when the source would need more than
    `MULTIPART_MAX_PARTS` parts → [STORAGE.md](STORAGE.md#s3-copies).
    """
    # ceil(size / MULTIPART_MAX_PARTS) in integers: a float is inexact past 2**53.
    return max(MULTIPART_COPY_PART_SIZE, -(-size // MULTIPART_MAX_PARTS))


class S3LateTagError(OSError):
    """A large copy or rewrite landed, then the tag write after it failed.

    Chained from the backend error; `acl` is the canned ACL the landed object was written with,
    None when it carries none, so a caller can record it as a success would
    → [STORAGE.md](STORAGE.md#s3-copies).
    """

    def __init__(self, message: str, acl: ObjectCannedACL | None) -> None:
        super().__init__(message)
        self.acl = acl


_ALL_USERS_URI = "http://acs.amazonaws.com/groups/global/AllUsers"
_AUTHENTICATED_USERS_URI = "http://acs.amazonaws.com/groups/global/AuthenticatedUsers"

# Group grant → the canned ACL that produces it, broadest first: S3 lists `public-read-write`
# as AllUsers READ then AllUsers WRITE, so the whole set decides, not the first grant.
_GRANT_TO_CANNED_ACL: tuple[tuple[tuple[str, str], ObjectCannedACL], ...] = (
    ((_ALL_USERS_URI, "WRITE"), "public-read-write"),
    ((_ALL_USERS_URI, "READ"), "public-read"),
    ((_AUTHENTICATED_USERS_URI, "READ"), "authenticated-read"),
)


def _group_grant(grant: GrantTypeDef) -> tuple[str, str] | None:
    """Return a group grant's ``(URI, Permission)``, else None; other grantee keys are ignored."""
    grantee = grant.get("Grantee", {})
    if grantee.get("Type") != "Group":
        return None
    return grantee.get("URI", ""), grant.get("Permission", "")


def canned_acl_from_grants(grants: list[GrantTypeDef]) -> ObjectCannedACL | None:
    """Return the canned ACL a grant list was created with, if it is a group canned ACL.

    Args:
        grants: The ``Grants`` list of a ``GetObjectAcl`` response.

    Returns:
        The broadest canned ACL the group grants produce, in any order, else None (owner-only
        or individually granted objects).
    """
    groups = {_group_grant(grant) for grant in grants}
    for group, acl in _GRANT_TO_CANNED_ACL:
        if group in groups:
            return acl
    return None


def grants_all_users_read(grants: list[GrantTypeDef]) -> bool:
    """Return True iff any grant in `grants` gives the AllUsers group READ."""
    return any(_group_grant(grant) == (_ALL_USERS_URI, "READ") for grant in grants)


class S3Client:
    """Bucket and object operations on one S3 endpoint.

    Callers use these methods only; the boto3 resource and client stay inside this module.
    """

    def __init__(
        self,
        endpoint: str,
        access_key: str,
        secret_key: str,
        verify: bool = True,
    ) -> None:
        """Connect to `endpoint` with static credentials.

        Args:
            endpoint: S3 endpoint URL.
            access_key: Access key id.
            secret_key: Secret access key.
            verify: False disables verification; any other value verifies TLS against
                botocore's CA lookup → [CONFIG.md](CONFIG.md#tls-trust).
        """
        config = Config(
            connect_timeout=_TIMEOUT_S,
            read_timeout=_TIMEOUT_S,
            max_pool_connections=_POOL_SIZE,
            retries={"total_max_attempts": _TOTAL_MAX_ATTEMPTS},
        )
        # A session of its own: each construction reads the AWS config file and variables again,
        # and boto3's process-wide default session neither leaks in nor changes →
        # [CONFIG.md](CONFIG.md#tls-trust). Only the parsed service models are shared.
        botocore_session = botocore.session.Session()
        data_path: str | None = botocore_session.get_config_variable("data_path")
        botocore_session.register_component("data_loader", _shared_loader(data_path))
        self._s3: S3ServiceResource = Session(botocore_session=botocore_session).resource(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            # botocore resolves the CA bundle variables only for None; True means certifi alone.
            # Only False turns verification off, so a stray non-bool fails closed.
            verify=False if verify is False else None,
            config=config,
        )

    @property
    def _client(self) -> BotoS3Client:
        return self._s3.meta.client

    # Buckets

    def bucket_head(self, bucket: str) -> None:
        """HEAD `bucket`; a missing bucket raises `ClientError` like any other failure."""
        self._client.head_bucket(Bucket=bucket)

    def bucket_create(self, bucket: str, acl: BucketCannedACL | None = None) -> None:
        """Create `bucket`, with canned `acl` when given."""
        if acl is None:
            self._s3.create_bucket(Bucket=bucket)
        else:
            self._s3.create_bucket(Bucket=bucket, ACL=acl)

    def bucket_delete(self, bucket: str, delete_nonempty: bool = False) -> None:
        """Delete `bucket`; with `delete_nonempty`, delete its objects first."""
        target = self._s3.Bucket(bucket)
        if delete_nonempty:
            target.objects.all().delete()
        target.delete()

    def bucket_list(self, bucket: str, prefix: str = "") -> Iterator[str]:
        """Yield every key in `bucket` that starts with `prefix`, paginating lazily."""
        objects = self._s3.Bucket(bucket).objects
        listing = objects.filter(Prefix=prefix) if prefix else objects.all()
        return (obj.key for obj in listing)

    # Objects: read

    def object_head(self, bucket: str, key: str) -> HeadObjectOutputTypeDef:
        """HEAD `key`; a missing key raises `ClientError` like any other failure."""
        return self._client.head_object(Bucket=bucket, Key=key)

    def object_get_stream(self, bucket: str, key: str) -> StreamingBody:
        """Return an unread streaming body of `key`."""
        return self._s3.Object(bucket, key).get()["Body"]

    def object_get_metadata(self, bucket: str, key: str) -> dict[str, str]:
        """Return the user metadata of `key`, keys lowercase as a rewrite writes them."""
        return _lower_keys(self._client.head_object(Bucket=bucket, Key=key).get("Metadata", {}))

    def _acl_or_group(
        self, bucket: str, key: str, acl: ObjectCannedACL | None
    ) -> ObjectCannedACL | None:
        """Return `acl`, else the group canned ACL of `key`, read with one more request.

        → [STORAGE.md](STORAGE.md#s3-acl-rules).
        """
        if acl is not None:
            return acl
        return canned_acl_from_grants(self.object_get_acl(bucket, key))

    def object_get_acl(self, bucket: str, key: str) -> list[GrantTypeDef]:
        """Return the ACL grants of `key`."""
        return list(self._client.get_object_acl(Bucket=bucket, Key=key).get("Grants", []))

    # Objects: write

    def object_put(
        self,
        bucket: str,
        key: str,
        data: bytes | IO[bytes],
        metadata: dict[str, str] | None = None,
        acl: ObjectCannedACL | None = None,
    ) -> None:
        """Write `data` to `key` in one request."""
        self._s3.Object(bucket, key).put(Body=data, Metadata=metadata or {}, **_acl_args(acl))

    def object_upload(
        self,
        data: IO[bytes],
        bucket: str,
        key: str,
        metadata: dict[str, str] | None = None,
        acl: ObjectCannedACL | None = None,
        io_chunksize: int = 256 * KIB,
    ) -> None:
        """Stream `data` to `key`, switching to a threaded multipart upload for large bodies.

        Args:
            data: Readable binary stream.
            bucket: Target bucket.
            key: Target key.
            metadata: User metadata.
            acl: Canned ACL.
            io_chunksize: Read size from `data`.
        """
        extra_args: dict[str, Any] = {"Metadata": metadata or {}, **_acl_args(acl)}
        config = TransferConfig(
            max_concurrency=_UPLOAD_CONCURRENCY,
            multipart_chunksize=_UPLOAD_PART_SIZE,
            multipart_threshold=_UPLOAD_MULTIPART_THRESHOLD,
            io_chunksize=io_chunksize,
        )
        self._s3.Bucket(bucket).upload_fileobj(data, Key=key, ExtraArgs=extra_args, Config=config)

    def object_delete(self, bucket: str, key: str) -> None:
        """Delete `key`; deleting an absent key succeeds."""
        self._s3.Object(bucket, key).delete()

    def object_delete_many(
        self, bucket: str, keys: list[str]
    ) -> tuple[list[str], list[tuple[str, str]]]:
        """Delete up to 1000 `keys` with one ``DeleteObjects`` request.

        Returns:
            ``(deleted, errors)``: the keys the response reports deleted, and ``(key, reason)``
            for every per-key error it reports. A key in neither list is the caller's to judge.
        """
        objects: list[ObjectIdentifierTypeDef] = [{"Key": key} for key in keys]
        resp = self._client.delete_objects(
            Bucket=bucket, Delete={"Objects": objects, "Quiet": False}
        )
        deleted = [d["Key"] for d in resp.get("Deleted", []) if "Key" in d]
        errors = [
            (e["Key"], f"{e.get('Code')}: {e.get('Message')}")
            for e in resp.get("Errors", [])
            if "Key" in e
        ]
        return deleted, errors

    # Objects: conditional writes (the history lock)

    def object_put_if_absent(
        self, bucket: str, key: str, data: bytes, acl: ObjectCannedACL | None
    ) -> str:
        """Create `key` only if it does not exist (``IfNoneMatch=*``); `acl=None` sends none.

        Returns:
            The new object's ETag as reported, or ``""`` when the endpoint omitted it.
        """
        resp = self._client.put_object(
            Bucket=bucket, Key=key, Body=data, IfNoneMatch="*", **_acl_args(acl)
        )
        return str(resp.get("ETag") or "")

    def object_put_if_match(
        self, bucket: str, key: str, data: bytes, acl: ObjectCannedACL | None, etag: str
    ) -> str:
        """Overwrite `key` only while its ETag is still `etag` (``IfMatch``); `acl=None` sends none.

        A 412 is retried once with the bare ETag → `retry_bare_etag`.

        Returns:
            The new object's ETag as reported, or ``""`` when the endpoint omitted it.
        """
        resp = retry_bare_etag(
            lambda form: self._client.put_object(
                Bucket=bucket, Key=key, Body=data, IfMatch=form, **_acl_args(acl)
            ),
            etag,
        )
        return str(resp.get("ETag") or "")

    def object_get_with_etag(self, bucket: str, key: str) -> tuple[bytes, str]:
        """Return the body of `key` and the ETag it was read with, from one response.

        Returns:
            ``(body, etag)``; ``etag`` is ``""`` when the endpoint omitted it.
        """
        resp = self._client.get_object(Bucket=bucket, Key=key)
        return resp["Body"].read(), str(resp.get("ETag") or "")

    def object_delete_if_match(self, bucket: str, key: str, etag: str) -> None:
        """Delete `key` only while its ETag is still `etag` (``IfMatch``).

        A 412 is retried once with the bare ETag → `retry_bare_etag`.
        """
        retry_bare_etag(
            lambda form: self._client.delete_object(Bucket=bucket, Key=key, IfMatch=form), etag
        )

    # Objects: copies and metadata rewrites

    def object_copy_source(
        self, bucket: str, key: str, acl: ObjectCannedACL | None = None
    ) -> CopySource:
        """Read what a copy or metadata rewrite of `key` carries over: its HEAD, then its ACL.

        Args:
            bucket: Bucket.
            key: Object key.
            acl: Canned ACL the copy sets; None keeps the object's group canned ACL, read
                with one more request.

        Raises:
            OSError: If the HEAD carries no ETag, which the copy is conditional on, or no
                content length, which picks the single or multipart copy; before the ACL read.
        """
        head = self.object_head(bucket, key)
        etag, size = head.get("ETag"), head.get("ContentLength")
        if not etag or size is None:
            # An OSError, so callers' boto3-failure handling wraps it like any other.
            missing = "ETag" if not etag else "content length"
            raise OSError(f"S3 HEAD of {bucket}/{key} returned no {missing}")
        return CopySource(
            bucket=bucket,
            key=key,
            etag=etag,
            size=size,
            metadata=_lower_keys(head.get("Metadata", {})),
            content_headers=_content_headers(head),
            storage_headers=_storage_headers(head),
            write_acl=self._acl_or_group(bucket, key, acl),
        )

    def object_copy(
        self,
        bucket: str,
        src_key: str,
        dst_key: str,
        acl: ObjectCannedACL | None = None,
    ) -> ObjectCannedACL | None:
        """Copy an object within `bucket` with canned `acl`, else the source's group canned ACL.

        Keeps the user metadata, content and storage headers, and tags, copying only the
        version its HEAD read → [STORAGE.md](STORAGE.md#s3-copies). Not boto3's managed copy,
        whose multipart copy drops some of them on older s3transfer
        → [ROADMAP.md](ROADMAP.md#internal-design).

        Returns:
            The canned ACL the copy was made with, or None when it carries none.
        """
        return self.object_copy_from(self.object_copy_source(bucket, src_key, acl), dst_key)

    def object_copy_from(
        self, src: CopySource, dst_key: str, on_send: Callable[[], None] = _no_op
    ) -> ObjectCannedACL | None:
        """Copy the version of `src` its HEAD read to `dst_key` in its bucket, as `object_copy`.

        Args:
            src: The source as `object_copy_source` read it.
            dst_key: Destination key.
            on_send: Called just before the request that writes `dst_key` is sent, the
                ``CopyObject`` or the multipart completion; a failure before it wrote nothing.

        Returns:
            `src.write_acl`, the canned ACL the copy was made with.
        """
        bucket = src.bucket
        # Unconditional on `dst_key`: only the source is guarded, so either copy replaces it.
        if src.size < LARGE_OBJECT_THRESHOLD:
            on_send()
            # The default `COPY` directives keep the metadata, content headers, and tags.
            self._client.copy_object(
                Bucket=bucket, Key=dst_key, **_source_args(src), **_copy_args(src)
            )
        else:
            self._multipart_copy(src, dst_key, src.metadata, guard=False, on_send=on_send)
        return src.write_acl

    def object_rewrite_metadata(
        self,
        bucket: str,
        key: str,
        transform: Callable[[Mapping[str, str]], Sequence[Mapping[str, str]]],
        acl: ObjectCannedACL | None = None,
        *,
        on_send: Callable[[], None] = _no_op,
    ) -> None:
        """Replace the user metadata of `key` with the first candidate `transform` gives that fits.

        Reads the source once → `object_copy_source`, then rewrites it with each candidate of
        `transform(source metadata)` in turn. A candidate over the S3 size limit
        (``MetadataTooLarge``) gives way to the next, on the same source, so with the same ETag
        condition and no second HEAD or ACL read → [STORAGE.md](STORAGE.md#s3-metadata-rewrites).

        Args:
            bucket: Bucket.
            key: Object key.
            transform: Maps the source's metadata, keys lowercase, to at least one candidate to
                write, in order; callers lowercase their keys before any merge.
            acl: Canned ACL the rewrite sets; None keeps the object's group canned ACL.
            on_send: Called as `object_copy_from` calls it, before each candidate's write.

        Raises:
            ClientError: A 412 if the object changed since the HEAD, ``MetadataTooLarge`` if the
                last candidate is over the limit too, or any other failure at once.
            S3LateTagError: If the tag write after a large rewrite fails; the rewrite landed.
        """
        src = self.object_copy_source(bucket, key, acl)
        candidates = list(transform(src.metadata))
        while True:
            metadata = candidates.pop(0)
            try:
                self._rewrite_from(src, metadata, on_send)
            except ClientError as exc:
                if not candidates or not is_s3_metadata_too_large(exc):
                    raise
                logger.warning(
                    "Metadata of %s/%s exceeds the S3 limit; replacing it with keys %s",
                    bucket,
                    key,
                    sorted(candidates[0]),
                )
            else:
                return

    def _rewrite_from(
        self, src: CopySource, metadata: Mapping[str, str], on_send: Callable[[], None]
    ) -> None:
        """Replace the user metadata of `src` with `metadata`, keys as given.

        The copy is conditional on `src.etag`: a concurrent change raises a 412 `ClientError`
        → [STORAGE.md](STORAGE.md#s3-metadata-rewrites). Every request that carries it as
        ``IfMatch`` goes through `retry_bare_etag`.
        """
        if src.size < LARGE_OBJECT_THRESHOLD:
            rewrite_args = _new_object_args(src, metadata)
            on_send()
            # `CopySourceIfMatch` guards the read; `IfMatch` guards the write, so a write that
            # lands while the copy runs is not overwritten. Only `IfMatch` is retried bare:
            # `CopySourceIfMatch` keeps the quoted ETag, so the read stays guarded where an
            # unquoted `IfMatch` is ignored → [STORAGE.md](STORAGE.md#s3-conditional-writes).
            retry_bare_etag(
                lambda etag: self._client.copy_object(
                    Bucket=src.bucket,
                    Key=src.key,
                    **_source_args(src),
                    IfMatch=etag,
                    MetadataDirective="REPLACE",
                    **rewrite_args,
                ),
                src.etag,
            )
            return
        # `IfMatch` keeps a write that lands on the object after the last part.
        self._multipart_copy(src, src.key, metadata, guard=True, on_send=on_send)

    def _tag_set(self, src: CopySource) -> list[TagTypeDef]:
        """Return the tags of `src`, read with one request; empty when it has none."""
        return list(
            self._client.get_object_tagging(Bucket=src.bucket, Key=src.key).get("TagSet", [])
        )

    def _multipart_copy(
        self,
        src: CopySource,
        dst_key: str,
        metadata: Mapping[str, str],
        *,
        guard: bool,
        on_send: Callable[[], None] = _no_op,
    ) -> None:
        """Copy large `src` to `dst_key` in its bucket.

        A multipart upload starts empty, so it is given `metadata` and everything else a single
        copy keeps; the source's tags, read with one more request, are written once the
        completion returns → [STORAGE.md](STORAGE.md#s3-copies). With `guard` the completion
        carries `src.etag` as ``IfMatch`` → `retry_bare_etag`, and no condition without it; a
        retry resends only the completion, never the part copies. A failure of
        the parts or of the completion aborts the upload, unless the destination shows the upload
        landed and only its response was lost → `_completion_landed`. Nothing reaches `dst_key`
        before the completion, so `on_send` is called just before it.

        Raises:
            S3LateTagError: If the tag write after the completion fails.
        """
        upload_args = _new_object_args(src, metadata)
        tags = self._tag_set(src)
        upload_id = self._client.create_multipart_upload(
            Bucket=src.bucket, Key=dst_key, **upload_args
        )["UploadId"]
        try:
            parts = self._copy_parts(src, dst_key, upload_id)
            complete = functools.partial(
                self._client.complete_multipart_upload,
                Bucket=src.bucket,
                Key=dst_key,
                UploadId=upload_id,
                MultipartUpload={"Parts": parts},
            )
            on_send()
            try:
                if guard:
                    retry_bare_etag(lambda etag: complete(IfMatch=etag), src.etag)
                else:
                    complete()
            except S3_BACKEND_ERRORS:
                if not self._completion_landed(src.bucket, dst_key, upload_id, parts, metadata):
                    raise
                logger.warning(
                    "Multipart copy %s/%s completed though its completion failed",
                    src.bucket,
                    dst_key,
                )
        except BaseException:
            try:
                self._client.abort_multipart_upload(
                    Bucket=src.bucket, Key=dst_key, UploadId=upload_id
                )
            except S3_BACKEND_ERRORS as abort_exc:
                logger.warning(
                    "Abort of multipart copy %s/%s failed: %s", src.bucket, dst_key, abort_exc
                )
            raise
        if tags:
            # Not a `Tagging` header: with the metadata and the content and storage headers it
            # can pass S3's 8 KB of request headers. After the completion, so nothing is left to
            # abort if it fails.
            try:
                self._client.put_object_tagging(
                    Bucket=src.bucket, Key=dst_key, Tagging={"TagSet": tags}
                )
            except S3_BACKEND_ERRORS as exc:
                raise S3LateTagError(
                    f"S3 tag write to {src.bucket}/{dst_key} failed after its copy landed: {exc}",
                    src.write_acl,
                ) from exc

    def _completion_landed(
        self,
        bucket: str,
        key: str,
        upload_id: str,
        parts: list[CompletedPartTypeDef],
        metadata: Mapping[str, str],
    ) -> bool:
        """Return True iff upload `upload_id` of `parts` to `key` is gone and `key` holds it.

        Positive evidence only. ``ListParts`` answering ``NoSuchUpload`` shows the upload is no
        longer pending, so a destination that already matched before it cannot pass for it; then
        a HEAD shows the multipart ETag `parts` make and the user `metadata` the upload was given,
        since an upload aborted by another client or a lifecycle rule is gone too. A part ETag
        that is not hex, one that is not an MD5 (as under SSE-KMS, so no HEAD shows the computed
        ETag), or any other answer counts as not landed
        → [STORAGE.md](STORAGE.md#s3-copies).
        """
        expected = _multipart_etag(parts)
        if expected is None or not self._upload_gone(bucket, key, upload_id):
            return False
        try:
            head = self._client.head_object(Bucket=bucket, Key=key)
        except S3_BACKEND_ERRORS:
            return False
        return head.get("ETag") == expected and head.get("Metadata", {}) == dict(metadata)

    def _upload_gone(self, bucket: str, key: str, upload_id: str) -> bool:
        """Return True iff ``ListParts`` answers ``NoSuchUpload`` for upload `upload_id` of `key`.

        A pending upload, a refusal, or a lost response counts as not gone. The code is matched
        exactly, not through a not-found classifier: a missing bucket is a 404 as well.
        """
        try:
            self._client.list_parts(Bucket=bucket, Key=key, UploadId=upload_id, MaxParts=1)
        except ClientError as exc:
            return exc.response.get("Error", {}).get("Code") == "NoSuchUpload"
        except S3_BACKEND_ERRORS:
            return False
        return False

    def _copy_parts(
        self, src: CopySource, dst_key: str, upload_id: str
    ) -> list[CompletedPartTypeDef]:
        """Copy `src` into upload `upload_id` in `_copy_part_size` ranges; return its parts.

        Every part is conditional on `src.etag`, so no part reads a newer version.
        """
        parts: list[CompletedPartTypeDef] = []
        part_size = _copy_part_size(src.size)
        for number, start in enumerate(range(0, src.size, part_size), start=1):
            end = min(start + part_size, src.size) - 1
            response = self._client.upload_part_copy(
                Bucket=src.bucket,
                Key=dst_key,
                **_source_args(src),
                CopySourceRange=f"bytes={start}-{end}",
                PartNumber=number,
                UploadId=upload_id,
            )
            etag = response.get("CopyPartResult", {}).get("ETag")
            if not etag:
                # An OSError, so callers' boto3-failure handling wraps it like any other.
                raise OSError(f"S3 part {number} of {src.bucket}/{dst_key} returned no ETag")
            parts.append({"PartNumber": number, "ETag": etag})
        return parts
