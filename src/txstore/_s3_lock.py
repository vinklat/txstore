"""S3 writer lock for the history: conditional writes on one lock object.

`s3_lock` creates the lock object with ``IfNoneMatch=*`` and renews it from a thread while it is
held (`HeldLock`). A body nobody renews, as a crashed holder's, is taken over after `LOCK_TTL` by
overwriting it under ``IfMatch``, so breaking and acquiring are one atomic step and a peer that
acquires first is never robbed. Release deletes under ``IfMatch``. A write that may have landed with
its response lost is read back and, when it did, held. The client retries a precondition refused
against the quoted ETag once with the bare one, which some endpoints require →
[STORAGE.md](STORAGE.md#s3-conditional-writes).
"""

from __future__ import annotations

import json
import logging
import threading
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
    is_s3_conditional_write_lost,
    is_s3_not_found,
    s3_errors,
)
from txstore.base import StorageException, StorageLockTimeoutException

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

# Shorter than the acquire timeout, so a waiter outlasts a body nobody renews.
LOCK_TTL = timedelta(seconds=240)
LOCK_RENEW_INTERVAL_S = 30.0
LOCK_RENEW_RETRY_S = 5.0
# The holder stops trusting its lock this long before a peer may take it over.
LOCK_LEASE_MARGIN_S = 30.0
# A waiter sees a body only after it was stamped, so one unchanged for a whole TTL has run out on
# its holder's side too, however far apart the clocks are. Anything shorter does not prove that:
# the holder trusts its lock through failed renewals.
LOCK_WATCH_S = LOCK_TTL.total_seconds()
# A stamp further ahead than this is corrupt. Not a multiple of the TTL: txstore up to 0.1.6
# stamps 12 h ahead and never renews, and its live lock must not read as corrupt.
LOCK_MAX_AHEAD = timedelta(hours=24)
LOCK_ACQUIRE_TIMEOUT_S = 300.0
LOCK_RETRY_SLEEP_S = 0.25
# An undeleted lock makes every peer wait until the TTL expires, so retry the delete.
LOCK_RELEASE_ATTEMPTS = 3
LOCK_RELEASE_SLEEP_S = 0.5
# Reads that settle whether a write with a lost response landed. Few, since the client already
# retries each one: a dead endpoint must fail the acquire, not hang it.
LOCK_ADOPT_ATTEMPTS = 3
LOCK_ADOPT_SLEEP_S = 0.5


class _LockObject(NamedTuple):
    """Where the lock object lives."""

    client: S3Client
    bucket: str
    key: str
    acl: ObjectCannedACL | None


class _Lease(NamedTuple):
    """One version of the lock this acquire wrote, and until when it holds.

    Args:
        etag: Version tag the renewal and the release write against.
        expires_at: The stamp in the body, by the wall clock.
        deadline: The same moment by ``time.monotonic``.
    """

    etag: str
    expires_at: datetime
    deadline: float

    @classmethod
    def until(cls, etag: str, expires_at: datetime) -> _Lease:
        """The lease on version *etag* whose body is stamped *expires_at*."""
        remaining = (expires_at - datetime.now(UTC)).total_seconds()
        return cls(etag, expires_at, time.monotonic() + remaining)

    def doubtful(self) -> bool:
        """True once a peer may soon hold the lock, or already does."""
        return self.remaining() <= LOCK_LEASE_MARGIN_S

    def remaining(self) -> float:
        """Seconds left by whichever clock leaves less.

        A stepped wall clock and a monotonic one that stops while the host sleeps each miss time
        the other counts.
        """
        wall = (self.expires_at - datetime.now(UTC)).total_seconds()
        return min(wall, self.deadline - time.monotonic())


class _Refusal(NamedTuple):
    """A refused take-over and its summary: status, code, and the ETag as read."""

    exc: ClientError
    summary: str


