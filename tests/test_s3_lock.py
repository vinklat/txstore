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
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta, tzinfo
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import DEFAULT, Mock, patch

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError
from helpers.backends import backend_unavailable
from helpers.s3 import (
    bare_if_match_only,
    client_error,
    expired_lock_body,
    quoted_if_match_only,
    s3_bucket,
    s3_storage,
)
from helpers.storage import LOCK_FILENAME, put_then_fail
from urllib3.exceptions import SSLError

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
    _AcquireLog,
    _body_is_breakable,
    _conditional_write_lost,
    _delete,
    _LockObject,
    _read_back,
    _read_state,
    _release,
    _try_write,
)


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


def _no_lost_race(exc: ClientError) -> None:
    """`_try_write`'s *on_lost* for a write that must not lose a race."""
    pytest.fail(f"take-over unexpectedly lost the race: {exc}")


def _land_then_fail(real: Callable[..., Any], condition: str, error: BaseException) -> Any:
    """Wrap ``put_object`` to commit the first *condition* write, then raise *error*."""
    landed = {"done": False}

    def call(**kwargs: Any) -> Any:
        resp = real(**kwargs)
        if condition in kwargs and not landed["done"]:
            landed["done"] = True
            raise error
        return resp

    return call


def _put_without_etag(real: Callable[..., Any]) -> Callable[..., dict[str, object]]:
    """Wrap ``put_object`` to commit the write but answer without an ETag."""

    def call(**kwargs: Any) -> dict[str, object]:
        real(**kwargs)
        return {}

    return call


def test_lock_constants_match_the_contract() -> None:
    """Behaviour tests override these to run fast, so only this pins the STORAGE.md values."""
    assert lock_mod.LOCK_TTL == timedelta(hours=12)
    assert lock_mod.LOCK_MAX_AHEAD == 2 * lock_mod.LOCK_TTL
    assert lock_mod.LOCK_ACQUIRE_TIMEOUT_S == 300
    assert lock_mod.LOCK_RETRY_SLEEP_S == 0.25
    assert lock_mod.LOCK_RELEASE_ATTEMPTS == 3
    assert lock_mod.LOCK_RELEASE_SLEEP_S == 0.5
    assert lock_mod.LOCK_SETTLE_READS == 3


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
    assert isinstance(_try_write(_lock(storage), owner="solo"), str)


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
            assert _read_back(_lock(storage), "thief", _AcquireLog(LOCK_FILENAME)) is None
        # Byte-identical: the failed read must not have issued any take-over.
        assert storage.get(LOCK_FILENAME) == before
        assert json.loads(before)["owner"]


def test_s3_lock_retries_a_read_whose_body_fails_in_tls(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """botocore passes urllib3's `SSLError` through; it is a failed read, not an escaping error."""
    monkeypatch.setattr("txstore._s3_lock.LOCK_RETRY_SLEEP_S", 0.0)
    storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())
    client = storage._s3_client._client
    real_get = client.get_object
    broken = {"Body": Mock(read=Mock(side_effect=SSLError("bad record mac"))), "ETag": '"e"'}
    answers = iter([broken])

    def get(**kwargs: Any) -> Any:
        return next(answers, None) or real_get(**kwargs)

    with (
        caplog.at_level(logging.WARNING, logger="txstore._s3_lock"),
        patch.object(client, "get_object", side_effect=get) as reads,
        history_lock(storage),
    ):
        pass

    assert reads.call_count == 2
    assert "bad record mac" in caplog.text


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
        # an object stamped beyond the cap, which STORAGE.md#locking reads as corrupt
        pytest.param(
            b'{"owner": "ghost", "expires_at": "9999-12-31T23:59:59+00:00"}', id="far-future"
        ),
    ],
)
def test_s3_lock_corrupt_body_is_breakable(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, corrupt: bytes
) -> None:
    """Corrupt lock JSON is breakable, so a waiter recovers by overwriting it."""
    monkeypatch.setattr(lock_mod, "LOCK_ACQUIRE_TIMEOUT_S", 20.0)
    storage._obj_put_reserved(LOCK_FILENAME, corrupt)
    with history_lock(storage):
        assert storage.exists(LOCK_FILENAME)
        body = json.loads(storage.get(LOCK_FILENAME))
        assert "owner" in body
        assert "expires_at" in body


