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
from functools import partial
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
    """Record the failed reads and refused take-overs that explain why one acquire still waits.

    The acquire retries every `LOCK_RETRY_SLEEP_S`, so each kind logs at WARNING once per acquire,
    then at DEBUG. A later read retires what it disproves: any successful read retires a failed
    read, and a read finding the lock absent or live retires a refused take-over, which then lost
    a race. The timeout names what is left, so a caller without logging still learns why the lock
    was never acquired.
    """

    def __init__(self, key: str) -> None:
        self._key = key
        self._read_failure: StorageException | None = None
        self._refusal: _Refusal | None = None
        self._last_failure: Exception | None = None
        self._read_warned = False
        self._refusal_warned = False

    @property
    def last_failure(self) -> Exception | None:
        """The more recent of the failed read and the refused take-over still on record."""
        return self._last_failure

    def read_failed(self, exc: StorageException) -> None:
        """Record a failed lock read."""
        level = logging.DEBUG if self._read_warned else logging.WARNING
        self._read_warned = True
        self._read_failure = self._last_failure = exc
        logger.log(level, "Cannot read S3 history lock %s (will retry): %s", self._key, exc)

    def read_succeeded(self, *, breakable: bool) -> None:
        """Record a successful lock read; *breakable* is False for an absent or live lock."""
        self._read_failure = None
        if not breakable:
            self._refusal = None
        self._last_failure = self._refusal.exc if self._refusal is not None else None

    def take_over_refused(self, etag: str, exc: ClientError) -> None:
        """Record that the take-over against *etag*, the ETag as read, was refused with *exc*."""
        level = logging.DEBUG if self._refusal_warned else logging.WARNING
        self._refusal_warned = True
        summary = f"{s3_error_summary(exc)} (If-Match {etag} as read)"
        self._refusal = _Refusal(exc, summary)
        self._last_failure = exc
        logger.log(
            level, "Take-over of S3 history lock %s refused (will retry): %s", self._key, summary
        )

    def timeout_error(self, seconds: float) -> StorageLockTimeoutException:
        """The acquire timeout naming the failures still on record; raise from `last_failure`."""
        parts = [f"Timed out acquiring history lock {self._key} after {seconds:.0f}s"]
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
            take-over that no later read retired, when there is one.
        StorageException: If a write fails for a reason other than a lost race, or a lock read
            is refused with a 403.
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
            raise acquire_log.timeout_error(LOCK_ACQUIRE_TIMEOUT_S) from acquire_log.last_failure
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
    s3s-based servers such as RustFS rejected an unquoted ``If-Match`` at header parsing with 400
    ``InvalidArgument`` (rustfs/rustfs#1458); the first 412 then stands, so a lost race stays a
    lost race.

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


def _try_take_over(
    lock: _LockObject, owner: str, etag: str, on_lost: Callable[[ClientError], None]
) -> str | None:
    """Replace the lock body while it still matches *etag*.

    Args:
        lock: The lock object.
        owner: Owner id of this acquire.
        etag: ETag the breakable body was read with.
        on_lost: Called with the refusal when the write lost the race → `_conditional_write_lost`.

    Returns:
        The new ETag, or ``None`` when the write lost the race.

    Raises:
        StorageException: On any other failure, including the connection errors botocore reports
            as ``BotoCoreError``.
    """
    body = _lock_body(owner)
    with s3_errors("Failed to take over history lock"):
        try:
            new_etag = _retry_bare_etag(
                lambda form: lock.client.object_put_if_match(
                    lock.bucket, lock.key, body, lock.acl, form
                ),
                etag,
            )
        except ClientError as exc:
            if _conditional_write_lost(exc):
                on_lost(exc)
                return None
            raise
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
            than a lost race.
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
        acquire_log.read_succeeded(breakable=False)
        return None
    if state.body is not None and state.body.get("owner") == owner:
        # A retried write whose first attempt committed reads back as refused.
        logger.warning("Adopted own S3 history lock %s after a lost write response", lock.key)
        return state.etag
    breakable = state.body is None or _body_is_breakable(state.body)
    acquire_log.read_succeeded(breakable=breakable)
    if not breakable:
        return None
    taken = _try_take_over(
        lock, owner, state.etag, partial(acquire_log.take_over_refused, state.etag)
    )
    if taken is not None:
        logger.warning("Broke stale S3 history lock %s owner=%s", lock.key, owner)
    return taken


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
