"""S3 writer lock for the history: conditional writes on one lock object.

`s3_lock` creates the lock object with ``IfNoneMatch=*``; a crashed holder is taken over after
`LOCK_TTL` by overwriting its body under ``IfMatch``, so breaking and acquiring are one atomic
step and a peer that acquires first is never robbed. Release deletes under ``IfMatch``. A write
that may have landed with its response lost is read back before anything else is written and, when
it did land, held. The client retries a precondition refused against the quoted ETag once with the
bare one, which some endpoints require → [STORAGE.md](STORAGE.md#s3-conditional-writes).
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import NamedTuple

from botocore.exceptions import ClientError

from txstore._s3_client import (
    ObjectCannedACL,
    S3Client,
    is_s3_precondition_failed,
    s3_code_and_status,
    s3_error_summary,
)
from txstore._s3_errors import (
    found,
    is_s3_access_denied,
    is_s3_conditional_conflict,
    is_s3_not_found,
    s3_errors,
)
from txstore.base import StorageException, StorageLockTimeoutException

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

LOCK_TTL = timedelta(hours=12)
# A stamp further ahead than this is corrupt: one TTL of headroom for a fast holder clock.
LOCK_MAX_AHEAD = 2 * LOCK_TTL
LOCK_ACQUIRE_TIMEOUT_S = 300.0
LOCK_RETRY_SLEEP_S = 0.25
# Releasing is the only step that cannot be retried by the next writer: an
# undeleted lock blocks every peer until the TTL expires, so retry the delete.
LOCK_RELEASE_ATTEMPTS = 3
LOCK_RELEASE_SLEEP_S = 0.5
# Reads per acquire that may follow a write with a lost response. Few, since the client already
# retries each request: a dead endpoint must fail the acquire, not hang it. Not reset by a write
# that is answered, so one that keeps losing writes in between is not retried until the timeout.
LOCK_SETTLE_READS = 3


class _LockObject(NamedTuple):
    """Where the lock object lives."""

    client: S3Client
    bucket: str
    key: str
    acl: ObjectCannedACL | None


class _Refusal(NamedTuple):
    """A refused take-over and its summary: status, code, and the ETag as read."""

    exc: ClientError
    summary: str


class _AcquireLog:
    """Record the failures one acquire waits through, for its log lines and its timeout.

    The acquire retries every `LOCK_RETRY_SLEEP_S`, so failed reads and refused take-overs each
    log at WARNING once per acquire, then at DEBUG. Which failures a later read retires, and what
    the timeout names → [STORAGE.md](STORAGE.md#locking).
    """

    def __init__(self, key: str) -> None:
        self._key = key
        self._read_failure: StorageException | None = None
        self._refusal: _Refusal | None = None
        self._read_warned = False
        self._refusal_warned = False

    def newest_failure(self, lost_write: StorageException | None) -> Exception | None:
        """The most recent failure `timeout_error` names, when asked right after a read.

        A failed read is that read. No write follows *lost_write* until a read succeeds, so a
        refusal on record is older.
        """
        refused = self._refusal.exc if self._refusal is not None else None
        return self._read_failure or lost_write or refused

    def read_failed(self, exc: StorageException) -> None:
        """Record a failed lock read."""
        level = logging.DEBUG if self._read_warned else logging.WARNING
        self._read_warned = True
        self._read_failure = exc
        logger.log(level, "Cannot read S3 history lock %s (will retry): %s", self._key, exc)

    def read_succeeded(self, *, breakable: bool) -> None:
        """Record a successful lock read; *breakable* is False for an absent or live lock."""
        self._read_failure = None
        if not breakable:
            self._refusal = None

    def take_over_refused(self, etag: str, exc: ClientError) -> None:
        """Record that the take-over against *etag*, the ETag as read, was refused with *exc*."""
        level = logging.DEBUG if self._refusal_warned else logging.WARNING
        self._refusal_warned = True
        summary = f"{s3_error_summary(exc)} (If-Match {etag} as read)"
        self._refusal = _Refusal(exc, summary)
        logger.log(
            level, "Take-over of S3 history lock %s refused (will retry): %s", self._key, summary
        )

    def timeout_error(
        self, seconds: float, *, lost_write: StorageException | None = None
    ) -> StorageLockTimeoutException:
        """The acquire timeout naming *lost_write* and the failures still on record."""
        parts = [f"Timed out acquiring history lock {self._key} after {seconds:.0f}s"]
        if lost_write is not None:
            parts.append(f"last lock write failed: {lost_write}")
        if self._read_failure is not None:
            parts.append(f"last lock read failed: {self._read_failure}")
        if self._refusal is not None:
            parts.append(f"last take-over refused: {self._refusal.summary}")
        return StorageLockTimeoutException("; ".join(parts), key=self._key)


class _LockState(NamedTuple):
    """One consistent read of the lock object: its version tag and its body.

    Args:
        etag: Version the body was read with; the take-over writes against it.
        body: Parsed lock body, or ``None`` when present but unparseable —
            which still counts as breakable.
    """

    etag: str
    body: dict[str, object] | None


class _ReadBack(NamedTuple):
    """What one successful read means for the acquire; both ``None``: absent or live.

    Args:
        held: ETag of a body carrying this acquire's owner id, so the lock is held already.
        breakable: ETag the next write takes the lock over against.
    """

    held: str | None = None
    breakable: str | None = None


@contextmanager
def s3_lock(client: S3Client, bucket: str, key: str, acl: ObjectCannedACL | None) -> Iterator[None]:
    """Hold the lock object *key*: conditional create, else take over a breakable lock.

    Args:
        client: S3 client of the storage.
        bucket: Bucket holding the lock object.
        key: Full key of the lock object.
        acl: Canned ACL every lock write carries; ``None`` sends no ACL header.

    Yields:
        None while the lock is held.

    Raises:
        StorageLockTimeoutException: If the lock is not acquired within
            `LOCK_ACQUIRE_TIMEOUT_S`, chained from the most recent failed read, refused
            take-over, or lost write response that no later read retired, when there is one.
        StorageException: If a write is refused for a reason other than a lost race, if
            `LOCK_SETTLE_READS` reads before the timeout did not find a write that may have
            landed, or if a lock read is refused with a 403.
    """
    lock = _LockObject(client, bucket, key, acl)
    owner = str(uuid.uuid4())
    deadline = time.monotonic() + LOCK_ACQUIRE_TIMEOUT_S
    etag = _acquire(lock, owner, deadline, _AcquireLog(key))
    try:
        logger.debug("Acquired S3 history lock %s owner=%s", key, owner)
        yield
    finally:
        try:
            _release(lock, etag, owner)
        except BaseException:  # only an interrupt: `_release` logs its own failures
            _warn_left_behind(lock)
            raise


def _acquire(lock: _LockObject, owner: str, deadline: float, acquire_log: _AcquireLog) -> str:
    """Create the lock or take it over, retrying until *deadline*, a ``time.monotonic`` value.

    Each pass writes at most once, then reads once unless that write won or aborted the acquire,
    and the read picks the next write: a take-over of a breakable lock, else a create. So every
    write that lost a race or may have landed is read back before the acquire gives up, even past
    *deadline*: a landed body left unread would block every peer until `LOCK_TTL`. A write that
    may have landed holds back the next one until a read succeeds.

    Returns:
        The ETag of the lock now held by *owner*.

    Raises:
        StorageLockTimeoutException: As `s3_lock`.
        StorageException: As `s3_lock`.
    """
    target: str | None = None  # ETag the next write takes the lock over against
    unread: StorageException | None = None  # failure of a write that may have landed
    may_be_left = False  # a write that may have landed awaits its first successful read
    settle_reads = 0
    try:
        while True:
            if unread is None:
                on_lost = partial(acquire_log.take_over_refused, target) if target else None
                earlier_left, may_be_left = may_be_left, True  # in flight: an interrupt hides it
                try:
                    etag = _try_write(lock, owner, if_match=target, on_lost=on_lost)
                except StorageException as exc:
                    if not _write_may_have_landed(exc.__cause__):
                        may_be_left = earlier_left
                        raise
                    unread = exc
                    logger.warning(
                        "Write of S3 history lock %s may have landed (will read it back): %s",
                        lock.key,
                        exc,
                    )
                else:
                    if etag is not None:
                        return etag
                    # A write that lost the race may have landed: our own body refuses its resend.
            if unread is not None:
                settle_reads += 1
            seen = _read_back(lock, owner, acquire_log)
            if seen is not None:
                if seen.held is not None:
                    return seen.held
                may_be_left = False
            # Tried at once, and even past the deadline: otherwise an endpoint slow enough to spend
            # the whole timeout on one pass would never clear a stale lock.
            take_over_now = seen is not None and seen.breakable is not None and target is None
            capped = unread if settle_reads >= LOCK_SETTLE_READS else None
            timed_out = time.monotonic() >= deadline
            if capped is not None and not timed_out:
                raise capped
            if capped is not None or (timed_out and not take_over_now):
                raise acquire_log.timeout_error(
                    LOCK_ACQUIRE_TIMEOUT_S, lost_write=unread
                ) from acquire_log.newest_failure(unread)
            target = None
            if seen is not None:
                unread, target = None, seen.breakable
            if not take_over_now:
                time.sleep(LOCK_RETRY_SLEEP_S)
    except BaseException:
        # Interrupts included: no later step names the key.
        if may_be_left:
            _warn_left_behind(lock)
        raise


def _warn_left_behind(lock: _LockObject) -> None:
    """Name the key of a lock body that an unread write or an interrupted release may leave."""
    logger.warning(
        "Cannot tell whether S3 history lock %s was left behind; if it was, "
        "writers on this root stay blocked until the lock expires -- or, once no writer "
        "is running, delete %s to recover sooner",
        lock.key,
        lock.key,
    )


def _lock_body(owner: str) -> bytes:
    """Serialise a lock body claiming ownership until ``now + LOCK_TTL``."""
    return json.dumps(
        {"owner": owner, "expires_at": (datetime.now(UTC) + LOCK_TTL).isoformat()},
        separators=(",", ":"),
    ).encode("utf-8")


def _require_etag(lock: _LockObject, etag: str) -> str:
    """Return *etag*, failing loudly when the endpoint omitted it.

    Raises:
        StorageException: If *etag* is empty. Without a version tag the lock can neither be
            taken over nor released safely, so never fall back to an unconditional write.
    """
    if not etag:
        raise StorageException(f"S3 response for {lock.key} carried no ETag")
    return etag


def _etag_or_drop(lock: _LockObject, etag: str) -> str:
    """Return the ETag of a lock write, deleting the object when none was reported.

    The write already happened, so raising here would abandon a lock body that is inside its
    TTL and block every peer until it expires. The just-written body cannot be broken by anyone
    yet, so an unconditional best-effort delete is safe and leaves the root usable.

    Raises:
        StorageException: If the endpoint omitted the ETag.
    """
    if not etag:
        try:
            lock.client.object_delete(lock.bucket, lock.key)
        except Exception:
            logger.exception("Failed to drop un-taggable S3 history lock %s", lock.key)
    return _require_etag(lock, etag)


def _server_failed(exc: ClientError) -> bool:
    """Return True if *exc* carries a 5xx, which settles nothing for the lock, whatever its code.

    The shared classifiers match the code under any status, which suits copies: botocore reports an
    error embedded in a 200 response as a 500, code kept.
    """
    _, http = s3_code_and_status(exc)
    return http is not None and http >= 500


def _conditional_write_lost(exc: ClientError, *, take_over: bool) -> bool:
    """Return True if a conditional write lost the race for the lock.

    A refused precondition (412) and a concurrent-write conflict (409) mean a peer touched the
    lock, so retry from the top. A take-over also counts a not-found answer: its ``IfMatch``
    target vanished, which some endpoints answer with ``NoSuchKey`` and others with 412. A create
    writes only to an absent key, so a 404 there cannot be a lost race; it points at a wrong
    bucket or endpoint and raises at once instead of retrying until the acquire timeout.
    """
    return not _server_failed(exc) and (
        is_s3_precondition_failed(exc)
        or is_s3_conditional_conflict(exc)
        or (take_over and is_s3_not_found(exc))
    )


def _try_write(
    lock: _LockObject,
    owner: str,
    *,
    if_match: str | None = None,
    on_lost: Callable[[ClientError], None] | None = None,
) -> str | None:
    """Write a lock body for *owner*: create the lock object, or replace it under *if_match*.

    Args:
        lock: The lock object.
        owner: Owner id of this acquire.
        if_match: ETag the breakable body was read with, for a take-over; ``None`` creates the
            lock object only if it is absent.
        on_lost: Called with the refusal when the write lost the race → `_conditional_write_lost`.

    Returns:
        The new ETag, or ``None`` when the write lost the race: the lock object already exists,
        changed or vanished since it was read, or a concurrent conditional write ran. All mean
        "read the lock, then retry".

    Raises:
        StorageException: On any other failure, including a response without an ETag. The write
            may still have landed → `_write_may_have_landed`.
    """
    take_over = if_match is not None
    verb = "take over" if take_over else "acquire"
    body = _lock_body(owner)
    try:
        with s3_errors(f"Failed to {verb} history lock"):
            etag = lock.client.object_put_conditional(
                lock.bucket, lock.key, body, lock.acl, if_match=if_match
            )
    except StorageException as exc:
        cause = exc.__cause__
        if isinstance(cause, ClientError) and _conditional_write_lost(cause, take_over=take_over):
            if on_lost is not None:
                on_lost(cause)
            return None
        raise
    etag = _etag_or_drop(lock, etag)
    if take_over:
        logger.warning("Broke stale S3 history lock %s owner=%s", lock.key, owner)
    return etag


def _read_state(lock: _LockObject) -> _LockState | None:
    """Read the lock body and its ETag from one response.

    Both must come from the same read: judging expiry on one version and authorising the
    take-over with another reopens the race this design closes.

    Returns:
        The lock state, or ``None`` when the object is absent. A present but unparseable body
        yields ``body=None`` and stays breakable.

    Raises:
        StorageException: On transient / non-404 read failures. Callers must not treat those as
            a breakable lock — retry instead of taking over.
    """
    with s3_errors("Failed to read history lock"):
        read = found(lambda: lock.client.object_get_with_etag(lock.bucket, lock.key))
    if read is None:
        return None
    raw, etag = read
    etag = _require_etag(lock, etag)
    try:
        data = json.loads(raw)
    # Not only JSONDecodeError: too-deep nesting and an int past the digit limit raise too.
    except (ValueError, RecursionError):
        return _LockState(etag, None)
    return _LockState(etag, data if isinstance(data, dict) else None)


def _write_may_have_landed(cause: BaseException | None) -> bool:
    """Return True if a lock write that failed with *cause* may still have been stored.

    A transport failure or a 5xx says nothing about the write; a 3xx or 4xx refuses it. A failure
    before anything was sent, such as an invalid bucket name, counts as unknown too: the error does
    not say whether an earlier attempt was sent, since botocore signs each one anew. It costs the
    reads that settle it and warnings about a lock never written; the raised error names the cause.
    No cause is a response without an ETag, whose body was dropped.
    """
    if isinstance(cause, ClientError):
        _, http = s3_code_and_status(cause)
        return http is None or http >= 500
    return cause is not None


def _body_is_breakable(data: dict[str, object]) -> bool:
    """Return True if *data* is past ``expires_at`` or corrupt: no, unparseable, or over-cap."""
    expires_raw = data.get("expires_at")
    if not isinstance(expires_raw, str):
        return True
    try:
        expires_at = datetime.fromisoformat(expires_raw)
    except ValueError:
        return True
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    now = datetime.now(UTC)
    return now >= expires_at or expires_at - now > LOCK_MAX_AHEAD


def _read_back(lock: _LockObject, owner: str, acquire_log: _AcquireLog) -> _ReadBack | None:
    """Read the lock once and judge it for *owner*; never writes.

    A corrupt or past-TTL body is breakable. A body carrying *owner* is already held: a create or
    take-over of this acquire landed while its response was lost.

    Returns:
        The verdict, or ``None`` when the read failed and is to be retried.

    Raises:
        StorageException: If the read is refused with a 403: no retry within the acquire timeout
            can clear it, as for a refused write.
    """
    try:
        state = _read_state(lock)
    except StorageException as exc:
        # `s3_errors` chains the boto3 failure, so the cause carries the status.
        cause = exc.__cause__
        if (
            isinstance(cause, ClientError)
            and is_s3_access_denied(cause)
            and not _server_failed(cause)
        ):
            raise
        acquire_log.read_failed(exc)
        return None
    if state is not None and state.body is not None and state.body.get("owner") == owner:
        logger.warning("Adopted own S3 history lock %s after a lost write response", lock.key)
        return _ReadBack(held=state.etag)
    breakable = state is not None and (state.body is None or _body_is_breakable(state.body))
    acquire_log.read_succeeded(breakable=breakable)
    return _ReadBack(breakable=state.etag if state is not None and breakable else None)


def _delete(lock: _LockObject, etag: str) -> bool:
    """Delete the lock object while it still matches *etag*.

    The client retries a precondition refused against the quoted ETag with the bare one →
    `S3Client.object_delete_if_match`.

    Returns:
        True when our own version was deleted; False when the object is gone already or now
        holds another version, so a peer's lock is left alone.

    Raises:
        StorageException: On any other delete failure, including the connection errors botocore
            reports as ``BotoCoreError``. `_release` retries those.
    """
    with s3_errors("Failed to release history lock"):
        try:
            lock.client.object_delete_if_match(lock.bucket, lock.key, etag)
        except ClientError as exc:
            if _server_failed(exc):
                raise
            if is_s3_not_found(exc):
                return False
            if is_s3_precondition_failed(exc):
                logger.warning("S3 history lock %s changed version; skip delete", lock.key)
                return False
            raise
    return True


def _release(lock: _LockObject, etag: str, owner: str) -> None:
    """Release the lock, retrying a failed delete before giving up.

    A lock the holder fails to delete is not recoverable by the next writer: its body is still
    inside the TTL, so every peer waits out the acquire timeout and fails until `LOCK_TTL`
    expires. A transient delete error must therefore be retried rather than logged once.
    """
    for attempt in range(1, LOCK_RELEASE_ATTEMPTS + 1):
        try:
            if _delete(lock, etag):
                logger.debug("Released S3 history lock %s owner=%s", lock.key, owner)
            return
        except Exception:
            if attempt < LOCK_RELEASE_ATTEMPTS:
                logger.warning(
                    "Failed to release S3 history lock %s (attempt %d/%d) -- retrying",
                    lock.key,
                    attempt,
                    LOCK_RELEASE_ATTEMPTS,
                    exc_info=True,
                )
                time.sleep(LOCK_RELEASE_SLEEP_S)
                continue
            logger.exception(
                "Failed to release S3 history lock %s after %d attempts; if it is still there, "
                "writers on this root stay blocked until the lock expires -- or, once no writer "
                "is running, delete %s to recover sooner",
                lock.key,
                LOCK_RELEASE_ATTEMPTS,
                lock.key,
            )
