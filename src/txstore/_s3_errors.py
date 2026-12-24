"""S3 ``ClientError`` classifiers, the ETag-form retry, and the `StorageException` translation."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from botocore.exceptions import ClientError

from txstore._s3_client import S3_BACKEND_ERRORS
from txstore.base import StorageException, StorageNotFoundException

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

_S3_NOT_FOUND_CODES = frozenset({"404", "NoSuchKey", "NotFound"})
_S3_BUCKET_NOT_FOUND_CODES = frozenset({"404", "NoSuchBucket", "NotFound"})
_S3_PRECONDITION_CODES = frozenset({"412", "PreconditionFailed"})
_S3_CONFLICT_CODES = frozenset({"409", "ConditionalRequestConflict"})
_S3_METADATA_TOO_LARGE_CODES = frozenset({"MetadataTooLarge"})
_S3_ACCESS_DENIED_CODES = frozenset({"403", "AccessDenied", "Forbidden"})
_S3_INVALID_ARGUMENT_CODES = frozenset({"InvalidArgument"})


def _code_and_status(exc: ClientError) -> tuple[str, int | None]:
    """Return the botocore ``Error.Code`` (``""`` when absent) and the HTTP status of *exc*."""
    code = exc.response.get("Error", {}).get("Code") or ""
    return code, exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")


def s3_error_summary(exc: ClientError) -> str:
    """Return ``"<status> <code>"`` for *exc*, e.g. ``"412 PreconditionFailed"``.

    A missing status or code reads as ``?``.
    """
    code, http = _code_and_status(exc)
    return f"{http if http is not None else '?'} {code or '?'}"


def is_s3_not_found(exc: BaseException) -> bool:
    """Return True iff *exc* is an S3 not-found / missing-key error.

    Accepts the usual botocore ``Error.Code`` values and a bare HTTP 404
    when ``Code`` is empty — both shapes appear across HeadObject / GetObject /
    DeleteObject responses. The status is only consulted when ``Code`` is
    empty: a 404 carrying ``NoSuchBucket`` must not read as a missing key.

    The two conditional-write classifiers below deliberately relax that rule
    and accept the status whatever ``Code`` says. Not-found is a terminal
    verdict that makes a missing object look benign, so it stays conservative.
    A 412 or 409 means a refused conditional request: for the lock, biasing
    towards "refused" costs a retry, whereas missing a vendor-specific 412 would
    abort a writer that merely lost a race; for a metadata rewrite it raises
    ``StorageException`` with the metadata unchanged
    → [STORAGE.md](STORAGE.md#s3-metadata-rewrites).

    Anything that is not a ``ClientError`` is not a not-found answer.
    """
    if not isinstance(exc, ClientError):
        return False
    code, http = _code_and_status(exc)
    return code in _S3_NOT_FOUND_CODES or (not code and http == 404)


def found[R](call: Callable[[], R]) -> R | None:
    """Return what `call` returns, or None when it fails with an S3 not-found error.

    Any other error propagates unchanged → `is_s3_not_found`. `call` itself never returns None, or
    a success would read as missing.
    """
    try:
        return call()
    except ClientError as exc:
        if is_s3_not_found(exc):
            return None
        raise


def is_s3_bucket_not_found(exc: ClientError) -> bool:
    """Return True iff *exc* says the bucket itself is missing.

    The bucket counterpart of `is_s3_not_found`: ``NoSuchBucket`` counts here, and a bare
    HTTP 404 with an empty ``Code`` too, since HeadBucket has no body to carry one.
    """
    code, http = _code_and_status(exc)
    return code in _S3_BUCKET_NOT_FOUND_CODES or (not code and http == 404)


def is_s3_precondition_failed(exc: ClientError) -> bool:
    """Return True iff *exc* is a refused conditional write (HTTP 412)."""
    code, http = _code_and_status(exc)
    return code in _S3_PRECONDITION_CODES or http == 412


def is_s3_conditional_conflict(exc: ClientError) -> bool:
    """Return True iff *exc* is a concurrent-conditional-write conflict (HTTP 409).

    S3 answers a conditional write that races another conditional write on the
    same key with ``ConditionalRequestConflict`` instead of a refused
    precondition. It means "try again", not "give up".
    """
    code, http = _code_and_status(exc)
    return code in _S3_CONFLICT_CODES or http == 409


def is_s3_access_denied(exc: BaseException | None) -> bool:
    """Return True iff *exc* is an S3 refusal on permissions (HTTP 403).

    Accepts the status whatever ``Code`` says, like the conditional-write classifiers: every
    403 (``AccessDenied``, ``InvalidAccessKeyId``, ``SignatureDoesNotMatch``, …) persists past a
    retry, so the lock acquire stops instead of waiting out its timeout. Anything that is not a
    ``ClientError`` is not a refusal.
    """
    if not isinstance(exc, ClientError):
        return False
    code, http = _code_and_status(exc)
    return code in _S3_ACCESS_DENIED_CODES or http == 403


def is_s3_invalid_argument(exc: ClientError) -> bool:
    """Return True iff *exc* rejects a request argument, as s3s does a header it cannot parse.

    Matches the code only: other 400s, such as ``RequestTimeout`` or ``ExpiredToken``, are
    transient or unrelated to the request's headers.
    """
    code, _ = _code_and_status(exc)
    return code in _S3_INVALID_ARGUMENT_CODES


def is_s3_metadata_too_large(exc: ClientError) -> bool:
    """Return True iff *exc* refuses a metadata write over the S3 size limit."""
    code, _ = _code_and_status(exc)
    return code in _S3_METADATA_TOO_LARGE_CODES


def is_s3_late_tag_failure(exc: ClientError) -> bool:
    """Return True iff *exc* is a failed late tag write, so the copy or rewrite before it landed.

    `S3Client._multipart_copy` sends the only ``PutObjectTagging``, after the completion
    → [STORAGE.md](STORAGE.md#s3-copies).
    """
    return exc.operation_name == "PutObjectTagging"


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


@contextmanager
def s3_errors(
    message: str,
    *,
    on_error: Callable[[], None] | None = None,
    not_found: str | None = None,
    precondition_failed: str | None = None,
) -> Iterator[None]:
    """Raise a boto3 failure inside the block as `StorageException`, chained.

    Args:
        message: Prefix of the raised message; the backend error follows it.
        on_error: Called before raising, e.g. to count the failure in metrics.
        not_found: When set, a not-found `ClientError` raises `StorageNotFoundException`
            with this message instead.
        precondition_failed: When set, a refused precondition (412) raises `StorageException`
            with this message instead.

    Raises:
        StorageException: For a `ClientError`, `BotoCoreError`, or `OSError` in the block.
    """
    try:
        yield
    except S3_BACKEND_ERRORS as exc:
        if on_error is not None:
            on_error()
        if not_found is not None and is_s3_not_found(exc):
            raise StorageNotFoundException(not_found) from exc
        if (
            precondition_failed is not None
            and isinstance(exc, ClientError)
            and is_s3_precondition_failed(exc)
        ):
            raise StorageException(precondition_failed) from exc
        raise StorageException(f"{message}: {exc}") from exc
