"""Tests for txstore/_s3_lock.py: the conditional-write history lock on S3
(STORAGE.md#locking), against an in-process moto S3 server.
"""

from __future__ import annotations

import copy
import json
import logging
import math
import pickle
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, tzinfo
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import Mock, patch

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from helpers.backends import backend_unavailable
from helpers.s3 import (
    bare_if_match_only,
    client_error,
    expired_lock_body,
    quoted_if_match_only,
    s3_bucket,
    s3_storage,
)
from helpers.storage import LOCK_FILENAME, deadline, put_then_fail

from txstore import (
    StorageException,
    StorageLockTimeoutException,
    StorageS3,
    TransactionHistory,
    history_lock,
    maybe_transaction,
)
from txstore import _s3_lock as lock_mod
from txstore._s3_lock import (
    HeldLock,
    _AcquireLog,
    _body_is_breakable,
    _expires_at,
    _Lease,
    _LockObject,
    _LockWatch,
    _read_state,
    _release,
    _try_steal_breakable,
    _try_write,
)

_LOCK_WATCH_S = lock_mod.LOCK_WATCH_S  # `_no_watch` replaces it


@pytest.fixture(autouse=True)
def _no_watch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Take an expired lock over at the first read; the watch period has its own tests."""
    monkeypatch.setattr(lock_mod, "LOCK_WATCH_S", 0.0)


@pytest.fixture
def storage(moto_server: str) -> Iterator[StorageS3]:
    with s3_bucket(moto_server) as s:
        yield s


def _lock(storage: StorageS3) -> _LockObject:
    """The lock object of *storage*, as `StorageS3._obj_lock` names it."""
    return _LockObject(
        storage._s3_client,
        storage.bucket,
        storage._obj_full(LOCK_FILENAME),
        storage._reserved_acl(),
    )


def _written(storage: StorageS3, owner: str) -> str:
    """Create the lock for *owner* and return its ETag."""
    lease = _try_write(_lock(storage), owner=owner)
    assert lease is not None
    return lease.etag


def _lease(etag: str, seconds: float = 240) -> _Lease:
    """A lease on version *etag* with *seconds* left."""
    expires_at = datetime.now(UTC) + timedelta(seconds=seconds)
    return _Lease(etag, expires_at, lock_mod._lease_clock() + seconds)


def _no_lost_race(exc: ClientError) -> None:
    """`_try_write`'s *on_lost* for a write that must not lose a race."""
    pytest.fail(f"take-over unexpectedly lost the race: {exc}")


def test_lock_constants_match_the_contract() -> None:
    """Behaviour tests override these to run fast, so only this pins the STORAGE.md values."""
    assert lock_mod.LOCK_TTL == timedelta(seconds=240)
    assert lock_mod.LOCK_RENEW_INTERVAL_S == 30
    assert lock_mod.LOCK_RENEW_RETRY_S == 5
    assert lock_mod.LOCK_LEASE_MARGIN_S == 30
    assert _LOCK_WATCH_S == 240
    assert lock_mod.LOCK_MAX_AHEAD == timedelta(hours=24)
    assert lock_mod.LOCK_ACQUIRE_TIMEOUT_S == 300
    assert lock_mod.LOCK_RETRY_SLEEP_S == 0.25
    assert lock_mod.LOCK_RELEASE_ATTEMPTS == 3
    assert lock_mod.LOCK_RELEASE_SLEEP_S == 0.5
    assert lock_mod.LOCK_ADOPT_ATTEMPTS == 3
    assert lock_mod.LOCK_ADOPT_SLEEP_S == 0.5


def test_s3_history_lock_serialises_maybe_transaction(storage_public_verify: StorageS3) -> None:
    """Two sequential maybe_transaction commits both appear in S3 history."""
    with maybe_transaction(storage_public_verify):
        storage_public_verify.put("a.deb", b"a")
    with maybe_transaction(storage_public_verify):
        storage_public_verify.put("b.deb", b"b")

    records = TransactionHistory(storage_public_verify).load()
    assert len(records) == 2
    assert {m.id for m in records} == {1, 2}
    assert not storage_public_verify.exists(LOCK_FILENAME)


def test_s3_history_lock_released_on_failure(storage: StorageS3) -> None:

    with pytest.raises(RuntimeError, match="boom"):
        put_then_fail(storage)

    assert not storage.exists(LOCK_FILENAME)

    with maybe_transaction(storage):
        storage.put("y.deb", b"y")

    records = TransactionHistory(storage).load()
    assert len(records) == 1
    assert records[0].id == 1


def test_s3_history_lock_if_none_match_blocks_second_holder(storage: StorageS3) -> None:
    """While a lock is held, a second acquire attempt must not create a second lock."""
    with history_lock(storage):
        assert storage.exists(LOCK_FILENAME)
        assert _try_write(_lock(storage), owner="other") is None
    assert not storage.exists(LOCK_FILENAME)
    # A create that wins returns the version tag the holder releases against.
    assert _try_write(_lock(storage), owner="solo") is not None


def test_s3_history_lock_serialises_concurrent_writers(
    storage: StorageS3, moto_server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two real threads racing on the S3 IfNoneMatch lock must both commit distinctly.

    The peer S3 lock tests drive the private helpers synchronously; this one proves the
    conditional-put actually serialises genuine concurrent writers, as the FS backend is
    covered in `test_history.py`.
    """
    # No pytest-timeout plugin is installed and the default acquire timeout is 300s,
    # so cap it: a serialisation regression must fail fast instead of hanging the suite.
    monkeypatch.setattr(lock_mod, "LOCK_ACQUIRE_TIMEOUT_S", 20.0)

    errors: list[BaseException] = []
    started = threading.Barrier(2)

    def worker(name: str) -> None:
        try:
            # Instances are not thread-safe -> one per thread (STORAGE.md footmarks).
            local = s3_storage(moto_server, storage.bucket)
            started.wait(timeout=10)
            with maybe_transaction(local):
                # Hold the critical section so the peer genuinely contends on the lock.
                time.sleep(0.05)
                local.put(f"{name}.deb", name.encode())
        except BaseException as exc:  # collect for assertion
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=("a",)),
        threading.Thread(target=worker, args=("b",)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
        assert not t.is_alive()

    assert errors == []
    records = TransactionHistory(storage).load()
    assert len(records) == 2
    assert {m.id for m in records} == {1, 2}
    assert storage.exists("a.deb")
    assert storage.exists("b.deb")
    assert not storage.exists(LOCK_FILENAME)


def test_s3_lock_transient_read_does_not_count_as_expired(storage: StorageS3) -> None:
    """A non-404 read failure must not be treated as a breakable lock.

    The lock is read through the raw client (body and ETag must arrive together),
    so the patch has to target `get_object` — patching `storage.get` would
    intercept nothing and leave this test vacuous.
    """
    throttled = client_error("SlowDown", 503, "GetObject")
    with history_lock(storage):
        before = storage.get(LOCK_FILENAME)
        client = storage._s3_client._client
        with patch.object(client, "get_object", side_effect=throttled):
            with pytest.raises(StorageException, match="Failed to read history lock"):
                _read_state(_lock(storage))
            assert (
                _try_steal_breakable(
                    _lock(storage), "thief", _AcquireLog(LOCK_FILENAME), _LockWatch()
                )
                is None
            )
        # Byte-identical: the failed read must not have issued any take-over.
        assert storage.get(LOCK_FILENAME) == before
        assert json.loads(before)["owner"]


@pytest.mark.parametrize(
    "corrupt",
    [
        pytest.param(b"not-json", id="not-json"),
        pytest.param(b"[" * 100_000 + b"]" * 100_000, id="too-deep"),
        pytest.param(b'{"expires_at": ' + b"1" * 5000 + b"}", id="int-digit-limit"),
        # valid JSON that is not an object; `null` is left out, since it already reads as None
        pytest.param(b"[]", id="array"),
        pytest.param(b'"x"', id="string"),
        pytest.param(b"1", id="number"),
        pytest.param(b"{}", id="no-stamp"),
    ],
)
def test_s3_lock_corrupt_body_is_breakable(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, corrupt: bytes
) -> None:
    """A body without a readable stamp is broken at once, without the watch an expired one gets."""
    monkeypatch.setattr(lock_mod, "LOCK_ACQUIRE_TIMEOUT_S", 20.0)
    monkeypatch.setattr(lock_mod, "LOCK_WATCH_S", 60.0)
    storage._obj_put_reserved(LOCK_FILENAME, corrupt)
    with history_lock(storage):
        assert storage.exists(LOCK_FILENAME)
        body = json.loads(storage.get(LOCK_FILENAME))
        assert "owner" in body
        assert "expires_at" in body


def test_s3_lock_past_ttl_body_is_broken_by_new_holder(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A valid body whose `expires_at` has passed is taken over by a waiter.

    This is the TTL branch `TESTING.md` § Transaction history requires; the
    corrupt-body test never reaches the timestamp comparison.
    """
    monkeypatch.setattr(lock_mod, "LOCK_ACQUIRE_TIMEOUT_S", 20.0)
    storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())

    with history_lock(storage):
        body = json.loads(storage.get(LOCK_FILENAME))
        assert body["owner"] != "ghost"
        ttl = datetime.fromisoformat(str(body["expires_at"])) - datetime.now(UTC)
        assert timedelta(seconds=200) < ttl <= timedelta(seconds=240)
    assert not storage.exists(LOCK_FILENAME)


@pytest.mark.parametrize(
    "clone", [copy.copy, copy.deepcopy, lambda e: pickle.loads(pickle.dumps(e))]
)
def test_lock_timeout_exception_survives_copy_and_pickle(
    clone: Callable[[StorageLockTimeoutException], StorageLockTimeoutException],
) -> None:
    """A process pool pickles a worker's exception; the key must survive the round trip."""
    exc = StorageLockTimeoutException("Timed out", key="p/.transactions.lock")
    cloned = clone(exc)
    assert type(cloned) is StorageLockTimeoutException
    assert cloned.args == ("Timed out",)
    assert cloned.key == "p/.transactions.lock"


