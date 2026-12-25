"""StorageS3: S3 storage backend implementation.

Concrete `Storage` subclass for S3-compatible object storage. Supports:

  - Standard CRUD operations
  - Transactional operations with commit/rollback semantics (the full
    algorithm lives in `FootmarkMixin`; this module only supplies the
    backend primitives)
  - Object metadata management
  - Stream-based I/O
  - Canned ACL preservation across transactional copies via a per-instance
    sidecar → [STORAGE.md](STORAGE.md#s3-acl-rules)
"""

from __future__ import annotations

import builtins
import io
import logging
import os
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from typing import IO, Any, TypeIs, cast, get_args
from urllib.parse import urlunsplit

from botocore.exceptions import ClientError

from txstore._reserved import LOCK_FILENAME
from txstore._s3_acl import is_public
from txstore._s3_client import (
    S3_BACKEND_ERRORS,
    BucketCannedACL,
    CopySource,
    ObjectCannedACL,
    S3Client,
    S3LateTagError,
    is_s3_precondition_failed,
)
from txstore._s3_errors import (
    found,
    is_s3_bucket_not_found,
    is_s3_conditional_write_lost,
    is_s3_metadata_too_large,
    s3_errors,
    s3_write_may_have_landed,
)
from txstore._s3_lock import HeldLock, s3_lock
from txstore._streams import GuardedStream
from txstore.base import (
    CHUNK_SIZE,
    Storage,
    StorageException,
    StorageNotFoundException,
    StorageType,
)
from txstore.transaction import FootmarkMixin, TransactionModel
from txstore.url import (
    has_query_or_fragment,
    normalize_s3_prefix,
    parse_url,
    redact_url,
    strip_userinfo,
)

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

# Object canned ACLs that grant world-readable access. Post-PUT public
# verification only runs when the effective ACL is one of these.
_PUBLIC_OBJECT_ACLS = frozenset({"public-read", "public-read-write"})

# `DeleteObjects` accepts at most this many keys per request.
_DELETE_BATCH_SIZE = 1000
# Canned ACL of the history and lock objects unless `NO_ACL` → STORAGE.md#s3-acl-rules.
RESERVED_ACL: ObjectCannedACL = "private"

_BUCKET_ACL_CHOICES: frozenset[str] = frozenset(get_args(BucketCannedACL))
_OBJECT_ACL_CHOICES: frozenset[str] = frozenset(get_args(ObjectCannedACL))


class _SendFlag:
    """An `on_send` callback that records whether a copy sent its write.

    A copy or rewrite that fails before sending it wrote nothing, so its destination keeps
    its sidecar entry → [STORAGE.md](STORAGE.md#s3-acl-rules).
    """

    __slots__ = ("sent",)

    def __init__(self) -> None:
        self.sent = False

    def __call__(self) -> None:
        self.sent = True


def _changed_during_rewrite(message: str) -> str:
    """Return the message of a metadata rewrite whose ETag condition was refused.

    → [STORAGE.md](STORAGE.md#s3-metadata-rewrites).
    """
    return f"{message}: S3 object changed during metadata rewrite"


def is_bucket_acl(value: str) -> TypeIs[BucketCannedACL]:
    """Return True iff `value` is a bucket canned ACL; narrows it to `BucketCannedACL`."""
    return value in _BUCKET_ACL_CHOICES


def is_object_acl(value: str) -> TypeIs[ObjectCannedACL]:
    """Return True iff `value` is an object canned ACL; narrows it to `ObjectCannedACL`."""
    return value in _OBJECT_ACL_CHOICES


def parse_bucket_acl(value: str) -> BucketCannedACL:
    """Validate a canned ACL value for S3 bucket creation.

    Args:
        value: Raw argument or environment string.

    Raises:
        ValueError: If ``value`` is not a recognised bucket canned ACL.

    Returns:
        The validated literal value.
    """
    if not is_bucket_acl(value):
        raise ValueError(
            f"invalid S3 bucket ACL: {value!r} (choose from {sorted(_BUCKET_ACL_CHOICES)})"
        )
    return value


def parse_object_acl(value: str) -> ObjectCannedACL:
    """Validate a canned ACL value for S3 object operations.

    Args:
        value: Raw argument or environment string.

    Raises:
        ValueError: If ``value`` is not a recognised object canned ACL.

    Returns:
        The validated literal value.
    """
    if not is_object_acl(value):
        raise ValueError(
            f"invalid S3 object ACL: {value!r} (choose from {sorted(_OBJECT_ACL_CHOICES)})"
        )
    return value


