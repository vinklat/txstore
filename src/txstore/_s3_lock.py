"""S3 writer lock for the history: conditional writes on one lock object.

`s3_lock` creates the lock object with ``IfNoneMatch=*``; a crashed holder is taken over after
`LOCK_TTL` by overwriting its body under ``IfMatch``, so breaking and acquiring are one atomic
step and a peer that acquires first is never robbed. Release deletes under ``IfMatch``. A
precondition refused against the quoted ETag is retried once with the bare one, which some endpoints
require → [STORAGE.md](STORAGE.md#locking).
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

from botocore.exceptions import ClientError

from txstore._s3_client import ObjectCannedACL, S3Client
from txstore._s3_errors import (
    is_s3_access_denied,
    is_s3_bad_request,
    is_s3_conditional_conflict,
    is_s3_not_found,
    is_s3_precondition_failed,
    s3_error_summary,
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
# A lost race rewrites the lock and so changes its ETag; this many refused take-overs of one
# unchanged ETag mean the endpoint never matches ``IfMatch`` against the ETag it returned, which
# no wait can fix.
LOCK_TAKEOVER_REFUSALS = 5


class _LockObject(NamedTuple):
    """Where the lock object lives."""

    client: S3Client
    bucket: str
    key: str
    acl: ObjectCannedACL | None


class _AcquireLog:
    """Record failed reads and refused take-overs of one acquire, and build the refusal error.

    The loop decides when to stop. The acquire retries every `LOCK_RETRY_SLEEP_S`, so each kind
    logs at WARNING once per acquire, then at DEBUG; the loop's timeout names the last of each
    kind through `failure_summary`, so a caller without logging still learns why the lock was
    never acquired.

    Refusals against one unchanged ETag are also counted. A peer that wins the race rewrites the
    lock, so its ETag changes; an ETag refused pass after pass with 412 or 404 instead means the
    endpoint never matches ``IfMatch`` against the ETag ``GetObject`` returned. A 409 is a
    concurrent write, so it neither counts nor resets the count.
    """

    def __init__(self, key: str) -> None:
        self._key = key
        self._last_read: StorageException | None = None
        self._last_refusal: ClientError | None = None
        # Status, code, and the ETag as read of the last refusal, for the log and the errors.
        self._refusal_summary = ""
        self._streak = 0
        self._streak_etag: str | None = None
        self._last_failure: Exception | None = None

    @property
    def last_failure(self) -> Exception | None:
        """The more recent of the last failed read and the last refused take-over."""
        return self._last_failure

    def read_failed(self, exc: StorageException) -> None:
        """Record a failed lock read."""
        level = logging.WARNING if self._last_read is None else logging.DEBUG
        self._last_read = self._last_failure = exc
        logger.log(level, "Cannot read S3 history lock %s (will retry): %s", self._key, exc)

    def take_over_refused(self, etag: str, exc: ClientError) -> None:
        """Record that the take-over against *etag*, the ETag as read, was refused with *exc*."""
        level = logging.WARNING if self._last_refusal is None else logging.DEBUG
        self._last_refusal = self._last_failure = exc
        self._refusal_summary = f"{s3_error_summary(exc)} (If-Match {etag} as read)"
        if not is_s3_conditional_conflict(exc):
            self._streak = self._streak + 1 if etag == self._streak_etag else 1
            self._streak_etag = etag
        logger.log(
            level,
            "Take-over of S3 history lock %s refused (will retry): %s",
            self._key,
            self._refusal_summary,
        )

    @property
    def last_refusal(self) -> ClientError | None:
        """The last refused take-over, which `refused_error` is raised from."""
        return self._last_refusal

    def refusals_exhausted(self, etag: str) -> bool:
        """Return True once `LOCK_TAKEOVER_REFUSALS` refusals hit *etag*, the ETag as read now.

        Judged on the read after the last refusal, so a refused write that committed is adopted
        first, and a peer's write in between never trips the limit.
        """
        return self._streak >= LOCK_TAKEOVER_REFUSALS and etag == self._streak_etag

    def refused_error(self) -> StorageException:
        """The error that ends an acquire whose take-over the endpoint keeps refusing.

        Raise it from `last_refusal`: a failed read may have come after the refusal that
        reached the limit.
        """
        return StorageException(
            f"S3 endpoint refused the take-over of breakable history lock {self._key} "
            f"{self._streak} times against an unchanged ETag: {self._refusal_summary}; it never "
            "matched IfMatch on PutObject against the ETag GetObject returned -- delete the lock "
            "once no writer is running"
        )

    def failure_summary(self) -> str:
        """Name the last failed read and the last refused take-over, for the timeout message."""
        summary = ""
        if self._last_read is not None:
            summary += f"; last lock read failed: {self._last_read}"
        if self._last_refusal is not None:
            summary += f"; last take-over refused: {self._refusal_summary}"
        return summary


class _LockState(NamedTuple):
    """One consistent read of the lock object: its version tag and its body.

    Args:
        etag: Version the body was read with; the take-over writes against it.
        body: Parsed lock body, or ``None`` when present but unparseable —
            which still counts as breakable.
    """

    etag: str
    body: dict[str, object] | None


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
            `LOCK_ACQUIRE_TIMEOUT_S`, chained from the most recent failed read or refused
            take-over when there was one.
        StorageException: If a write fails for a reason other than a lost race, a lock read
            is refused with a 403, or `LOCK_TAKEOVER_REFUSALS` take-overs of one unchanged lock
            are refused, chained from the last refusal.
    """
    lock = _LockObject(client, bucket, key, acl)
    owner = str(uuid.uuid4())
    deadline = time.monotonic() + LOCK_ACQUIRE_TIMEOUT_S
    acquire_log = _AcquireLog(key)
    while True:
        etag = _try_create(lock, owner)
        if etag is not None:
            break
        etag = _try_steal_breakable(lock, owner, acquire_log)
        if etag is not None:
            break
        if time.monotonic() >= deadline:
            message = (
                f"Timed out acquiring history lock {key} after {LOCK_ACQUIRE_TIMEOUT_S:.0f}s"
                f"{acquire_log.failure_summary()}"
            )
            raise StorageLockTimeoutException(message, key=key) from acquire_log.last_failure
        time.sleep(LOCK_RETRY_SLEEP_S)

    logger.debug("Acquired S3 history lock %s owner=%s", key, owner)
    try:
        yield
    finally:
        _release(lock, etag, owner)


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


