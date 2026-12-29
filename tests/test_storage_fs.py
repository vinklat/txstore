"""Contract test for `StorageFS` (filesystem backend).

Required cases → `TESTING.md#required-coverage`. All tests run against a `tmp_path`-rooted
instance, with no network; an xattr assertion skips through `helpers.backends` where the
filesystem stores none.
"""

from __future__ import annotations

import errno
import fcntl
import io
import os
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import call, patch

import pytest
import xattr
from helpers.backends import (
    FOREIGN_XATTR,
    make_setgid,
    set_foreign_xattr,
    skip_without_user_xattrs,
)
from helpers.storage import FailingStream, Pipe, commit_transaction, deadline
from urllib3.exceptions import ProtocolError

from txstore import (
    ObjectOperation,
    StorageException,
    StorageFS,
    StorageNotFoundException,
    StorageNull,
    StorageTooLargeException,
    StorageType,
    TransactionHistory,
    calc_digests,
)


@pytest.fixture
def storage(tmp_path: Path) -> StorageFS:
    return StorageFS(str(tmp_path / "repo"))


# --------------------------------------------------------------------------- #
# Init / type
# --------------------------------------------------------------------------- #


def test_storage_fs_init_creates_base_dir(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "repo"
    StorageFS(str(target), auto_mkdir=True)
    assert target.is_dir()


def test_storage_fs_init_create_base_false_does_not_create(tmp_path: Path) -> None:
    target = tmp_path / "missing"
    StorageFS(str(target), create_base=False)
    assert not target.exists()


def test_storage_fs_init_auto_mkdir_false_still_creates_base_dir(tmp_path: Path) -> None:
    """`auto_mkdir` governs written objects' parents only, not the root."""
    target = tmp_path / "missing"
    StorageFS(str(target), auto_mkdir=False)
    assert target.is_dir()


def test_storage_fs_init_wraps_a_failing_base_dir_creation(tmp_path: Path) -> None:
    """One `StorageException` handler covers an unusable root, as for every backend."""
    blocker = tmp_path / "file"
    blocker.write_bytes(b"")
    with pytest.raises(StorageException, match="Failed to create base directory") as excinfo:
        StorageFS(str(blocker / "repo"))
    assert isinstance(excinfo.value.__cause__, OSError)


def test_storage_fs_create_base_false_reads_as_empty_storage(tmp_path: Path) -> None:
    """A missing root degrades to "empty", never a raw `OSError`."""
    storage = StorageFS(str(tmp_path / "missing"), create_base=False)
    assert storage.list() == []
    assert not storage.exists("foo.txt")
    with pytest.raises(StorageNotFoundException):
        storage.get("foo.txt")


def test_storage_fs_get_type(storage: StorageFS) -> None:
    assert storage.get_type() is StorageType.fs


def test_storage_fs_repr_contains_base_dir(storage: StorageFS) -> None:
    assert storage.base_dir in repr(storage)


# --------------------------------------------------------------------------- #
# put / get / exists
# --------------------------------------------------------------------------- #


def test_storage_fs_put_then_get_roundtrip(storage: StorageFS) -> None:
    storage.put("foo.txt", b"hello")
    assert storage.get("foo.txt") == b"hello"
    assert storage.exists("foo.txt")


def test_storage_fs_put_creates_nested_dirs(storage: StorageFS) -> None:
    storage.put("a/b/c/file.bin", b"x")
    assert storage.exists("a/b/c/file.bin")


def test_storage_fs_get_missing_raises(storage: StorageFS) -> None:
    with pytest.raises(StorageNotFoundException, match="File not found"):
        storage.get("nope.txt")
    assert storage.metrics.read_errors_total == 1


def test_storage_fs_get_stream_missing_raises_not_found(storage: StorageFS) -> None:
    with pytest.raises(StorageNotFoundException, match="File not found"):
        storage.get_stream("nope.txt")
    assert storage.metrics.read_errors_total == 1
    assert storage.metrics.read_objects_total == 0


def test_storage_fs_exists_false_for_missing(storage: StorageFS) -> None:
    assert not storage.exists("nope.txt")


def test_storage_fs_exists_false_under_a_file(storage: StorageFS) -> None:
    storage.put("f", b"x")
    assert not storage.exists("f/child")


@pytest.mark.parametrize("in_transaction", [False, True], ids=["plain", "transaction"])
def test_storage_fs_exists_false_for_a_directory_and_the_root(
    storage: StorageFS, in_transaction: bool
) -> None:
    storage.put("d/f", b"x")
    if in_transaction:
        storage.transaction_begin()
    assert not storage.exists("d")
    assert not storage.exists("")
    assert storage.exists("d/f")


def test_storage_fs_exists_false_for_a_link_to_a_directory(storage: StorageFS) -> None:
    storage.mkdir("d")
    os.symlink(Path(storage.base_dir, "d"), Path(storage.base_dir, "link"))
    assert not storage.exists("link")


@pytest.mark.parametrize("in_transaction", [False, True], ids=["plain", "transaction"])
@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda s: s.get("d"), id="get"),
        pytest.param(lambda s: s.get_metadata("d"), id="get_metadata"),
        pytest.param(lambda s: s.delete("d"), id="delete"),
        pytest.param(lambda s: s.copy("d", "e"), id="copy"),
    ],
)
def test_storage_fs_a_directory_is_not_found_as_exists_answers(
    storage: StorageFS, in_transaction: bool, call: Callable[[StorageFS], object]
) -> None:
    """Reads and deletes agree with `exists`: a directory is no object → STORAGE.md."""
    storage.put("d/x", b"x")
    if in_transaction:
        storage.transaction_begin()
    assert not storage.exists("d")
    with pytest.raises(StorageNotFoundException):
        call(storage)


@pytest.mark.parametrize("in_transaction", [False, True], ids=["plain", "transaction"])
@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda s: s.add_metadata("d", {"k": "v"}), id="add_metadata"),
        pytest.param(lambda s: s.delete_metadata("d"), id="delete_metadata"),
        pytest.param(lambda s: s.delete_metadata_fields("d", ["k"]), id="delete_metadata_fields"),
    ],
)
def test_storage_fs_metadata_of_a_directory_is_refused_as_exists_answers(
    storage: StorageFS, tmp_path: Path, in_transaction: bool, call: Callable[[StorageFS], object]
) -> None:
    """A directory is no object, so its xattrs stay as they were → STORAGE.md#storage-abi."""
    skip_without_user_xattrs(tmp_path)
    storage.put("d/x", b"x")
    directory = str(Path(storage.base_dir, "d"))
    xattr.set(directory, "k", "before", namespace=xattr.NS_USER)
    if in_transaction:
        storage.transaction_begin()
    with pytest.raises(StorageException, match="does not exist"):
        call(storage)
    assert xattr.get_all(directory, namespace=xattr.NS_USER) == [(b"k", b"before")]