def test_s3_lock_past_ttl_body_is_broken_by_new_holder(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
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
        assert timedelta(hours=11, minutes=59) < ttl <= timedelta(hours=12)
    assert f"Broke stale S3 history lock {LOCK_FILENAME}" in caplog.text
    assert not storage.exists(LOCK_FILENAME)


@pytest.mark.parametrize(
    "clone",
    [copy.copy, copy.deepcopy, lambda e: pickle.loads(pickle.dumps(e))],
    ids=["copy", "deepcopy", "pickle"],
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
    storage: StorageS3,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    condition: str,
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
    refused = client_error("PreconditionFailed", 412, "PutObject")
    put = _land_then_fail(client.put_object, condition, refused)
    with patch.object(client, "put_object", side_effect=put), history_lock(storage):
        assert json.loads(storage.get(LOCK_FILENAME))["owner"] != "ghost"

    assert "Adopted own S3 history lock" in caplog.text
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
    """Release deletes only the holder's own version of the lock object."""
    _require_conditional_delete(storage)
    etag = _try_write(_lock(storage), owner="me")
    assert etag is not None

    # A peer replaced the body: our stale ETag must not delete their lock.
    storage._obj_put_reserved(LOCK_FILENAME, b'{"owner":"peer"}')
    assert _delete(_lock(storage), etag) is False
    assert storage.exists(LOCK_FILENAME)

    # Clear it the way the lock code does; `storage.delete` refuses reserved
    # paths → tests/test_reserved.py.
    storage._s3_client._client.delete_object(
        Bucket=storage.bucket, Key=storage._apply_prefix(LOCK_FILENAME)
    )
    # Already gone: benign, reported as "not ours to delete".
    assert _delete(_lock(storage), etag) is False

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
    assert _conditional_write_lost(conflict, take_over=False) is True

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
    assert _conditional_write_lost(missing, take_over=False) is False
    assert _conditional_write_lost(missing, take_over=True) is True

    client = storage._s3_client._client
    with (
        patch.object(client, "put_object", side_effect=missing),
        pytest.raises(StorageException, match="Failed to acquire history lock"),
    ):
        _try_write(_lock(storage), owner="me")
    assert not storage.exists(LOCK_FILENAME)


def test_s3_lock_untaggable_create_does_not_orphan_the_lock(storage: StorageS3) -> None:
    """A write whose response carries no ETag must not leave a live lock behind."""
    client = storage._s3_client._client
    with patch.object(client, "put_object", side_effect=_put_without_etag(client.put_object)):
        with pytest.raises(StorageException, match="carried no ETag"):
            _try_write(_lock(storage), owner="untaggable")

    # Without the cleanup the object would sit here for the whole TTL.
    assert not storage.exists(LOCK_FILENAME)


@pytest.mark.parametrize(
    ("code", "status", "failing"),
    [
        pytest.param("SlowDown", 503, 1, id="503"),
        pytest.param("ConditionalRequestConflict", 409, 1, id="409"),
        pytest.param("NoSuchKey", 500, 1, id="not-found-500"),
        pytest.param("PreconditionFailed", 500, 1, id="precondition-500"),
    ],
)
def test_s3_release_lock_retries_transient_delete_failure(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, code: str, status: int, failing: int
) -> None:
    """A transient delete error must be retried, not swallowed after one try.

    An undeleted lock blocks every peer until `LOCK_TTL` expires, so the holder
    is the only party that can still fix it. A 409 is a concurrent write racing the
    delete, not a changed version: the lock is still ours, so it is retried too. A 5xx says
    nothing about the lock, whatever its code.
    """
    monkeypatch.setattr(lock_mod, "LOCK_RELEASE_SLEEP_S", 0.0)

    etag = _try_write(_lock(storage), owner="me")
    assert etag is not None

    client = storage._s3_client._client
    real_delete = client.delete_object
    attempts: list[int] = []

    def flaky_delete(**kwargs: Any) -> Any:
        attempts.append(1)
        if len(attempts) <= failing:
            raise client_error(code, status)
        return real_delete(**kwargs)

    with patch.object(client, "delete_object", side_effect=flaky_delete):
        _release(_lock(storage), etag, owner="me")

    assert len(attempts) == failing + 1
    assert not storage.exists(LOCK_FILENAME)


def test_s3_release_lock_gives_up_after_all_attempts(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Exhausted release attempts log the recovery hint instead of raising."""
    monkeypatch.setattr(lock_mod, "LOCK_RELEASE_SLEEP_S", 0.0)
    client = storage._s3_client._client

    with (
        patch.object(client, "delete_object", side_effect=client_error("SlowDown", 503)) as delete,
        caplog.at_level(logging.ERROR),
    ):
        _release(_lock(storage), '"deadbeef"', owner="me")

    assert delete.call_count == 3
    assert f"once no writer is running, delete {LOCK_FILENAME}" in caplog.messages[-1]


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

    with (
        patch.object(client, "delete_object", side_effect=down),
        pytest.raises(StorageException, match="Failed to release history lock"),
    ):
        _delete(_lock(storage), '"deadbeef"')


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
        "within-cap",
        "beyond-cap",
        "far-future",
    ],
)
def test_s3_lock_body_expiry_decides_breakability(body: dict[str, object], breakable: bool) -> None:
    """A corrupt or over-capped `expires_at` is breakable; a naive one is read as UTC.

    See STORAGE.md#locking.
    """
    assert _body_is_breakable(body) is breakable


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
    assert _body_is_breakable({"expires_at": at_cap.isoformat()}) is False
    over_cap = at_cap + timedelta(microseconds=1)
    assert _body_is_breakable({"expires_at": over_cap.isoformat()}) is True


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


def test_s3_lock_read_and_read_back_of_an_absent_lock_return_none(storage: StorageS3) -> None:
    """Finding the lock absent also retires an earlier refused take-over: it lost a race."""
    acquire_log = _AcquireLog(LOCK_FILENAME)
    acquire_log.take_over_refused('"e"', client_error("PreconditionFailed", 412))
    assert _read_state(_lock(storage)) is None
    assert _read_back(_lock(storage), "me", acquire_log) == (None, None)
    assert acquire_log.newest_failure(None) is None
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
    """403 is not "retry": create, take-over, and release raise instead of waiting."""
    client = storage._s3_client._client
    denied = client_error("AccessDenied", 403)

    with patch.object(client, "put_object", side_effect=denied):
        with pytest.raises(StorageException, match="Failed to acquire history lock"):
            _try_write(_lock(storage), owner="me")
        with pytest.raises(StorageException, match="Failed to take over history lock"):
            _try_write(_lock(storage), owner="me", if_match='"deadbeef"', on_lost=_no_lost_race)
    with (
        patch.object(client, "delete_object", side_effect=denied),
        pytest.raises(StorageException, match="Failed to release history lock"),
    ):
        _delete(_lock(storage), '"deadbeef"')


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
    storage: StorageS3, caplog: pytest.LogCaptureFixture
) -> None:
    client = storage._s3_client._client
    with (
        patch.object(client, "put_object", return_value={}),
        patch.object(client, "delete_object", side_effect=client_error("SlowDown", 503)),
        caplog.at_level(logging.ERROR, logger="txstore._s3_lock"),
        pytest.raises(StorageException, match="carried no ETag"),
    ):
        _try_write(_lock(storage), owner="untaggable")
    assert "Failed to drop un-taggable" in caplog.text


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
    with (
        patch.object(
            client, "put_object", side_effect=bare_if_match_only(client.put_object)
        ) as put,
        patch.object(
            client, "delete_object", side_effect=bare_if_match_only(client.delete_object)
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
    etag = _try_write(_lock(storage), owner="me")
    assert etag is not None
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
        _release(_lock(storage), etag, owner="me")
    return etag, forms


def test_s3_lock_release_keeps_the_lock_on_a_400_bare_retry(
    storage: StorageS3, caplog: pytest.LogCaptureFixture
) -> None:
    """A 400 on the bare retry keeps the quoted 412: the version changed, so the lock stays."""
    with caplog.at_level(logging.WARNING, logger="txstore._s3_lock"):
        etag, forms = _release_after_a_quoted_412(storage, client_error("InvalidArgument", 400))
    assert forms == [etag, etag.strip('"')]
    assert "changed version" in caplog.text
    assert storage.exists(LOCK_FILENAME)


@pytest.mark.parametrize(("code", "status"), [("SlowDown", 503), ("InvalidArgument", 500)])
def test_s3_lock_release_retries_after_a_5xx_bare_retry(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, code: str, status: int
) -> None:
    """A 5xx on the bare retry is a failed delete, whatever its code: the release tries again and
    deletes the lock."""
    monkeypatch.setattr(lock_mod, "LOCK_RELEASE_SLEEP_S", 0.0)
    etag, forms = _release_after_a_quoted_412(storage, client_error(code, status))
    assert forms == [etag, etag.strip('"'), etag]
    assert not storage.exists(LOCK_FILENAME)


def test_s3_lock_takeover_denied_aborts_the_acquire(
    storage: StorageS3, caplog: pytest.LogCaptureFixture
) -> None:
    """A 403 on the take-over is no lost race: the acquire raises at once, warning of no lock."""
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
    assert "Cannot tell" not in caplog.text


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
    etag = _try_write(_lock(storage), owner="peer")
    assert etag is not None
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


def _time_out_when(
    monkeypatch: pytest.MonkeyPatch,
    done: Callable[[], bool],
    sleep: Callable[[float], None] = lambda _s: None,
) -> None:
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

    monkeypatch.setattr(lock_mod, "time", SimpleNamespace(monotonic=monotonic, sleep=sleep))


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
    pytest.param(ConnectionResetError("reset"), id="os-error"),
    pytest.param(client_error("InternalError", 500, "PutObject"), id="500"),
    pytest.param(client_error("SlowDown", 503, "PutObject"), id="503"),
    pytest.param(client_error("AccessDenied", 500, "PutObject"), id="denied-500"),
    pytest.param(client_error("InternalError", op="PutObject"), id="no-status"),
]


@pytest.mark.parametrize("condition", ["IfNoneMatch", "IfMatch"])
@pytest.mark.parametrize("error", _LOST_RESPONSES)
def test_s3_lock_adopts_a_landed_write_whose_every_response_was_lost(
    storage: StorageS3, caplog: pytest.LogCaptureFixture, condition: str, error: Exception
) -> None:
    """A write that landed but failed in transport or with a 5xx is held, not left to its TTL.

    The warning says whether an expired holder may have been displaced.
    """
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
    verb = "take over" if condition == "IfMatch" else "acquire"
    assert f"may have landed (will read it back): Failed to {verb} history lock" in caplog.text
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


def test_s3_lock_failed_read_back_is_retried_before_another_write(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that may have landed is read back until a read succeeds, with no second create."""
    monkeypatch.setattr(lock_mod, "LOCK_RETRY_SLEEP_S", 0.0)
    client = storage._s3_client._client
    down = EndpointConnectionError(endpoint_url=storage.endpoint)
    put = _land_then_fail(client.put_object, "IfNoneMatch", down)
    get, reads = _fail_read(client, failing=1)
    with (
        patch.object(client, "put_object", side_effect=put) as puts,
        patch.object(client, "get_object", side_effect=get),
        history_lock(storage),
    ):
        assert reads["n"] == 2
        assert puts.call_count == 1
    assert not storage.exists(LOCK_FILENAME)


def test_s3_lock_adopts_a_create_that_lands_after_its_read_back(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first read finds nothing; the next create is refused by our own late body."""
    monkeypatch.setattr(lock_mod, "LOCK_RETRY_SLEEP_S", 0.0)
    client = storage._s3_client._client
    real_put, real_get = client.put_object, client.get_object
    delayed: list[dict[str, Any]] = []
    reads = {"n": 0}

    def put(**kwargs: Any) -> Any:
        if not delayed:
            delayed.append(kwargs)
            raise EndpointConnectionError(endpoint_url=storage.endpoint)
        return real_put(**kwargs)

    def get(**kwargs: Any) -> Any:
        reads["n"] += 1
        try:
            return real_get(**kwargs)
        finally:
            if reads["n"] == 1:
                real_put(**delayed[0])

    with (
        patch.object(client, "put_object", side_effect=put) as puts,
        patch.object(client, "get_object", side_effect=get),
        history_lock(storage),
    ):
        assert (puts.call_count, reads["n"]) == (2, 2)
    assert not storage.exists(LOCK_FILENAME)


@pytest.mark.parametrize("condition", ["IfNoneMatch", "IfMatch"])
def test_s3_lock_retries_a_write_that_did_not_land(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, condition: str
) -> None:
    """One transport failure does not abort the acquire once a read finds no body of ours."""
    monkeypatch.setattr(lock_mod, "LOCK_RETRY_SLEEP_S", 0.0)
    if condition == "IfMatch":
        storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())
    client = storage._s3_client._client
    real_put = client.put_object
    failed: list[str] = []

    def put(**kwargs: Any) -> Any:
        if condition in kwargs and not failed:
            failed.append(condition)
            raise EndpointConnectionError(endpoint_url=storage.endpoint)
        return real_put(**kwargs)

    with patch.object(client, "put_object", side_effect=put), history_lock(storage):
        assert json.loads(storage.get(LOCK_FILENAME))["owner"] != "ghost"
    assert failed
    assert not storage.exists(LOCK_FILENAME)


@pytest.mark.parametrize("later", ["past-deadline", "creates-refused", "create-lost-first"])
def test_s3_lock_lost_takeover_is_read_back_whatever_follows(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, later: str
) -> None:
    """A landed take-over is held although the deadline passed or a new create would fail."""
    storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())
    client = storage._s3_client._client
    real_put = client.put_object
    landed: list[str] = []

    def put(**kwargs: Any) -> Any:
        if landed:
            raise client_error("AccessDenied", 403, "PutObject")
        if later == "create-lost-first" and "IfNoneMatch" in kwargs:
            raise ReadTimeoutError(endpoint_url=storage.endpoint)
        resp = real_put(**kwargs)
        if "IfMatch" in kwargs:
            landed.append(kwargs["IfMatch"])
            raise EndpointConnectionError(endpoint_url=storage.endpoint)
        return resp

    _time_out_when(monkeypatch, lambda: later != "creates-refused" and bool(landed))
    with patch.object(client, "put_object", side_effect=put), history_lock(storage):
        assert json.loads(storage.get(LOCK_FILENAME))["owner"] != "ghost"
    assert landed
    assert not storage.exists(LOCK_FILENAME)


@pytest.mark.parametrize(
    ("timed_out", "tries"),
    [pytest.param(False, 3, id="cap"), pytest.param(True, 1, id="past-deadline")],
)
@pytest.mark.parametrize("peer", [False, True], ids=["absent", "peer"])
def test_s3_lock_writes_that_never_land_raise_their_own_error(
    storage: StorageS3,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    peer: bool,
    timed_out: bool,
    tries: int,
) -> None:
    """Every read back finds no body of ours: the write error surfaces, a peer's lock is kept.

    Past the deadline it surfaces as the cause of the acquire timeout.
    """
    if peer:
        assert _try_write(_lock(storage), owner="peer") is not None
    client = storage._s3_client._client
    down = EndpointConnectionError(endpoint_url=storage.endpoint)
    _time_out_when(monkeypatch, lambda: timed_out)
    with (
        patch.object(client, "put_object", side_effect=down) as put,
        patch.object(client, "get_object", side_effect=client.get_object) as get,
        caplog.at_level(logging.WARNING, logger="txstore._s3_lock"),
        pytest.raises(StorageException, match="Failed to acquire history lock") as raised,
        history_lock(storage),
    ):
        pass  # pragma: no cover - the create fails

    failure: BaseException | None = raised.value
    if timed_out:
        assert isinstance(failure, StorageLockTimeoutException)
        assert failure.key == LOCK_FILENAME
        assert "last lock write failed: Failed to acquire history lock" in str(failure)
        failure = failure.__cause__
    assert type(failure) is StorageException
    assert failure.__cause__ is down
    assert (put.call_count, get.call_count) == (tries, tries)
    assert sum("may have landed" in m for m in caplog.messages) == tries
    assert "Cannot tell" not in caplog.text
    assert storage.exists(LOCK_FILENAME) is peer
    if peer:
        assert json.loads(storage.get(LOCK_FILENAME))["owner"] == "peer"


def test_s3_lock_takeovers_that_never_land_leave_no_write_unread(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The last read back starts no take-over, so the expired body stays as it was."""
    storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())
    monkeypatch.setattr(lock_mod, "LOCK_RETRY_SLEEP_S", 0.0)
    client = storage._s3_client._client
    real_put = client.put_object
    down = client_error("SlowDown", 503, "PutObject")

    def fail_take_over(**kwargs: Any) -> Any:
        if "IfMatch" not in kwargs:
            return real_put(**kwargs)
        # An unread take-over outlives the acquire timeout, so an unbounded one would never end.
        assert _take_over_puts(put) <= 3, "take-over started after the last read back"
        raise down

    with (
        patch.object(client, "put_object", side_effect=fail_take_over) as put,
        patch.object(client, "get_object", side_effect=client.get_object) as get,
        pytest.raises(StorageException, match="Failed to take over history lock") as raised,
        history_lock(storage),
    ):
        pass  # pragma: no cover - every take-over fails

    assert raised.value.__cause__ is down
    # Every failed take-over was read back, though each read found a breakable lock.
    assert "Cannot tell" not in caplog.text
    # The first read finds the expired lock; the other three each follow a failed take-over.
    assert _take_over_puts(put) == 3
    assert get.call_count == 4
    assert json.loads(storage.get(LOCK_FILENAME))["owner"] == "ghost"


@pytest.mark.parametrize(
    ("read_error", "timed_out", "reads", "message"),
    [
        pytest.param(
            client_error("SlowDown", 503, "GetObject"), False, 3, "acquire", id="every-read-fails"
        ),
        pytest.param(
            client_error("AccessDenied", 403, "GetObject"), False, 1, "read", id="read-refused"
        ),
        pytest.param(
            client_error("AccessDenied", 500, "GetObject"), False, 3, "acquire", id="denied-500"
        ),
        pytest.param(
            client_error("NoSuchKey", 500, "GetObject"), False, 3, "acquire", id="absent-500"
        ),
        pytest.param(
            client_error("SlowDown", 503, "GetObject"), True, 1, "acquire", id="past-deadline"
        ),
    ],
)
def test_s3_lock_landed_write_never_read_back_names_the_key(
    storage: StorageS3,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    read_error: ClientError,
    timed_out: bool,
    reads: int,
    message: str,
) -> None:
    """Failed reads back are bounded, and a warning names the key that may be left."""
    _time_out_when(monkeypatch, lambda: timed_out)
    client = storage._s3_client._client
    down = EndpointConnectionError(endpoint_url=storage.endpoint)
    put = _land_then_fail(client.put_object, "IfNoneMatch", down)
    with (
        patch.object(client, "put_object", side_effect=put) as puts,
        patch.object(client, "get_object", side_effect=read_error) as get,
        caplog.at_level(logging.WARNING, logger="txstore._s3_lock"),
        pytest.raises(StorageException, match=f"Failed to {message} history lock") as raised,
        history_lock(storage),
    ):
        pass  # pragma: no cover - the landed write cannot be read back

    if timed_out:
        assert isinstance(raised.value, StorageLockTimeoutException)
        assert raised.value.__cause__ is not None
        assert raised.value.__cause__.__cause__ is read_error
    else:
        assert raised.value.__cause__ is (down if message == "acquire" else read_error)
    assert (puts.call_count, get.call_count) == (1, reads)
    (warning,) = [m for m in caplog.messages if "Cannot tell" in m]
    assert f"delete {LOCK_FILENAME}" in warning


@pytest.mark.parametrize(
    "read_error",
    [
        pytest.param(None, id="read"),
        pytest.param(client_error("SlowDown", 503, "GetObject"), id="read-fails"),
        pytest.param(client_error("AccessDenied", 403, "GetObject"), id="read-refused"),
    ],
)
def test_s3_lock_landed_takeover_refused_at_the_deadline_is_read_back(
    storage: StorageS3,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    read_error: ClientError | None,
) -> None:
    """The replay of a landed take-over answers 412 as the deadline passes: held, or warned of."""
    storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())
    client = storage._s3_client._client
    real_put, real_get = client.put_object, client.get_object
    landed: list[str] = []

    def put(**kwargs: Any) -> Any:
        if "IfMatch" not in kwargs:
            return real_put(**kwargs)
        if not landed:
            real_put(**kwargs)
            landed.append(kwargs["IfMatch"])
        raise client_error("PreconditionFailed", 412, "PutObject")

    def get(**kwargs: Any) -> Any:
        if landed and read_error is not None:
            raise read_error
        return real_get(**kwargs)

    _time_out_when(monkeypatch, lambda: bool(landed))
    held = False
    with (
        patch.object(client, "put_object", side_effect=put),
        patch.object(client, "get_object", side_effect=get),
        nullcontext() if read_error is None else pytest.raises(StorageException),
        history_lock(storage),
    ):
        held = True
    assert held is (read_error is None)
    assert ("Cannot tell" in caplog.text) is (read_error is not None)
    assert storage.exists(LOCK_FILENAME) is (read_error is not None)


@pytest.mark.parametrize(
    ("last_error", "message"),
    [
        pytest.param(client_error("SlowDown", 503, "GetObject"), "^Timed out", id="read-fails"),
        pytest.param(
            client_error("AccessDenied", 403, "GetObject"), "^Failed to read", id="read-refused"
        ),
        pytest.param(
            client_error("AccessDenied", 403, "PutObject"),
            "^Failed to acquire",
            id="create-refused",
        ),
    ],
)
def test_s3_lock_refused_takeover_is_warned_of_until_a_read_succeeds(
    storage: StorageS3,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    last_error: ClientError,
    message: str,
) -> None:
    """A landed take-over answered 412 still warns when a create follows it, however that ends."""
    storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())
    client = storage._s3_client._client
    refused = client_error("PreconditionFailed", 412, "PutObject")
    land = _land_then_fail(client.put_object, "IfMatch", refused)
    down = client_error("SlowDown", 503, "GetObject")

    def put(**kwargs: Any) -> Any:
        if puts.call_count == 4 and last_error.operation_name == "PutObject":
            raise last_error
        return land(**kwargs)

    with (
        patch.object(client, "put_object", side_effect=put) as puts,
        patch.object(
            client, "get_object", wraps=client.get_object, side_effect=[DEFAULT, down, last_error]
        ) as get,
    ):
        _time_out_when(monkeypatch, lambda: get.call_count == 3)
        with pytest.raises(StorageException, match=message), history_lock(storage):
            pass  # pragma: no cover - the landed take-over cannot be read back

    # A create, the take-over with each ETag form, and the create that follows.
    assert puts.call_count == 4
    assert "IfNoneMatch" in puts.call_args.kwargs
    assert "Cannot tell" in caplog.text


@pytest.mark.parametrize("lost", [False, True], ids=["create-refused", "create-lost"])
def test_s3_lock_stale_lock_first_seen_past_the_deadline_is_taken_over(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, lost: bool
) -> None:
    """An endpoint that spends the whole timeout on one pass must still clear a stale lock."""
    storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())
    client = storage._s3_client._client
    real_put = client.put_object

    def put(**kwargs: Any) -> Any:
        if lost and "IfNoneMatch" in kwargs:
            raise EndpointConnectionError(endpoint_url=storage.endpoint)
        return real_put(**kwargs)

    monkeypatch.setattr(lock_mod, "LOCK_ACQUIRE_TIMEOUT_S", 0.0)
    with patch.object(client, "put_object", side_effect=put) as puts, history_lock(storage):
        assert puts.call_count == 2
    assert not storage.exists(LOCK_FILENAME)


