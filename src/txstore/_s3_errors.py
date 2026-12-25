"""S3 ``ClientError`` classifiers and the `StorageException` translation.

The precondition and invalid-argument classifiers live in `_s3_client`, beside the ETag-form retry
that uses them.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager

from botocore.exceptions import ClientError

from txstore._s3_client import S3_BACKEND_ERRORS, is_s3_precondition_failed, s3_code_and_status
from txstore.base import StorageException, StorageNotFoundException

_S3_NOT_FOUND_CODES = frozenset({"404", "NoSuchKey", "NotFound"})
_S3_BUCKET_NOT_FOUND_CODES = frozenset({"404", "NoSuchBucket", "NotFound"})
_S3_CONFLICT_CODES = frozenset({"409", "ConditionalRequestConflict"})
_S3_ACCESS_DENIED_CODES = frozenset({"403", "AccessDenied", "Forbidden"})
_S3_METADATA_TOO_LARGE_CODES = frozenset({"MetadataTooLarge"})


def is_s3_not_found(exc: BaseException) -> bool:
    """Return True iff *exc* is an S3 not-found / missing-key error.

    Accepts the usual botocore ``Error.Code`` values and a bare HTTP 404
    when ``Code`` is empty — both shapes appear across HeadObject / GetObject /
    DeleteObject responses. The status is only consulted when ``Code`` is
    empty: a 404 carrying ``NoSuchBucket`` must not read as a missing key.

    The conditional-write classifiers, `is_s3_conditional_conflict` and
    `txstore._s3_client.is_s3_precondition_failed`, deliberately relax that rule
    and accept the status whatever ``Code`` says; their own docstrings say why.
    Not-found is a terminal verdict that makes a missing object look benign, so
    it stays conservative.

    Anything that is not a ``ClientError`` is not a not-found answer.
    """
    if not isinstance(exc, ClientError):
        return False
    code, http = s3_code_and_status(exc)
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
    code, http = s3_code_and_status(exc)
    return code in _S3_BUCKET_NOT_FOUND_CODES or (not code and http == 404)


def is_s3_conditional_conflict(exc: ClientError) -> bool:
    """Return True iff *exc* is a concurrent-conditional-write conflict (HTTP 409).

    S3 answers a conditional write that races another conditional write on the
    same key with ``ConditionalRequestConflict`` instead of a refused
    precondition. It means "try again", not "give up", so the status counts whatever ``Code``
    says, as for a 412.
    """
    code, http = s3_code_and_status(exc)
    return code in _S3_CONFLICT_CODES or http == 409


def is_s3_conditional_write_lost(exc: ClientError, *, replacing: bool) -> bool:
    """Return True iff *exc* says a conditional write found another version than it expected.

    A refused precondition (412) and a concurrent-write conflict (409) mean another writer touched
    the key. When *replacing* a version under ``IfMatch``, a not-found answer counts too: the
    target vanished, which some endpoints answer with ``NoSuchKey`` and others with 412. A create
    writes only to an absent key, so a 404 there points at a wrong bucket or endpoint instead.
    """
    return (
        is_s3_precondition_failed(exc)
        or is_s3_conditional_conflict(exc)
        or (replacing and is_s3_not_found(exc))
    )


def is_s3_access_denied(exc: BaseException | None) -> bool:
    """Return True iff *exc* is an S3 refusal on permissions (HTTP 403).

    Accepts the status whatever ``Code`` says, like the conditional-write classifiers: every
    403 (``AccessDenied``, ``InvalidAccessKeyId``, ``SignatureDoesNotMatch``, …) persists past a
    retry, so the lock acquire stops instead of waiting out its timeout. Anything that is not a
    ``ClientError`` is not a refusal.
    """
    if not isinstance(exc, ClientError):
        return False
    code, http = s3_code_and_status(exc)
    return code in _S3_ACCESS_DENIED_CODES or http == 403


def is_s3_metadata_too_large(exc: ClientError) -> bool:
    """Return True iff *exc* refuses a metadata write over the S3 size limit."""
    code, _ = s3_code_and_status(exc)
    return code in _S3_METADATA_TOO_LARGE_CODES


def s3_write_may_have_landed(cause: BaseException | None) -> bool:
    """Return True if an S3 write that failed with *cause* may still have been stored.

    A transport failure or a 5xx says nothing about the write; a 4xx refuses it. ``None`` is a
    failure txstore raised itself, on a response without an ETag → `txstore._s3_lock`.
    """
    if isinstance(cause, ClientError):
        _, http = s3_code_and_status(cause)
        return http is None or http >= 500
    return cause is not None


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