def test_storage_fs_a_staged_write_onto_a_directory_is_refused(
    storage: StorageFS,
) -> None:
    storage.mkdir("d")
    storage.transaction_begin()
    with pytest.raises(StorageException, match="Not a regular file"):
        storage.put("d", b"x")
    assert storage.list() == []
    assert os.listdir(storage.base_dir) == ["d"], "refused at staging: no footmark left"


@pytest.mark.parametrize(
    "write",
    [
        pytest.param(lambda s: s.put("d", b"x"), id="put"),
        pytest.param(lambda s: s.put_stream("d", io.BytesIO(b"x")), id="put_stream"),
    ],
)
def test_storage_fs_a_plain_write_onto_a_directory_is_refused(
    storage: StorageFS, write: Callable[[StorageFS], object]
) -> None:
    storage.put("d/x", b"x")
    with pytest.raises(StorageException):
        write(storage)
    assert os.listdir(storage.base_dir) == ["d"]
    assert os.listdir(Path(storage.base_dir, "d")) == ["x"]


def test_storage_fs_exists_checks_a_staged_write_not_the_directory_it_shadows(
    storage: StorageFS,
) -> None:
    """`mkdir` acts at once, so a directory lands on the original path of a staged write.

    `exists` and `get` still see the staged write, as the overlay does → STORAGE.md#footmarks.
    """
    storage.transaction_begin()
    storage.put("a", b"x")
    storage.mkdir("a")
    assert storage.exists("a")
    assert storage.get("a") == b"x"


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
@pytest.mark.parametrize("verb", ["exists", "delete"])
def test_storage_fs_unreadable_parent_is_a_backend_error_not_a_missing_object(
    storage: StorageFS, verb: str
) -> None:
    """Only "not found" reads as missing → STORAGE.md#backend-primitives."""
    storage.put("locked/x", b"x")
    locked = Path(storage.base_dir, "locked")
    locked.chmod(0o000)
    try:
        with pytest.raises(StorageException) as info:
            getattr(storage, verb)("locked/x")
    finally:
        locked.chmod(0o755)
    assert not isinstance(info.value, StorageNotFoundException)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