def test_s3_lock_timeout_chains_from_a_lost_write_over_an_older_refusal(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A take-over refused, then one lost past the deadline: both named, chained from the later."""
    storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())
    client = storage._s3_client._client
    real_put = client.put_object
    refused = client_error("ConditionalRequestConflict", 409, "PutObject")
    lost = client_error("SlowDown", 503, "PutObject")
    failures = iter([refused, lost])

    def put(**kwargs: Any) -> Any:
        if "IfMatch" in kwargs:
            raise next(failures)
        return real_put(**kwargs)

    with patch.object(client, "put_object", side_effect=put) as puts:
        _time_out_when(monkeypatch, lambda: _take_over_puts(puts) == 2)
        with pytest.raises(StorageLockTimeoutException) as raised, history_lock(storage):
            pass  # pragma: no cover - every take-over fails

    assert "last lock write failed: Failed to take over history lock" in str(raised.value)
    assert "last take-over refused: 409 ConditionalRequestConflict" in str(raised.value)
    assert raised.value.__cause__ is not None
    assert raised.value.__cause__.__cause__ is lost


def test_s3_lock_adopts_a_landed_write_on_the_last_read_back(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last read back starts no take-over but still holds an own body it finds."""
    monkeypatch.setattr(lock_mod, "LOCK_RETRY_SLEEP_S", 0.0)
    client = storage._s3_client._client
    lost = ReadTimeoutError(endpoint_url=storage.endpoint)
    down = client_error("SlowDown", 503, "GetObject")
    put = _land_then_fail(client.put_object, "IfNoneMatch", lost)
    with (
        patch.object(client, "put_object", side_effect=put),
        patch.object(
            client, "get_object", wraps=client.get_object, side_effect=[down, down, DEFAULT]
        ) as get,
        history_lock(storage),
    ):
        assert get.call_count == lock_mod.LOCK_SETTLE_READS
    assert not storage.exists(LOCK_FILENAME)


def test_s3_lock_read_back_cap_spans_the_acquire(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lost writes with a refused one between them still share one read-back budget."""
    assert _try_write(_lock(storage), owner="peer") is not None
    client = storage._s3_client._client
    real_put = client.put_object
    down = client_error("SlowDown", 503, "PutObject")

    def lose_every_other(**kwargs: Any) -> Any:
        if put.call_count % 2:
            raise down
        return real_put(**kwargs)

    _time_out_when(monkeypatch, lambda: False)
    with (
        patch.object(client, "put_object", side_effect=lose_every_other) as put,
        pytest.raises(StorageException, match="Failed to acquire history lock"),
        history_lock(storage),
    ):
        pass  # pragma: no cover - the third lost write exhausts the reads
    assert put.call_count == 5


@pytest.mark.parametrize("code", ["PreconditionFailed", "ConditionalRequestConflict"])
def test_s3_lock_5xx_with_a_lost_race_code_holds_back_the_next_write(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    """The status decides, not the code: the write may have landed, so its reads are bounded."""
    _time_out_when(monkeypatch, lambda: False)
    client = storage._s3_client._client
    failed = client_error(code, 500, "PutObject")
    with (
        patch.object(client, "put_object", side_effect=failed) as put,
        patch.object(client, "get_object", side_effect=client_error("SlowDown", 503)) as get,
        pytest.raises(StorageException, match="Failed to acquire history lock") as raised,
        history_lock(storage),
    ):
        pass  # pragma: no cover - the write never settles
    assert raised.value.__cause__ is failed
    assert (put.call_count, get.call_count) == (1, 3)


@pytest.mark.parametrize(
    "answers",
    [
        pytest.param([("PreconditionFailed", 412), ("InvalidArgument", 500)], id="bare-500"),
        pytest.param([("PreconditionFailed", 500), ("PreconditionFailed", 412)], id="quoted-500"),
    ],
)
def test_s3_lock_5xx_to_either_etag_form_holds_back_the_next_write(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, answers: list[tuple[str, int]]
) -> None:
    """The other form's 412 must not turn a take-over that may have landed into a lost race."""
    storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())
    _time_out_when(monkeypatch, lambda: False)
    client = storage._s3_client._client
    errors = [client_error(code, status, "PutObject") for code, status in answers]
    (failed,) = [e for e in errors if e.response["ResponseMetadata"]["HTTPStatusCode"] == 500]
    # The first create meets the stale lock; no later one is sent.
    refusals = [client_error("PreconditionFailed", 412, "PutObject"), *errors]
    stale = client.get_object(Bucket=storage.bucket, Key=storage._obj_full(LOCK_FILENAME))
    down = client_error("SlowDown", 503, "GetObject")
    with (
        patch.object(client, "put_object", side_effect=refusals),
        patch.object(client, "get_object", side_effect=[stale, down, down, down]) as get,
        pytest.raises(StorageException, match="Failed to take over history lock") as raised,
        history_lock(storage),
    ):
        pass  # pragma: no cover - the write never settles
    assert raised.value.__cause__ is failed
    assert get.call_count == 1 + lock_mod.LOCK_SETTLE_READS


def test_s3_lock_write_without_an_etag_is_not_adopted(storage: StorageS3) -> None:
    """A write without an ETag raises even when its body stays behind and could be read back."""
    client = storage._s3_client._client
    with (
        patch.object(client, "put_object", side_effect=_put_without_etag(client.put_object)),
        patch.object(client, "delete_object", side_effect=client_error("SlowDown", 503)),
        patch.object(client, "get_object", side_effect=client.get_object) as get,
        pytest.raises(StorageException, match="carried no ETag"),
        history_lock(storage),
    ):
        pass  # pragma: no cover - the create reports no ETag
    assert get.call_count == 0


@pytest.mark.parametrize(("code", "status"), [("PermanentRedirect", 301), ("AccessDenied", 403)])
def test_s3_lock_refused_write_is_not_read_back(
    storage: StorageS3, caplog: pytest.LogCaptureFixture, code: str, status: int
) -> None:
    """A 3xx or 4xx is a definite refusal: nothing landed, so no read and no warning of a lock."""
    client = storage._s3_client._client
    with (
        patch.object(client, "put_object", side_effect=client_error(code, status)),
        patch.object(client, "get_object", side_effect=client.get_object) as get,
        pytest.raises(StorageException, match="Failed to acquire history lock"),
        history_lock(storage),
    ):
        pass  # pragma: no cover - the create is refused
    assert get.call_count == 0
    assert "Cannot tell" not in caplog.text


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit], ids=["ctrl-c", "exit"])
@pytest.mark.parametrize("step", ["create", "take-over", "read-back", "sleep"])
def test_s3_lock_interrupted_acquire_names_a_lock_it_may_leave(
    storage: StorageS3,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    step: str,
    interrupt: type[BaseException],
) -> None:
    """An interrupt before a landed write is read back propagates after a warning of the key."""
    condition = "IfMatch" if step == "take-over" else "IfNoneMatch"
    if step == "take-over":
        storage._obj_put_reserved(LOCK_FILENAME, expired_lock_body())
    client = storage._s3_client._client
    lost = EndpointConnectionError(endpoint_url=storage.endpoint)
    stop = interrupt()
    put = _land_then_fail(
        client.put_object, condition, stop if step in ("create", "take-over") else lost
    )
    read_error = {"read-back": stop, "sleep": lost}.get(step)
    sleep = Mock(side_effect=stop)
    _time_out_when(monkeypatch, lambda: False, sleep=sleep)
    with (
        patch.object(client, "put_object", side_effect=put),
        patch.object(client, "get_object", side_effect=read_error or client.get_object),
        caplog.at_level(logging.WARNING, logger="txstore._s3_lock"),
        pytest.raises(interrupt) as raised,
        history_lock(storage),
    ):
        pass  # pragma: no cover - the acquire is interrupted

    assert raised.value is stop
    assert sleep.called is (step == "sleep")
    assert storage.exists(LOCK_FILENAME)
    (warning,) = [m for m in caplog.messages if "Cannot tell" in m]
    assert f"delete {LOCK_FILENAME}" in warning


