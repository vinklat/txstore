"""`StorageS3`-specific transaction behavior: ACL carry-over and the batched reclaim.

The lifecycle every backend shares lives in `test_transactions.py`. moto keeps a source's ACL
on a server-side copy where real S3 resets it, so the ACL tests also spy on the ACL each copy
is made with.
"""

from __future__ import annotations

import io
import logging
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock, patch

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from helpers.s3 import (
    LONG_TAGS,
    bare_if_match_only,
    client_error,
    expired_lock_body,
    is_public,
    s3_bucket,
    s3_storage,
    set_default_acl,
    tag_object,
    tag_write_failures,
)
from helpers.storage import (
    abandon_transaction,
    commit_transaction,
    footmarks_of,
    iso_timestamp,
    seed_history,
    seed_old_and_new,
    transaction_record,
)

from txstore import (
    HistoryRetention,
    ObjectCannedACL,
    StorageException,
    StorageNotFoundException,
    StorageS3,
    Timestamp,
    TransactionHistory,
    TransactionModel,
    history_lock,
    maybe_transaction,
)

if TYPE_CHECKING:
    from mypy_boto3_s3.literals import StorageClassType


@pytest.fixture
def storage(moto_server: str) -> Iterator[StorageS3]:
    with s3_bucket(moto_server, name="test-txn") as s:
        yield s


def _raw_keys(s: StorageS3) -> set[str]:
    """Every key in the bucket (including footmarks), prefix stripped."""
    return set(s._obj_iter_rel_all())


def _hidden_keys(s: StorageS3) -> list[str]:
    return sorted(k for k in _raw_keys(s) if k.rsplit("/", 1)[-1].startswith("."))


def _copy_acls(storage: StorageS3) -> Any:
    """Spy on `S3Client.object_copy_from`; each call's ``args`` are its source and destination."""
    return patch.object(
        storage._s3_client, "object_copy_from", side_effect=storage._s3_client.object_copy_from
    )


# --------------------------------------------------------------------------- #
# ACL carry-over
# --------------------------------------------------------------------------- #


def test_commit_copies_the_put_footmark_with_the_requested_acl(storage: StorageS3) -> None:
    """A non-group canned ACL cannot be read back from grants, so the sidecar carries it."""
    storage.transaction_begin()
    storage.put("a.txt", b"x", acl="bucket-owner-full-control")

    with _copy_acls(storage) as spy:
        storage.transaction_commit()

    assert [c.args[0].write_acl for c in spy.call_args_list] == ["bucket-owner-full-control"]


def test_copy_in_a_transaction_uses_the_acl_recorded_for_the_staged_source(
    storage: StorageS3,
) -> None:
    storage.transaction_begin()
    storage.put("b.txt", b"x", acl="authenticated-read")

    with _copy_acls(storage) as spy:
        storage.copy("b.txt", "c.txt")

    assert [c.args[0].write_acl for c in spy.call_args_list] == ["authenticated-read"]


def test_copy_outside_a_transaction_derives_the_acl_from_the_source_grants(
    storage: StorageS3,
) -> None:
    storage.put("src.txt", b"data", acl="public-read")

    with _copy_acls(storage) as spy:
        storage.copy("src.txt", "dst.txt")

    assert [c.args[0].write_acl for c in spy.call_args_list] == ["public-read"]
    assert is_public(storage, "dst.txt")


@pytest.mark.parametrize("rewrite", ["put", "copy"])
def test_rewrite_without_acl_drops_the_recorded_acl(storage: StorageS3, rewrite: str) -> None:
    """A stale sidecar entry would widen the rewritten object to public at commit."""
    storage.put("private.txt", b"p")
    storage.transaction_begin()
    storage.put("a.txt", b"x", acl="public-read")
    if rewrite == "put":
        storage.put("a.txt", b"y")
    else:
        storage.copy("private.txt", "a.txt")
    storage.transaction_commit()
    assert not is_public(storage, "a.txt")


def test_commit_put_preserves_public_read_acl(storage: StorageS3) -> None:
    storage.transaction_begin()
    storage.put("a.txt", b"x", acl="public-read")
    storage.transaction_commit()
    assert is_public(storage, "a.txt")


def test_commit_put_stream_preserves_public_read_acl(storage: StorageS3) -> None:
    storage.transaction_begin()
    storage.put_stream("s.txt", io.BytesIO(b"x"), acl="public-read")
    storage.transaction_commit()
    assert is_public(storage, "s.txt")


def test_revert_restores_public_read_acl_after_modify(storage: StorageS3) -> None:
    storage.put("a.txt", b"orig", acl="public-read")
    txn = storage.transaction_begin()
    storage.put("a.txt", b"changed", acl="public-read")
    storage.transaction_commit()
    assert is_public(storage, "a.txt")

    storage.transaction_revert(txn)
    assert storage.get("a.txt") == b"orig"
    assert is_public(storage, "a.txt")


def test_revert_restores_public_read_acl_after_delete(storage: StorageS3) -> None:
    storage.put("a.txt", b"orig", acl="public-read")
    txn = storage.transaction_begin()
    storage.delete("a.txt")
    storage.transaction_commit()
    assert not storage.exists("a.txt")

    storage.transaction_revert(txn)
    assert storage.exists("a.txt")
    assert is_public(storage, "a.txt")


def test_add_metadata_records_an_explicit_acl_for_commit(storage: StorageS3) -> None:
    """A non-group ACL only the sidecar carries reaches the commit copy of the staged rewrite."""
    storage.put("a.txt", b"x")

    storage.transaction_begin()
    storage.add_metadata("a.txt", {"k": "v"}, acl="bucket-owner-full-control")

    with _copy_acls(storage) as spy:
        storage.transaction_commit()

    assert [c.args[0].write_acl for c in spy.call_args_list] == ["bucket-owner-full-control"]


def test_add_metadata_preserves_source_acl_without_explicit_acl(
    storage: StorageS3,
) -> None:
    """Even without re-passing acl, the source's public-read survives commit."""
    storage.put("a.txt", b"x", acl="public-read")

    storage.transaction_begin()
    storage.add_metadata("a.txt", {"k": "v"})
    storage.transaction_commit()

    assert is_public(storage, "a.txt")


def test_add_metadata_keeps_the_acl_a_staged_put_recorded(storage: StorageS3) -> None:
    """A non-group ACL only the sidecar carries survives a later rewrite without `acl`."""
    storage.transaction_begin()
    storage.put("a.txt", b"x", acl="bucket-owner-full-control")
    storage.add_metadata("a.txt", {"k": "v"})

    with _copy_acls(storage) as spy:
        storage.transaction_commit()

    assert [c.args[0].write_acl for c in spy.call_args_list] == ["bucket-owner-full-control"]