@pytest.mark.parametrize("probe", ["_obj_exists", "_obj_is_object", "_obj_is_container"])
def test_storage_fs_existence_probes_raise_on_an_unreadable_parent(
    storage: StorageFS, probe: str
) -> None:
    """Every probe reads only "not found" as absence → STORAGE.md#backend-primitives."""
    storage.put("locked/x", b"x")
    locked = Path(storage.base_dir, "locked")
    locked.chmod(0o000)
    try:
        with pytest.raises(StorageException, match="Error checking"):
            getattr(storage, probe)(storage._obj_full("locked/x"))
    finally:
        locked.chmod(0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
@pytest.mark.parametrize("listing", [StorageFS.list, StorageFS.list_sizes])
def test_storage_fs_list_raises_on_an_unreadable_directory(
    storage: StorageFS, listing: Callable[[StorageFS], object]
) -> None:
    """A skipped directory would hide footmarks from revert → STORAGE.md#backend-primitives."""
    storage.put("a/x", b"x")
    locked = Path(storage.base_dir, "a")
    locked.chmod(0o000)
    try:
        with pytest.raises(StorageException, match="Cannot list .*/a") as info:
            listing(storage)
    finally:
        locked.chmod(0o755)
    assert isinstance(info.value.__cause__, PermissionError)


@pytest.mark.parametrize("error", [FileNotFoundError, NotADirectoryError])
def test_storage_fs_list_ignores_a_directory_gone_during_the_walk(
    storage: StorageFS, error: type[OSError]
) -> None:
    storage.put("a/x", b"x")
    storage.put("b/y", b"y")
    gone = os.path.join(storage.base_dir, "a")
    real_scandir = os.scandir

    def scandir(path: str) -> Iterator[os.DirEntry[str]]:
        if path == gone:
            raise error(path)
        return real_scandir(path)

    with patch("os.scandir", side_effect=scandir):
        assert storage.list() == ["b/y"]


def test_storage_fs_lists_paths_relative_to_the_filesystem_root() -> None:
    walked = [("/", ["top"]), ("/etc", ["hosts"]), ("/etc/apt", ["s"])]
    with patch.object(StorageFS, "_walk", return_value=walked):
        assert list(StorageFS("/")._obj_iter_rel_all()) == ["top", "etc/hosts", "etc/apt/s"]


def test_storage_fs_list_reads_symlinks_without_following_or_failing(storage: StorageFS) -> None:
    """A link to a directory is skipped; any other, a broken or looping one too, is a file."""
    storage.put("a/x", b"x")
    root = Path(storage.base_dir)
    for name, target in {"dir": "a", "file": "a/x", "gone": "missing", "loop": "loop"}.items():
        (root / name).symlink_to(target)
    assert sorted(storage._obj_iter_rel_all()) == ["a/x", "file", "gone", "loop"]


@pytest.mark.parametrize("in_transaction", [False, True])
def test_storage_fs_list_sizes_follows_only_symlinks_a_read_follows(
    storage: StorageFS, tmp_path_factory: pytest.TempPathFactory, in_transaction: bool
) -> None:
    """A bad link has size 0: it fails neither the listing nor the match with `list`."""
    outside = tmp_path_factory.mktemp("outside") / "big"
    outside.write_bytes(b"12345")
    storage.put("a/x", b"abc")
    root = Path(storage.base_dir)
    targets = {"dir": "a", "file": "a/x", "gone": "missing", "loop": "loop", "out": str(outside)}
    for name, target in targets.items():
        (root / name).symlink_to(target)
    if in_transaction:
        storage.transaction_begin()

    sizes = storage.list_sizes()

    assert sizes == {"a/x": 3, "file": 3, "gone": 0, "loop": 0, "out": 0}
    assert sizes.keys() == set(storage.list())


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_storage_fs_list_sizes_raises_when_a_size_cannot_be_read(storage: StorageFS) -> None:
    """A permission error must not pass for an empty file."""
    storage.put("a/x", b"abc")
    locked = Path(storage.base_dir, "a")
    locked.chmod(0o444)  # Listable, but nothing in it can be stat'ed.
    try:
        assert storage.list() == ["a/x"]
        with pytest.raises(StorageException, match="Error reading the size of a/x") as info:
            storage.list_sizes()
    finally:
        locked.chmod(0o755)
    assert isinstance(info.value.__cause__, PermissionError)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
@pytest.mark.parametrize("in_transaction", [False, True])
def test_storage_fs_list_sizes_raises_for_a_link_to_an_unreadable_target(
    storage: StorageFS, in_transaction: bool
) -> None:
    """The target is hidden, so only the link can report the error."""
    storage.put("a/.hidden", b"abc")
    root = Path(storage.base_dir)
    (root / "link").symlink_to("a/.hidden")
    if in_transaction:
        storage.transaction_begin()
    assert storage.list_sizes() == {"link": 3}
    (root / "a").chmod(0o444)
    try:
        with pytest.raises(StorageException, match="Error reading the size of link") as info:
            storage.list_sizes()
    finally:
        (root / "a").chmod(0o755)
    assert isinstance(info.value.__cause__, PermissionError)


@pytest.mark.parametrize("target", ["target", ".hidden"])
@pytest.mark.parametrize("change", ["overwrite", "overwrite through the link", "create", "delete"])
def test_storage_fs_list_sizes_sees_a_link_target_staged(
    storage: StorageFS, target: str, change: str
) -> None:
    root = Path(storage.base_dir)
    (root / "link").symlink_to("middle")
    (root / "middle").symlink_to(target)
    if change != "create":
        storage.put(target, b"old")
    storage.transaction_begin()
    if change == "delete":
        storage.delete(target)
    else:
        storage.put("link" if change == "overwrite through the link" else target, b"longer")

    staged = storage.list_sizes()

    expected = 0 if change == "delete" else len(storage.get("link"))
    assert staged["link"] == staged["middle"] == expected
    storage.transaction_commit()
    assert storage.list_sizes() == staged


def test_storage_fs_list_sizes_gives_what_is_no_regular_file_size_0(storage: StorageFS) -> None:
    """The directories stand for files replaced since the listing, which names no directory."""
    storage.put("dir/x", b"abc")
    root = Path(storage.base_dir)
    os.mkfifo(root / "fifo")
    (root / "to_dir").symlink_to("dir")
    (root / "to_fifo").symlink_to("fifo")
    listing = ["dir", "dir/x", "fifo", "to_dir", "to_fifo"]
    with patch.object(storage, "_obj_iter_rel_all", return_value=listing):
        sizes = storage.list_sizes()
    assert sizes == {"dir": 0, "dir/x": 3, "fifo": 0, "to_dir": 0, "to_fifo": 0}


@pytest.mark.parametrize("error", [FileNotFoundError, NotADirectoryError])
def test_storage_fs_list_sizes_gives_a_file_gone_since_the_listing_size_0(
    storage: StorageFS, error: type[OSError]
) -> None:
    storage.put("gone", b"abc")
    storage.put("kept", b"ab")
    real_lstat = os.lstat

    def lstat(path: str) -> os.stat_result:
        if path == os.path.join(storage.base_dir, "gone"):
            raise error(path)
        return real_lstat(path)

    with patch("os.lstat", side_effect=lstat):
        assert storage.list_sizes() == {"gone": 0, "kept": 2}


class _UnsizedEntry:
    """A directory entry without `stat`, so reading a size from it fails the test."""

    def __init__(self, entry: os.DirEntry[str]) -> None:
        self.name = entry.name
        self.path = entry.path
        self.is_dir = entry.is_dir
        self.is_symlink = entry.is_symlink


def test_storage_fs_only_list_sizes_reads_sizes_and_only_of_listed_files(
    storage: StorageFS,
) -> None:
    """`list`, a commit, and a revert read no size, and `list_sizes` none of a leftover footmark."""
    storage.put("a", b"old")
    storage.put("other", b"x")
    path, other = (os.path.join(storage.base_dir, rel) for rel in ("a", "other"))
    real_scandir = os.scandir

    @contextmanager
    def scandir(top: str) -> Iterator[Iterator[_UnsizedEntry]]:
        with real_scandir(top) as entries:
            yield (_UnsizedEntry(entry) for entry in entries)

    with (
        patch("os.scandir", side_effect=scandir),
        patch("os.stat", wraps=os.stat) as stat,
        patch("os.lstat", wraps=os.lstat) as lstat,
    ):
        assert sorted(storage.list()) == ["a", "other"]
        stat.assert_not_called()
        lstat.assert_not_called()

        # Both stat the paths they write, so only an untouched file shows a size read.
        storage.transaction_revert(commit_transaction(storage, "a", b"new"))
        commit_transaction(storage, "a", b"newer")
        assert call(other) not in stat.mock_calls + lstat.mock_calls

        assert storage.hidden_objects()
        stat.reset_mock()
        lstat.reset_mock()
        assert storage.list_sizes() == {"a": 5, "other": 1}
        stat.assert_not_called()
        assert sorted(lstat.mock_calls) == [call(path), call(other)]


def test_storage_fs_list_skips_a_directory_replaced_by_a_symlink(
    storage: StorageFS, tmp_path_factory: pytest.TempPathFactory
) -> None:
    outside = tmp_path_factory.mktemp("outside")
    (outside / "secret").write_bytes(b"")
    storage.put("top", b"")
    storage.mkdir("a")
    directory = Path(storage.base_dir, "a")
    paths = iter(storage._obj_iter_rel_all())
    assert next(paths) == "top"
    directory.rmdir()
    directory.symlink_to(outside)
    assert list(paths) == []


def test_storage_fs_put_keeps_metadata_under_a_read_only_mode(storage: StorageFS) -> None:
    """Setting a `user.` xattr needs owner-write, so the mode is applied after it."""
    skip_without_user_xattrs(Path(storage.base_dir))
    storage.put("k", b"data", metadata={"content-hash": "abc"}, acl="0444")
    assert storage.get_metadata("k") == {"content-hash": "abc"}
    assert Path(storage.base_dir, "k").stat().st_mode & 0o7777 == 0o444


def test_storage_fs_put_with_a_mode_keeps_metadata_under_any_umask(storage: StorageFS) -> None:
    """A umask that masks owner-write must not reach the temp file the xattrs are set on."""
    skip_without_user_xattrs(Path(storage.base_dir))
    previous = os.umask(0o277)
    try:
        storage.put("k", b"data", metadata={"content-hash": "abc"}, acl="0644")
    finally:
        os.umask(previous)
    assert storage.get_metadata("k") == {"content-hash": "abc"}
    assert Path(storage.base_dir, "k").stat().st_mode & 0o7777 == 0o644


@pytest.mark.parametrize(
    ("call", "synced"),
    [
        pytest.param(lambda s: s._obj_put_reserved("r", b"[]"), 2, id="history"),
        pytest.param(lambda s: s.copy("a", "b"), 2, id="copy"),
        pytest.param(lambda s: s.put("b", b"x"), 0, id="put"),
        pytest.param(lambda s: s.move("a", "b"), 0, id="move"),
    ],
)
def test_storage_fs_fsyncs_only_history_and_copies(
    storage: StorageFS, call: Callable[[StorageFS], None], synced: int
) -> None:
    """The file and its directory, or nothing → STORAGE.md#failure-semantics."""
    storage.put("a", b"x")
    with patch("os.fsync") as fsync:
        call(storage)
    assert fsync.call_count == synced


def test_storage_fs_put_metrics(storage: StorageFS) -> None:
    storage.put("a.txt", b"abc")
    assert storage.metrics.write_objects_total == 1
    assert storage.metrics.write_bytes == 3


def test_storage_fs_get_metrics(storage: StorageFS) -> None:
    storage.put("a.txt", b"abc")
    storage.get("a.txt")
    assert storage.metrics.read_objects_total == 1
    assert storage.metrics.read_bytes == 3


# --------------------------------------------------------------------------- #
# put_stream / get_stream
# --------------------------------------------------------------------------- #


def test_storage_fs_put_stream_then_get_stream(storage: StorageFS) -> None:
    storage.put_stream("s.bin", io.BytesIO(b"streamed"))
    with storage.get_stream("s.bin") as fp:
        assert fp.read() == b"streamed"


@pytest.mark.parametrize("in_transaction", [False, True], ids=["plain", "transaction"])
@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda s: s.get("obj"), id="get"),
        pytest.param(lambda s: s.get_stream("obj"), id="get_stream"),
        pytest.param(lambda s: s.get_metadata("obj"), id="get_metadata"),
        pytest.param(lambda s: s.delete("obj"), id="delete"),
        pytest.param(lambda s: s.copy("obj", "dst"), id="copy"),
    ],
)
def test_storage_fs_a_fifo_is_not_found_as_exists_answers(
    storage: StorageFS, in_transaction: bool, call: Callable[[StorageFS], object]
) -> None:
    """A FIFO planted as an object is no object, and never blocks the caller → STORAGE.md."""
    Path(storage.base_dir).mkdir(parents=True, exist_ok=True)
    os.mkfifo(Path(storage.base_dir, "obj"))
    if in_transaction:
        storage.transaction_begin()

    with deadline(5):
        assert not storage.exists("obj")
        with pytest.raises(StorageNotFoundException):
            call(storage)