def test_s3_lock_interrupted_wait_for_a_peer_does_not_warn(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Every write was refused and read back, so nothing of this acquire can be left."""
    assert _try_write(_lock(storage), owner="peer") is not None
    _time_out_when(monkeypatch, lambda: False, sleep=Mock(side_effect=KeyboardInterrupt))
    with (
        caplog.at_level(logging.WARNING, logger="txstore._s3_lock"),
        pytest.raises(KeyboardInterrupt),
        history_lock(storage),
    ):
        pass  # pragma: no cover - the peer holds the lock
    assert "Cannot tell" not in caplog.text


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit], ids=["ctrl-c", "exit"])
@pytest.mark.parametrize("step", ["delete", "retry-sleep"])
def test_s3_lock_interrupted_release_names_the_key(
    storage: StorageS3,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    step: str,
    interrupt: type[BaseException],
) -> None:
    """A release interrupted in its delete or between two of them warns of the key."""
    error = interrupt() if step == "delete" else client_error("SlowDown", 503, "Delete")
    _time_out_when(monkeypatch, lambda: False, sleep=Mock(side_effect=interrupt))
    client = storage._s3_client._client
    with (
        patch.object(client, "delete_object", side_effect=error),
        caplog.at_level(logging.WARNING, logger="txstore._s3_lock"),
        pytest.raises(interrupt),
        history_lock(storage),
    ):
        pass
    assert storage.exists(LOCK_FILENAME)
    assert f"delete {LOCK_FILENAME}" in caplog.text


def test_s3_lock_interrupted_acquired_log_releases(storage: StorageS3) -> None:
    def debug(msg: str, *args: object) -> None:
        if msg.startswith("Acquired"):
            raise KeyboardInterrupt

    with (
        patch.object(lock_mod.logger, "debug", side_effect=debug),
        pytest.raises(KeyboardInterrupt),
        history_lock(storage),
    ):
        pass  # pragma: no cover
    assert not storage.exists(LOCK_FILENAME)


@pytest.mark.parametrize(
    "stop",
    [
        pytest.param(None, id="read"),
        pytest.param(client_error("SlowDown", 503, "GetObject"), id="read-fails"),
        pytest.param(client_error("AccessDenied", 403, "GetObject"), id="read-refused"),
        pytest.param(KeyboardInterrupt(), id="interrupt"),
    ],
)
def test_s3_lock_landed_create_refused_is_read_back_or_warned_of(
    storage: StorageS3,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stop: BaseException | None,
) -> None:
    """The resend of a landed create answers 412: held once read, else warned of with the key."""
    client = storage._s3_client._client
    put = _land_then_fail(
        client.put_object, "IfNoneMatch", client_error("PreconditionFailed", 412, "PutObject")
    )
    _time_out_when(monkeypatch, lambda: True)
    with (
        patch.object(client, "put_object", side_effect=put) as puts,
        patch.object(client, "get_object", side_effect=stop or client.get_object),
        caplog.at_level(logging.WARNING, logger="txstore._s3_lock"),
        nullcontext() if stop is None else pytest.raises((StorageException, KeyboardInterrupt)),
        history_lock(storage),
    ):
        pass
    assert puts.call_count == 1
    assert storage.exists(LOCK_FILENAME) is (stop is not None)
    warnings = [m for m in caplog.messages if "Cannot tell" in m]
    assert len(warnings) == (stop is not None)
    assert all(f"delete {LOCK_FILENAME}" in m for m in warnings)