class _AcquireLog:
    """Record the failed reads and refused take-overs that explain why one acquire still waits.

    The acquire retries every `LOCK_RETRY_SLEEP_S`, so each kind logs at WARNING once per acquire,
    then at DEBUG. Which failures a later read retires, and what the timeout names →
    [STORAGE.md](STORAGE.md#locking).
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


class _LockWatch:
    """How long one acquire has seen the lock object unchanged, by its monotonic clock.

    Every renewal changes the ETag, so the lease on a version that stays for a whole TTL has run
    out, however far the waiter's clock is from the holder's.
    """

    def __init__(self) -> None:
        self._etag: str | None = None
        self._since = 0.0

    def unchanged(self, etag: str) -> bool:
        """Record that a read found version *etag*; True once it stayed for `LOCK_WATCH_S`."""
        now = time.monotonic()
        if etag != self._etag:
            self._etag, self._since = etag, now
        return now >= self._since + LOCK_WATCH_S


class HeldLock:
    """The held lock: a thread renews it until `release`, and `check` tells whether it still holds.

    A renewal is one ``IfMatch`` write against the held version, so it can never overwrite a
    peer's lock, and one that succeeds late, after the lease ran out, proves nobody took the lock
    in between. Rules → [STORAGE.md](STORAGE.md#locking).
    """

    def __init__(self, lock: _LockObject, owner: str, lease: _Lease) -> None:
        self._lock = lock
        self._owner = owner
        # Written by the renewal thread alone while it runs; each is one reference assignment.
        self._lease = lease
        self._lost = False
        self._warned = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="txstore-s3-lock", daemon=True)

    def start(self) -> None:
        """Start renewing."""
        self._thread.start()

    def check(self) -> None:
        """Refuse to go on once the lock is no longer surely held.

        Raises:
            StorageException: If a peer took the lock, it vanished, or its lease ran out before a
                renewal succeeded.
        """
        if self._lost:
            raise StorageException(
                f"Lost S3 history lock {self._lock.key}: it was taken or deleted"
            )
        if self._lease.doubtful():
            raise StorageException(
                f"Lost S3 history lock {self._lock.key}: its lease ran out without a renewal"
            )

    def release(self) -> None:
        """Stop renewing, wait for a renewal in flight, and delete the lock unless it was lost."""
        try:
            self._stop.set()
            if self._thread.ident is not None:
                self._thread.join()
        finally:
            if not self._lost:
                _release(self._lock, self._lease, self._owner)

    def _run(self) -> None:
        # A write whose response took long may have used up part of the lease already.
        age = LOCK_TTL.total_seconds() - self._lease.remaining()
        delay = max(0.0, LOCK_RENEW_INTERVAL_S - age)
        while not self._stop.wait(delay):
            delay = LOCK_RENEW_INTERVAL_S
            try:
                self._renew()
            except Exception as exc:
                self._renewal_failed(exc)
                delay = LOCK_RENEW_RETRY_S
            if self._lost:
                logger.warning("Lost S3 history lock %s: taken or deleted", self._lock.key)
                return

    def _renew(self) -> None:
        """Extend the lease once, adopting an earlier renewal that landed unseen.

        Raises:
            StorageException: If the renewal failed or was refused with the lock still ours; the
                next one may succeed.
        """
        refusal = ""
        # Twice: a refusal may only mean that the ETag is one renewal behind.
        for _ in range(2):
            with s3_errors("Failed to renew history lock"):
                try:
                    renewed = _put_body(self._lock, self._owner, if_match=self._lease.etag)
                except ClientError as exc:
                    if not is_s3_conditional_write_lost(exc, replacing=True):
                        raise
                    refusal = s3_error_summary(exc)
                else:
                    # Without an ETag the body just written is still our lock: keep it, and let
                    # the next renewal read it back.
                    _require_etag(self._lock, renewed.etag)
                    self._lease = renewed
                    self._warned = False
                    return
            state = _read_state(self._lock)
            own = _own_lease(state, self._owner) if state is not None else None
            if own is None:
                self._lost = True
                return
            if own.etag == self._lease.etag:
                break
            self._lease = own
        raise StorageException(f"renewal refused: {refusal}")

    def _renewal_failed(self, exc: Exception) -> None:
        """Log a failed renewal, as a warning once until one succeeds."""
        level = logging.DEBUG if self._warned else logging.WARNING
        self._warned = True
        logger.log(level, "Cannot renew S3 history lock %s (will retry): %s", self._lock.key, exc)


@contextmanager
def s3_lock(
    client: S3Client, bucket: str, key: str, acl: ObjectCannedACL | None
) -> Iterator[HeldLock]:
    """Hold the lock object *key*: conditional create, else take over a breakable lock.

    Args:
        client: S3 client of the storage.
        bucket: Bucket holding the lock object.
        key: Full key of the lock object.
        acl: Canned ACL every lock write carries; ``None`` sends no ACL header.

    Yields:
        The held lock, renewed until the block ends.

    Raises:
        StorageLockTimeoutException: If the lock is not acquired within
            `LOCK_ACQUIRE_TIMEOUT_S`, chained from the most recent failed read or refused
            take-over that no later read retired, when there is one.
        StorageException: If a write fails for a reason other than a lost race and is not found
            to have landed, or a lock read is refused with a 403.
    """
    lock = _LockObject(client, bucket, key, acl)
    owner = str(uuid.uuid4())
    # A stalled renewal or release gives up in time for another try. The acquire keeps the patient
    # client: its adoption reads count on the client's own retries.
    quick = lock._replace(client=client.quick())
    held = HeldLock(quick, owner, _acquire(lock, owner))
    logger.debug("Acquired S3 history lock %s owner=%s", key, owner)
    try:
        held.start()
        yield held
    finally:
        held.release()


def _acquire(lock: _LockObject, owner: str) -> _Lease:
    """Wait for the lock and return the lease on it; failures → `s3_lock`."""
    deadline = time.monotonic() + LOCK_ACQUIRE_TIMEOUT_S
    acquire_log = _AcquireLog(lock.key)
    watch = _LockWatch()
    while True:
        try:
            lease = _try_write(lock, owner)
            if lease is None:
                lease = _try_steal_breakable(lock, owner, acquire_log, watch)
        except StorageException as exc:
            # Only a write gets past this: the one read failure raised is a 403.
            if not _write_may_have_landed(exc.__cause__):
                raise
            lease = _adopt_landed_write(lock, owner, deadline)
            if lease is None:
                raise
        if lease is not None:
            return lease
        if time.monotonic() >= deadline:
            raise acquire_log.timeout_error(LOCK_ACQUIRE_TIMEOUT_S) from acquire_log.last_failure
        time.sleep(LOCK_RETRY_SLEEP_S)


def _lock_body(owner: str, expires_at: datetime) -> bytes:
    """Serialise a lock body claiming ownership until *expires_at*."""
    return json.dumps(
        {"owner": owner, "expires_at": expires_at.isoformat()},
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
    """Return the ETag of an acquiring write, deleting the object when none was reported.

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


def _put_body(lock: _LockObject, owner: str, *, if_match: str | None) -> _Lease:
    """Send one conditional write of a fresh body for *owner*; ``None`` creates the object.

    The lease is timed before the request, so neither a slow answer nor a clock stepped meanwhile
    extends it.

    Returns:
        The lease; its ETag is ``""`` when the endpoint omitted it.

    Raises:
        ClientError, BotoCoreError, OSError: What boto3 raised, for the caller to classify.
    """
    expires_at = datetime.now(UTC) + LOCK_TTL
    lease = _Lease.until("", expires_at)
    etag = lock.client.object_put_conditional(
        lock.bucket, lock.key, _lock_body(owner, expires_at), lock.acl, if_match=if_match
    )
    return lease._replace(etag=etag)


def _try_write(
    lock: _LockObject,
    owner: str,
    *,
    if_match: str | None = None,
    on_lost: Callable[[ClientError], None] | None = None,
) -> _Lease | None:
    """Write a lock body for *owner*: create the lock object, or replace it under *if_match*.

    Args:
        lock: The lock object.
        owner: Owner id of this acquire.
        if_match: ETag of the breakable body a take-over replaces; ``None`` creates the lock
            object only if it is absent.
        on_lost: Called with the refusal when the write lost the race
            → `is_s3_conditional_write_lost`.

    Returns:
        The new lease, or ``None`` when the write lost the race: a lock object already exists, it
        changed or vanished since it was read, or a concurrent conditional write conflicted. All
        mean "retry".

    Raises:
        StorageException: On any other failure, including the connection errors botocore reports
            as ``BotoCoreError``.
    """
    take_over = if_match is not None
    verb = "take over" if take_over else "acquire"
    with s3_errors(f"Failed to {verb} history lock"):
        try:
            lease = _put_body(lock, owner, if_match=if_match)
        except ClientError as exc:
            if is_s3_conditional_write_lost(exc, replacing=take_over):
                if on_lost is not None:
                    on_lost(exc)
                return None
            raise
    _etag_or_drop(lock, lease.etag)
    return lease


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


def _own_lease(state: _LockState, owner: str) -> _Lease | None:
    """Return the lease *state* gives *owner*, or ``None`` when the body is not one it wrote."""
    if state.body is None or state.body.get("owner") != owner:
        return None
    expires_at = _expires_at(state.body)
    return None if expires_at is None else _Lease.until(state.etag, expires_at)


def _adopt(lock: _LockObject, state: _LockState, owner: str) -> _Lease | None:
    """Return the lease on a body an earlier write of this acquire left, with a warning."""
    lease = _own_lease(state, owner)
    if lease is not None:
        logger.warning("Adopted own S3 history lock %s after a lost write response", lock.key)
    return lease


def _write_may_have_landed(cause: BaseException | None) -> bool:
    """Return True if a lock write that failed with *cause* may still have been stored.

    A transport failure or a 5xx says nothing about the write; a 4xx refuses it. ``None`` is a
    failure txstore raised itself, on a response without an ETag → `_etag_or_drop`.
    """
    if isinstance(cause, ClientError):
        _, http = s3_code_and_status(cause)
        return http is None or http >= 500
    return cause is not None


def _adopt_landed_write(lock: _LockObject, owner: str, deadline: float) -> _Lease | None:
    """Read the lock back after a write with a lost response; hold it if the write landed.

    Without this the body would block every peer until `LOCK_TTL`. A failed read is retried up to
    `LOCK_ADOPT_ATTEMPTS` reads in all, unless refused with a 403 or past *deadline*, a
    ``time.monotonic`` value.

    Returns:
        The lease when the lock carries *owner*, otherwise ``None``: the write did not land, or no
        read could tell.
    """
    for attempt in range(1, LOCK_ADOPT_ATTEMPTS + 1):
        try:
            state = _read_state(lock)
        except StorageException as exc:
            if (
                attempt < LOCK_ADOPT_ATTEMPTS
                and not is_s3_access_denied(exc.__cause__)
                and time.monotonic() < deadline
            ):
                time.sleep(LOCK_ADOPT_SLEEP_S)
                continue
            logger.warning(
                "Cannot tell whether a failed write left S3 history lock %s behind: %s; if it did, "
                "writers on this root stay blocked until the lock expires -- or, once no writer "
                "is running, delete %s to recover sooner",
                lock.key,
                exc,
                lock.key,
            )
            return None
        return _adopt(lock, state, owner) if state is not None else None
    return None  # pragma: no cover - the last attempt always returns


def _expires_at(data: dict[str, object]) -> datetime | None:
    """Return the ``expires_at`` of *data*; ``None`` if it is missing or unparseable."""
    expires_raw = data.get("expires_at")
    if not isinstance(expires_raw, str):
        return None
    try:
        expires_at = datetime.fromisoformat(expires_raw)
    except ValueError:
        return None
    return expires_at if expires_at.tzinfo is not None else expires_at.replace(tzinfo=UTC)


def _body_is_breakable(data: dict[str, object], *, unchanged: bool) -> bool:
    """Return True if *data* is corrupt (no, unparseable, or over-cap stamp) or expired.

    Expired takes both clocks: past ``expires_at`` by ours, and *unchanged* for `LOCK_WATCH_S`, so
    a waiter whose clock runs fast does not break a lock its holder renews.
    """
    expires_at = _expires_at(data)
    if expires_at is None:
        return True
    now = datetime.now(UTC)
    return expires_at - now > LOCK_MAX_AHEAD or (unchanged and now >= expires_at)


def _try_steal_breakable(
    lock: _LockObject, owner: str, acquire_log: _AcquireLog, watch: _LockWatch
) -> _Lease | None:
    """Take the lock over if one consistent read shows it is breakable.

    A corrupt body, or an expired one nobody renews, is breakable. The take-over is a single
    conditional write against the ETag read alongside that body, so a peer that acquires in between
    refuses it instead of losing its own lock. A body carrying *owner* is already held: a retried
    create or take-over whose first attempt committed answers 412 to its replay.

    Args:
        lock: The lock object.
        owner: Owner id of this acquire, unique per `s3_lock` call.
        acquire_log: Records this acquire's failed reads and refused take-overs.
        watch: Follows how long this acquire has seen the lock unchanged.

    Returns:
        The lease when the lock was taken over or found held by *owner*, otherwise ``None``.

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
    # A retried write whose first attempt committed reads back as refused.
    own = _adopt(lock, state, owner)
    if own is not None:
        return own
    unchanged = watch.unchanged(state.etag)
    breakable = state.body is None or _body_is_breakable(state.body, unchanged=unchanged)
    acquire_log.read_succeeded(breakable=breakable)
    if not breakable:
        return None
    taken = _try_write(
        lock,
        owner,
        if_match=state.etag,
        on_lost=partial(acquire_log.take_over_refused, state.etag),
    )
    if taken is not None:
        logger.warning("Broke stale S3 history lock %s owner=%s", lock.key, owner)
    return taken


def _delete(lock: _LockObject, etag: str) -> bool:
    """Delete the lock object while it still matches *etag*.

    The client retries a precondition refused against the quoted ETag with the bare one →
    `S3Client.object_delete_if_match`.

    Returns:
        True when that version was deleted; False when the object is gone already or the delete
        was refused, as for another version.

    Raises:
        StorageException: On any other delete failure, including the connection errors botocore
            reports as ``BotoCoreError``. `_release` retries those.
    """
    with s3_errors("Failed to release history lock"):
        try:
            lock.client.object_delete_if_match(lock.bucket, lock.key, etag)
        except ClientError as exc:
            if is_s3_not_found(exc):
                return False
            if is_s3_precondition_failed(exc):
                return False
            raise
    return True


def _delete_own(lock: _LockObject, lease: _Lease, owner: str, *, read_first: bool) -> None:
    """Delete the lock while its body is *owner*'s; leave any other alone, with a warning.

    A refused delete may only mean that a last renewal landed with its response lost, so the lock
    is read again and the version found deleted, if it is still ours.

    Args:
        lock: The lock object.
        lease: The last lease known.
        owner: Owner id of this acquire.
        read_first: Read the lock before the first delete too: a peer may hold it, and an endpoint
            that ignores ``IfMatch`` on a delete would drop the peer's.

    Raises:
        StorageException: If a read or delete fails.
    """
    etag = None if read_first else lease.etag
    refused: str | None = None
    # Ends: with renewal stopped, a version that stays ours stops changing.
    while True:
        if etag is None:
            state = _read_state(lock)
            if state is None:
                return
            own = _own_lease(state, owner)
            if own is None or own.etag == refused:
                logger.warning(
                    "Left S3 history lock %s in place: %s",
                    lock.key,
                    "a peer holds it" if own is None else "the endpoint refused its delete",
                )
                return
            etag = own.etag
        if _delete(lock, etag):
            logger.debug("Released S3 history lock %s owner=%s", lock.key, owner)
            return
        refused, etag = etag, None


def _release(lock: _LockObject, lease: _Lease, owner: str) -> None:
    """Release the lock, retrying a failed delete before giving up.

    A lock the holder fails to delete makes every peer wait until `LOCK_TTL` expires, so a
    transient delete error is retried rather than logged once. A retry reads the lock first, since
    the failed delete may have landed and let a peer in.
    """
    for attempt in range(1, LOCK_RELEASE_ATTEMPTS + 1):
        try:
            _delete_own(lock, lease, owner, read_first=attempt > 1 or lease.doubtful())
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