@pytest.mark.parametrize("read", ["get", "get_stream"])
def test_storage_fs_a_staged_write_swapped_for_a_fifo_stays_a_backend_error(
    storage: StorageFS, read: str
) -> None:
    """Only an original that is no file is missing; a broken PUT footmark is a failure."""
    storage.transaction_begin()
    storage.put("obj", b"staged")
    footmark = Path(storage._add_footmark(storage._obj_full("obj"), ObjectOperation.PUT))
    footmark.unlink()
    os.mkfifo(footmark)

    with deadline(5), pytest.raises(StorageException, match="Not a regular file") as info:
        getattr(storage, read)("obj")
    assert not isinstance(info.value, StorageNotFoundException)


def test_storage_fs_history_load_refuses_a_fifo_history_file(storage: StorageFS) -> None:
    """A FIFO planted as the history would otherwise block every loader."""
    Path(storage.base_dir).mkdir(parents=True, exist_ok=True)
    os.mkfifo(Path(storage.base_dir, ".transactions.json"))

    with deadline(5), pytest.raises(StorageException, match="Not a regular file"):
        TransactionHistory(storage).load()


def test_storage_fs_history_lock_refuses_a_fifo_lock_file(storage: StorageFS) -> None:
    """The lock never reads its file, but a FIFO there is refused by rule, not by accident."""
    Path(storage.base_dir).mkdir(parents=True, exist_ok=True)
    os.mkfifo(Path(storage.base_dir, ".transactions.lock"))

    with deadline(5), pytest.raises(StorageException, match="Not a regular file"):
        with storage._obj_lock():
            pass


def test_storage_fs_get_stream_returns_a_blocking_handle(storage: StorageFS) -> None:
    """`regular_opener`'s non-blocking check must not leak into the stream a caller reads."""
    storage.put("s.bin", b"x")
    with storage.get_stream("s.bin") as fp:
        assert os.get_blocking(fp.fileno())


@pytest.mark.parametrize(
    "error",
    [
        OSError("simulated mid-stream failure"),
        # A dropped connection in a caller's own HTTP body: not an OSError.
        ProtocolError("Connection broken: IncompleteRead"),
        ValueError("caller stream bug"),
        StorageException("source read failed"),
    ],
    ids=["oserror", "urllib3", "other", "storage"],
)
def test_storage_fs_put_stream_failure_leaves_no_partial_file(
    storage: StorageFS, error: Exception
) -> None:
    stream = FailingStream(error=error)
    with pytest.raises(StorageException) as raised:
        storage.put_stream("out.bin", stream)  # type: ignore[arg-type]
    if isinstance(error, StorageException):
        assert raised.value is error

    assert not storage.exists("out.bin")
    assert storage.metrics.write_errors_total == 1
    # No .tmp. leftovers anywhere under base_dir.
    leftover = list(Path(storage.base_dir).rglob("*.tmp.*"))
    assert leftover == []


def test_storage_fs_put_stream_failure_in_txn_does_not_corrupt_original(
    storage: StorageFS,
) -> None:
    storage.put("orig.bin", b"good-data")
    txn = storage.transaction_begin()

    stream = FailingStream(b"bad")
    with pytest.raises(StorageException):
        storage.put_stream("orig.bin", stream)  # type: ignore[arg-type]

    # In-txn read should still return the original.
    assert storage.get("orig.bin") == b"good-data"

    # Commit must not apply any corrupt PUT footmark.
    storage.transaction_commit()
    assert storage.get("orig.bin") == b"good-data"

    # No leftover footmarks.
    leftover = list(Path(storage.base_dir).rglob("*.tmp.*"))
    assert leftover == []
    del txn


def test_storage_fs_put_stream_acl_chmod_applied(storage: StorageFS) -> None:
    storage.put_stream("f.txt", io.BytesIO(b"data"), acl="0644")
    mode = (Path(storage.base_dir) / "f.txt").stat().st_mode & 0o777
    assert mode == 0o644
    leftover = list(Path(storage.base_dir).rglob("*.tmp.*"))
    assert leftover == []


@pytest.mark.parametrize(
    ("acl", "expected"),
    [
        pytest.param("4755", 0o755, id="setuid-masked"),
        pytest.param("0600", 0o600, id="private"),
        pytest.param("999", None, id="not-octal-ignored"),
        pytest.param("public-read", None, id="canned-acl-ignored"),
    ],
)
def test_storage_fs_put_stream_acl_sets_only_permission_bits(
    storage: StorageFS, acl: str, expected: int | None
) -> None:
    previous = os.umask(0)  # A fixed umask, so a wrong creation mode cannot hide under it.
    try:
        storage.put_stream("f.txt", io.BytesIO(b"data"), acl=acl)
    finally:
        os.umask(previous)

    mode = (Path(storage.base_dir) / "f.txt").stat().st_mode & 0o7777
    assert mode == (0o666 if expected is None else expected)


def test_storage_fs_put_stream_refuses_a_planted_temp_symlink(
    storage: StorageFS, tmp_path: Path
) -> None:
    """A planted link at the temp path fails `O_EXCL` before it could be followed.

    `O_NOFOLLOW` stays as defence in depth; with `O_EXCL` set it is never the guard that fires.
    """
    victim = tmp_path / "victim"
    victim.write_bytes(b"keep me")
    with patch("txstore._fs_paths.secrets.token_hex", return_value="guess"):
        (Path(storage.base_dir) / ".f.txt.tmp.guess").symlink_to(victim)
        with pytest.raises(StorageException, match="Error writing") as raised:
            storage.put("f.txt", b"attack")

    assert isinstance(raised.value.__cause__, FileExistsError)

    assert victim.read_bytes() == b"keep me"
    assert not storage.exists("f.txt")