def _conditional_write_lost(exc: ClientError) -> bool:
    """Return True if a conditional write lost the race for the lock.

    Covers a refused precondition, a concurrent-write conflict, and a vanished object: a
    conditional write against a missing key answers ``NoSuchKey`` on some endpoints and 412 on
    others. All mean a peer touched the lock, so retry from the top.
    """
    return is_s3_precondition_failed(exc) or is_s3_conditional_conflict(exc) or is_s3_not_found(exc)


def _bare_etag(etag: str) -> str | None:
    """Return *etag* without its surrounding double quotes, or ``None`` when it has none.

    An empty or ``"*"`` quoted ETag has no bare form: an empty ``If-Match`` that an endpoint
    ignores, or the wildcard ``If-Match: *``, would match any version and make the retry
    unconditional.
    """
    if len(etag) > 2 and etag[0] == etag[-1] == '"' and etag != '"*"':
        return etag[1:-1]
    return None


def _retry_bare_etag[T](call: Callable[[str], T], etag: str) -> T:
    """Run the conditional *call* against *etag*, retrying a 412 once with the bare ETag.

    Ceph RGW matches ``If-Match`` only against the bare ETag, while ``GetObject`` returns it
    quoted. Both forms name the same version, so the retry cannot match a peer's newer write.
    An endpoint that accepts only the quoted form may refuse the bare one with a 400; the first
    412 then stands, so a lost race stays a lost race.

    Raises:
        ClientError: Any non-412 failure at once; the first 412 when the retry is refused with a
            400; else the failure of the retry.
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
        if not is_s3_bad_request(exc):
            raise
        logger.debug("Unquoted If-Match %s refused: %s", bare, s3_error_summary(exc))
    raise refused


def _try_create(lock: _LockObject, owner: str) -> str | None:
    """Create the lock object if absent.

    Returns:
        The new ETag, or ``None`` when a lock object already exists or a concurrent conditional
        write conflicted; both mean "retry".

    Raises:
        StorageException: On any failure other than the refused write, including the
            connection errors botocore reports as ``BotoCoreError``.
    """
    with s3_errors("Failed to acquire history lock"):
        try:
            etag = lock.client.object_put_if_absent(
                lock.bucket, lock.key, _lock_body(owner), lock.acl
            )
        except ClientError as exc:
            if is_s3_precondition_failed(exc) or is_s3_conditional_conflict(exc):
                return None
            raise
    return _etag_or_drop(lock, etag)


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
        try:
            raw, etag = lock.client.object_get_with_etag(lock.bucket, lock.key)
        except ClientError as exc:
            if is_s3_not_found(exc):
                return None
            raise
    etag = _require_etag(lock, etag)
    try:
        data = json.loads(raw)
    # Not only JSONDecodeError: too-deep nesting and an int past the digit limit raise too.
    except (ValueError, RecursionError):
        return _LockState(etag, None)
    return _LockState(etag, data if isinstance(data, dict) else None)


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


def _try_take_over(lock: _LockObject, owner: str, etag: str) -> str:
    """Replace the lock body while it still matches *etag*.

    Returns:
        The new ETag.

    Raises:
        StorageException: On any failure, chained from it: a refused write the caller reads as a
            lost race, or another failure, including the connection errors botocore reports as
            ``BotoCoreError``.
    """
    body = _lock_body(owner)
    with s3_errors("Failed to take over history lock"):
        new_etag = _retry_bare_etag(
            lambda form: lock.client.object_put_if_match(
                lock.bucket, lock.key, body, lock.acl, form
            ),
            etag,
        )
    return _etag_or_drop(lock, new_etag)


def _try_steal_breakable(lock: _LockObject, owner: str, acquire_log: _AcquireLog) -> str | None:
    """Take the lock over if one consistent read shows it is breakable.

    A missing, corrupt, or past-TTL body is breakable. The take-over is a single conditional
    write against the ETag read alongside that body, so a peer that acquires in between refuses
    it instead of losing its own lock. A live body carrying *owner* is already held: a retried
    create or take-over whose first attempt committed answers 412 to its replay.

    Args:
        lock: The lock object.
        owner: Owner id of this acquire, unique per `s3_lock` call.
        acquire_log: Records this acquire's failed reads and refused take-overs.

    Returns:
        The ETag when the lock was taken over or found held by *owner*, otherwise ``None``.

    Raises:
        StorageException: If the read is refused with a 403: no retry within the acquire timeout
            can clear it, as for a refused write. Also if the take-over fails for a reason other
            than a lost race, or if a breakable lock still carries the ETag that
            `LOCK_TAKEOVER_REFUSALS` take-overs were refused against, chained from the last.
    """
    try:
        state = _read_state(lock)
    except StorageException as exc:
        # `s3_errors` chains the boto3 failure, so the cause carries the status.
        if is_s3_access_denied(exc.__cause__):
            raise
        acquire_log.read_failed(exc)
        return None
    if state is None:
        return None
    if state.body is not None and state.body.get("owner") == owner:
        # A retried write whose first attempt committed reads back as refused.
        logger.warning("Adopted own S3 history lock %s after a lost write response", lock.key)
        return state.etag
    if state.body is not None and not _body_is_breakable(state.body):
        return None
    if acquire_log.refusals_exhausted(state.etag):
        raise acquire_log.refused_error() from acquire_log.last_refusal
    try:
        etag = _try_take_over(lock, owner, state.etag)
    except StorageException as exc:
        cause = exc.__cause__
        if not (isinstance(cause, ClientError) and _conditional_write_lost(cause)):
            raise
        acquire_log.take_over_refused(state.etag, cause)
        return None
    logger.warning("Broke stale S3 history lock %s owner=%s", lock.key, owner)
    return etag


def _delete(lock: _LockObject, etag: str) -> bool:
    """Delete the lock object while it still matches *etag*.

    A precondition refused against the quoted ETag is retried with the bare one →
    `_retry_bare_etag`.

    Returns:
        True when our own version was deleted; False when the object is gone already or now
        holds another version, so a peer's lock is left alone.

    Raises:
        StorageException: On any other delete failure, including the connection errors botocore
            reports as ``BotoCoreError``. `_release` retries those.
    """
    with s3_errors("Failed to release history lock"):
        try:
            _retry_bare_etag(
                lambda form: lock.client.object_delete_if_match(lock.bucket, lock.key, form),
                etag,
            )
        except ClientError as exc:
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
                "Failed to release S3 history lock %s after %d attempts; writers on this root "
                "stay blocked until the lock expires -- or delete %s to recover sooner",
                lock.key,
                LOCK_RELEASE_ATTEMPTS,
                lock.key,
            )