def test_s3_lock_live_body_is_never_broken(
    moto_server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lock still inside its TTL is waited for, then the acquire times out.

    A prefixed root, so the timeout's key tells the S3 object key from the root-relative name.
    """
    monkeypatch.setattr(lock_mod, "LOCK_ACQUIRE_TIMEOUT_S", 0.2)
    monkeypatch.setattr(lock_mod, "LOCK_RETRY_SLEEP_S", 0.01)
    live = json.dumps(
        {"owner": "live", "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()}
    ).encode("utf-8")

    with s3_bucket(moto_server, prefix="p") as storage:
        storage._obj_put_reserved(LOCK_FILENAME, live)

        with pytest.raises(
            StorageLockTimeoutException, match="Timed out acquiring history lock"
        ) as raised:
            with history_lock(storage):
                pass  # pragma: no cover - the acquire must never succeed

        assert raised.value.key == "p/" + LOCK_FILENAME
        # No lock read failed, so there is nothing to chain from.
        assert raised.value.__cause__ is None
        assert json.loads(storage.get(LOCK_FILENAME))["owner"] == "live"


@pytest.mark.parametrize("condition", ["IfNoneMatch", "IfMatch"])
def test_s3_lock_adopts_its_own_body_after_a_lost_write_response(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, condition: str
) -> None:
    """A committed create or take-over whose replay is refused is held, not waited on.

    botocore retries a write whose response was lost; the replay of a committed conditional
    write answers 412, and treating that as a peer's lock blocked every writer for the TTL.
    """
    monkeypatch.setattr(lock_mod, "LOCK_ACQUIRE_TIMEOUT_S", 2.0)
    monkeypatch.setattr(lock_mod, "LOCK_RETRY_SLEEP_S", 0.05)
    if condition == "IfMatch":
        storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())

    client = storage._s3_client._client
    real_put = client.put_object
    replayed = {"done": False}

    def commit_then_refuse_replay(**kwargs: Any) -> dict[str, object]:
        resp = real_put(**kwargs)  # passthrough of botocore kwargs
        if condition in kwargs and not replayed["done"]:
            replayed["done"] = True
            raise client_error("PreconditionFailed", 412, "PutObject")
        return dict(resp)

    with patch.object(client, "put_object", side_effect=commit_then_refuse_replay):
        with history_lock(storage):
            assert json.loads(storage.get(LOCK_FILENAME))["owner"] != "ghost"

    assert replayed["done"]
    assert not storage.exists(LOCK_FILENAME)


@pytest.mark.parametrize(
    "endpoint",
    [
        pytest.param(lambda real: real, id="both-forms"),
        pytest.param(bare_if_match_only, id="bare-etag-only"),
        pytest.param(quoted_if_match_only, id="quoted-etag-only"),
    ],
)
def test_s3_lock_takeover_is_atomic_against_peer_breaker(
    storage: StorageS3,
    monkeypatch: pytest.MonkeyPatch,
    endpoint: Callable[[Callable[..., Any]], Callable[..., Any]],
) -> None:
    """A peer that acquires between our read and our write keeps its lock.

    On an endpoint that refuses the quoted ETag, the bare-ETag retry still names our stale
    version, so it is refused too (#31). On one that rejects the bare form as malformed, the
    lost race still waits instead of aborting the acquire.

    Deterministic stand-in for two waiters breaking the same stale lock. The
    injected peer takes the lock over after we have read it, so our own
    take-over is left holding a stale ETag: it must be refused, not applied.
    Before the conditional take-over this path deleted the peer's live lock and
    granted us the section, leaving two holders.
    """
    storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())

    real_read = lock_mod._read_state
    reads = {"n": 0}

    def read_then_peer_takes_over(st: lock_mod._LockObject) -> object:
        state = real_read(st)
        reads["n"] += 1
        if state is not None and reads["n"] == 1:
            assert (
                lock_mod._try_write(st, "peer", if_match=state.etag, on_lost=_no_lost_race)
                is not None
            )
        return state  # deliberately stale ETag on the first read

    monkeypatch.setattr(lock_mod, "_read_state", read_then_peer_takes_over)
    # Time out right after the second read, whatever the runner's speed: that read finds the
    # peer's live lock and retires our refused take-over.
    _time_out_when(monkeypatch, lambda: reads["n"] >= 2)
    client = storage._s3_client._client

    with (
        patch.object(client, "put_object", side_effect=endpoint(client.put_object)),
        pytest.raises(
            StorageLockTimeoutException, match="Timed out acquiring history lock"
        ) as raised,
    ):
        with history_lock(storage):
            pass  # pragma: no cover - the peer holds the lock

    assert reads["n"] == 2
    assert json.loads(storage.get(LOCK_FILENAME))["owner"] == "peer"
    # The next read found the peer's live lock, so the refusal was a lost race, not the reason.
    assert "take-over refused" not in str(raised.value)
    assert raised.value.__cause__ is None


def test_s3_delete_lock_is_conditional(storage: StorageS3) -> None:
    """Release deletes only the version it read as the holder's own."""
    _require_conditional_delete(storage)
    etag = _written(storage, "me")

    # A peer replaces the body between the release's read and its delete.
    real_delete = storage._s3_client.object_delete_if_match
    sent: list[str] = []

    def replaced_first(bucket: str, key: str, if_match: str) -> None:
        sent.append(if_match)
        storage._obj_put_reserved(LOCK_FILENAME, b'{"owner":"peer"}')
        real_delete(bucket, key, if_match)

    with patch.object(storage._s3_client, "object_delete_if_match", side_effect=replaced_first):
        _release(_lock(storage), "me")
    assert sent == [etag]
    assert json.loads(storage.get(LOCK_FILENAME))["owner"] == "peer"

    # Clear it the way the lock code does; `storage.delete` refuses reserved
    # paths → tests/test_reserved.py.
    storage._s3_client._client.delete_object(
        Bucket=storage.bucket, Key=storage._apply_prefix(LOCK_FILENAME)
    )

    # End to end: a body swapped inside the section survives our release.
    with history_lock(storage):
        storage._obj_put_reserved(LOCK_FILENAME, b'{"owner":"peer2"}')
    assert storage.exists(LOCK_FILENAME)


def test_s3_lock_concurrent_breakers_of_expired_lock(
    storage: StorageS3, moto_server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two real threads breaking one stale lock must still serialise."""
    monkeypatch.setattr(lock_mod, "LOCK_ACQUIRE_TIMEOUT_S", 20.0)
    storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())

    errors: list[BaseException] = []
    started = threading.Barrier(2)

    def worker(name: str) -> None:
        try:
            # Instances are not thread-safe -> one per thread (STORAGE.md footmarks).
            local = s3_storage(moto_server, storage.bucket)
            started.wait(timeout=10)
            with maybe_transaction(local):
                time.sleep(0.05)
                local.put(f"{name}.deb", name.encode())
        except BaseException as exc:  # collect for assertion
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=("a",)),
        threading.Thread(target=worker, args=("b",)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
        assert not t.is_alive()

    assert errors == []
    records = TransactionHistory(storage).load()
    assert {m.id for m in records} == {1, 2}
    assert not storage.exists(LOCK_FILENAME)


def test_s3_lock_conditional_conflict_is_retried_not_fatal(storage: StorageS3) -> None:
    """A 409 ConditionalRequestConflict means "retry", so acquire must not raise.

    S3 answers a conditional write racing another conditional write on the same
    key with 409 instead of 412; treating it as a hard error aborted the whole
    insert/sync instead of looping.
    """
    conflict = client_error("ConditionalRequestConflict", 409, "PutObject")
    client = storage._s3_client._client
    with patch.object(client, "put_object", side_effect=conflict):
        assert _try_write(_lock(storage), owner="racer") is None
    assert not storage.exists(LOCK_FILENAME)


def test_s3_lock_create_treats_a_missing_key_as_a_failure(storage: StorageS3) -> None:
    """A 404 on the create is no lost race, as it is on a take-over: acquire fails at once.

    A create writes only to an absent key, so a not-found answer points at a wrong bucket or
    endpoint; retrying would wait out the acquire timeout → STORAGE.md#locking.
    """
    missing = client_error("NoSuchKey", 404, "PutObject")
    client = storage._s3_client._client
    with (
        patch.object(client, "put_object", side_effect=missing),
        pytest.raises(StorageException, match="Failed to acquire history lock"),
    ):
        _try_write(_lock(storage), owner="me")
    assert not storage.exists(LOCK_FILENAME)


def test_s3_lock_untaggable_create_does_not_orphan_the_lock(storage: StorageS3) -> None:
    """A write whose response carries no ETag must not leave a live lock behind."""
    real_put = storage._s3_client._client.put_object

    def put_without_etag(**kwargs: Any) -> dict[str, object]:
        real_put(**kwargs)  # passthrough of botocore kwargs
        return {}

    client = storage._s3_client._client
    with patch.object(client, "put_object", side_effect=put_without_etag):
        with pytest.raises(StorageException, match="carried no ETag"):
            _try_write(_lock(storage), owner="untaggable")

    # Without the cleanup the object would sit here for the whole TTL.
    assert not storage.exists(LOCK_FILENAME)


def test_s3_lock_untaggable_create_keeps_the_lock_a_peer_took_over(storage: StorageS3) -> None:
    """A holder paused past its TTL before the cleanup must not delete its successor's lock."""
    client = storage._s3_client._client
    real_put = client.put_object

    def put_without_etag_then_pause(**kwargs: Any) -> dict[str, object]:
        real_put(**kwargs)
        with patch.object(client, "put_object", real_put):
            storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body("peer"))
        return {}

    with (
        patch.object(client, "put_object", side_effect=put_without_etag_then_pause),
        pytest.raises(StorageException, match="carried no ETag"),
    ):
        _try_write(_lock(storage), owner="untaggable")
    assert json.loads(storage.get(LOCK_FILENAME))["owner"] == "peer"


@pytest.mark.parametrize(
    ("code", "status"), [("SlowDown", 503), ("ConditionalRequestConflict", 409)], ids=["503", "409"]
)
def test_s3_release_lock_retries_transient_delete_failure(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, code: str, status: int
) -> None:
    """A transient delete error must be retried, not swallowed after one try.

    An undeleted lock blocks every peer until `LOCK_TTL` expires, so the holder
    is the only party that can still fix it. A 409 is a concurrent write racing the
    delete, not a changed version: the lock is still ours, so it is retried too.
    """
    monkeypatch.setattr(lock_mod, "LOCK_RELEASE_SLEEP_S", 0.0)

    _written(storage, "me")

    client = storage._s3_client._client
    real_delete = client.delete_object
    attempts: list[int] = []

    def flaky_delete(**kwargs: Any) -> Any:
        attempts.append(1)
        if len(attempts) == 1:
            raise client_error(code, status)
        return real_delete(**kwargs)

    with patch.object(client, "delete_object", side_effect=flaky_delete):
        _release(_lock(storage), "me")

    assert len(attempts) == 2
    assert not storage.exists(LOCK_FILENAME)


@pytest.mark.parametrize(
    "error",
    [
        client_error("SlowDown", 503),
        client_error("AccessDenied", 403),
        EndpointConnectionError(endpoint_url="https://s3.invalid"),
    ],
    ids=["503", "403", "transport"],
)
def test_s3_release_lock_gives_up_after_all_attempts(
    storage: StorageS3,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    """Exhausted release attempts log the recovery hint instead of raising."""
    monkeypatch.setattr(lock_mod, "LOCK_RELEASE_SLEEP_S", 0.0)
    _written(storage, "me")
    client = storage._s3_client._client

    with (
        patch.object(client, "delete_object", side_effect=error) as delete,
        caplog.at_level(logging.ERROR),
    ):
        _release(_lock(storage), "me")

    assert delete.call_count == 3
    assert LOCK_FILENAME in caplog.text


def test_s3_lock_connection_error_is_mapped_to_storage_exception(storage: StorageS3) -> None:
    """A BotoCoreError on any lock write surfaces as StorageException.

    Connection failures are `BotoCoreError`, not `ClientError`; callers handle
    only `StorageException`, so an unwrapped one escaped every transactional
    write on S3 as a traceback.
    """
    client = storage._s3_client._client
    down = EndpointConnectionError(endpoint_url=storage.endpoint)

    with patch.object(client, "put_object", side_effect=down):
        with pytest.raises(StorageException, match="Failed to acquire history lock"):
            _try_write(_lock(storage), owner="me")
        with pytest.raises(StorageException, match="Failed to take over history lock"):
            _try_write(_lock(storage), owner="me", if_match='"deadbeef"', on_lost=_no_lost_race)


def _require_conditional_delete(storage: StorageS3) -> None:
    """Skip unless the server refuses ``DeleteObject`` with a stale ``If-Match``.

    The lock requires that endpoint feature (STORAGE.md#locking); older moto releases, such as
    some distributions package, accept the delete regardless.
    """
    client = storage._s3_client._client
    client.put_object(Bucket=storage.bucket, Key="probe", Body=b"x")
    try:
        client.delete_object(Bucket=storage.bucket, Key="probe", IfMatch='"0"')
    except ClientError:
        client.delete_object(Bucket=storage.bucket, Key="probe")
        return
    backend_unavailable("S3 server does not enforce If-Match on DeleteObject")


# --------------------------------------------------------------------------- #
# Expiry and error paths
# --------------------------------------------------------------------------- #


def _stamp(delta: timedelta, *, aware: bool) -> str:
    when = datetime.now(UTC) + delta
    return (when if aware else when.replace(tzinfo=None)).isoformat()


@pytest.mark.parametrize(
    ("body", "breakable"),
    [
        ({}, True),
        ({"expires_at": 123}, True),
        ({"expires_at": "yesterday"}, True),
        ({"expires_at": _stamp(timedelta(hours=-1), aware=False)}, True),
        ({"expires_at": _stamp(timedelta(hours=1), aware=False)}, False),
        ({"expires_at": _stamp(timedelta(hours=1), aware=True)}, False),
        ({"expires_at": _stamp(timedelta(hours=12), aware=True)}, False),
        ({"expires_at": _stamp(lock_mod.LOCK_MAX_AHEAD - timedelta(hours=1), aware=True)}, False),
        ({"expires_at": _stamp(lock_mod.LOCK_MAX_AHEAD + timedelta(hours=1), aware=True)}, True),
        ({"expires_at": "9999-12-31T23:59:59+00:00"}, True),
    ],
    ids=[
        "missing",
        "non-string",
        "unparseable",
        "naive-past",
        "naive-future",
        "aware-future",
        "txstore-0.1.6",
        "within-cap",
        "beyond-cap",
        "far-future",
    ],
)
def test_s3_lock_body_expiry_decides_breakability(body: dict[str, object], breakable: bool) -> None:
    """A corrupt or over-capped `expires_at` is breakable; a naive one is read as UTC.

    Only one that cannot be read is so before the watch period ends. See STORAGE.md#locking.
    """
    assert _body_is_breakable(body, unchanged=True) is breakable
    assert _body_is_breakable(body, unchanged=False) is (_expires_at(body) is None)


def test_s3_lock_stamp_cap_is_exclusive(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stamp exactly `LOCK_MAX_AHEAD` ahead is live; one microsecond more is corrupt."""
    now = datetime(2026, 1, 1, tzinfo=UTC)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            del tz
            return cls.fromisoformat(now.isoformat())

    monkeypatch.setattr(lock_mod, "datetime", _Frozen)
    at_cap = now + lock_mod.LOCK_MAX_AHEAD
    assert _body_is_breakable({"expires_at": at_cap.isoformat()}, unchanged=True) is False
    over_cap = at_cap + timedelta(microseconds=1)
    assert _body_is_breakable({"expires_at": over_cap.isoformat()}, unchanged=True) is True


def test_s3_lock_read_failure_warns_once_per_acquire(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An endpoint failing every read must not log one warning per 0.25 s retry."""
    monkeypatch.setattr(lock_mod, "LOCK_ACQUIRE_TIMEOUT_S", 0.2)
    monkeypatch.setattr(lock_mod, "LOCK_RETRY_SLEEP_S", 0.01)
    assert _try_write(_lock(storage), owner="peer") is not None
    client = storage._s3_client._client

    with (
        patch.object(client, "get_object", side_effect=client_error("SlowDown", 503)) as get,
        caplog.at_level(logging.WARNING, logger="txstore._s3_lock"),
        pytest.raises(StorageLockTimeoutException, match="Timed out acquiring") as raised,
    ):
        with history_lock(storage):
            pass

    assert get.call_count > 1
    assert sum("Cannot read S3 history lock" in r.getMessage() for r in caplog.records) == 1
    # Without logging configured, the timeout alone still names the read failure.
    assert "last lock read failed" in str(raised.value)
    assert "SlowDown" in str(raised.value)
    assert isinstance(raised.value.__cause__, StorageException)


def test_s3_lock_read_and_steal_of_an_absent_lock_return_none(storage: StorageS3) -> None:
    """Finding the lock absent also retires an earlier refused take-over: it lost a race."""
    acquire_log = _AcquireLog(LOCK_FILENAME)
    acquire_log.take_over_refused('"e"', client_error("PreconditionFailed", 412))
    assert _read_state(_lock(storage)) is None
    assert _try_steal_breakable(_lock(storage), "me", acquire_log, _LockWatch()) is None
    assert acquire_log.last_failure is None
    assert "take-over refused" not in str(acquire_log.timeout_error(1))


def test_s3_lock_read_without_an_etag_raises(storage: StorageS3) -> None:
    """Without a version tag the lock can neither be taken over nor released safely."""
    with (
        patch.object(storage._s3_client, "object_get_with_etag", return_value=(b"{}", "")),
        pytest.raises(StorageException, match="carried no ETag"),
    ):
        _read_state(_lock(storage))


def test_s3_lock_read_connection_error_is_mapped(storage: StorageS3) -> None:
    client = storage._s3_client._client
    down = EndpointConnectionError(endpoint_url=storage.endpoint)
    with (
        patch.object(client, "get_object", side_effect=down),
        pytest.raises(StorageException, match="Failed to read history lock"),
    ):
        _read_state(_lock(storage))


def test_s3_lock_refused_writes_other_than_a_lost_race_abort(storage: StorageS3) -> None:
    """403 is not "retry": create and take-over raise instead of waiting."""
    client = storage._s3_client._client
    denied = client_error("AccessDenied", 403)

    with patch.object(client, "put_object", side_effect=denied):
        with pytest.raises(StorageException, match="Failed to acquire history lock"):
            _try_write(_lock(storage), owner="me")
        with pytest.raises(StorageException, match="Failed to take over history lock"):
            _try_write(_lock(storage), owner="me", if_match='"deadbeef"', on_lost=_no_lost_race)


def test_s3_lock_refused_read_aborts_the_acquire(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 403 on the lock read cannot clear within the timeout, so it aborts like a refused write."""
    monkeypatch.setattr(lock_mod, "LOCK_ACQUIRE_TIMEOUT_S", 20.0)
    assert _try_write(_lock(storage), owner="peer") is not None
    client = storage._s3_client._client

    with (
        patch.object(client, "get_object", side_effect=client_error("AccessDenied", 403)) as get,
        pytest.raises(StorageException, match="Failed to read history lock") as raised,
    ):
        with history_lock(storage):
            pass

    assert get.call_count == 1
    assert not isinstance(raised.value, StorageLockTimeoutException)
    assert "Timed out" not in str(raised.value)


def test_s3_lock_untaggable_create_raises_even_when_the_drop_fails(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(lock_mod, "LOCK_RELEASE_SLEEP_S", 0.0)
    client = storage._s3_client._client
    quick = storage._s3_client.quick._client
    real_put = client.put_object

    def put_without_etag(**kwargs: Any) -> dict[str, object]:
        real_put(**kwargs)
        return {}

    with (
        patch.object(client, "put_object", side_effect=put_without_etag),
        patch.object(quick, "delete_object", side_effect=client_error("SlowDown", 503)) as delete,
        caplog.at_level(logging.ERROR, logger="txstore._s3_lock"),
        pytest.raises(StorageException, match="carried no ETag"),
    ):
        _try_write(_lock(storage), owner="untaggable")
    assert delete.call_count == lock_mod.LOCK_RELEASE_ATTEMPTS
    assert "Failed to release S3 history lock" in caplog.text


# --------------------------------------------------------------------------- #
# ETag forms and refused take-overs (#31)
# --------------------------------------------------------------------------- #


def _take_over_puts(put: Any) -> int:
    """Count the ``IfMatch`` puts a patched ``put_object`` received."""
    return sum("IfMatch" in c.kwargs for c in put.call_args_list)


def _refuse_if_match(real: Callable[..., Any], error: ClientError) -> Callable[..., Any]:
    """Wrap a boto3 put to raise *error* on every ``IfMatch`` write, as a broken endpoint does."""

    def call(**kwargs: Any) -> Any:
        if "IfMatch" in kwargs:
            raise error
        return real(**kwargs)

    return call


def test_s3_lock_takeover_and_release_fall_back_to_the_bare_etag(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An endpoint matching ``IfMatch`` only on the bare ETag still lets an expired lock go."""
    monkeypatch.setattr(lock_mod, "LOCK_ACQUIRE_TIMEOUT_S", 20.0)
    storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())
    client = storage._s3_client._client
    quick = storage._s3_client.quick._client
    with (
        patch.object(
            client, "put_object", side_effect=bare_if_match_only(client.put_object)
        ) as put,
        patch.object(
            quick, "delete_object", side_effect=bare_if_match_only(quick.delete_object)
        ) as delete,
    ):
        with history_lock(storage):
            assert json.loads(storage.get(LOCK_FILENAME))["owner"] != "ghost"
        # Release refused the quoted ETag too, and deleted our version with the bare one.
        assert not storage.exists(LOCK_FILENAME)

    for call in (put, delete):
        if_matches = [c.kwargs["IfMatch"] for c in call.call_args_list if "IfMatch" in c.kwargs]
        assert len(if_matches) == 2
        assert if_matches[0] == f'"{if_matches[1]}"'


def _release_after_a_quoted_412(
    storage: StorageS3, bare_error: ClientError
) -> tuple[str, list[str]]:
    """Release our own lock while ``DeleteObject`` refuses the quoted ETag with 412 and the bare one
    with *bare_error*, then lets any later delete through; return the ETag and the forms sent."""
    etag = _written(storage, "me")
    client = storage._s3_client._client
    real_delete = client.delete_object
    forms: list[str] = []

    def refuse_twice(**kwargs: Any) -> Any:
        forms.append(kwargs["IfMatch"])
        if len(forms) == 1:
            raise client_error("PreconditionFailed", 412)
        if len(forms) == 2:
            raise bare_error
        return real_delete(**kwargs)

    with patch.object(client, "delete_object", side_effect=refuse_twice):
        _release(_lock(storage), "me")
    return etag, forms


@pytest.mark.parametrize(
    ("code", "status"), [("InvalidArgument", 400), ("SlowDown", 503)], ids=["400", "503"]
)
def test_s3_lock_release_retries_a_delete_refused_in_both_etag_forms(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, code: str, status: int
) -> None:
    monkeypatch.setattr(lock_mod, "LOCK_RELEASE_SLEEP_S", 0.0)
    etag, forms = _release_after_a_quoted_412(storage, client_error(code, status))
    assert forms == [etag, etag.strip('"'), etag]
    assert not storage.exists(LOCK_FILENAME)


def test_s3_lock_takeover_denied_aborts_the_acquire(storage: StorageS3) -> None:
    """A 403 on the take-over is no lost race: the acquire raises at once."""
    storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())
    client = storage._s3_client._client
    denied = client_error("AccessDenied", 403)
    with (
        patch.object(
            client, "put_object", side_effect=_refuse_if_match(client.put_object, denied)
        ) as put,
        pytest.raises(StorageException, match="Failed to take over history lock") as raised,
    ):
        with history_lock(storage):
            pass  # pragma: no cover - the take-over is denied

    assert not isinstance(raised.value, StorageLockTimeoutException)
    assert raised.value.__cause__ is denied
    assert _take_over_puts(put) == 1


def test_s3_lock_takeover_of_a_vanished_lock_retries(storage: StorageS3) -> None:
    """A lock deleted between the read and the take-over answers 404: retry, then acquire."""
    storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())
    client = storage._s3_client._client
    real_put = client.put_object
    vanished = {"done": False}

    def vanish_once(**kwargs: Any) -> Any:
        if "IfMatch" in kwargs and not vanished["done"]:
            vanished["done"] = True
            raise client_error("NoSuchKey", 404)
        return real_put(**kwargs)

    with patch.object(client, "put_object", side_effect=vanish_once):
        with history_lock(storage):
            assert json.loads(storage.get(LOCK_FILENAME))["owner"] != "ghost"
    assert vanished["done"]


@pytest.mark.parametrize(
    ("code", "status"),
    [("PreconditionFailed", 412), ("ConditionalRequestConflict", 409), ("NoSuchKey", 404)],
)
def test_s3_lock_takeover_reports_a_lost_race(storage: StorageS3, code: str, status: int) -> None:
    """A take-over that lost the race hands its refusal to *on_lost* and returns ``None``."""
    etag = _written(storage, "peer")
    client = storage._s3_client._client
    lost = client_error(code, status)
    seen: list[ClientError] = []
    with patch.object(client, "put_object", side_effect=_refuse_if_match(client.put_object, lost)):
        assert _try_write(_lock(storage), "me", if_match=etag, on_lost=seen.append) is None
    assert seen == [lost]


_FAKE_CLOCK_READS = 1000
# Refused IfMatch puts a timeout test lets through before it passes the acquire deadline; a 412
# costs two per pass (quoted, then bare), a 409 one.
_REFUSED_PUTS = 10


def _time_out_when(monkeypatch: pytest.MonkeyPatch, done: Callable[[], bool]) -> None:
    """Pass the acquire deadline as soon as *done* holds, whatever the runner's speed.

    It swaps the lock module's own ``time`` binding, not the global module: moto serves from
    threads of this process, and a patched ``time.monotonic`` would stop their clock too.

    The clock fails the test after `_FAKE_CLOCK_READS` reads, so a *done* that never holds
    cannot spin the acquire forever.
    """
    reads = {"n": 0}

    def monotonic() -> float:
        reads["n"] += 1
        if reads["n"] > _FAKE_CLOCK_READS:
            raise AssertionError(f"acquire still running after {_FAKE_CLOCK_READS} clock reads")
        return math.inf if done() else 0.0

    monkeypatch.setattr(
        lock_mod, "time", SimpleNamespace(monotonic=monotonic, sleep=lambda _s: None)
    )


def test_s3_lock_refused_takeovers_wait_for_the_timeout(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Take-overs refused on every pass leave the acquire to its timeout, which names them.

    The refusal is logged as a warning once per acquire, then at debug.
    """
    storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())
    client = storage._s3_client._client
    real_put = client.put_object
    refused: list[ClientError] = []
    if_matches: list[str] = []

    def refuse(**kwargs: Any) -> Any:
        if "IfMatch" not in kwargs:
            return real_put(**kwargs)
        if_matches.append(kwargs["IfMatch"])
        refused.append(client_error("PreconditionFailed", 412))
        raise refused[-1]

    _time_out_when(monkeypatch, lambda: len(refused) >= _REFUSED_PUTS)
    with (
        patch.object(client, "put_object", side_effect=refuse),
        caplog.at_level(logging.DEBUG, logger="txstore._s3_lock"),
        pytest.raises(StorageLockTimeoutException) as raised,
    ):
        with history_lock(storage):
            pass  # pragma: no cover - every take-over is refused

    assert len(refused) >= _REFUSED_PUTS
    # The timeout names the ETag as read, the quoted form, not the bare retry.
    assert f"last take-over refused: 412 PreconditionFailed (If-Match {if_matches[0]} as read)" in (
        str(raised.value)
    )
    assert raised.value.__cause__ is refused[-1]
    levels = [r.levelno for r in caplog.records if "Take-over of S3 history lock" in r.getMessage()]
    assert levels.count(logging.WARNING) == 1
    assert logging.DEBUG in levels


def test_s3_lock_conflicts_on_an_unchanged_etag_wait_for_the_timeout(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 409 is not retried with the bare ETag, and the timeout names it."""
    storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())
    client = storage._s3_client._client
    conflict = client_error("ConditionalRequestConflict", 409)
    with patch.object(
        client, "put_object", side_effect=_refuse_if_match(client.put_object, conflict)
    ) as put:
        _time_out_when(monkeypatch, lambda: _take_over_puts(put) >= _REFUSED_PUTS)
        with pytest.raises(StorageLockTimeoutException) as raised, history_lock(storage):
            pass  # pragma: no cover - every take-over conflicts

    # One put per pass: a 409 is not retried with the bare ETag.
    assert _take_over_puts(put) == _REFUSED_PUTS
    assert "last take-over refused: 409 ConditionalRequestConflict" in str(raised.value)
    assert raised.value.__cause__ is conflict


def _fail_read(client: Any, failing: int) -> tuple[Callable[..., Any], dict[str, int]]:
    """Wrap ``get_object`` to fail the *failing*-th lock read with a 503; also return the count."""
    real_get = client.get_object
    reads = {"n": 0}

    def get(**kwargs: Any) -> Any:
        reads["n"] += 1
        if reads["n"] == failing:
            raise client_error("SlowDown", 503)
        return real_get(**kwargs)

    return get, reads


def test_s3_lock_timeout_names_both_failures_and_chains_from_the_later(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A take-over refused, then a failed read: the timeout names both and chains from the read."""
    storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())
    client = storage._s3_client._client
    refused = client_error("PreconditionFailed", 412)
    get, reads = _fail_read(client, failing=2)
    _time_out_when(monkeypatch, lambda: reads["n"] >= 2)
    with (
        patch.object(client, "get_object", side_effect=get),
        patch.object(
            client, "put_object", side_effect=_refuse_if_match(client.put_object, refused)
        ),
        pytest.raises(StorageLockTimeoutException) as raised,
    ):
        with history_lock(storage):
            pass  # pragma: no cover - every take-over is refused

    assert "last lock read failed" in str(raised.value)
    assert "last take-over refused: 412 PreconditionFailed" in str(raised.value)
    assert isinstance(raised.value.__cause__, StorageException)
    assert "SlowDown" in str(raised.value.__cause__)


def test_s3_lock_timeout_drops_a_read_failure_a_later_read_retired(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed read followed by a successful one no longer explains the wait."""
    storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())
    client = storage._s3_client._client
    refused = client_error("PreconditionFailed", 412)
    get, reads = _fail_read(client, failing=1)
    _time_out_when(monkeypatch, lambda: reads["n"] >= 2)
    with (
        patch.object(client, "get_object", side_effect=get),
        patch.object(
            client, "put_object", side_effect=_refuse_if_match(client.put_object, refused)
        ),
        pytest.raises(StorageLockTimeoutException) as raised,
    ):
        with history_lock(storage):
            pass  # pragma: no cover - every take-over is refused

    assert "last lock read failed" not in str(raised.value)
    assert "last take-over refused: 412 PreconditionFailed" in str(raised.value)
    assert raised.value.__cause__ is refused


def test_s3_lock_acquire_log_warns_once_per_kind(caplog: pytest.LogCaptureFixture) -> None:
    acquire_log = _AcquireLog("k")
    read_error = StorageException("Failed to read history lock: SlowDown")
    with caplog.at_level(logging.DEBUG, logger="txstore._s3_lock"):
        for _ in range(3):
            acquire_log.read_failed(read_error)
            acquire_log.take_over_refused('"e1"', client_error("PreconditionFailed", 412))
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert any("Cannot read" in m for m in warnings)
    assert any("Take-over" in m and '(If-Match "e1" as read)' in m for m in warnings)
    assert sum(r.levelno == logging.DEBUG for r in caplog.records) == 4


# --------------------------------------------------------------------------- #
# Lock writes with a lost response
# --------------------------------------------------------------------------- #

_LOST_RESPONSES = [
    pytest.param(EndpointConnectionError(endpoint_url="https://s3.invalid"), id="transport"),
    pytest.param(client_error("InternalError", 500, "PutObject"), id="5xx"),
]


def _land_then_fail(real: Callable[..., Any], condition: str, error: Exception) -> Any:
    """Wrap ``put_object`` to commit the first *condition* write, then raise *error*."""
    landed = {"done": False}

    def call(**kwargs: Any) -> Any:
        resp = real(**kwargs)
        if condition in kwargs and not landed["done"]:
            landed["done"] = True
            raise error
        return resp

    return call


@pytest.mark.parametrize("condition", ["IfNoneMatch", "IfMatch"])
@pytest.mark.parametrize("error", _LOST_RESPONSES)
def test_s3_lock_adopts_a_landed_write_whose_every_response_was_lost(
    storage: StorageS3, caplog: pytest.LogCaptureFixture, condition: str, error: Exception
) -> None:
    """A write that landed but failed in transport or with a 5xx is held, not left to its TTL."""
    if condition == "IfMatch":
        storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())
    client = storage._s3_client._client
    put = _land_then_fail(client.put_object, condition, error)
    with (
        patch.object(client, "put_object", side_effect=put),
        caplog.at_level(logging.WARNING, logger="txstore._s3_lock"),
        history_lock(storage),
    ):
        assert json.loads(storage.get(LOCK_FILENAME))["owner"] != "ghost"
    assert "Adopted own S3 history lock" in caplog.text
    assert not storage.exists(LOCK_FILENAME)


def test_s3_lock_adopts_a_takeover_whose_bare_etag_retry_failed(storage: StorageS3) -> None:
    """The quoted write landed, its replay answered 412, and the bare retry failed in transport."""
    storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())
    client = storage._s3_client._client
    real_put = client.put_object
    forms: list[str] = []

    def put(**kwargs: Any) -> Any:
        if "IfMatch" not in kwargs:
            return real_put(**kwargs)
        forms.append(kwargs["IfMatch"])
        if len(forms) > 1:
            raise EndpointConnectionError(endpoint_url=storage.endpoint)
        real_put(**kwargs)
        raise client_error("PreconditionFailed", 412, "PutObject")

    with patch.object(client, "put_object", side_effect=put), history_lock(storage):
        assert json.loads(storage.get(LOCK_FILENAME))["owner"] != "ghost"
    assert len(forms) == 2
    assert not storage.exists(LOCK_FILENAME)