@pytest.mark.parametrize("seekable", [True, False], ids=["seekable", "pipe"])
def test_storage_fs_put_stream_counts_the_written_bytes(storage: StorageFS, seekable: bool) -> None:
    body = b"x" * 5000
    stream = io.BytesIO(body) if seekable else Pipe(body)

    storage.put_stream("f.bin", stream)  # type: ignore[arg-type]

    assert storage.metrics.write_bytes == 5000


@pytest.mark.parametrize(
    ("error", "message"),
    [
        pytest.param(FileNotFoundError("gone"), "Parent directory not found", id="missing-parent"),
        pytest.param(PermissionError("denied"), "Permission denied", id="permission"),
        pytest.param(OSError("disk full"), "Error writing", id="other"),
    ],
)
def test_storage_fs_put_maps_a_rename_failure_and_cleans_up(
    storage: StorageFS, error: OSError, message: str
) -> None:
    with (
        patch("txstore._fs_paths.os.replace", side_effect=error),
        pytest.raises(StorageException, match=message) as exc_info,
    ):
        storage.put("f.txt", b"data")

    assert exc_info.value.__cause__ is error
    assert storage.metrics.write_errors_total == 1
    assert list(Path(storage.base_dir).rglob("*.tmp.*")) == []


@pytest.mark.parametrize(
    ("error", "expected", "message"),
    [
        pytest.param(
            FileNotFoundError("gone"), StorageNotFoundException, "File not found", id="missing"
        ),
        pytest.param(
            PermissionError("denied"), StorageException, "Permission denied", id="permission"
        ),
        pytest.param(OSError("io"), StorageException, "Error opening", id="other"),
    ],
)
def test_storage_fs_get_stream_maps_an_open_failure(
    storage: StorageFS, error: OSError, expected: type[StorageException], message: str
) -> None:
    storage.put("f.txt", b"data")
    with (
        patch("builtins.open", side_effect=error),
        pytest.raises(expected, match=message),
    ):
        storage.get_stream("f.txt")
    assert storage.metrics.read_errors_total == 1


@pytest.mark.parametrize("verb", ["get", "get_stream"])
def test_storage_fs_read_refuses_a_link_swapped_in_after_resolution(
    storage: StorageFS, tmp_path: Path, verb: str
) -> None:
    """A writer in the root cannot redirect a read outside it → `VALIDATION.md#filename-safety`."""
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"SECRET")
    storage.put("f.txt", b"data")
    resolve = storage._read_target

    def resolve_then_swap(path: str) -> str:
        full = resolve(path)
        os.remove(full)
        os.symlink(secret, full)
        return full

    with (
        patch.object(storage, "_read_target", side_effect=resolve_then_swap),
        pytest.raises(StorageException),
    ):
        getattr(storage, verb)("f.txt")
    assert storage.metrics.read_errors_total == 1


class _FailingRead(io.BytesIO):
    """An opened file whose body read fails, as a disk error does."""

    def read(self, size: int | None = -1) -> bytes:
        raise OSError("io")


@pytest.mark.parametrize(
    "read",
    [lambda s: s.get("f.txt"), lambda s: s.get_stream("f.txt").read(4)],
    ids=["get", "get_stream"],
)
def test_storage_fs_maps_a_body_read_failure(
    storage: StorageFS, read: Callable[[StorageFS], bytes]
) -> None:
    """→ STORAGE.md#storage-abi: a read error on the body is a `StorageException`."""
    storage.put("f.txt", b"data")
    with (
        patch("builtins.open", return_value=_FailingRead()),
        pytest.raises(StorageException, match="Error reading f.txt") as excinfo,
    ):
        read(storage)
    assert isinstance(excinfo.value.__cause__, OSError)
    assert storage.metrics.read_errors_total == 1


def test_storage_fs_get_stream_seeks(storage: StorageFS) -> None:
    """A caller can seek an `fs` body, as debkit's `.deb` reader does."""
    storage.put("s.bin", b"0123456789")
    with storage.get_stream("s.bin") as fp:
        assert fp.seekable()
        fp.seek(4)
        assert fp.read(3) == b"456"
        assert fp.tell() == 7


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda s: s.delete_metadata("f.txt"), id="delete_metadata"),
        pytest.param(lambda s: s.delete_metadata_fields("f.txt", ["k"]), id="fields"),
    ],
)
def test_storage_fs_metadata_removal_maps_an_xattr_failure(
    storage: StorageFS, call: Callable[[StorageFS], None]
) -> None:
    storage.put("f.txt", b"data")
    with (
        patch("txstore._fs_paths.xattr.get_all", return_value=[(b"k", b"v")]),
        patch("txstore._fs_paths.xattr.remove", side_effect=OSError("io")),
        pytest.raises(StorageException, match="Failed to delete metadata"),
    ):
        call(storage)