class _ByteCounter:
    """Read-only, non-seekable view of a stream that counts the bytes read through it."""

    def __init__(self, stream: IO[bytes]) -> None:
        self._stream = stream
        self.count = 0

    def read(self, size: int = -1) -> bytes:
        """Read from the wrapped stream and count the bytes."""
        chunk = self._stream.read(size)
        self.count += len(chunk)
        return chunk


def _remaining_size(stream: IO[bytes]) -> int | None:
    """Return the bytes left in a seekable *stream* without consuming them, else None."""
    seekable = getattr(stream, "seekable", None)
    if seekable is None or not seekable():
        return None
    start = stream.tell()
    end = stream.seek(0, os.SEEK_END)
    stream.seek(start)
    return end - start


class StorageS3(FootmarkMixin, Storage):
    """S3 storage backend implementation."""

    def __init__(
        self,
        endpoint: str,
        bucket: str,
        access_token: str,
        secret_token: str,
        prefix: str | None = None,
        verify: bool = True,
        create_bucket: bool = False,
        bucket_acl: BucketCannedACL | None = None,
        verify_public_acl: bool = True,
        default_acl: ObjectCannedACL | None = None,
    ) -> None:
        """Initialise an `StorageS3` instance.

        Args:
            endpoint: S3 service endpoint URL; any userinfo is dropped, since SigV4 signs
                with the keys and botocore's logs and error text echo the endpoint.
            bucket: Bucket name.
            access_token: Access key.
            secret_token: Secret key.
            prefix: Optional key prefix applied to every operation; trailing slashes are
                dropped → VALIDATION.md.
            verify: Verify TLS certificates; the CA store → [CONFIG.md](CONFIG.md#tls-trust).
            create_bucket: Auto-create the bucket if missing.
            bucket_acl: Canned ACL to set on bucket creation.
            verify_public_acl: When True (default), every successful `put` / `put_stream`
                whose effective ACL is a public canned ACL re-reads the object's ACL and raises
                `StorageException` if the AllUsers READ grant is missing. Explicit non-public
                ACLs (e.g. ``private``) skip the probe. Set to False for buckets that do not
                require a public-read invariant (tests, private buckets).
            default_acl: Canned ACL applied by ``put`` / ``put_stream`` when the caller passes
                ``acl=None``, so a deployment-wide ACL (e.g. ``public-read``) is chosen once
                instead of at every write site. ``None`` sends no ACL. It also decides the ACL
                of the history and lock objects → [STORAGE.md](STORAGE.md#s3-acl-rules).

        Raises:
            StorageException: If `endpoint` names no host or botocore rejects its AWS
                environment or config → [STORAGE.md](STORAGE.md#construction), or
                `create_bucket` is set and the bucket cannot be created.
            ValueError: If the authority of `endpoint` does not parse or it carries a query or
                fragment, without naming it → [VALIDATION.md](VALIDATION.md#storage-urls), or
                `prefix` holds an empty segment → VALIDATION.md.
        """
        parts = parse_url(endpoint)
        # botocore echoes the endpoint in its errors, query included.
        if has_query_or_fragment(endpoint):
            raise ValueError("S3 endpoint carries a query or fragment: it takes neither")
        if not parts.hostname:
            raise StorageException(f"Invalid S3 endpoint: {redact_url(endpoint)}")
        self.endpoint = urlunsplit(parts._replace(netloc=strip_userinfo(parts.netloc)))
        self.bucket = bucket
        self.prefix = normalize_s3_prefix(prefix)
        self.bucket_acl = bucket_acl
        self._verify_public_acl = verify_public_acl
        self._default_acl: ObjectCannedACL | None = default_acl
        super().__init__()

        logger.debug(
            "Init S3 storage class: %s bucket=%s prefix=%s",
            redact_url(self.endpoint),
            bucket,
            self.prefix,
        )

        try:
            with s3_errors("Error configuring S3 client"):
                self._s3_client = S3Client(self.endpoint, access_token, secret_token, verify=verify)
        except ValueError as exc:
            # botocore converts some config values with a bare int(), e.g. AWS_CSM_PORT; every
            # check of txstore's own runs above → [STORAGE.md](STORAGE.md#construction).
            raise StorageException(f"Error configuring S3 client: {exc}") from exc
        # Full key → the verbatim canned ACL written to it in the active transaction, so its
        # internal copies (`_backup`, the staged metadata copy, commit of a PUT footmark)
        # re-apply exactly what the caller asked for; cleared when the next transaction begins
        # → [STORAGE.md](STORAGE.md#s3-acl-rules).
        self._acls: dict[str, ObjectCannedACL] = {}
        self._held_lock: HeldLock | None = None
        # ETag of each reserved object as first read, or since written, under the held lock; None
        # is an absent one.
        self._reserved_etags: dict[str, str | None] = {}

        if create_bucket:
            self.create_bucket()

    def __repr__(self) -> str:
        """Return a string representation of the S3 storage."""
        return f"{self.get_type()} {redact_url(self.endpoint)}/{self.bucket}"

    def get_type(self) -> StorageType:
        """Return the storage backend type identifier."""
        return StorageType.s3

    # =========================================================================
    # Key Resolution
    # =========================================================================

    def _apply_prefix(self, path: str) -> str:
        """Prepend the configured prefix (if any) to `path`."""
        if self.prefix is not None:
            return f"{self.prefix}/{path}"
        return path

    def _strip_prefix(self, path: str) -> str:
        """Strip the configured prefix (if any) from `path`."""
        if self.prefix is not None and path.startswith(f"{self.prefix}/"):
            return path[len(self.prefix) + 1 :]
        return path

    # =========================================================================
    # Backend primitives (consumed by FootmarkMixin)
    # =========================================================================

    def _obj_full(self, rel: str) -> str:
        """Return the prefixed S3 key for a relative path."""
        return self._apply_prefix(rel)

    def _obj_iter_rel_all(self) -> Iterable[str]:
        """Return every key under the prefix as a relative key (prefix stripped), fully listed.

        Lists `<prefix>/`, not the bare prefix: S3 matches prefixes as plain strings, so a bare
        `pkg` would also return a sibling root's `pkg2/...` keys.
        """
        with s3_errors("Error listing S3 bucket"):
            keys = list(self._s3_client.bucket_list(self.bucket, prefix=self._apply_prefix("")))
        return [self._strip_prefix(key) for key in keys]

    def _obj_exists(self, full: str) -> bool:
        """Return True iff `full` exists; any error but "not found" → `StorageException`."""
        with s3_errors(f"Error checking S3 object {full}"):
            return found(lambda: self._s3_client.object_head(self.bucket, full)) is not None

    def _obj_copy(self, src_full: str, dst_full: str) -> None:
        """Copy `src_full` to `dst_full`, carrying the source's canned ACL → `_copy_with_acl`.

        Raises:
            OSError: If the source changed since the copy's HEAD (a refused condition, 412),
                chained from the `ClientError`; the caller wraps it with its own context
                → [STORAGE.md](STORAGE.md#s3-copies).
            S3LateTagError: If the tag write after a large copy fails; the copy landed.
        """
        try:
            self._copy_with_acl(src_full, dst_full)
        except ClientError as exc:
            if is_s3_precondition_failed(exc):
                raise OSError(f"S3 source {src_full} changed during copy") from exc
            raise

    def _copy_with_acl(self, src_full: str, dst_full: str) -> None:
        """Copy `src_full` to `dst_full`, keeping the destination's sidecar entry in step.

        Inside a transaction the ACL recorded for the source wins and is recorded for the
        destination, and a failure once the copy sent its write drops the destination's entry;
        otherwise the copy carries the source's group canned ACL
        → [STORAGE.md](STORAGE.md#s3-acl-rules).
        """
        in_txn = self.in_transaction()
        # Prepared before the handler: a failed HEAD or ACL read writes nothing, so the
        # destination keeps its entry.
        src = self._s3_client.object_copy_source(
            self.bucket, src_full, self._acls.get(src_full) if in_txn else None
        )
        sent = _SendFlag()
        try:
            acl = self._s3_client.object_copy_from(src, dst_full, on_send=sent)
        except S3LateTagError as exc:
            # The copy landed, so its ACL is recorded as a success records it
            # → [STORAGE.md](STORAGE.md#s3-acl-rules).
            if in_txn:
                self._record_acl(dst_full, exc.acl)
            raise
        except BaseException:
            # Once the write was sent, whether the copy landed is unknown, a 412 after a lost
            # response or an interrupt included, so commit reads the destination's own grants
            # → [STORAGE.md](STORAGE.md#s3-acl-rules).
            if in_txn and sent.sent:
                self._acls.pop(dst_full, None)
            raise
        if in_txn:
            self._record_acl(dst_full, acl)

    def _obj_delete(self, full: str) -> None:
        """Hard-delete the object at `full`, dropping its sidecar entry.

        → [STORAGE.md](STORAGE.md#s3-acl-rules).
        """
        self._s3_client.object_delete(self.bucket, full)
        self._acls.pop(full, None)

    def _obj_reclaim_delete_many(
        self, rels: Sequence[str]
    ) -> tuple[list[str], list[tuple[str, str]]]:
        """Delete listed footmarks with ``DeleteObjects``, 1000 keys per request.

        One round trip per chunk instead of one per key, on the keys
        `_obj_checked_footmark` returns, as `_reclaim_footmark` deletes. A refused
        footmark or a per-key ``Errors`` entry becomes a failure; a key the response
        names in neither list is reported as failed rather than assumed gone, so the
        reclaim result and its orphan-sweep warning stay accurate. A chunk whose call
        fails as a whole falls back to the per-key default.

        Args:
            rels: Relative paths of footmark objects to remove.

        Returns:
            ``(removed, failed)`` as `FootmarkMixin._obj_reclaim_delete_many`.
        """
        removed: list[str] = []
        failed: list[tuple[str, str]] = []
        for start in range(0, len(rels), _DELETE_BATCH_SIZE):
            by_key: dict[str, str] = {}
            for rel in rels[start : start + _DELETE_BATCH_SIZE]:
                try:
                    by_key[self._obj_checked_footmark(rel)] = rel
                except StorageNotFoundException:
                    removed.append(rel)
                except StorageException as exc:
                    failed.append((rel, str(exc)))
            if not by_key:
                continue
            try:
                deleted, errors = self._s3_client.object_delete_many(self.bucket, list(by_key))
            except S3_BACKEND_ERRORS as exc:
                logger.warning(
                    "Batched footmark delete failed, deleting one key at a time: %s", exc
                )
                chunk_removed, chunk_failed = super()._obj_reclaim_delete_many(
                    list(by_key.values())
                )
                removed.extend(chunk_removed)
                failed.extend(chunk_failed)
                continue
            seen: set[str] = set()
            for key in deleted:
                if key in by_key:
                    removed.append(by_key[key])
                    seen.add(key)
            for key, reason in errors:
                if key in by_key:
                    failed.append((by_key[key], reason))
                    seen.add(key)
            failed.extend(
                (rel, "missing from DeleteObjects response")
                for key, rel in by_key.items()
                if key not in seen
            )
        return removed, failed

    def _obj_touch(self, full: str) -> None:
        """Create an empty marker object at `full`."""
        self._s3_client.object_put(self.bucket, full, b"")

    def _reserved_acl(self) -> ObjectCannedACL | None:
        """ACL every reserved object is written with: `RESERVED_ACL`, the default, or none.

        `make_storage` maps `NO_ACL` to no default ACL. Then the bucket's policy and ownership
        settings decide access. A bucket that enforces bucket-owner ownership refuses every ACL
        but ``bucket-owner-full-control``, so that default is kept rather than replaced by
        `RESERVED_ACL` → [STORAGE.md](STORAGE.md#s3-acl-rules).
        """
        if self._default_acl is None or self._default_acl == "bucket-owner-full-control":
            return self._default_acl
        return RESERVED_ACL

    @contextmanager
    def _obj_lock(self) -> Iterator[None]:
        """Hold the conditional-write lock on ``.transactions.lock`` → `s3_lock`."""
        with s3_lock(
            self._s3_client,
            self.bucket,
            self._obj_full(LOCK_FILENAME),
            self._reserved_acl(),
        ) as held:
            self._held_lock = held
            try:
                yield
            finally:
                self._held_lock = None
                self._reserved_etags.clear()

    def _obj_lock_check(self) -> None:
        """Refuse to go on once the lock this instance holds was lost → `HeldLock.check`."""
        if self._held_lock is not None:
            self._held_lock.check()

    def _obj_lock_identity(self) -> tuple[str, str, str, str]:
        """Return endpoint, bucket, and lock key → [STORAGE.md](STORAGE.md#locking)."""
        return ("s3", self.endpoint, self.bucket, self._obj_full(LOCK_FILENAME))

    def _obj_put_reserved(self, rel: str, data: bytes) -> None:
        """Write the reserved root object `rel` directly → `_reserved_acl`.

        Under the held lock it is replaced only while it is still the version read there, since
        the lock can be lost before this write lands → [STORAGE.md](STORAGE.md#locking).

        Raises:
            StorageException: If the write fails, `rel` is no longer that version, or the lock is
                found lost after a read made here.
        """
        full = self._obj_full(rel)
        if self._held_lock is None:
            self._upload(rel, full, io.BytesIO(data), None, self._reserved_acl())
            return
        if rel not in self._reserved_etags:
            self._obj_get_reserved(rel)
            # Only a lock still held now proves that the version just read is not a peer's.
            self._obj_lock_check()
        known = self._reserved_etags[rel]
        if known == "":
            raise StorageException(f"Cannot write {rel}: its last write carried no ETag")
        with s3_errors(f"Error writing S3 object {rel}"):
            try:
                etag = self._s3_client.object_put_conditional(
                    self.bucket, full, data, self._reserved_acl(), if_match=known
                )
            except S3_BACKEND_ERRORS as exc:
                refused = isinstance(exc, ClientError) and is_s3_conditional_write_lost(
                    exc, replacing=known is not None
                )
                if not refused and not s3_write_may_have_landed(exc):
                    raise
                # A resend is refused too when the first attempt landed with its response lost.
                try:
                    read = found(lambda: self._s3_client.object_get_with_etag(self.bucket, full))
                except S3_BACKEND_ERRORS as read_exc:
                    logger.warning("Cannot tell whether the write of %s landed: %s", rel, read_exc)
                    raise exc from None
                if read is None or read[0] != data:
                    if not refused:
                        raise
                    raise StorageException(
                        f"Cannot write {rel}: it changed since it was read under the history lock"
                    ) from exc
                etag = read[1]
        self._reserved_etags[rel] = etag

    def _obj_get_reserved(self, rel: str) -> bytes | None:
        """Read the reserved root object `rel` directly; ``None`` when it is missing.

        Under the held lock its version is remembered for `_obj_put_reserved`: the first one, so
        that a later read cannot adopt a peer's write the caller never merged.
        """
        with s3_errors(f"Error reading S3 object {rel}"):
            read = found(
                lambda: self._s3_client.object_get_with_etag(self.bucket, self._obj_full(rel))
            )
        data, etag = read if read is not None else (None, None)
        if self._held_lock is not None and rel not in self._reserved_etags:
            if etag == "":
                raise StorageException(f"S3 response for {rel} carried no ETag")
            self._reserved_etags[rel] = etag
        return data

    def _record_acl(self, full_key: str, acl: ObjectCannedACL | None) -> None:
        """Remember the canned ACL written to `full_key` in this transaction.

        A write without one drops the entry, so an earlier ACL never outlives the object it was
        written with → [STORAGE.md](STORAGE.md#s3-acl-rules).
        """
        if acl:
            self._acls[full_key] = acl
        else:
            self._acls.pop(full_key, None)

    def transaction_begin(self, transaction_id: int = 0) -> TransactionModel:
        """Begin a transaction with an empty ACL sidecar → `FootmarkMixin.transaction_begin`."""
        model = super().transaction_begin(transaction_id)
        self._acls.clear()
        return model

    # =========================================================================
    # Public ACL probe
    # =========================================================================

    def verify_public(self, path: str) -> None:
        """Raise `StorageException` if `path` does not grant AllUsers READ.

        Inside a transaction the probe reads the staged PUT footmark when there is one, as every
        other read does → [STORAGE.md](STORAGE.md#s3-acl-rules).

        Raises:
            StorageNotFoundException: If `path` is missing or the root `""`.
            StorageException: If the grant is missing, the probe fails, or `path` is marked for
                deletion in the active transaction.
        """
        self._require_public(path, self._source_target(path))

    def _require_public(
        self, path: str, full_key: str, on_missing: Callable[[], None] | None = None
    ) -> None:
        """Raise unless `full_key`, the key `path` names now, grants AllUsers READ.

        `full_key` is the staged footmark inside a transaction, so a post-write probe checks
        what was written, not the committed original → [STORAGE.md](STORAGE.md#s3-acl-rules).
        `on_missing` runs only when the grant is absent, not when the probe itself fails.
        """
        if not self._is_public(full_key):
            if on_missing is not None:
                on_missing()
            raise StorageException(f"Object verify {path}: has not public ACL")

    def _is_public(self, full_key: str) -> bool:
        """Return True iff the live ACL on `full_key` grants AllUsers READ → `is_public`."""
        return is_public(self._s3_client, self.bucket, full_key)

    def _verify_public_if_required(
        self, path: str, full_key: str, acl: ObjectCannedACL | None
    ) -> None:
        """Raise if a public ACL was requested but AllUsers READ is missing.

        A write names the object it creates, so a key gone by the probe is a backend failure,
        not a missing object → [STORAGE.md](STORAGE.md#s3-acl-rules).
        """
        if not self._verify_public_acl or acl not in _PUBLIC_OBJECT_ACLS:
            return
        try:
            self._require_public(path, full_key, self.metrics.write_errors_inc)
        except StorageNotFoundException as exc:
            raise StorageException(f"Object verify {path}: object vanished after write") from exc

    # =========================================================================
    # Object Operations - Read
    # =========================================================================

    def list(self) -> builtins.list[str]:
        """List bucket objects, overlaying uncommitted changes."""
        logger.debug("list S3 objects from bucket %s ...", self.bucket)
        return self._overlay_list()

    def get_metadata(self, path: str) -> dict[str, Any]:
        """Return the metadata of `path`."""
        logger.debug("S3 GET metadata %s...", path)
        full_key = self._source_target(path)
        with s3_errors(
            f"Error reading S3 object metadata {path}", not_found=f"S3 object not found: {path}"
        ):
            return self._s3_client.object_get_metadata(self.bucket, full_key)

    def exists(self, path: str) -> bool:
        """Return True iff `path` exists in the bucket; the root ``""`` names no object → False.

        → [STORAGE.md](STORAGE.md#storage-abi).
        """
        logger.debug("S3 EXISTS %s...", path)
        return self._overlay_exists(path)

    def get_stream(self, path: str) -> IO[bytes]:
        """Open a streaming read of `path`; a read failure → `StorageException`.

        → [STORAGE.md](STORAGE.md#storage-abi).
        """
        logger.debug("S3 GET (stream) %s...", path)
        full_key = self._read_target(path)
        with s3_errors(
            f"Error reading S3 object {path}",
            on_error=self.metrics.read_errors_inc,
            not_found=f"S3 object not found: {path}",
        ):
            stream = self._s3_client.object_get_stream(self.bucket, full_key)
        self.metrics.read_objects_inc()
        guarded = GuardedStream(
            cast(IO[bytes], stream),
            errors=S3_BACKEND_ERRORS,
            path=f"S3 object {path}",
            metrics=self.metrics,
        )
        return cast(IO[bytes], guarded)

    # =========================================================================
    # Object Operations - Write
    # =========================================================================

    def put_stream(
        self,
        path: str,
        stream: IO[bytes],
        metadata: dict[str, str] | None = None,
        acl: str | None = None,
    ) -> None:
        """Stream-put `stream` to the bucket at `path`.

        Whether the post-write public-ACL check runs is controlled by the
        instance-level `verify_public_acl` flag and the effective ACL
        (only public canned ACLs are probed).

        Raises:
            StorageException: If `path` is a reserved storage-root object
                → [VALIDATION.md](VALIDATION.md#filename-safety), or the write fails.
            ValueError: If `acl` is not an object canned ACL
                → [VALIDATION.md](VALIDATION.md#s3-canned-acls).
        """
        acl = self._default_acl if acl is None else parse_object_acl(acl)
        logger.debug("S3 PUT (stream) %s... (acl=%s)", path, acl)
        with self._stage_write(path) as full_key:
            try:
                nbytes = self._upload(path, full_key, stream, metadata, acl)
            except StorageException:
                self.metrics.write_errors_inc()
                raise
        self.metrics.write_bytes_inc(nbytes)
        self.metrics.write_objects_inc()
        if self.in_transaction():
            self._record_acl(full_key, acl)
        self._verify_public_if_required(path, full_key, acl)

    def _upload(
        self,
        path: str,
        full_key: str,
        stream: IO[bytes],
        metadata: dict[str, str] | None,
        acl: ObjectCannedACL | None,
    ) -> int:
        """Upload `stream` to `full_key`; shared by user and reserved writes.

        Metrics are the caller's, from the raised error and the returned size
        → [STORAGE.md](STORAGE.md#storage-abi).

        Returns:
            The number of bytes uploaded.
        """
        # A seekable stream is measured, since boto3 may seek and re-read it; any other is
        # counted as it is read.
        size = _remaining_size(stream)
        counter = _ByteCounter(stream)
        try:
            with s3_errors(f"Error writing S3 object {path}"):
                self._s3_client.object_upload(
                    self.bucket,
                    full_key,
                    stream if size is not None else cast(IO[bytes], counter),
                    metadata=metadata,
                    io_chunksize=CHUNK_SIZE,
                    acl=acl,
                )
        except StorageException:
            raise
        except Exception as exc:
            # Only the source stream raises past the backend errors, e.g. urllib3 from a caller's
            # HTTP body.
            raise StorageException(f"Error reading the stream for S3 object {path}: {exc}") from exc
        return counter.count if size is None else size

    def _rewrite_metadata(
        self,
        full_key: str,
        message: str,
        write: Callable[[CopySource, Callable[[], None]], None],
        *,
        acl: ObjectCannedACL | None = None,
    ) -> None:
        """Read the source of `full_key` once, then rewrite its metadata with `write`.

        `write(src, on_send)` sends the rewrite → `S3Client.object_rewrite_metadata`; every
        attempt it makes reuses `src`, so one HEAD and one ACL read serve the verb. A refused ETag
        condition raises with `_changed_during_rewrite`, any other failure with `message`
        → [STORAGE.md](STORAGE.md#s3-metadata-rewrites). An explicit `acl` inside a
        transaction is recorded once the rewrite landed, a late tag failure included: unlike a
        content write, a rewrite without `acl` keeps the key's sidecar entry, whichever write
        recorded it → [STORAGE.md](STORAGE.md#s3-acl-rules).
        """
        record = acl is not None and self.in_transaction()
        with s3_errors(message, precondition_failed=_changed_during_rewrite(message)):
            # Before the handler: a failed HEAD or ACL read writes nothing, so the entry stays.
            src = self._s3_client.object_copy_source(self.bucket, full_key, acl)
            # `None` sends no ACL → STORAGE.md#s3-acl-rules.
            acl_label = src.write_acl or "none sent"
            logger.debug("S3 rewrite metadata of %s (acl=%s)...", full_key, acl_label)
            sent = _SendFlag()
            try:
                write(src, sent)
            except S3LateTagError:
                if record:
                    self._record_acl(full_key, acl)
                raise
            except BaseException:
                # Once sent, the rewrite may have landed with `acl`, so the entry it replaces goes.
                if record and sent.sent:
                    self._acls.pop(full_key, None)
                raise
        if record:
            self._record_acl(full_key, acl)

    def add_metadata(
        self,
        path: str,
        metadata: dict[str, str],
        acl: str | None = None,
    ) -> None:
        """Merge `metadata` (and optional `acl`) onto `path` (supports >5 GB objects).

        When the merged metadata exceeds the S3 user-metadata limit (``MetadataTooLarge``), the
        existing keys are dropped and only `metadata` is written
        → [STORAGE.md](STORAGE.md#s3-metadata-rewrites).

        Without `acl` the object keeps its group canned ACL, as the other metadata rewrites do;
        `default_acl` applies only to content writes → [STORAGE.md](STORAGE.md#s3-acl-rules).

        Raises:
            ValueError: If `acl` is not an object canned ACL
                → [VALIDATION.md](VALIDATION.md#s3-canned-acls).
        """
        acl = None if acl is None else parse_object_acl(acl)
        full_key = self._metadata_target(path)

        logger.debug("S3 add metadata keys %s to %s...", sorted(metadata), full_key)
        self._rewrite_metadata(
            full_key,
            f"Error writing metadata {path}",
            lambda src, on_send: self._merge_metadata(path, src, metadata, on_send),
            acl=acl,
        )

    def _merge_metadata(
        self, path: str, src: CopySource, metadata: dict[str, str], on_send: Callable[[], None]
    ) -> None:
        """Rewrite `src` with `metadata` merged in, or with `metadata` alone past the S3 limit.

        → [STORAGE.md](STORAGE.md#s3-metadata-rewrites).
        """
        # Lowercased before the merge, as `src.metadata` is: the last entry for a key wins.
        new = {key.lower(): value for key, value in metadata.items()}
        try:
            self._s3_client.object_rewrite_metadata(src, {**src.metadata, **new}, on_send=on_send)
        except ClientError as exc:
            if not is_s3_metadata_too_large(exc):
                raise
            logger.warning(
                "Merged metadata of %s exceeds the S3 limit; replacing it with keys %s",
                path,
                sorted(new),
            )
            # The same source: no second HEAD or ACL read, and the same ETag condition.
            self._s3_client.object_rewrite_metadata(src, new, on_send=on_send)

    # =========================================================================
    # Object Operations - Delete
    # =========================================================================

    def delete(self, path: str) -> None:
        """Delete `path` from the bucket (or stage a DELETE marker in a txn).

        Raises:
            StorageNotFoundException: If `path` does not exist.
            StorageException: If `path` is a reserved storage-root object
                → [VALIDATION.md](VALIDATION.md#filename-safety), or the delete fails.
        """
        logger.debug("S3 DELETE %s...", path)
        self._stage_delete(path)
        self.metrics.delete_objects_inc()

    def delete_metadata(self, path: str) -> None:
        """Remove every metadata field from `path`."""
        logger.debug("S3 delete all metadata in %s...", path)
        self._rewrite_metadata(
            self._metadata_target(path),
            f"Error deleting metadata {path}",
            lambda src, on_send: self._s3_client.object_rewrite_metadata(src, {}, on_send=on_send),
        )

    def delete_metadata_fields(self, path: str, keys: builtins.list[str]) -> None:
        """Remove the named metadata `keys` from `path`, in any case; absent keys are ignored."""
        logger.debug("S3 delete metadata %s in %s...", keys, path)
        if not keys:
            return
        full_key = self._metadata_target(path)
        drop = {key.lower() for key in keys}
        self._rewrite_metadata(
            full_key,
            f"Error deleting metadata {path}",
            lambda src, on_send: self._s3_client.object_rewrite_metadata(
                src, {k: v for k, v in src.metadata.items() if k not in drop}, on_send=on_send
            ),
        )

    # =========================================================================
    # Object Operations - Copy/Move
    # =========================================================================

    def copy(self, path_src: str, path_dst: str) -> None:
        """Copy an object within the bucket, with its canned ACL.

        Copying a key onto itself is a no-op → [STORAGE.md](STORAGE.md#storage-abi).

        Raises:
            StorageNotFoundException: If `path_src` does not exist.
        """
        logger.debug("S3 copy %s to %s...", path_src, path_dst)
        self._copy_object(path_src, path_dst)

    def move(self, path_src: str, path_dst: str) -> None:
        """Move an object within the bucket (implemented as copy + delete).

        Moving a key onto itself is a no-op → [STORAGE.md](STORAGE.md#storage-abi).

        Raises:
            StorageException: If either path is a reserved storage-root object or the root
                `""` → [VALIDATION.md](VALIDATION.md#filename-safety), checked before the copy
                leg runs, or a leg fails.
            StorageNotFoundException: If `path_src` does not exist.
        """
        logger.debug("S3 move %s to %s...", path_src, path_dst)
        self._move_object(path_src, path_dst)

    # =========================================================================
    # Directory Operations (no-op on S3)
    # =========================================================================

    def mkdir(self, path: str) -> None:
        """No-op: S3 directories are virtual (key prefixes)."""
        logger.debug("S3 mkdir %s (no-op)", path)

    def rmdir(self, path: str) -> None:
        """No-op: S3 directories are virtual (key prefixes)."""
        logger.debug("S3 rmdir %s (no-op)", path)

    # =========================================================================
    # Bucket Operations
    # =========================================================================

    def exists_bucket(self) -> bool:
        """Return True iff the bucket exists."""
        with s3_errors(f"Error checking S3 bucket {self.bucket}"):
            try:
                self._s3_client.bucket_head(self.bucket)
            except ClientError as exc:
                if is_s3_bucket_not_found(exc):
                    return False
                raise
            return True

    def create_bucket(self) -> None:
        """Create the bucket if missing."""
        if self.exists_bucket():
            return
        logger.info("Create S3 bucket %s.", self.bucket)
        with s3_errors(f"Error creating S3 bucket {self.bucket}"):
            self._s3_client.bucket_create(self.bucket, acl=self.bucket_acl)

    def delete_bucket(self) -> None:
        """Delete the bucket (incl. non-empty contents).

        Raises:
            StorageException: If a prefix is set: the bucket also holds every key outside it
                → [STORAGE.md](STORAGE.md#backend-specifics).
        """
        self._refuse_prefixed("delete bucket")
        if not self.exists_bucket():
            return
        logger.debug("Delete S3 bucket %s.", self.bucket)
        with s3_errors(f"Error deleting S3 bucket {self.bucket}"):
            self._s3_client.bucket_delete(self.bucket, delete_nonempty=True)

    def format(self) -> None:
        """Reset the bucket (delete + recreate).

        Raises:
            StorageException: If a prefix is set: the reset would also delete every key outside
                it → [STORAGE.md](STORAGE.md#backend-specifics).
        """
        self._refuse_prefixed("format")
        self.delete_bucket()
        self.create_bucket()

    def _refuse_prefixed(self, op: str) -> None:
        """Refuse a whole-bucket `op` on a prefixed storage → STORAGE.md#backend-specifics.

        Raises:
            StorageException: If a prefix is set: the bucket also holds every key outside it.
        """
        if self.prefix is not None:
            raise StorageException(
                f"Refusing to {op} {self.bucket} from a prefixed storage: it would also delete "
                f"every key outside {self.prefix}/"
            )