def test_s3_lock_adoption_read_is_retried(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lock_mod, "LOCK_ADOPT_SLEEP_S", 0.0)
    client = storage._s3_client._client
    down = EndpointConnectionError(endpoint_url=storage.endpoint)
    get, reads = _fail_read(client, failing=1)
    with (
        patch.object(
            client,
            "put_object",
            side_effect=_land_then_fail(client.put_object, "IfNoneMatch", down),
        ),
        patch.object(client, "get_object", side_effect=get),
        history_lock(storage),
    ):
        assert reads["n"] == 2
    assert not storage.exists(LOCK_FILENAME)


@pytest.mark.parametrize("peer", [False, True], ids=["absent", "peer"])
def test_s3_lock_write_that_did_not_land_raises_its_own_error(
    storage: StorageS3, caplog: pytest.LogCaptureFixture, peer: bool
) -> None:
    """One read that finds no body of ours settles it; a peer's lock is left alone."""
    if peer:
        assert _try_write(_lock(storage), owner="peer") is not None
    client = storage._s3_client._client
    down = EndpointConnectionError(endpoint_url=storage.endpoint)
    with (
        patch.object(client, "put_object", side_effect=down),
        patch.object(client, "get_object", side_effect=client.get_object) as get,
        caplog.at_level(logging.WARNING, logger="txstore._s3_lock"),
        pytest.raises(StorageException, match="Failed to acquire history lock") as raised,
        history_lock(storage),
    ):
        pass  # pragma: no cover - the create fails

    assert raised.value.__cause__ is down
    assert get.call_count == 1
    assert not [r for r in caplog.records if r.name == "txstore._s3_lock"]
    assert storage.exists(LOCK_FILENAME) is peer
    if peer:
        assert json.loads(storage.get(LOCK_FILENAME))["owner"] == "peer"