@pytest.mark.parametrize("err", [errno.ENOTSUP, errno.EOPNOTSUPP], ids=["ENOTSUP", "EOPNOTSUPP"])
@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda s: s.delete_metadata("f.txt"), id="delete_metadata"),
        pytest.param(lambda s: s.delete_metadata_fields("f.txt", ["k"]), id="fields"),
    ],
)
def test_storage_fs_metadata_removal_skips_a_filesystem_without_xattrs(
    storage: StorageFS,
    call: Callable[[StorageFS], None],
    err: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No metadata can exist there, so none is left to remove → `STORAGE.md#storage-abi`."""
    storage.put("f.txt", b"data")
    with (
        patch("txstore._fs_paths.xattr.get_all", side_effect=OSError(err, "nope")),
        patch("txstore._fs_paths.xattr.remove", side_effect=OSError(err, "nope")),
        caplog.at_level("WARNING"),
    ):
        call(storage)
    assert "Failed to delete xattrs" in caplog.text


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda s: s.add_metadata("f.txt", {"a\x00b": "v"}), id="add"),
        pytest.param(lambda s: s.delete_metadata_fields("f.txt", ["\udcff"]), id="fields"),
    ],
)
def test_storage_fs_metadata_change_refuses_an_unencodable_key(
    storage: StorageFS, call: Callable[[StorageFS], None]
) -> None:
    storage.put("f.txt", b"data")
    with pytest.raises(StorageException, match="Invalid xattr"):
        call(storage)


def test_storage_fs_put_keeps_the_object_when_a_key_is_unencodable(
    storage: StorageFS, caplog: pytest.LogCaptureFixture
) -> None:
    """The xattr failure is logged, and the write still lands and counts."""
    with caplog.at_level("WARNING"):
        storage.put("f.txt", b"data", metadata={"a\x00b": "v"})
    assert storage.get("f.txt") == b"data"
    assert storage.metrics.write_objects_total == 1
    assert "Invalid xattr" in caplog.text


def test_storage_fs_add_metadata_maps_an_xattr_failure(storage: StorageFS) -> None:
    storage.put("f.txt", b"data")
    with (
        patch("txstore.storage_fs.set_xattrs", side_effect=OSError(errno.EACCES, "denied")),
        pytest.raises(StorageException, match="Failed to set metadata"),
    ):
        storage.add_metadata("f.txt", {"k": "v"})


def test_storage_fs_add_metadata_skips_a_filesystem_without_xattrs(
    storage: StorageFS, caplog: pytest.LogCaptureFixture
) -> None:
    """Mirrors `get_metadata`, which yields `{}` there → `STORAGE.md#storage-abi`."""
    storage.put("f.txt", b"data")
    with (
        patch("txstore.storage_fs.set_xattrs", side_effect=OSError(errno.ENOTSUP, "nope")),
        caplog.at_level("WARNING"),
    ):
        storage.add_metadata("f.txt", {"k": "v"})
    assert "Failed to set xattr" in caplog.text


def test_storage_fs_put_keeps_the_object_when_an_xattr_fails(
    storage: StorageFS, caplog: pytest.LogCaptureFixture
) -> None:
    """Metadata on a write is best-effort → STORAGE.md#storage-abi."""
    with (
        patch("txstore.storage_fs.set_xattrs", side_effect=OSError(errno.EACCES, "denied")),
        caplog.at_level("WARNING"),
    ):
        storage.put("f.txt", b"data", metadata={"k": "v"})
    assert storage.get("f.txt") == b"data"
    assert "Failed to set xattr" in caplog.text


def test_storage_fs_move_maps_a_rename_failure(storage: StorageFS) -> None:
    storage.put("a.txt", b"data")
    with (
        patch("txstore.storage_fs.os.replace", side_effect=OSError(errno.EACCES, "denied")),
        pytest.raises(StorageException, match="Failed to move"),
    ):
        storage.move("a.txt", "b.txt")
    assert storage.exists("a.txt")


def test_storage_fs_move_across_devices_copies_then_deletes(storage: StorageFS) -> None:
    """Across devices a move is a copy, so it lands only the permission bits."""
    storage.put("a.txt", b"data")
    source = Path(storage.base_dir, "a.txt")
    make_setgid(source)
    real_replace = os.replace
    calls: list[str] = []

    def rename_across_devices(src: str, dst: str) -> None:
        """Refuse the move's rename; the copy's own temp-file replace still works."""
        calls.append(src)
        if len(calls) == 1:
            raise OSError(errno.EXDEV, "cross-device")
        real_replace(src, dst)

    with patch("txstore.storage_fs.os.replace", side_effect=rename_across_devices):
        storage.move("a.txt", "b.txt")
    assert storage.get("b.txt") == b"data"
    assert not storage.exists("a.txt")
    assert Path(storage.base_dir, "b.txt").stat().st_mode & 0o7777 == 0o755


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_storage_fs_failed_move_leaves_the_destination_untouched(storage: StorageFS) -> None:
    """`shutil.move` fell back to copying over the destination when the rename was refused."""
    storage.put("ro/f.txt", b"new")
    storage.put("g.txt", b"old")
    ro = Path(storage.base_dir, "ro")
    ro.chmod(0o555)
    try:
        with pytest.raises(StorageException, match="Failed to move"):
            storage.move("ro/f.txt", "g.txt")
    finally:
        ro.chmod(0o755)
    assert storage.get("g.txt") == b"old"
    assert storage.get("ro/f.txt") == b"new"


def test_storage_fs_history_lock_unlock_failure_is_logged_not_raised(
    storage: StorageFS, caplog: pytest.LogCaptureFixture
) -> None:
    real_flock = fcntl.flock

    def flock(fd: int, op: int) -> None:
        if op == fcntl.LOCK_UN:
            raise OSError("nfs")
        real_flock(fd, op)

    with patch("txstore.storage_fs.fcntl.flock", side_effect=flock), storage._obj_lock():
        pass

    assert "Failed to unlock FS history lock" in caplog.text


# --------------------------------------------------------------------------- #
# list
# --------------------------------------------------------------------------- #


def test_storage_fs_list_excludes_hidden_only(storage: StorageFS) -> None:
    storage.put("a.txt", b"a")
    storage.put("b/c.txt", b"c")
    storage.put("trust.CA", b"x")
    # Only dotfiles are hidden; an arbitrary suffix is a regular object.
    (Path(storage.base_dir) / ".hidden").write_bytes(b"x")
    assert set(storage.list()) == {"a.txt", "b/c.txt", "trust.CA"}


# --------------------------------------------------------------------------- #
# delete / delete_metadata
# --------------------------------------------------------------------------- #


def test_storage_fs_delete_removes_file(storage: StorageFS) -> None:
    storage.put("d.txt", b"x")
    storage.delete("d.txt")
    assert not storage.exists("d.txt")


# --------------------------------------------------------------------------- #
# copy / move
# --------------------------------------------------------------------------- #


def test_storage_fs_copy_creates_destination(storage: StorageFS) -> None:
    storage.put("src.txt", b"data")
    storage.copy("src.txt", "dst/sub/dst.txt")
    assert storage.get("dst/sub/dst.txt") == b"data"
    assert storage.exists("src.txt")


@pytest.mark.parametrize("in_transaction", [False, True], ids=["direct", "staged"])
@pytest.mark.parametrize("verb", ["copy", "move"])
def test_storage_fs_copy_or_move_of_a_missing_source_creates_no_parent(
    storage: StorageFS, verb: str, in_transaction: bool
) -> None:
    """The source is checked before the destination's parent is created."""
    if in_transaction:
        storage.transaction_begin()
    before = sorted(Path(storage.base_dir).rglob("*"))
    with pytest.raises(StorageNotFoundException):
        getattr(storage, verb)("absent.txt", "a/b/c.txt")
    assert sorted(Path(storage.base_dir).rglob("*")) == before


@pytest.mark.parametrize("verb", ["copy", "move"])
def test_storage_fs_copy_or_move_of_a_missing_source_onto_a_directory_refuses_the_directory(
    storage: StorageFS, verb: str
) -> None:
    """The directory refusal is a path refusal, so it precedes the missing-source check."""
    storage.mkdir("d")
    with pytest.raises(StorageException, match="onto a directory") as info:
        getattr(storage, verb)("absent.txt", "d")
    assert not isinstance(info.value, StorageNotFoundException)


@pytest.mark.parametrize("in_transaction", [False, True], ids=["direct", "staged"])
@pytest.mark.parametrize("verb", ["copy", "move"])
def test_storage_fs_copy_and_move_check_the_source_once(
    storage: StorageFS, verb: str, in_transaction: bool
) -> None:
    """The mixin resolves the source once; the copy leg of a move does not resolve it again."""
    storage.put("src.txt", b"data")
    if in_transaction:
        storage.transaction_begin()
    with patch.object(storage, "_existing_source", wraps=storage._existing_source) as source:
        getattr(storage, verb)("src.txt", "dst.txt")
    assert source.call_count == 1


@pytest.mark.parametrize(
    ("verb", "in_transaction", "expected"),
    [
        pytest.param("copy", False, {"dst.txt": 2}, id="copy-direct"),
        pytest.param("copy", True, {"dst.txt": 2}, id="copy-staged"),
        pytest.param("move", False, {"src.txt": 1, "dst.txt": 1}, id="move-direct"),
        pytest.param("move", True, {"src.txt": 2, "dst.txt": 2}, id="move-staged"),
    ],
)
def test_storage_fs_copy_and_move_leave_the_reserved_checks_to_the_mixin(
    storage: StorageFS, verb: str, in_transaction: bool, expected: dict[str, int]
) -> None:
    """FS adds its directory refusals through `_obj_check_transfer`, not its own reserved checks;
    the remaining repeats are the staging steps' own guards."""
    storage.put("src.txt", b"data")
    if in_transaction:
        storage.transaction_begin()
    with patch.object(storage, "_obj_check_reserved", wraps=storage._obj_check_reserved) as check:
        getattr(storage, verb)("src.txt", "dst.txt")
    assert Counter(call.args[0] for call in check.call_args_list) == expected


# --------------------------------------------------------------------------- #
# mkdir / rmdir
# --------------------------------------------------------------------------- #


def test_storage_fs_mkdir_creates_directory(storage: StorageFS) -> None:
    storage.mkdir("new/dir")
    assert (Path(storage.base_dir) / "new" / "dir").is_dir()


def test_storage_fs_mkdir_idempotent(storage: StorageFS) -> None:
    storage.mkdir("a")
    storage.mkdir("a")  # must not raise


def test_storage_fs_mkdir_over_a_file_raises(storage: StorageFS) -> None:
    """A file is not a directory; `mkdir` must not report success over it → STORAGE.md."""
    storage.put("f", b"x")
    with pytest.raises(StorageException, match="Failed to create directory"):
        storage.mkdir("f")
    assert storage.get("f") == b"x"


def test_storage_fs_mkdir_under_a_file_raises(storage: StorageFS) -> None:
    storage.put("f", b"x")
    with pytest.raises(StorageException, match="Failed to create directory"):
        storage.mkdir("f/sub")


def test_storage_fs_rmdir_removes_recursively(storage: StorageFS) -> None:
    storage.put("d/f.txt", b"x")
    storage.rmdir("d")
    assert not (Path(storage.base_dir) / "d").exists()


def test_storage_fs_rmdir_of_a_link_removes_the_directory_it_resolves_to(
    storage: StorageFS,
) -> None:
    storage.put("real/x", b"x")
    storage.put("keep", b"k")
    Path(storage.base_dir, "real/.dot").write_bytes(b"dot")
    Path(storage.base_dir, "link").symlink_to("real")

    storage.rmdir("link")

    assert not Path(storage.base_dir, "real").exists()
    assert storage.get("keep") == b"k"


def test_storage_fs_rmdir_missing_raises(storage: StorageFS) -> None:
    with pytest.raises(StorageException):
        storage.rmdir("nope")


# --------------------------------------------------------------------------- #
# format() is intentionally a StorageException
# --------------------------------------------------------------------------- #


def test_storage_fs_format_raises_storage_exception(storage: StorageFS) -> None:
    with pytest.raises(StorageException, match="delete the base directory"):
        storage.format()


# --------------------------------------------------------------------------- #
# Path traversal defence
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("bad", ["../escape.txt", "a/../../escape", "sub/../../../etc/passwd"])
def test_storage_fs_rejects_traversal(storage: StorageFS, bad: str) -> None:
    with pytest.raises(StorageException, match="Path traversal"):
        storage.put(bad, b"x")


_ESCAPE = "../escape.txt"
# Replaced by the absolute path of the file outside the root.
_ABSOLUTE = "<absolute>"

_EVERY_PATH_ARGUMENT = [
    pytest.param(lambda s, p: s.get(p), id="get"),
    pytest.param(lambda s, p: s.get_stream(p), id="get_stream"),
    pytest.param(lambda s, p: s.exists(p), id="exists"),
    pytest.param(lambda s, p: s.get_metadata(p), id="get_metadata"),
    pytest.param(lambda s, p: s.put(p, b"x"), id="put"),
    pytest.param(lambda s, p: s.put_stream(p, io.BytesIO(b"x")), id="put_stream"),
    pytest.param(lambda s, p: s.add_metadata(p, {"k": "v"}), id="add_metadata"),
    pytest.param(lambda s, p: s.delete(p), id="delete"),
    pytest.param(lambda s, p: s.delete_metadata(p), id="delete_metadata"),
    pytest.param(lambda s, p: s.delete_metadata_fields(p, ["k"]), id="delete_fields"),
    pytest.param(lambda s, p: s.copy(p, "dst.txt"), id="copy-source"),
    pytest.param(lambda s, p: s.copy("ok.txt", p), id="copy-destination"),
    pytest.param(lambda s, p: s.move(p, "dst.txt"), id="move-source"),
    pytest.param(lambda s, p: s.move("ok.txt", p), id="move-destination"),
    pytest.param(lambda s, p: s.mkdir(p), id="mkdir"),
    pytest.param(lambda s, p: s.rmdir(p), id="rmdir"),
    pytest.param(lambda s, p: s.transfer(p, StorageNull()), id="transfer"),
]


@pytest.mark.parametrize("in_transaction", [False, True], ids=["direct", "staged"])
@pytest.mark.parametrize(
    ("bad", "match"),
    [
        (_ESCAPE, "Path traversal"),
        (_ABSOLUTE, "Absolute paths"),
        ("out/escape.txt", "Path traversal"),
        ("a\x00b", "Invalid path"),
        ("a\ud800b", "Invalid path"),
    ],
    ids=["traversal", "absolute", "symlink-escape", "nul", "lone-surrogate"],
)
@pytest.mark.parametrize("call", _EVERY_PATH_ARGUMENT)
def test_storage_fs_refuses_a_bad_path_in_every_path_argument(
    storage: StorageFS,
    call: Callable[[StorageFS, str], object],
    bad: str,
    match: str,
    in_transaction: bool,
) -> None:
    """Every verb refuses an escaping or unencodable path, never as a raw ValueError.

    `_obj_full` does not confine, and the helpers past the path check raise the OS's own
    error for a path it cannot take, so the check must come first on every verb. `out` is a
    symlink inside the root to the directory above it.
    """
    escape = Path(storage.base_dir).parent / "escape.txt"
    escape.write_bytes(b"outside")
    (Path(storage.base_dir) / "out").symlink_to(escape.parent, target_is_directory=True)
    if bad == _ABSOLUTE:
        bad = str(escape)
    storage.put("ok.txt", b"x")
    if in_transaction:
        storage.transaction_begin()

    with pytest.raises(StorageException, match=match):
        call(storage, bad)

    assert escape.read_bytes() == b"outside"


@pytest.mark.parametrize("in_transaction", [False, True], ids=["direct", "staged"])
def test_storage_fs_delete_metadata_fields_empty_keys_skips_the_path_check(
    storage: StorageFS, in_transaction: bool
) -> None:
    """An empty `keys` list returns before any path check, as on S3 → `STORAGE.md#storage-abi`."""
    if in_transaction:
        storage.transaction_begin()
    storage.delete_metadata_fields(_ESCAPE, [])


def test_storage_fs_rejects_absolute_path(storage: StorageFS) -> None:
    with pytest.raises(StorageException, match="Absolute paths"):
        storage.put("/abs/path", b"x")


# --------------------------------------------------------------------------- #
# transfer
# --------------------------------------------------------------------------- #


def test_storage_fs_transfer_between_two_instances(tmp_path: Path) -> None:
    src = StorageFS(str(tmp_path / "src"))
    dst = StorageFS(str(tmp_path / "dst"))
    src.put("file.bin", b"payload")
    digests = src.transfer("file.bin", dst)
    assert dst.get("file.bin") == b"payload"
    assert digests["Size"] == "7"
    assert "SHA256" in digests


# --------------------------------------------------------------------------- #
# Metadata (xattr) -- best-effort, must not raise on simple round-trip
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("err", "metadata"),
    [
        pytest.param(errno.EOPNOTSUPP, {}, id="no-xattr-support"),
        pytest.param(errno.EIO, None, id="io-error"),
        pytest.param(errno.EACCES, None, id="permission"),
    ],
)
def test_storage_fs_get_metadata_raises_unless_xattrs_are_unsupported(
    storage: StorageFS, err: int, metadata: dict[str, str] | None
) -> None:
    """Only a filesystem without xattrs reads as "no metadata"; real failures raise."""
    storage.put("m.txt", b"x")
    with patch("txstore._fs_paths.xattr.get_all", side_effect=OSError(err, os.strerror(err))):
        if metadata is None:
            with pytest.raises(StorageException, match="Failed to read metadata"):
                storage.get_metadata("m.txt")
        else:
            assert storage.get_metadata("m.txt") == metadata