@pytest.mark.parametrize("storage_class", ["GLACIER", "DEEP_ARCHIVE"])
def test_a_restored_archive_object_reverts_from_its_backup(
    storage: StorageS3, storage_class: StorageClassType
) -> None:
    """A backup copied into the archive class could not be copied back until restored."""
    client = storage._s3_client._client
    full = storage._obj_full("a.txt")
    client.put_object(Bucket=storage.bucket, Key=full, Body=b"orig", StorageClass=storage_class)
    client.restore_object(Bucket=storage.bucket, Key=full, RestoreRequest={"Days": 1})

    txn = storage.transaction_begin()
    storage.put("a.txt", b"new")
    storage.transaction_commit()
    storage.transaction_revert(txn)

    assert storage.get("a.txt") == b"orig"


def test_add_metadata_in_a_transaction_keeps_the_storage_headers(storage: StorageS3) -> None:
    """The backup, staged, and commit copies each pass the storage headers on again."""
    client = storage._s3_client._client
    full = storage._obj_full("a.txt")
    client.put_object(
        Bucket=storage.bucket,
        Key=full,
        Body=b"x",
        StorageClass="STANDARD_IA",
        WebsiteRedirectLocation="/elsewhere",
    )

    storage.transaction_begin()
    storage.add_metadata("a.txt", {"k": "v"})
    storage.transaction_commit()

    head = client.head_object(Bucket=storage.bucket, Key=full)
    assert (head.get("StorageClass"), head.get("WebsiteRedirectLocation")) == (
        "STANDARD_IA",
        "/elsewhere",
    )
    assert storage.get_metadata("a.txt") == {"k": "v"}


@pytest.mark.parametrize(
    "rewrite",
    [
        pytest.param(lambda s: s.add_metadata("a.txt", {"k": "v"}), id="add"),
        pytest.param(lambda s: s.delete_metadata("a.txt"), id="clear"),
        pytest.param(lambda s: s.delete_metadata_fields("a.txt", ["old"]), id="fields"),
    ],
)
@pytest.mark.parametrize("default", [None, "private"], ids=["no-default", "private-default"])
def test_metadata_rewrite_outside_a_transaction_keeps_a_public_acl(
    moto_server: str, default: ObjectCannedACL | None, rewrite: Callable[[StorageS3], object]
) -> None:
    """Outside a transaction no commit copy re-applies the ACL, so the rewrite must keep it."""
    with s3_bucket(moto_server, default_acl=default) as storage:
        storage.put("a.txt", b"x", metadata={"old": "1"}, acl="public-read")
        rewrite(storage)

        assert is_public(storage, "a.txt")


@pytest.mark.parametrize("in_transaction", [False, True], ids=["direct", "staged"])
def test_add_metadata_keeps_a_private_acl_under_a_public_default(
    moto_server: str, in_transaction: bool
) -> None:
    """A metadata change is no content write: the default ACL never widens the object."""
    with s3_bucket(moto_server, default_acl="public-read") as storage:
        storage.put("a.txt", b"x", acl="private")
        if in_transaction:
            storage.transaction_begin()
        storage.add_metadata("a.txt", {"k": "v"})
        if in_transaction:
            storage.transaction_commit()

        assert not is_public(storage, "a.txt")
        assert storage.get_metadata("a.txt")["k"] == "v"


def test_a_failed_add_metadata_records_no_acl(storage: StorageS3) -> None:
    """The ACL of a rewrite that never landed must not reach the object at commit."""
    storage.put("a.txt", b"x")
    storage.transaction_begin()
    with (
        patch.object(
            storage._s3_client, "object_rewrite_metadata", side_effect=client_error("InternalError")
        ),
        pytest.raises(StorageException, match="Error writing metadata a.txt"),
    ):
        storage.add_metadata("a.txt", {"k": "v"}, acl="public-read")
    storage.transaction_commit()

    assert not is_public(storage, "a.txt")


def _stage_public(storage: StorageS3) -> str:
    """Begin a transaction staging ``pub.bin`` public-read; return its footmark's key."""
    storage.transaction_begin()
    storage.put("pub.bin", b"public", acl="public-read")
    [footmark] = _hidden_keys(storage)
    return storage._obj_full(footmark)


def _tag_long(storage: StorageS3, key: str) -> None:
    """Give the object at full `key` tags, so a multipart copy of it writes them late."""
    tag_object(storage._s3_client._client, storage.bucket, key, LONG_TAGS)


def _fail_late_tags(m: pytest.MonkeyPatch, storage: StorageS3, failure: BaseException) -> None:
    """Make every copy multipart, its late tag write raising `failure`."""
    m.setattr("txstore._s3_client.LARGE_OBJECT_THRESHOLD", 1)

    def refuse(**_: object) -> None:
        raise failure

    m.setattr(storage._s3_client._client, "put_object_tagging", refuse)