@pytest.mark.parametrize(
    ("code", "status", "sleep", "timeout", "reads"),
    [
        pytest.param("SlowDown", 503, 0.0, 300.0, 3, id="every-read-fails"),
        pytest.param("AccessDenied", 403, 0.0, 300.0, 1, id="read-refused"),
        pytest.param("SlowDown", 503, 0.0, 0.0, 1, id="past-deadline"),
        pytest.param("SlowDown", 503, 1.0, 1.0, 1, id="sleep-would-pass-the-deadline"),
    ],
)
def test_s3_lock_unread_landed_write_raises_the_write_error(
    storage: StorageS3,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    code: str,
    status: int,
    sleep: float,
    timeout: float,
    reads: int,
) -> None:
    """Failed adoption reads are bounded; the write error surfaces and a warning names the key."""
    monkeypatch.setattr(lock_mod, "LOCK_ADOPT_SLEEP_S", sleep)
    monkeypatch.setattr(lock_mod, "LOCK_ACQUIRE_TIMEOUT_S", timeout)
    read_error = client_error(code, status, "GetObject")
    client = storage._s3_client._client
    down = EndpointConnectionError(endpoint_url=storage.endpoint)
    put = _land_then_fail(client.put_object, "IfNoneMatch", down)
    with (
        patch.object(client, "put_object", side_effect=put),
        patch.object(client, "get_object", side_effect=read_error) as get,
        caplog.at_level(logging.WARNING, logger="txstore._s3_lock"),
        pytest.raises(StorageException, match="Failed to acquire history lock") as raised,
        history_lock(storage),
    ):
        pass  # pragma: no cover - the landed write cannot be read back

    assert raised.value.__cause__ is down
    assert get.call_count == reads
    (warning,) = [r.getMessage() for r in caplog.records if r.name == "txstore._s3_lock"]
    assert f"delete {LOCK_FILENAME}" in warning