def test_storage_fs_add_and_get_metadata(storage: StorageFS, tmp_path: Path) -> None:
    skip_without_user_xattrs(tmp_path)
    storage.put("m.txt", b"x")
    storage.add_metadata("m.txt", {"k": "v"})
    md = storage.get_metadata("m.txt")
    assert md.get("k") == "v"


def test_storage_fs_metadata_ignores_other_xattr_namespaces(
    storage: StorageFS, tmp_path: Path
) -> None:
    """An ACL or label on the file is not txstore metadata: never read, never removed."""
    skip_without_user_xattrs(tmp_path)
    storage.put("m.txt", b"x", metadata={"k": "v"})
    path = Path(storage.base_dir, "m.txt")
    set_foreign_xattr(path)

    assert storage.get_metadata("m.txt") == {"k": "v"}
    storage.delete_metadata("m.txt")

    assert [name for name, _ in xattr.get_all(str(path))] == [FOREIGN_XATTR]


def test_storage_fs_get_metadata_skips_an_undecodable_xattr(storage: StorageFS) -> None:
    """A key or value that is not UTF-8 was set outside txstore and is left out."""
    storage.put("m.txt", b"x")
    pairs = [(b"ok", b"v"), (b"bad", b"\xff"), (b"\xff", b"v")]
    with patch("txstore._fs_paths.xattr.get_all", return_value=pairs):
        assert storage.get_metadata("m.txt") == {"ok": "v"}