@pytest.mark.parametrize("failure", tag_write_failures())
def test_a_copy_failing_its_late_tag_write_records_the_acl_it_landed_with(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """The copy replaced the staged public bytes, so commit must not re-apply their ACL."""
    storage.put("private.bin", b"PRIVATE", acl="private")
    _tag_long(storage, storage._obj_full("private.bin"))
    footmark = _stage_public(storage)
    with monkeypatch.context() as m:
        _fail_late_tags(m, storage, failure)
        with pytest.raises(StorageException):
            storage.copy("private.bin", "pub.bin")
    set_default_acl(storage._s3_client._client, storage.bucket, footmark)

    with _copy_acls(storage) as spy:
        storage.transaction_commit()

    assert [c.args[0].write_acl for c in spy.call_args_list] == [None]
    assert storage.get("pub.bin") == b"PRIVATE"
    assert not is_public(storage, "pub.bin")


def test_a_late_tag_failure_outside_a_transaction_records_no_acl(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sidecar is kept only while a transaction is active, failed copies included."""
    storage.put("pub.bin", b"public", acl="public-read")
    _tag_long(storage, storage._obj_full("pub.bin"))
    with monkeypatch.context() as m:
        _fail_late_tags(m, storage, client_error("AccessDenied", 403, op="PutObjectTagging"))
        with pytest.raises(StorageException):
            storage.copy("pub.bin", "new.bin")
    assert storage._acls == {}


def test_a_staged_delete_drops_the_acl_recorded_for_the_footmark(storage: StorageS3) -> None:
    storage.transaction_begin()
    storage.put("a.txt", b"x", acl="public-read")
    storage.delete("a.txt")
    assert storage._acls == {}


def test_a_new_copy_destination_removed_after_its_late_tag_failure_keeps_no_acl(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The failed copy's footmark is removed, so the ACL recorded for it goes with it."""
    footmark = _stage_public(storage)
    _tag_long(storage, footmark)
    with monkeypatch.context() as m:
        _fail_late_tags(m, storage, client_error("AccessDenied", 403, op="PutObjectTagging"))
        with pytest.raises(StorageException):
            storage.copy("pub.bin", "new.bin")
    assert not storage.exists("new.bin")
    assert storage._acls == {footmark: "public-read"}


@pytest.mark.parametrize("failure", tag_write_failures())
def test_a_copy_failing_its_late_tag_write_records_the_acl_recorded_for_its_source(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """A non-group ACL only the sidecar carries reaches the commit copy of the landed copy."""
    _stage_public(storage)
    storage.put("src.bin", b"SRC", acl="bucket-owner-full-control")
    [src_footmark] = [key for key in _hidden_keys(storage) if "src.bin" in key]
    _tag_long(storage, storage._obj_full(src_footmark))
    with monkeypatch.context() as m:
        _fail_late_tags(m, storage, failure)
        with pytest.raises(StorageException):
            storage.copy("src.bin", "pub.bin")

    with _copy_acls(storage) as spy:
        storage.transaction_commit()

    acls = {c.args[1]: c.args[0].write_acl for c in spy.call_args_list}
    assert acls[storage._obj_full("pub.bin")] == "bucket-owner-full-control"


@pytest.mark.parametrize("failure", tag_write_failures())
@pytest.mark.parametrize(
    ("acl", "committed", "public"),
    [
        pytest.param("private", "private", False, id="explicit"),
        pytest.param(None, "public-read", True, id="none-keeps-the-recorded"),
    ],
)
def test_add_metadata_failing_its_late_tag_write_records_only_an_explicit_acl(
    storage: StorageS3,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
    acl: ObjectCannedACL | None,
    committed: str,
    public: bool,
) -> None:
    """A rewrite that landed private must not be widened back; one without `acl` keeps it."""
    footmark = _stage_public(storage)
    _tag_long(storage, footmark)
    with monkeypatch.context() as m:
        _fail_late_tags(m, storage, failure)
        with pytest.raises(StorageException, match="Error writing metadata pub.bin"):
            storage.add_metadata("pub.bin", {"k": "v"}, acl=acl)

    with _copy_acls(storage) as spy:
        storage.transaction_commit()

    assert [c.args[0].write_acl for c in spy.call_args_list] == [committed]
    assert is_public(storage, "pub.bin") is public


# Interrupts a caller may catch before committing by hand; `maybe_transaction` discards on them.
_INTERRUPTS = [
    pytest.param(KeyboardInterrupt, id="keyboard-interrupt"),
    pytest.param(SystemExit, id="system-exit"),
]


@pytest.mark.parametrize("interrupt", _INTERRUPTS)
def test_a_copy_interrupted_in_its_late_tag_write_drops_the_stale_acl(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, interrupt: type[BaseException]
) -> None:
    """The copy replaced the staged public bytes, so commit must not re-apply their ACL."""
    storage.put("private.bin", b"PRIVATE", acl="private")
    _tag_long(storage, storage._obj_full("private.bin"))
    footmark = _stage_public(storage)
    with monkeypatch.context() as m:
        _fail_late_tags(m, storage, interrupt())
        with pytest.raises(interrupt):
            storage.copy("private.bin", "pub.bin")
    set_default_acl(storage._s3_client._client, storage.bucket, footmark)

    with _copy_acls(storage) as spy:
        storage.transaction_commit()

    assert [c.args[0].write_acl for c in spy.call_args_list] == [None]
    assert storage.get("pub.bin") == b"PRIVATE"
    assert not is_public(storage, "pub.bin")


@pytest.mark.parametrize("interrupt", _INTERRUPTS)
def test_add_metadata_interrupted_in_its_late_tag_write_drops_the_stale_acl(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, interrupt: type[BaseException]
) -> None:
    """A rewrite that may have landed private must not be widened back by the old entry."""
    footmark = _stage_public(storage)
    _tag_long(storage, footmark)
    with monkeypatch.context() as m:
        _fail_late_tags(m, storage, interrupt())
        with pytest.raises(interrupt):
            storage.add_metadata("pub.bin", {"k": "v"}, acl="private")

    with _copy_acls(storage) as spy:
        storage.transaction_commit()

    assert [c.args[0].write_acl for c in spy.call_args_list] == [None]
    assert not is_public(storage, "pub.bin")


def test_a_copy_failing_before_it_landed_drops_the_destination_acl(storage: StorageS3) -> None:
    """Whether a failed copy landed is unknown, so commit reads the destination's own grants."""
    footmark = _stage_public(storage)
    storage.put("src.bin", b"SRC")
    refused = client_error("AccessDenied", 403, op="CopyObject")

    with (
        patch.object(storage._s3_client._client, "copy_object", side_effect=refused),
        pytest.raises(StorageException),
    ):
        storage.copy("src.bin", "pub.bin")

    assert footmark not in storage._acls
    storage.transaction_commit()
    assert is_public(storage, "pub.bin")


# The source is staged without an ACL, so its preparation reads the source's ACL too.
@pytest.mark.parametrize("read", ["object_copy_source", "object_get_acl"])
def test_a_copy_failing_its_source_read_keeps_the_destination_acl(
    storage: StorageS3, read: str
) -> None:
    """A failed source HEAD or ACL read writes nothing, so commit still applies the staged ACL."""
    storage.transaction_begin()
    storage.put("pub.bin", b"staged", acl="bucket-owner-full-control")
    [footmark] = _hidden_keys(storage)
    storage.put("src.bin", b"SRC")
    unavailable = client_error("ServiceUnavailable", 503)

    with (
        patch.object(storage._s3_client, read, side_effect=unavailable),
        pytest.raises(StorageException),
    ):
        storage.copy("src.bin", "pub.bin")

    assert storage._acls[storage._obj_full(footmark)] == "bucket-owner-full-control"
    with _copy_acls(storage) as spy:
        storage.transaction_commit()

    acls = {c.args[1]: c.args[0].write_acl for c in spy.call_args_list}
    assert acls[storage._obj_full("pub.bin")] == "bucket-owner-full-control"
    assert storage.get("pub.bin") == b"staged"


def _copy_or_rewrite(storage: StorageS3, call: str) -> None:
    """Copy onto staged ``pub.bin``, or rewrite its metadata with the ACL it was staged with."""
    if call == "copy":
        storage.copy("src.bin", "pub.bin")
    else:
        storage.add_metadata("pub.bin", {"k": "v"}, acl="bucket-owner-full-control")


def _fail_large_copy_call(m: pytest.MonkeyPatch, storage: StorageS3, op: str) -> None:
    """Make every copy multipart, and its client call `op` refuse with a 503."""
    m.setattr("txstore._s3_client.LARGE_OBJECT_THRESHOLD", 1)
    unavailable = client_error("ServiceUnavailable", 503, op=op)
    m.setattr(storage._s3_client._client, op, Mock(side_effect=unavailable))


@pytest.mark.parametrize("call", ["copy", "add_metadata"])
@pytest.mark.parametrize(
    "op", ["get_object_tagging", "create_multipart_upload", "upload_part_copy"]
)
def test_a_large_copy_failing_before_its_completion_keeps_the_destination_acl(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, call: str, op: str
) -> None:
    """Nothing reaches the destination before the completion, so commit applies the staged ACL."""
    storage.transaction_begin()
    storage.put("pub.bin", b"staged", acl="bucket-owner-full-control")
    [footmark] = _hidden_keys(storage)
    storage.put("src.bin", b"SRC")
    with monkeypatch.context() as m:
        _fail_large_copy_call(m, storage, op)
        with pytest.raises(StorageException):
            _copy_or_rewrite(storage, call)

    assert storage._acls[storage._obj_full(footmark)] == "bucket-owner-full-control"
    with _copy_acls(storage) as spy:
        storage.transaction_commit()

    acls = {c.args[1]: c.args[0].write_acl for c in spy.call_args_list}
    assert acls[storage._obj_full("pub.bin")] == "bucket-owner-full-control"
    assert storage.get("pub.bin") == b"staged"


@pytest.mark.parametrize("call", ["copy", "add_metadata"])
def test_a_large_copy_failing_its_completion_drops_the_destination_acl(
    storage: StorageS3, monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    """A failed completion not shown to have landed may have, so the staged entry goes."""
    storage.transaction_begin()
    storage.put("pub.bin", b"staged", acl="bucket-owner-full-control")
    [footmark] = _hidden_keys(storage)
    storage.put("src.bin", b"SRC")
    with monkeypatch.context() as m:
        _fail_large_copy_call(m, storage, "complete_multipart_upload")
        with pytest.raises(StorageException):
            _copy_or_rewrite(storage, call)

    assert storage._obj_full(footmark) not in storage._acls


def test_a_copy_refused_with_a_412_after_it_landed_drops_the_destination_acl(
    storage: StorageS3,
) -> None:
    """A resent copy meets a 412 once the first landed, so the staged public entry must go."""
    footmark = _stage_public(storage)
    storage.put("src.bin", b"PRIVATE", acl="private")
    client = storage._s3_client._client
    real = client.copy_object

    def landed_then_refused(**kwargs: Any) -> object:
        real(**kwargs)
        raise client_error("PreconditionFailed", 412, op="CopyObject")

    with (
        patch.object(client, "copy_object", side_effect=landed_then_refused),
        pytest.raises(StorageException) as info,
    ):
        storage.copy("src.bin", "pub.bin")

    assert isinstance(info.value.__cause__, OSError)
    assert footmark not in storage._acls
    storage.transaction_commit()
    assert storage.get("pub.bin") == b"PRIVATE"
    assert not is_public(storage, "pub.bin")


def test_transaction_forget_batches_the_s3_deletes(storage: StorageS3) -> None:
    """Every footmark of a reclaim goes out in one `DeleteObjects` call, not one delete per key."""
    first = commit_transaction(storage, "a.deb")
    second = commit_transaction(storage, "b.deb")
    client = storage._s3_client._client

    with (
        patch.object(client, "delete_objects", side_effect=client.delete_objects) as many,
        patch.object(client, "delete_object", side_effect=client.delete_object) as one,
    ):
        removed = storage.transaction_forget([first, second])

    assert many.call_count == 1
    assert one.call_count == 0
    assert len(removed) == 2
    hidden = _hidden_keys(storage)
    for model in (first, second):
        assert not footmarks_of(hidden, model)


def test_transaction_discard_batches_the_s3_deletes(storage: StorageS3) -> None:
    """A discard is reclamation of its own footmarks: one `DeleteObjects`, no per-key delete."""
    storage.put("old.deb", b"old")
    storage.transaction_begin()
    for name in ("old.deb", "a.deb", "b.deb"):
        storage.put(name, b"staged")
    client = storage._s3_client._client
    s3 = storage._s3_client

    with (
        patch.object(client, "delete_objects", side_effect=client.delete_objects) as many,
        patch.object(s3, "object_delete", side_effect=s3.object_delete) as one,
    ):
        storage.transaction_discard()

    assert many.call_count == 1
    assert one.call_count == 0
    assert _hidden_keys(storage) == []
    assert storage.get("old.deb") == b"old"


def test_reclaim_delete_many_chunks_at_the_s3_limit(storage: StorageS3) -> None:
    """1001 keys need two requests; a missing key deletes as a success, as on S3."""
    rels = [f".x.{i}" for i in range(1001)]
    client = storage._s3_client._client

    with patch.object(client, "delete_objects", side_effect=client.delete_objects) as many:
        removed, failed = storage._obj_reclaim_delete_many(rels)

    assert [len(c.kwargs["Delete"]["Objects"]) for c in many.call_args_list] == [1000, 1]
    # moto ignores `Quiet`; on S3 a quiet response lists no `Deleted` key at all.
    assert all(c.kwargs["Delete"]["Quiet"] is False for c in many.call_args_list)
    assert sorted(removed) == sorted(rels)
    assert failed == []


def test_reclaim_delete_many_reports_a_key_the_response_omits_as_failed(
    storage: StorageS3,
) -> None:
    """A key in neither `Deleted` nor `Errors` is not assumed gone → STORAGE.md."""
    client = storage._s3_client._client
    with patch.object(client, "delete_objects", return_value={"Deleted": [], "Errors": []}):
        removed, failed = storage._obj_reclaim_delete_many([".x.1"])

    assert removed == []
    assert failed == [(".x.1", "missing from DeleteObjects response")]


def _check_refusing_and_losing(storage: StorageS3) -> AbstractContextManager[Any]:
    """Patch the footmark check to refuse `.x.refused` and report `.x.gone` as vanished."""
    checked = storage._obj_checked_footmark

    def check(rel: str) -> str:
        if rel == ".x.refused":
            raise StorageException("refused")
        if rel == ".x.gone":
            raise StorageNotFoundException("gone")
        return checked(rel)

    return patch.object(storage, "_obj_checked_footmark", side_effect=check)


@pytest.mark.parametrize("batch", ["deletes", "fails"])
def test_reclaim_delete_many_resolves_every_key_through_the_footmark_check(
    storage: StorageS3, batch: str
) -> None:
    """The batch, and its per-key fallback, delete what `_reclaim_footmark` would, once each."""
    storage.put(".x.refused", b"keep")
    storage.put(".x.ok", b"drop")
    client = storage._s3_client._client
    outcome = ConnectionResetError("reset") if batch == "fails" else client.delete_objects

    with (
        _check_refusing_and_losing(storage),
        patch.object(client, "delete_objects", side_effect=outcome),
    ):
        removed, failed = storage._obj_reclaim_delete_many([".x.refused", ".x.gone", ".x.ok"])

    assert sorted(removed) == [".x.gone", ".x.ok"]
    assert failed == [(".x.refused", "refused")]
    assert storage.get(".x.refused") == b"keep"


def test_reclaim_delete_many_sends_no_request_for_a_chunk_with_no_live_key(
    storage: StorageS3,
) -> None:
    """S3 rejects an empty ``DeleteObjects``, so a chunk the check emptied is skipped."""
    client = storage._s3_client._client
    with (
        _check_refusing_and_losing(storage),
        patch.object(client, "delete_objects", side_effect=client.delete_objects) as many,
    ):
        removed, failed = storage._obj_reclaim_delete_many([".x.gone"])

    assert many.call_count == 0
    assert (removed, failed) == ([".x.gone"], [])


def test_reclaim_delete_many_ignores_a_key_outside_the_chunk(storage: StorageS3) -> None:
    """A response entry for a key the chunk never sent is neither removed nor failed."""
    client = storage._s3_client._client
    response = {
        "Deleted": [{"Key": ".x.1"}, {"Key": ".stray"}],
        "Errors": [{"Key": ".other", "Code": "AccessDenied", "Message": "denied"}],
    }
    with patch.object(client, "delete_objects", return_value=response):
        removed, failed = storage._obj_reclaim_delete_many([".x.1"])

    assert removed == [".x.1"]
    assert failed == []


def test_prune_leaves_a_key_the_batch_rejects_for_the_orphan_sweep(
    storage: StorageS3, caplog: pytest.LogCaptureFixture
) -> None:
    """A per-key `Errors` entry is a failure: logged, kept out of the result, swept later."""
    old = storage.transaction_begin()
    storage.put("old.deb", b"payload")
    storage.put("old2.deb", b"payload")
    storage.transaction_commit()
    new = commit_transaction(storage, "new.deb")
    seed_history(storage, [transaction_record(old), transaction_record(new)])
    doomed = footmarks_of(_hidden_keys(storage), old)
    stubborn = doomed[0]
    client = storage._s3_client._client
    real = client.delete_objects

    def inject(**kwargs: Any) -> Any:
        delete = kwargs["Delete"]
        assert isinstance(delete, dict)
        objects = [o for o in delete["Objects"] if o["Key"] != stubborn]
        resp = real(Bucket=kwargs["Bucket"], Delete={"Objects": objects, "Quiet": False})
        resp.setdefault("Errors", []).append(
            {"Key": stubborn, "Code": "AccessDenied", "Message": "denied"}
        )
        return resp

    history = TransactionHistory(storage)
    later = datetime.now(UTC) + timedelta(days=400)
    with (
        caplog.at_level(logging.WARNING),
        patch.object(client, "delete_objects", side_effect=inject),
    ):
        result = history.prune(HistoryRetention(keep=1, max_age_days=90), now=later)

    assert stubborn in _raw_keys(storage)
    assert result.footmark_paths == doomed[1:]
    assert "Failed to remove footmark" in caplog.text
    assert "resisted removal" in caplog.text
    assert [m.id for m in history.load()] == [new.id]
    preview = history.prune(HistoryRetention(keep=1, max_age_days=90), orphans=True, dry_run=True)
    assert preview.orphans == [stubborn]


@pytest.mark.parametrize(
    "boom",
    [
        client_error("InternalError", op="DeleteObjects"),
        EndpointConnectionError(endpoint_url="http://s3"),
        ConnectionResetError("reset"),
    ],
    ids=["client-error", "botocore-error", "os-error"],
)
def test_reclaim_falls_back_to_single_deletes_when_the_batch_call_fails(
    storage: StorageS3, boom: Exception
) -> None:
    model = storage.transaction_begin()
    storage.put("a.deb", b"payload")
    storage.put("b.deb", b"payload")
    storage.transaction_commit()
    client = storage._s3_client._client

    with (
        patch.object(client, "delete_objects", side_effect=boom),
        patch.object(client, "delete_object", side_effect=client.delete_object) as one,
    ):
        removed = storage.transaction_forget([model])

    assert len(removed) == 2
    assert one.call_count == 2
    assert not footmarks_of(_hidden_keys(storage), model)


def test_reclaim_delete_many_strips_the_prefix(moto_server: str) -> None:
    """Returned paths are relative, as the caller passed them, not prefixed keys."""
    with s3_bucket(moto_server, name="test-txn", prefix="repo") as prefixed:
        model = commit_transaction(prefixed, "a.deb")
        removed = prefixed.transaction_forget([model])

        assert removed
        assert not [rel for rel in removed if rel.startswith("repo/")]
        assert not footmarks_of(prefixed._obj_iter_rel_all(), model)


def test_prune_rewrites_history_and_reclaims_footmarks_on_s3(storage: StorageS3) -> None:
    old, new = seed_old_and_new(storage)
    history = TransactionHistory(storage)
    later = datetime.now(UTC) + timedelta(days=400)

    result = history.prune(HistoryRetention(keep=1, max_age_days=90), now=later)

    assert [m.id for m in result.records] == [old.id]
    assert result.orphans == []
    hidden = _hidden_keys(storage)
    assert footmarks_of(hidden, old) == []
    assert footmarks_of(hidden, new)
    assert [m.id for m in history.load()] == [new.id]
    # The S3 lock is released by deleting its object.
    assert ".transactions.lock" not in _raw_keys(storage)
    # Pruning is not a revert: the committed object stays.
    assert storage.get("old.deb") == b"old"


def test_maybe_transaction_prunes_under_the_lock_on_s3(storage: StorageS3) -> None:
    """Auto-prune reuses the commit's listing and holds the S3 lock it took for the commit."""
    # A frozen begin timestamp ages the record while its tokens still regenerate.
    with patch(
        "txstore.transaction.now_timestamp", return_value=Timestamp.from_json(iso_timestamp(400))
    ):
        with maybe_transaction(storage):
            storage.put("old.deb", b"old")
    old = TransactionHistory(storage).load()[0]
    assert footmarks_of(_hidden_keys(storage), old)
    lock_held: list[bool] = []
    real_forget = storage.transaction_forget

    def forget(*args: Any, **kwargs: Any) -> list[str]:
        lock_held.append(".transactions.lock" in _raw_keys(storage))
        return real_forget(*args, **kwargs)

    with patch.object(storage, "transaction_forget", side_effect=forget):
        with maybe_transaction(storage, HistoryRetention(keep=1, max_age_days=90)):
            storage.put("new.deb", b"new")

    assert lock_held == [True]
    assert [m.id for m in TransactionHistory(storage).load()] == [old.id + 1]
    assert footmarks_of(_hidden_keys(storage), old) == []
    assert ".transactions.lock" not in _raw_keys(storage)


def test_a_root_locked_by_this_thread_is_refused_at_once_on_s3(
    storage: StorageS3, moto_server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A nested acquire through a second instance fails at once, not after the acquire timeout.

    Each acquire writes a fresh owner id, so the lock object alone never recognises its holder.
    """
    monkeypatch.setattr("txstore._s3_lock.LOCK_ACQUIRE_TIMEOUT_S", 1.0)
    nested = s3_storage(moto_server, storage.bucket)

    with maybe_transaction(storage):
        storage.put("a.deb", b"a")
        with pytest.raises(StorageException, match="this thread already holds"):
            with maybe_transaction(nested):
                pass

    assert [m.id for m in TransactionHistory(storage).load()] == [1]
    assert ".transactions.lock" not in _raw_keys(storage)


def test_prune_with_orphans_sweeps_residue_on_s3(storage: StorageS3) -> None:
    recorded = commit_transaction(storage, "kept.deb")
    seed_history(storage, [transaction_record(recorded)])
    crashed = storage.transaction_begin()
    storage.put("ghost.deb", b"lost")
    abandon_transaction(storage)

    result = TransactionHistory(storage).prune(
        HistoryRetention(keep=1, max_age_days=90), orphans=True
    )

    assert result.records == []
    assert result.orphans
    hidden = _hidden_keys(storage)
    assert footmarks_of(hidden, crashed) == []
    assert footmarks_of(hidden, recorded)


# --------------------------------------------------------------------------- #
# Real client errors through the overlay
# --------------------------------------------------------------------------- #


def test_commit_maps_a_client_error_and_stays_retryable(storage: StorageS3) -> None:
    """A real botocore failure, not only an injected primitive one, crosses the overlay."""
    storage.transaction_begin()
    storage.put("a.txt", b"v")
    client = storage._s3_client._client

    with (
        patch.object(client, "copy_object", side_effect=client_error("AccessDenied", 403)),
        pytest.raises(StorageException, match="Failed to commit PUT") as raised,
    ):
        storage.transaction_commit()

    assert type(raised.value) is StorageException
    assert isinstance(raised.value.__cause__, ClientError)
    assert storage.in_transaction()
    assert storage.transaction_commit() is True
    assert not storage.in_transaction()
    assert storage.get("a.txt") == b"v"


def _commit_delete(s: StorageS3) -> Callable[[], object]:
    s.put("a.txt", b"v")
    s.transaction_begin()
    s.delete("a.txt")
    return s.transaction_commit


def _revert_restore(s: StorageS3) -> Callable[[], object]:
    s.put("a.txt", b"orig")
    model = commit_transaction(s, "a.txt", b"new")
    return lambda: s.transaction_revert(model)


def _revert_created(s: StorageS3) -> Callable[[], object]:
    model = commit_transaction(s, "new.txt")
    return lambda: s.transaction_revert(model)


def _discard(s: StorageS3) -> Callable[[], object]:
    s.transaction_begin()
    s.put("a.txt", b"v")
    return s.transaction_discard


def _stage_backup(s: StorageS3) -> Callable[[], object]:
    s.put("a.txt", b"orig")
    s.transaction_begin()
    return lambda: s.put("a.txt", b"new")


def _committed_delete(s: StorageS3, result: object) -> bool:
    return result is True and not s.in_transaction() and not s.exists("a.txt")


def _restored(s: StorageS3, _result: object) -> bool:
    return s.get("a.txt") == b"orig" and s.hidden_objects() == []


def _created_removed(s: StorageS3, _result: object) -> bool:
    return not s.exists("new.txt") and s.hidden_objects() == []


def _discarded(s: StorageS3, _result: object) -> bool:
    return not s.in_transaction() and s.hidden_objects() == [] and not s.exists("a.txt")


def _staged(s: StorageS3, _result: object) -> bool:
    return s.in_transaction() and s.get("a.txt") == b"new"


@pytest.mark.parametrize(
    ("arrange", "calls", "message", "was_active", "settled"),
    [
        pytest.param(
            _commit_delete,
            ["delete_object"],
            "Failed to commit DELETE",
            True,
            _committed_delete,
            id="commit-delete",
        ),
        pytest.param(
            _revert_restore,
            ["copy_object"],
            "Failed to restore",
            False,
            _restored,
            id="revert-restore",
        ),
        pytest.param(
            _revert_created,
            ["delete_object"],
            "Failed to remove newly created",
            False,
            _created_removed,
            id="revert-created",
        ),
        pytest.param(
            _discard,
            ["delete_objects", "delete_object"],
            "Failed to remove footmark",
            True,
            _discarded,
            id="discard",
        ),
        pytest.param(
            _stage_backup,
            ["copy_object"],
            "Failed to create backup",
            True,
            _staged,
            id="stage-backup",
        ),
    ],
)
def test_client_error_on_a_transaction_path_is_chained_and_retryable(
    storage: StorageS3,
    arrange: Callable[[StorageS3], Callable[[], object]],
    calls: list[str],
    message: str,
    was_active: bool,
    settled: Callable[[StorageS3, object], bool],
) -> None:
    """The S3 primitive runs on each path, so a real botocore error crosses `_wrap` unchanged."""
    operation = arrange(storage)
    client = storage._s3_client._client
    boom = client_error("SlowDown", 503)

    with ExitStack() as stack:
        for call in calls:
            stack.enter_context(patch.object(client, call, side_effect=boom))
        with pytest.raises(StorageException, match=message) as raised:
            operation()

    assert type(raised.value) is StorageException
    assert raised.value.__cause__ is boom
    if was_active:
        assert storage.in_transaction()
    # The retry must finish the job, not merely stop raising.
    assert settled(storage, operation())


def test_direct_delete_maps_a_client_error(storage: StorageS3) -> None:
    storage.put("a.txt", b"v")
    client = storage._s3_client._client

    with (
        patch.object(client, "delete_object", side_effect=client_error("AccessDenied", 403)),
        pytest.raises(StorageException, match="Failed to delete a.txt") as raised,
    ):
        storage.delete("a.txt")

    assert isinstance(raised.value.__cause__, ClientError)
    assert storage.exists("a.txt")


# --------------------------------------------------------------------------- #
# A writer lock lost while held
# --------------------------------------------------------------------------- #


def _lose_lock(storage: StorageS3) -> None:
    """Let a peer take the lock *storage* holds, and its next renewal find out."""
    held = storage._held_lock
    assert held is not None
    storage._obj_put_reserved(".transactions.lock", expired_lock_body("peer"))
    held._renew()


def _lose_lock_after(storage: StorageS3, owner: object, name: str) -> Any:
    """Patch method *name* of *owner* to run, then lose the lock."""
    real = getattr(owner, name)

    def call(*args: Any, **kwargs: Any) -> Any:
        result = real(*args, **kwargs)
        _lose_lock(storage)
        return result

    return patch.object(owner, name, side_effect=call)


def test_lock_lost_in_the_body_discards_the_transaction(storage: StorageS3) -> None:
    with (
        _lose_lock_after(storage, storage, "put"),
        pytest.raises(StorageException, match="Lost S3 history lock"),
        maybe_transaction(storage),
    ):
        storage.put("a.deb", b"a")
    # Only the peer's lock is left: no original, no footmark, no history.
    assert _raw_keys(storage) == {".transactions.lock"}
    assert storage._held_lock is None


def test_lock_lost_while_commit_lists_writes_no_original(storage: StorageS3) -> None:
    with (
        _lose_lock_after(storage, storage, "_categorize"),
        pytest.raises(StorageException, match="Lost S3 history lock"),
        maybe_transaction(storage),
    ):
        storage.put("a.deb", b"a")
    assert not storage.exists("a.deb")
    assert TransactionHistory(storage).load() == []


def test_lock_lost_before_the_history_write_keeps_the_peers_records(storage: StorageS3) -> None:
    """The history read at the start is stale by then; writing it back would drop the peer's."""
    peer = {"id": 1, "timestamp": iso_timestamp(0)}
    real = storage._commit_listed

    def commit() -> Any:
        result = real()
        seed_history(storage, [peer])
        _lose_lock(storage)
        return result

    with (
        patch.object(storage, "_commit_listed", side_effect=commit),
        pytest.raises(StorageException, match="Lost S3 history lock"),
        maybe_transaction(storage),
    ):
        storage.put("a.deb", b"a")
    (record,) = TransactionHistory(storage).load()
    assert record.timestamp.to_json() == peer["timestamp"]


@pytest.mark.parametrize("operation", ["revert", "prune", "dry-run"])
def test_lock_lost_before_a_revert_or_prune_changes_nothing(
    storage: StorageS3, operation: str
) -> None:
    seed_old_and_new(storage)
    history = TransactionHistory(storage)
    later = datetime.now(UTC) + timedelta(days=400)
    prune = partial(history.prune, HistoryRetention(keep=1, max_age_days=90), now=later)
    run: dict[str, Callable[[], object]] = {
        "revert": history.revert_last,
        "prune": prune,
        "dry-run": partial(prune, dry_run=True),
    }
    before = _raw_keys(storage)
    with (
        _lose_lock_after(storage, history, "load"),
        pytest.raises(StorageException, match="Lost S3 history lock"),
    ):
        run[operation]()
    assert _raw_keys(storage) - {".transactions.lock"} == before
    assert len(history.load()) == 2


def _revert_losing_the_lock_after(storage: StorageS3, restores: int) -> list[str]:
    """Run ``revert_last``, losing the lock after *restores* originals; return those restored."""
    real = storage._obj_copy
    restored: list[str] = []

    def copy(src: str, dst: str, *args: Any, **kwargs: Any) -> None:
        real(src, dst, *args, **kwargs)
        restored.append(dst)
        if len(restored) == restores:
            _lose_lock(storage)

    with (
        patch.object(storage, "_obj_copy", side_effect=copy),
        pytest.raises(StorageException, match="Lost S3 history lock"),
    ):
        TransactionHistory(storage).revert_last()
    return restored


@pytest.mark.parametrize("restores", [1, 3], ids=["mid-restore", "before-cleanup"])
def test_lock_lost_during_a_revert_stops_it_and_a_retry_finishes(
    storage: StorageS3, restores: int
) -> None:
    """Going on could overwrite a peer's object and then delete the BACKUPs that hold ours."""
    names = ("a", "b", "c")
    for content in (b"old", b"new"):
        with maybe_transaction(storage):
            for name in names:
                storage.put(name, content)
    hidden = _hidden_keys(storage)

    restored = _revert_losing_the_lock_after(storage, restores)

    assert len(restored) == restores
    for name in names:
        assert storage.get(name) == (b"old" if storage._obj_full(name) in restored else b"new")
    assert [k for k in _hidden_keys(storage) if k != ".transactions.lock"] == hidden
    assert len(TransactionHistory(storage).load()) == 2

    storage._s3_client.object_delete(storage.bucket, storage._obj_full(".transactions.lock"))
    TransactionHistory(storage).revert_last()
    assert [storage.get(name) for name in names] == [b"old"] * 3
    assert len(TransactionHistory(storage).load()) == 1


def test_lock_lost_during_a_revert_keeps_the_objects_it_would_delete(storage: StorageS3) -> None:
    with maybe_transaction(storage):
        storage.put("a", b"a")
        storage.put("b", b"b")
    real = storage._obj_delete

    def delete(full: str) -> None:
        real(full)
        _lose_lock(storage)

    with (
        patch.object(storage, "_obj_delete", side_effect=delete),
        pytest.raises(StorageException, match="Lost S3 history lock"),
    ):
        TransactionHistory(storage).revert_last()
    assert sorted(name for name in ("a", "b") if storage.exists(name)) in (["a"], ["b"])


# --------------------------------------------------------------------------- #
# Conditional history writes
# --------------------------------------------------------------------------- #


def _patch_history_put(storage: StorageS3, call: Callable[..., Any]) -> Any:
    """Send each ``PutObject`` of the history file to *call* with the real method first."""
    client = storage._s3_client._client
    real = client.put_object

    def put(**kwargs: Any) -> Any:
        if kwargs["Key"].endswith(".transactions.json"):
            return call(real, **kwargs)
        return real(**kwargs)

    return patch.object(client, "put_object", side_effect=put)


@pytest.mark.parametrize("seeded", [False, True], ids=["first-record", "later-record"])
def test_a_history_write_landing_after_a_peers_keeps_the_peers_record(
    storage: StorageS3, moto_server: str, seeded: bool
) -> None:
    """The last lock check passed, then the write stalled past the lease."""
    if seeded:
        with maybe_transaction(storage):
            storage.put("base", b"0")
    peer = s3_storage(moto_server, storage.bucket)
    peers: list[str] = []

    def stalled(real: Callable[..., Any], **kwargs: Any) -> Any:
        if not peers:
            seed_history(peer, [{"id": 1, "timestamp": iso_timestamp(0)}])
            peers.extend(r.timestamp.to_json() for r in TransactionHistory(peer).load())
        return real(**kwargs)

    with (
        _patch_history_put(storage, stalled),
        pytest.raises(StorageException, match="changed since it was read under the history lock"),
        maybe_transaction(storage),
    ):
        storage.put("mine", b"1")
    assert [r.timestamp.to_json() for r in TransactionHistory(storage).load()] == peers
    assert storage._reserved_etags == {}


@pytest.mark.parametrize("seeded", [False, True], ids=["first-record", "later-record"])
@pytest.mark.parametrize("call", ["save", "append"])
def test_a_history_write_without_a_read_keeps_a_peers_record(
    storage: StorageS3, moto_server: str, seeded: bool, call: str
) -> None:
    """A caller of its own may hold the lock and pass the records without loading them there."""
    if seeded:
        with maybe_transaction(storage):
            storage.put("base", b"0")
    records = TransactionHistory(storage).load()
    mine = TransactionModel(7, Timestamp.from_json(iso_timestamp(0)))
    peer = s3_storage(moto_server, storage.bucket)
    peers = [{"id": 1, "timestamp": iso_timestamp(1)}]

    def stalled(real: Callable[..., Any], **kwargs: Any) -> Any:
        seed_history(peer, peers)
        return real(**kwargs)

    history = TransactionHistory(storage)
    write = {
        "save": partial(history.save, [*records, mine]),
        "append": partial(history.append, mine, records=records),
    }[call]
    with (
        _patch_history_put(storage, stalled),
        pytest.raises(StorageException, match="changed since it was read under the history lock"),
        history_lock(storage),
    ):
        write()
    assert [transaction_record(r) for r in history.load()] == peers


def test_a_history_write_without_a_read_settles_a_lost_response(storage: StorageS3) -> None:
    def land(real: Callable[..., Any], **kwargs: Any) -> Any:
        real(**kwargs)
        raise client_error("SlowDown", 503)

    with _patch_history_put(storage, land), history_lock(storage):
        TransactionHistory(storage).save([])
    assert storage._obj_get_reserved(".transactions.json") == b"[]"


def test_a_lock_lost_during_the_read_before_a_history_write_stops_it(storage: StorageS3) -> None:
    """The version read then may be the peer's: writing over it would drop the peer's record."""
    real = storage._obj_get_reserved

    def read(rel: str) -> bytes | None:
        if rel == ".transactions.json":  # `_lose_lock` writes the lock object through here too
            _lose_lock(storage)
            storage._upload(rel, storage._obj_full(rel), io.BytesIO(b"[1]"), None, None)
        return real(rel)

    with (
        patch.object(storage, "_obj_get_reserved", side_effect=read),
        pytest.raises(StorageException, match="Lost S3 history lock"),
        history_lock(storage),
    ):
        TransactionHistory(storage).save([])
    assert storage._obj_get_reserved(".transactions.json") == b"[1]"


def test_a_history_write_refused_only_on_its_resend_is_a_success(storage: StorageS3) -> None:
    """botocore resends a write whose response was lost; the landed one then answers 412."""

    def refuse_resend(real: Callable[..., Any], **kwargs: Any) -> Any:
        real(**kwargs)
        raise client_error("PreconditionFailed", 412)

    with _patch_history_put(storage, refuse_resend):
        for content in (b"1", b"2"):
            with maybe_transaction(storage):
                storage.put("a", content)
    assert [r.id for r in TransactionHistory(storage).load()] == [1, 2]


def test_a_failed_history_write_keeps_the_version_it_was_based_on(storage: StorageS3) -> None:
    with history_lock(storage):
        assert storage._obj_get_reserved(".transactions.json") is None
        with (
            _patch_history_put(storage, Mock(side_effect=client_error("SlowDown", 503))),
            pytest.raises(StorageException, match="SlowDown"),
        ):
            storage._obj_put_reserved(".transactions.json", b"[]")
        assert storage._reserved_etags == {".transactions.json": None}


def test_a_later_read_does_not_adopt_a_peers_history(storage: StorageS3) -> None:
    """The caller merges what it read first, so the write must stay conditional on that."""
    with history_lock(storage):
        storage._obj_get_reserved(".transactions.json")
        storage._upload(
            ".transactions.json",
            storage._obj_full(".transactions.json"),
            io.BytesIO(b"[1]"),
            None,
            None,
        )
        storage._obj_get_reserved(".transactions.json")
        with pytest.raises(StorageException, match="changed since it was read"):
            storage._obj_put_reserved(".transactions.json", b"[]")


def test_history_writes_work_with_the_bare_etag_only(storage: StorageS3) -> None:
    client = storage._s3_client._client
    with patch.object(client, "put_object", side_effect=bare_if_match_only(client.put_object)):
        for content in (b"1", b"2"):
            with maybe_transaction(storage):
                storage.put("a", content)
    assert [r.id for r in TransactionHistory(storage).load()] == [1, 2]


def test_a_second_history_write_after_one_without_an_etag_is_refused(storage: StorageS3) -> None:
    """The first landed, so it succeeds; without a version the next could drop a peer's record."""
    conditions: list[object] = []

    def put(real: Callable[..., Any], **kwargs: Any) -> Any:
        conditions.append(kwargs.get("IfNoneMatch") or kwargs.get("IfMatch"))
        real(**kwargs)
        return {}

    with _patch_history_put(storage, put), history_lock(storage):
        storage._obj_get_reserved(".transactions.json")
        storage._obj_put_reserved(".transactions.json", b"[]")
        with pytest.raises(StorageException, match="its last write carried no ETag"):
            storage._obj_put_reserved(".transactions.json", b"[ ]")
    assert conditions == ["*"]
    assert storage._obj_get_reserved(".transactions.json") == b"[]"


def test_a_history_read_without_an_etag_fails_before_anything_is_staged(
    storage: StorageS3,
) -> None:
    with maybe_transaction(storage):
        storage.put("a", b"1")
    before = _raw_keys(storage)
    client = storage._s3_client._client
    real = client.get_object

    def get(**kwargs: Any) -> Any:
        response = dict(real(**kwargs))
        if kwargs["Key"].endswith(".transactions.json"):
            del response["ETag"]
        return response

    with patch.object(client, "get_object", side_effect=get):
        with (
            pytest.raises(StorageException, match="carried no ETag"),
            maybe_transaction(storage),
        ):
            storage.put("a", b"2")  # pragma: no cover - the history read fails first
        # Without the lock there is no write to guard.
        assert len(TransactionHistory(storage).load()) == 1
    assert storage.get("a") == b"1"
    assert _raw_keys(storage) == before


def test_a_lease_run_out_during_the_commit_still_records_it(storage: StorageS3) -> None:
    """Nobody took the lock, and an unrecorded commit could never be reverted."""
    with maybe_transaction(storage):
        storage.put("a", b"1")
    real = storage._commit_listed

    def commit() -> Any:
        result = real()
        held = storage._held_lock
        assert held is not None
        held._lease = held._lease._replace(deadline=0.0)
        return result

    with patch.object(storage, "_commit_listed", side_effect=commit), maybe_transaction(storage):
        storage.put("a", b"2")
    history = TransactionHistory(storage)
    assert len(history.load()) == 2
    history.revert_last()
    assert storage.get("a") == b"1"


@pytest.mark.parametrize(
    "failure",
    [
        client_error("InternalError", 500),
        EndpointConnectionError(endpoint_url="https://s3.invalid"),
    ],
    ids=["5xx", "transport"],
)
def test_a_history_write_that_landed_with_its_response_lost_is_a_success(
    storage: StorageS3, failure: Exception
) -> None:
    """Raising would make a rerun of the revert undo one transaction more."""

    def lose_response(real: Callable[..., Any], **kwargs: Any) -> Any:
        real(**kwargs)
        raise failure

    history = TransactionHistory(storage)
    with _patch_history_put(storage, lose_response):
        for content in (b"1", b"2"):
            with maybe_transaction(storage):
                storage.put("a", content)
        history.revert_last()
    assert [r.id for r in history.load()] == [1]
    assert storage.get("a") == b"1"


@pytest.mark.parametrize("read_fails", [False, True])
def test_a_history_write_that_did_not_land_raises_its_own_failure(
    storage: StorageS3, read_fails: bool
) -> None:
    client = storage._s3_client
    with history_lock(storage):
        storage._obj_get_reserved(".transactions.json")
        read = (
            Mock(side_effect=client_error("SlowDown", 503))
            if read_fails
            else Mock(wraps=client.object_get_with_etag)
        )
        with (
            patch.object(client, "object_get_with_etag", read),
            _patch_history_put(storage, Mock(side_effect=client_error("InternalError", 500))),
            pytest.raises(StorageException, match="InternalError"),
        ):
            storage._obj_put_reserved(".transactions.json", b"[]")
        assert storage._reserved_etags == {".transactions.json": None}


def test_a_history_write_refused_with_a_4xx_is_not_read_back(storage: StorageS3) -> None:
    client = storage._s3_client
    with history_lock(storage):
        storage._obj_get_reserved(".transactions.json")
        with (
            patch.object(client, "object_get_with_etag") as read,
            _patch_history_put(storage, Mock(side_effect=client_error("AccessDenied", 403))),
            pytest.raises(StorageException, match="AccessDenied"),
        ):
            storage._obj_put_reserved(".transactions.json", b"[]")
        read.assert_not_called()