def test_s3_lock_refused_write_is_not_read_back(storage: StorageS3) -> None:
    """A 4xx is a definite refusal: nothing landed, so the acquire raises without a read."""
    client = storage._s3_client._client
    with (
        patch.object(client, "put_object", side_effect=client_error("AccessDenied", 403)),
        patch.object(client, "get_object", side_effect=client.get_object) as get,
        pytest.raises(StorageException, match="Failed to acquire history lock"),
        history_lock(storage),
    ):
        pass  # pragma: no cover - the create is refused
    assert get.call_count == 0


# --------------------------------------------------------------------------- #
# Renewal and takeover of an unrenewed lock
# --------------------------------------------------------------------------- #


def _short_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink every lock period, keeping their order: interval < margin < TTL = watch < timeout."""
    monkeypatch.setattr(lock_mod, "LOCK_TTL", timedelta(seconds=2))
    monkeypatch.setattr(lock_mod, "LOCK_RENEW_INTERVAL_S", 0.1)
    monkeypatch.setattr(lock_mod, "LOCK_RENEW_RETRY_S", 0.05)
    monkeypatch.setattr(lock_mod, "LOCK_LEASE_MARGIN_S", 0.2)
    monkeypatch.setattr(lock_mod, "LOCK_WATCH_S", 2.0)
    monkeypatch.setattr(lock_mod, "LOCK_RETRY_SLEEP_S", 0.02)
    monkeypatch.setattr(lock_mod, "LOCK_ADOPT_SLEEP_S", 0.0)
    monkeypatch.setattr(lock_mod, "LOCK_ACQUIRE_TIMEOUT_S", 20.0)


def test_s3_lock_section_longer_than_the_ttl_keeps_its_lock(
    storage: StorageS3, moto_server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A waiting peer gets in only once the holder releases, however long the section runs."""
    _short_lease(monkeypatch)
    order: list[str] = []

    def peer() -> None:
        with history_lock(s3_storage(moto_server, storage.bucket)):
            order.append("peer")

    thread = threading.Thread(target=peer)
    with history_lock(storage):
        thread.start()
        time.sleep(2.5)  # past the TTL and the watch, which run side by side
        order.append("holder")
    thread.join(timeout=15)
    assert not thread.is_alive()
    assert order == ["holder", "peer"]
    assert not storage.exists(LOCK_FILENAME)