def test_storage_fs_add_metadata_accepts_acl_kwarg(storage: StorageFS) -> None:
    storage.put("m.txt", b"x")
    # ACL is silently ignored on FS; must not raise.
    storage.add_metadata("m.txt", {}, acl="public-read")


@pytest.mark.parametrize("in_transaction", [False, True], ids=["direct", "in-transaction"])
@pytest.mark.parametrize("operation", ["copy", "move"])
def test_storage_fs_copy_or_move_without_auto_mkdir_refuses_a_missing_parent(
    tmp_path: Path, operation: str, in_transaction: bool
) -> None:
    """The instance `auto_mkdir` governs `copy` / `move` as it does `put` (STORAGE.md)."""
    storage = StorageFS(str(tmp_path / "repo"), auto_mkdir=False)
    storage.put("a.txt", b"a")
    if in_transaction:
        storage.transaction_begin()

    with pytest.raises(StorageException):
        getattr(storage, operation)("a.txt", "sub/b.txt")

    assert not (tmp_path / "repo" / "sub").exists()
    assert storage.get("a.txt") == b"a"


@pytest.mark.parametrize("in_transaction", [False, True], ids=["direct", "in-transaction"])
@pytest.mark.parametrize("operation", ["copy", "move"])
def test_storage_fs_copy_or_move_with_auto_mkdir_creates_the_parent(
    tmp_path: Path, operation: str, in_transaction: bool
) -> None:
    storage = StorageFS(str(tmp_path / "repo"), auto_mkdir=True)
    storage.put("a.txt", b"a")
    if in_transaction:
        storage.transaction_begin()

    getattr(storage, operation)("a.txt", "sub/b.txt")
    if in_transaction:
        storage.transaction_commit()

    assert storage.get("sub/b.txt") == b"a"


def test_storage_fs_capped_transfer_leaves_no_object_or_temp_file(storage: StorageFS) -> None:
    """→ STORAGE.md#storage-abi: a source over `max_size` writes nothing at the destination."""
    storage.put("big.bin", b"x" * 100)
    with pytest.raises(StorageTooLargeException):
        storage.transfer("big.bin", storage, "copy.bin", max_size=10)
    assert os.listdir(storage.base_dir) == ["big.bin"]
    assert storage.metrics.write_errors_total == 1


def test_storage_fs_get_digests_reads_the_object(storage: StorageFS) -> None:
    """→ STORAGE.md#digests: digests without a sink storage."""
    body = b"digest me"
    storage.put("d.bin", body)
    assert storage.get_digests("d.bin") == calc_digests(body)


def test_storage_fs_get_caps_the_size(storage: StorageFS) -> None:
    """→ STORAGE.md#storage-abi: at the cap the object is read, one byte over it is refused."""
    storage.put("cap.bin", b"abcd")
    assert storage.get("cap.bin", max_size=4) == b"abcd"
    with pytest.raises(StorageTooLargeException, match="cap.bin is larger than 3 bytes"):
        storage.get("cap.bin", max_size=3)
    assert storage.metrics.read_errors_total == 1