def test_lock_ttl_ends_within_the_acquire_timeout() -> None:
    """A body nobody renews, however it was left, must not outlast a waiter."""
    assert lock_mod.LOCK_TTL.total_seconds() < lock_mod.LOCK_ACQUIRE_TIMEOUT_S
    assert _LOCK_WATCH_S < lock_mod.LOCK_ACQUIRE_TIMEOUT_S


def test_s3_lock_whose_renewals_fail_is_not_taken_while_its_holder_trusts_it(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A waiter an hour fast reads every stamp as past; the watch alone must outlast the lease."""
    _short_lease(monkeypatch)
    held = _held(storage)  # its renewal thread never starts, as if every renewal failed

    class _Fast(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return cls.fromisoformat((datetime.now(tz) + timedelta(hours=1)).isoformat())

    trusted_until = held._lease.deadline - lock_mod.LOCK_LEASE_MARGIN_S
    lock, log, watch = _lock(storage), _AcquireLog(LOCK_FILENAME), _LockWatch()
    monkeypatch.setattr(lock_mod, "datetime", _Fast)
    while _try_steal_breakable(lock, "peer", log, watch) is None:
        assert lock_mod._lease_clock() < trusted_until + 10
        time.sleep(0.02)
    assert lock_mod._lease_clock() > trusted_until


@pytest.mark.parametrize("left_by", ["unread", "late", "refused-resend"])
def test_s3_lock_body_a_failed_acquire_left_ends_within_one_acquire(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, left_by: str
) -> None:
    """A body its writer could not settle is taken over by the next acquire, not after hours.

    Its read-back failed too, the write landed after the read-back, or a resend answered 403.
    """
    _short_lease(monkeypatch)
    monkeypatch.setattr(lock_mod, "LOCK_TTL", timedelta(seconds=0.6))
    monkeypatch.setattr(lock_mod, "LOCK_WATCH_S", 0.6)
    client = storage._s3_client._client
    real_put, real_get = client.put_object, client.get_object
    down = EndpointConnectionError(endpoint_url=storage.endpoint)
    sent: list[dict[str, Any]] = []

    def put(**kwargs: Any) -> Any:
        sent.append(kwargs)
        if left_by != "late":
            real_put(**kwargs)
        raise client_error("AccessDenied", 403) if left_by == "refused-resend" else down

    def get(**kwargs: Any) -> Any:
        if left_by == "unread":
            raise down
        return real_get(**kwargs)

    with (
        patch.object(client, "put_object", side_effect=put),
        patch.object(client, "get_object", side_effect=get),
        pytest.raises(StorageException, match="Failed to acquire history lock"),
        history_lock(storage),
    ):
        pass  # pragma: no cover - the acquire fails
    if left_by == "late":
        real_put(**sent[0])
    left = json.loads(storage.get(LOCK_FILENAME))["owner"]

    with history_lock(storage):
        assert json.loads(storage.get(LOCK_FILENAME))["owner"] != left
    assert not storage.exists(LOCK_FILENAME)


@pytest.mark.parametrize("renewed", [True, False])
@pytest.mark.parametrize(
    "ahead", [timedelta(seconds=-1), timedelta(hours=25)], ids=["expired", "over-cap"]
)
def test_s3_lock_out_of_date_by_our_clock_is_broken_only_when_not_renewed(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, renewed: bool, ahead: timedelta
) -> None:
    """A waiter whose clock is wrong may read a live stamp so; a changing ETag still stops it."""

    def body() -> bytes:
        stamp = _stamp(ahead, aware=True)
        return json.dumps({"owner": "ghost", "expires_at": stamp}).encode("utf-8")

    monkeypatch.setattr(lock_mod, "LOCK_WATCH_S", 0.3)
    monkeypatch.setattr(lock_mod, "LOCK_RETRY_SLEEP_S", 0.02)
    monkeypatch.setattr(lock_mod, "LOCK_ACQUIRE_TIMEOUT_S", 1.0 if renewed else 20.0)
    storage._obj_put_reserved(LOCK_FILENAME, body())
    client = storage._s3_client._client
    real_get = client.get_object

    def get(**kwargs: Any) -> Any:
        if renewed:
            storage._obj_put_reserved(LOCK_FILENAME, body())
        return real_get(**kwargs)

    started = time.monotonic()
    with patch.object(client, "get_object", side_effect=get):
        if renewed:
            with pytest.raises(StorageLockTimeoutException), history_lock(storage):
                pass  # pragma: no cover - the holder keeps renewing
        else:
            with history_lock(storage):
                assert time.monotonic() - started >= 0.3
    if renewed:
        assert json.loads(storage.get(LOCK_FILENAME))["owner"] == "ghost"


def _held(storage: StorageS3) -> HeldLock:
    """A lock held as ``me``, its renewal thread not started."""
    lease = _try_write(_lock(storage), owner="me")
    assert lease is not None
    return HeldLock(_lock(storage), "me", lease)


@contextmanager
def _renewing(held: HeldLock) -> Iterator[None]:
    """Run *held*'s renewal thread, and end it even when an assertion fails."""
    held.start()
    try:
        yield
    finally:
        held.release()


def test_s3_lock_renewal_outlives_an_outage_and_warns_once(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(lock_mod, "LOCK_RENEW_INTERVAL_S", 0.01)
    monkeypatch.setattr(lock_mod, "LOCK_RENEW_RETRY_S", 0.01)
    held = _held(storage)
    before = held._lease
    client = storage._s3_client._client
    real_put = client.put_object
    puts: list[int] = []
    recovered = threading.Event()

    def put(**kwargs: Any) -> Any:
        puts.append(1)
        if len(puts) <= 3:
            raise client_error("SlowDown", 503)
        if len(puts) > 4:  # the fourth renewal is on record by now
            recovered.set()
        return real_put(**kwargs)

    with (
        patch.object(client, "put_object", side_effect=put),
        caplog.at_level(logging.WARNING, logger="txstore._s3_lock"),
    ):
        with _renewing(held):
            assert recovered.wait(10)
            held.check()
    assert held._lease.etag != before.etag
    assert held._lease.expires_at > before.expires_at
    assert not held._thread.is_alive()
    assert sum("Cannot renew" in r.getMessage() for r in caplog.records) == 1
    assert not storage.exists(LOCK_FILENAME)


def test_s3_lock_renewals_under_a_stopped_clock_change_the_etag(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A waiter takes an expired lock over once its ETag stays, so every renewal must change it."""
    now = datetime.now(UTC)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            del tz
            return cls.fromisoformat(now.isoformat())

    monkeypatch.setattr(lock_mod, "datetime", _Frozen)
    held = _held(storage)
    etags = [held._lease.etag]
    for _ in range(2):
        held._renew()
        etags.append(held._lease.etag)
    assert len(set(etags)) == 3


def test_s3_lock_lease_is_not_extended_by_a_clock_stepped_back_after_its_stamp(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    class _Stepped(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            calls.append(1)
            back = timedelta(hours=1 if len(calls) > 1 else 0)
            return cls.fromisoformat((datetime.now(tz) - back).isoformat())

    monkeypatch.setattr(lock_mod, "datetime", _Stepped)
    lease = _held(storage)._lease
    assert lease.remaining() <= lock_mod.LOCK_TTL.total_seconds()


def test_s3_lock_with_a_used_up_lease_is_renewed_at_once(storage: StorageS3) -> None:
    """A write answered late leaves little of its lease; the first renewal does not wait."""
    held = _held(storage)
    held._lease = _lease(held._lease.etag, 1)
    client = storage._s3_client._client
    renewing = threading.Event()
    real_put = client.put_object

    def put(**kwargs: Any) -> Any:
        renewing.set()
        return real_put(**kwargs)

    with patch.object(client, "put_object", side_effect=put):
        with _renewing(held):
            assert renewing.wait(10)
    held.check()


def test_s3_lock_warns_again_about_a_second_outage(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(lock_mod, "LOCK_RENEW_INTERVAL_S", 0.01)
    monkeypatch.setattr(lock_mod, "LOCK_RENEW_RETRY_S", 0.01)
    held = _held(storage)
    client = storage._s3_client._client
    real_put = client.put_object
    puts: list[int] = []
    recovered = threading.Event()

    def put(**kwargs: Any) -> Any:
        puts.append(1)
        if len(puts) in (1, 2, 4, 5):
            raise client_error("SlowDown", 503)
        if len(puts) > 5:
            recovered.set()
        return real_put(**kwargs)

    with (
        patch.object(client, "put_object", side_effect=put),
        caplog.at_level(logging.WARNING, logger="txstore._s3_lock"),
        _renewing(held),
    ):
        assert recovered.wait(10)
    warnings = [r.getMessage() for r in caplog.records if "Cannot renew" in r.getMessage()]
    assert len(warnings) == 2
    assert "Failed to renew history lock" in warnings[0]


def test_s3_lock_failed_renewal_is_retried_before_the_next_interval(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lock_mod, "LOCK_RENEW_RETRY_S", 0.01)
    held = _held(storage)
    held._lease = _lease(held._lease.etag, 200)  # first renewal due at once, the next in 30 s
    client = storage._s3_client._client
    real_put = client.put_object
    puts: list[int] = []
    renewed = threading.Event()

    def put(**kwargs: Any) -> Any:
        puts.append(1)
        if len(puts) == 1:
            raise client_error("SlowDown", 503)
        renewed.set()
        return real_put(**kwargs)

    with patch.object(client, "put_object", side_effect=put), _renewing(held):
        assert renewed.wait(10)


def test_s3_lock_renews_and_releases_with_the_quick_client(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stalled request may cost one short attempt, not the client's three of 60 s."""
    quick = storage._s3_client.quick
    assert storage._s3_client.quick is quick
    config: Any = quick._client.meta.config
    assert (config.connect_timeout, config.read_timeout) == (10, 10)
    assert config.retries["total_max_attempts"] == 1
    # Two stalled attempts, each with the retry wait, fit between a renewal and the lease margin.
    spent = 2 * (config.connect_timeout + config.read_timeout + lock_mod.LOCK_RENEW_RETRY_S)
    left = lock_mod.LOCK_TTL.total_seconds() - lock_mod.LOCK_RENEW_INTERVAL_S
    assert spent < left - lock_mod.LOCK_LEASE_MARGIN_S

    monkeypatch.setattr(lock_mod, "LOCK_RENEW_INTERVAL_S", 0.01)
    renewed = threading.Event()
    real_put = quick._client.put_object

    def put(**kwargs: Any) -> Any:
        renewed.set()
        return real_put(**kwargs)

    with (
        patch.object(quick._client, "put_object", side_effect=put),
        patch.object(
            quick._client, "delete_object", side_effect=quick._client.delete_object
        ) as delete,
        history_lock(storage),
    ):
        assert renewed.wait(10)
    assert delete.call_count == 1
    assert not storage.exists(LOCK_FILENAME)


def test_s3_lock_renewal_without_an_etag_keeps_the_lock(storage: StorageS3) -> None:
    """The body just written is ours: dropping it would hand the section to a peer."""
    held = _held(storage)
    client = storage._s3_client._client
    real_put = client.put_object

    def put_without_etag(**kwargs: Any) -> dict[str, object]:
        real_put(**kwargs)
        return {}

    with (
        patch.object(client, "put_object", side_effect=put_without_etag),
        pytest.raises(StorageException, match="carried no ETag"),
    ):
        held._renew()
    assert json.loads(storage.get(LOCK_FILENAME))["owner"] == "me"
    held.check()
    held._renew()
    held.release()
    assert not storage.exists(LOCK_FILENAME)


def _step_back(
    monkeypatch: pytest.MonkeyPatch, real: Callable[..., Any], condition: str
) -> Callable[..., Any]:
    """Wrap ``put_object`` to step the wall clock an hour back during a *condition* write."""

    class _Back(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            return cls.fromisoformat((datetime.now(tz) - timedelta(hours=1)).isoformat())

    def call(**kwargs: Any) -> Any:
        if condition in kwargs:
            monkeypatch.setattr(lock_mod, "datetime", _Back)
        return real(**kwargs)

    return call


def test_s3_lock_lease_is_timed_before_its_write(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wall clock stepped back while the write is in flight does not extend the lease."""
    client = storage._s3_client._client
    real_put = client.put_object
    deadlines: list[float] = []

    def put(**kwargs: Any) -> Any:
        deadlines.append(lock_mod._lease_clock() + lock_mod.LOCK_TTL.total_seconds())
        return real_put(**kwargs)

    with patch.object(
        client, "put_object", side_effect=_step_back(monkeypatch, put, "IfNoneMatch")
    ):
        lease = _try_write(_lock(storage), owner="me")
    assert lease is not None
    assert lease.deadline <= deadlines[0]


@pytest.mark.parametrize("condition", ["IfNoneMatch", "IfMatch"])
def test_s3_lock_adopted_body_is_not_trusted_before_a_renewal(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, condition: str
) -> None:
    """Its stamp cannot tell how long ago it was written once the wall clock stepped back."""
    if condition == "IfMatch":
        storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())
    client = storage._s3_client._client
    down = EndpointConnectionError(endpoint_url=storage.endpoint)
    land = _land_then_fail(client.put_object, condition, down)
    put = _step_back(monkeypatch, land, condition)
    with patch.object(client, "put_object", side_effect=put), deadline(30):
        lease = lock_mod._acquire(_lock(storage), "me")
    assert lease.doubtful()
    held = HeldLock(_lock(storage), "me", lease)
    with (
        patch.object(client, "put_object", side_effect=down),
        pytest.raises(StorageException, match="lease ran out"),
    ):
        held.check()
    held.check()
    assert not held._lease.doubtful()


def test_s3_lock_renewal_adopted_unseen_does_not_extend_the_lease(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the version is taken from the read-back: the lease stays timed before its write."""
    held = _held(storage)
    before = held._lease
    client = storage._s3_client._client
    down = EndpointConnectionError(endpoint_url=storage.endpoint)
    land = _land_then_fail(client.put_object, "IfMatch", down)
    with patch.object(client, "put_object", side_effect=_step_back(monkeypatch, land, "IfMatch")):
        with pytest.raises(StorageException):
            held._renew()
    # The next renewal is refused, reads the landed one back, and fails to confirm it.
    refused = [client_error("PreconditionFailed", 412), client_error("PreconditionFailed", 412)]
    with (
        patch.object(client, "put_object", side_effect=[*refused, down]),
        pytest.raises(StorageException),
    ):
        held._renew()
    assert held._lease.etag != before.etag
    assert held._lease.deadline <= before.deadline
    held._renew()
    held.release()
    assert not storage.exists(LOCK_FILENAME)


def test_s3_lock_is_released_when_its_renewal_cannot_start(storage: StorageS3) -> None:
    real = threading.Thread.start

    def start(thread: threading.Thread) -> None:
        # The moto server starts a thread per request; only the renewal fails.
        if thread.name == "txstore-s3-lock":
            raise RuntimeError("can't start new thread")
        real(thread)

    with (
        patch.object(threading.Thread, "start", start),
        pytest.raises(StorageException, match="Cannot start renewing.*new thread") as raised,
        history_lock(storage),
    ):
        pass  # pragma: no cover - the renewal thread fails to start
    assert isinstance(raised.value.__cause__, RuntimeError)
    assert not storage.exists(LOCK_FILENAME)


def test_s3_lock_is_released_when_the_wait_for_its_renewal_is_interrupted(
    storage: StorageS3,
) -> None:
    held = _held(storage)
    held.start()
    with (
        patch.object(held._thread, "join", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        held.release()
    held._thread.join(10)
    assert not storage.exists(LOCK_FILENAME)


def test_s3_lock_renewal_adopts_one_that_landed_unseen(storage: StorageS3) -> None:
    held = _held(storage)
    client = storage._s3_client._client
    down = EndpointConnectionError(endpoint_url=storage.endpoint)
    put = _land_then_fail(client.put_object, "IfMatch", down)
    with patch.object(client, "put_object", side_effect=put):
        with pytest.raises(StorageException):
            held._renew()
        held._renew()
    held.check()
    held.release()
    assert not storage.exists(LOCK_FILENAME)


def test_s3_lock_renews_with_the_bare_etag(storage: StorageS3) -> None:
    held = _held(storage)
    before = held._lease.etag
    client = storage._s3_client._client
    with patch.object(client, "put_object", side_effect=bare_if_match_only(client.put_object)):
        held._renew()
    assert held._lease.etag != before


def test_s3_lock_refused_renewal_of_our_own_version_is_not_a_loss(storage: StorageS3) -> None:
    """An endpoint refusing both ETag forms leaves the lock ours until its lease runs out."""
    held = _held(storage)
    client = storage._s3_client._client
    refused = client_error("PreconditionFailed", 412)
    with (
        patch.object(client, "put_object", side_effect=refused),
        pytest.raises(StorageException, match="renewal refused: 412 PreconditionFailed"),
    ):
        held._renew()
    held.check()


def test_s3_lock_renewal_gives_up_on_an_etag_that_keeps_moving(storage: StorageS3) -> None:
    """Two refusals end one renewal; the next interval goes on from the newest version."""
    held = _held(storage)
    client = storage._s3_client._client
    real_put = client.put_object

    def put(**kwargs: Any) -> Any:
        real_put(**{k: v for k, v in kwargs.items() if k != "IfMatch"})
        raise client_error("ConditionalRequestConflict", 409)

    with (
        patch.object(client, "put_object", side_effect=put),
        pytest.raises(StorageException, match="renewal refused: 409"),
        deadline(30),
    ):
        held._renew()
    held.check()
    held.release()
    assert not storage.exists(LOCK_FILENAME)


@pytest.mark.parametrize("peer", [True, False], ids=["taken", "deleted"])
def test_s3_lock_renewal_finds_the_lock_lost(
    storage: StorageS3,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    peer: bool,
) -> None:
    """The thread ends, `check` refuses, and the release sends no delete at a peer's lock."""
    monkeypatch.setattr(lock_mod, "LOCK_RENEW_INTERVAL_S", 0.01)
    held = _held(storage)
    storage._s3_client.object_delete(storage.bucket, storage._obj_full(LOCK_FILENAME))
    if peer:
        assert _try_write(_lock(storage), owner="peer") is not None
    client = storage._s3_client._client
    with (
        patch.object(client, "delete_object", side_effect=client.delete_object) as delete,
        caplog.at_level(logging.WARNING, logger="txstore._s3_lock"),
    ):
        held.start()
        held._thread.join(10)
        assert not held._thread.is_alive()
        with pytest.raises(StorageException, match="taken or deleted"):
            held.check()
        held.release()
    assert delete.call_count == 0
    assert "Lost S3 history lock" in caplog.text
    assert storage.exists(LOCK_FILENAME) is peer


def test_s3_lock_release_waits_for_a_renewal_in_flight(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deleting before the renewal lands would leave its body behind or race it."""
    monkeypatch.setattr(lock_mod, "LOCK_RENEW_INTERVAL_S", 0.01)
    held = _held(storage)
    client = storage._s3_client._client
    real_put = client.put_object
    in_flight, land = threading.Event(), threading.Event()

    def put(**kwargs: Any) -> Any:
        in_flight.set()
        assert land.wait(10)
        return real_put(**kwargs)

    with patch.object(client, "put_object", side_effect=put):
        held.start()
        releasing = threading.Thread(target=held.release)
        try:
            assert in_flight.wait(10)
            releasing.start()
            releasing.join(0.1)
            assert releasing.is_alive()
            assert storage.exists(LOCK_FILENAME)
        finally:
            land.set()
            if releasing.ident is not None:
                releasing.join(10)
            else:  # pragma: no cover - only after a failed assertion
                held.release()
    assert not releasing.is_alive()
    assert not storage.exists(LOCK_FILENAME)


def test_s3_lock_release_deletes_a_renewal_that_landed_unseen(
    storage: StorageS3, caplog: pytest.LogCaptureFixture
) -> None:
    """The release reads the version to delete, so one it never saw is no obstacle."""
    held = _held(storage)
    before = held._lease.etag
    assert _try_write(_lock(storage), "me", if_match=before, on_lost=_no_lost_race) is not None
    with caplog.at_level(logging.WARNING, logger="txstore._s3_lock"):
        held.release()
    assert not storage.exists(LOCK_FILENAME)
    assert _lock_records(caplog) == []


def test_s3_lock_release_is_bounded_when_every_delete_is_refused(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Even while the ETag changes at every read, as behind a broken gateway."""
    monkeypatch.setattr(lock_mod, "LOCK_RELEASE_SLEEP_S", 0.0)
    _written(storage, "me")
    real_read = lock_mod._read_state
    reads: list[str] = []

    def moving(lock: _LockObject) -> Any:
        state = real_read(lock)
        assert state is not None
        reads.append(f'"{len(reads)}"')
        return state._replace(etag=reads[-1])

    monkeypatch.setattr(lock_mod, "_read_state", moving)
    refused = client_error("PreconditionFailed", 412)
    with (
        patch.object(storage._s3_client._client, "delete_object", side_effect=refused),
        caplog.at_level(logging.ERROR, logger="txstore._s3_lock"),
        deadline(30),
    ):
        _release(_lock(storage), "me")
    assert len(reads) == 3
    assert "to recover sooner" in caplog.text


def _lock_records(caplog: pytest.LogCaptureFixture) -> list[str]:
    """What the lock module itself logged; caplog also captures the S3 server's records."""
    return [r.getMessage() for r in caplog.records if r.name == "txstore._s3_lock"]


def test_s3_lock_release_of_a_vanished_lock_is_silent(
    storage: StorageS3, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="txstore._s3_lock"):
        _release(_lock(storage), "me")
    assert _lock_records(caplog) == []


def _ignoring_if_match(real: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap ``delete_object`` to drop ``IfMatch``, as an endpoint that does not support it."""
    return lambda **kwargs: real(**{k: v for k, v in kwargs.items() if k != "IfMatch"})


def test_s3_lock_release_reads_the_lock_before_deleting(
    storage: StorageS3, caplog: pytest.LogCaptureFixture
) -> None:
    """A peer may hold it by then, and not every endpoint refuses a stale delete."""
    _written(storage, "peer")
    client = storage._s3_client._client
    with (
        patch.object(
            client, "delete_object", side_effect=_ignoring_if_match(client.delete_object)
        ) as delete,
        caplog.at_level(logging.WARNING, logger="txstore._s3_lock"),
    ):
        _release(_lock(storage), "me")
    assert delete.call_count == 0
    assert storage.exists(LOCK_FILENAME)
    assert "a peer holds it" in caplog.text


def test_s3_lock_release_reads_the_lock_before_a_second_delete(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first delete landed with its response lost, and a peer took the lock meanwhile."""
    monkeypatch.setattr(lock_mod, "LOCK_RELEASE_SLEEP_S", 0.0)
    _written(storage, "me")
    client = storage._s3_client._client
    real_delete = _ignoring_if_match(client.delete_object)
    deletes: list[int] = []

    def delete(**kwargs: Any) -> Any:
        deletes.append(1)
        real_delete(**kwargs)
        assert _try_write(_lock(storage), owner="peer") is not None
        raise EndpointConnectionError(endpoint_url=storage.endpoint)

    with patch.object(client, "delete_object", side_effect=delete):
        _release(_lock(storage), "me")
    assert len(deletes) == 1
    assert json.loads(storage.get(LOCK_FILENAME))["owner"] == "peer"


@pytest.mark.parametrize(("wall", "elapsed"), [(10.0, 500.0), (500.0, 10.0)])
def test_s3_lock_lease_ends_by_either_clock(
    storage: StorageS3, wall: float, elapsed: float
) -> None:
    """A paused machine may stop the lease clock; a stepped wall clock moves only itself."""
    held = _held(storage)
    held.check()
    held._lease = _Lease(
        held._lease.etag,
        datetime.now(UTC) + timedelta(seconds=wall),
        lock_mod._lease_clock() + elapsed,
    )
    client = storage._s3_client._client
    down = EndpointConnectionError(endpoint_url=storage.endpoint)
    with (
        patch.object(client, "put_object", side_effect=down),
        pytest.raises(StorageException, match="lease ran out") as raised,
    ):
        held.check()
    assert "Failed to renew history lock" in str(raised.value.__cause__)


@pytest.mark.parametrize("peer", [False, True], ids=["still-ours", "taken"])
def test_s3_lock_check_settles_a_run_out_lease_with_a_renewal(
    storage: StorageS3, peer: bool
) -> None:
    """A conditional write that succeeds proves nobody took the lock; a refused one finds who."""
    held = _held(storage)
    held._lease = _lease(held._lease.etag, -10)
    if peer:
        assert (
            _try_write(_lock(storage), "peer", if_match=held._lease.etag, on_lost=_no_lost_race)
            is not None
        )
        with pytest.raises(StorageException, match="taken or deleted"):
            held.check()
        # Known lost: a further check needs no request.
        with (
            patch.object(storage._s3_client._client, "put_object") as put,
            pytest.raises(StorageException, match="taken or deleted"),
        ):
            held.check()
        put.assert_not_called()
    else:
        held.check()
        assert held._lease.remaining() > 200
    assert json.loads(storage.get(LOCK_FILENAME))["owner"] == ("peer" if peer else "me")


def test_s3_lock_lease_is_timed_by_a_clock_that_counts_suspension(storage: StorageS3) -> None:
    """`time.monotonic` stops while the host sleeps, so it would outlast a peer's take-over."""
    clock = getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC)
    left = _held(storage)._lease.deadline - time.clock_gettime(clock)
    assert 200 < left <= lock_mod.LOCK_TTL.total_seconds()


def test_s3_lock_taken_while_its_host_was_suspended_is_refused(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wall clock was set back on resume, so only the lease clock tells the time that passed."""
    held = _held(storage)
    taken = _try_write(_lock(storage), "peer", if_match=held._lease.etag, on_lost=_no_lost_race)
    assert taken is not None
    resumed = lock_mod._lease_clock() + lock_mod.LOCK_TTL.total_seconds()
    monkeypatch.setattr(lock_mod, "_lease_clock", lambda: resumed)
    with pytest.raises(StorageException, match="taken or deleted"):
        held.check()


def _doubted_by_the_wall_clock(held: HeldLock) -> None:
    """Leave *held* a lease that only the wall clock doubts, so that a step back can hide it."""
    held._lease = held._lease._replace(expires_at=datetime.now(UTC) + timedelta(seconds=10))


@pytest.mark.parametrize("newer_etag", [False, True])
def test_s3_lock_check_renews_a_doubted_lease_though_the_clock_steps_back(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, newer_etag: bool
) -> None:
    """Nor does a newer ETag settle the doubt, read back meanwhile by a renewal that then failed."""
    held = _held(storage)
    taken = _try_write(_lock(storage), "peer", if_match=held._lease.etag, on_lost=_no_lost_race)
    assert taken is not None
    _doubted_by_the_wall_clock(held)
    reads: list[int] = []

    class _Stepped(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Self:
            reads.append(1)
            if newer_etag and len(reads) == 1:
                held._lease = held._lease._replace(etag='"newer"')
            back = timedelta(hours=1 if len(reads) > 1 else 0)
            return cls.fromisoformat((datetime.now(tz) - back).isoformat())

    monkeypatch.setattr(lock_mod, "datetime", _Stepped)
    with pytest.raises(StorageException, match="taken or deleted"):
        held.check()


def test_s3_lock_check_reports_a_failed_renewal_though_the_clock_steps_back(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = _held(storage)
    client = storage._s3_client._client
    _doubted_by_the_wall_clock(held)
    down = Mock(side_effect=EndpointConnectionError(endpoint_url=storage.endpoint))
    with (
        patch.object(client, "put_object", side_effect=_step_back(monkeypatch, down, "IfMatch")),
        pytest.raises(StorageException, match="lease ran out") as raised,
    ):
        held.check()
    assert "Failed to renew history lock" in str(raised.value.__cause__)


def test_s3_lock_check_sends_nothing_while_the_lease_is_good(storage: StorageS3) -> None:
    held = _held(storage)
    with patch.object(held, "_renew") as renew:
        held.check()
    renew.assert_not_called()


def test_s3_lock_check_waits_for_a_renewal_in_flight(storage: StorageS3) -> None:
    """Two renewals of one version at once would refuse each other; the first settles both."""
    held = _held(storage)
    held._lease = _lease(held._lease.etag, 1)
    client = storage._s3_client._client
    real_put = client.put_object
    in_flight, land = threading.Event(), threading.Event()
    puts: list[int] = []
    errors: list[BaseException] = []

    def put(**kwargs: Any) -> Any:
        puts.append(1)
        in_flight.set()
        assert land.wait(10)
        return real_put(**kwargs)

    def check() -> None:
        try:
            held.check()
        except BaseException as exc:  # collect for assertion
            errors.append(exc)

    checking = threading.Thread(target=check)
    with patch.object(client, "put_object", side_effect=put), _renewing(held):
        try:
            assert in_flight.wait(10)
            checking.start()
            checking.join(0.1)
            assert checking.is_alive()
        finally:
            land.set()
        checking.join(10)
    assert not checking.is_alive()
    assert errors == []
    assert len(puts) == 1
