"""`StorageFS`-specific transaction behavior: per-path reclaim and symlink confinement.

The lifecycle every backend shares lives in `test_transactions.py`.
"""

from __future__ import annotations

import errno
import io
import logging
import os
import re
import stat
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from helpers.backends import make_setgid, skip_without_user_xattrs
from helpers.storage import commit_transaction, deadline

from txstore import (
    HistoryRetention,
    ObjectOperation,
    StorageException,
    StorageFS,
    StorageNotFoundException,
    Timestamp,
    TransactionHistory,
    TransactionModel,
    maybe_transaction,
)


@pytest.fixture
def storage(tmp_path: Path) -> StorageFS:
    return StorageFS(str(tmp_path / "repo"))


def test_transaction_forget_continues_past_a_failing_delete(
    storage: StorageFS, caplog: pytest.LogCaptureFixture
) -> None:
    """One stubborn footmark must not abort the reclaim of the others."""
    model = commit_transaction(storage, "a.deb")
    storage.put("b.deb", b"x")
    model2 = storage.transaction_begin()
    storage.put("b.deb", b"y")
    storage.transaction_commit()

    doomed = [model, model2]
    real_delete = storage._reclaim_footmark
    calls: list[str] = []

    def flaky(rel: str) -> None:
        calls.append(rel)
        if len(calls) == 1:
            raise OSError("device busy")
        real_delete(rel)

    with (
        caplog.at_level(logging.WARNING),
        patch.object(storage, "_reclaim_footmark", side_effect=flaky),
    ):
        removed = storage.transaction_forget(doomed)

    assert len(removed) == len(calls) - 1
    assert "Failed to remove footmark" in caplog.text


@pytest.mark.parametrize("in_transaction", [False, True], ids=["direct", "staged"])
@pytest.mark.parametrize("verb", ["copy", "move"])
@pytest.mark.parametrize("alias", ["dot", "symlink", "hardlink"])
def test_copy_or_move_onto_an_alias_of_itself_keeps_the_object(
    storage: StorageFS, alias: str, verb: str, in_transaction: bool
) -> None:
    """A `./` segment, a symlink, or a hard link names the same file, so the call is a no-op."""
    storage.put("d/f.deb", b"data")
    if alias == "dot":
        src, dst = "d/f.deb", "d/./f.deb"
    elif alias == "symlink":
        Path(storage.base_dir, "d", "link.deb").symlink_to("f.deb")
        src, dst = "d/link.deb", "d/f.deb"
    else:
        Path(storage.base_dir, "d", "link.deb").hardlink_to(Path(storage.base_dir, "d", "f.deb"))
        src, dst = "d/link.deb", "d/f.deb"
    inode = os.stat(Path(storage.base_dir, "d", "f.deb")).st_ino
    if in_transaction:
        storage.transaction_begin()
    getattr(storage, verb)(src, dst)
    if in_transaction:
        storage.transaction_commit()

    assert storage.get("d/f.deb") == b"data"
    # A real copy would replace the file with a new one.
    assert os.stat(Path(storage.base_dir, "d", "f.deb")).st_ino == inode
    # Copy-then-delete would also leave `d/f.deb`; only a no-op keeps the source name.
    assert os.path.lexists(Path(storage.base_dir, src))


@pytest.mark.parametrize("staged_on", ["src", "dst"])
def test_move_between_hard_links_after_a_staged_write_moves(
    storage: StorageFS, staged_on: str
) -> None:
    """A write staged on one name splits the pair, so the move is real, as outside one."""
    storage.put("d/a.deb", b"old")
    Path(storage.base_dir, "d", "b.deb").hardlink_to(Path(storage.base_dir, "d", "a.deb"))
    storage.transaction_begin()
    storage.put(f"d/{'a' if staged_on == 'src' else 'b'}.deb", b"new")
    expected = storage.get("d/a.deb")
    storage.move("d/a.deb", "d/b.deb")
    storage.transaction_commit()

    assert storage.get("d/b.deb") == expected
    assert not storage.exists("d/a.deb")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: s.add_metadata("d/f.deb", {"k": "v"}),
        lambda s: s.delete_metadata("d/f.deb"),
        lambda s: s.delete_metadata_fields("d/f.deb", ["k"]),
    ],
    ids=["add_metadata", "delete_metadata", "delete_metadata_fields"],
)
def test_metadata_change_of_a_delete_marked_object_is_refused(
    storage: StorageFS, mutate: Callable[[StorageFS], object]
) -> None:
    """A metadata verb must not stage a PUT that makes `list` resurrect a staged delete."""
    storage.put("d/f.deb", b"data")
    storage.transaction_begin()
    storage.delete("d/f.deb")
    with pytest.raises(StorageException, match="marked for deletion"):
        mutate(storage)

    assert not storage.exists("d/f.deb")
    assert storage.list() == []
    storage.transaction_discard()
    assert storage.get("d/f.deb") == b"data"


def test_move_onto_a_delete_marked_hard_link_moves_the_object(storage: StorageFS) -> None:
    """The destination's staged delete must not make the move a no-op that commit then empties."""
    storage.put("d/f.deb", b"data")
    Path(storage.base_dir, "d", "link.deb").hardlink_to(Path(storage.base_dir, "d", "f.deb"))
    storage.transaction_begin()
    storage.delete("d/f.deb")
    storage.move("d/link.deb", "d/f.deb")
    storage.transaction_commit()

    assert storage.get("d/f.deb") == b"data"
    assert not storage.exists("d/link.deb")


def test_move_onto_a_hard_linked_staged_object_keeps_the_object(storage: StorageFS) -> None:
    """Hard-linked PUT footmarks stand in for a case alias, which Linux CI cannot fold."""
    storage.transaction_begin()
    storage.put("a.deb", b"data")
    put = ObjectOperation.PUT
    a_put = storage._add_footmark(storage._obj_full("a.deb"), put)
    Path(storage._add_footmark(storage._obj_full("b.deb"), put)).hardlink_to(a_put)
    storage.move("a.deb", "b.deb")
    storage.transaction_commit()

    assert storage.get("a.deb") == b"data"


def _orphan_model() -> TransactionModel:
    """A transaction no history records: anyone who can write into the root can mint its tokens."""
    return TransactionModel(4242, Timestamp.from_json("2020-01-01T00:00:00Z"))


def _plant_victim(storage: StorageFS, tmp_path: Path, where: str) -> Path:
    """A file a planted link points at: outside the root, or a committed object inside it.

    Path confinement accepts the inside case, so the link check has to refuse it.
    """
    if where == "outside":
        victim = tmp_path / "outside" / "secret"
        victim.parent.mkdir()
        victim.write_bytes(b"keep me")
        return victim
    storage.put("pool/important.deb", b"keep me")
    return Path(storage.base_dir, "pool", "important.deb")


@contextmanager
def _swap_after_check(
    storage: StorageFS, monkeypatch: pytest.MonkeyPatch, footmark: Path, swap: Callable[[], None]
) -> Iterator[None]:
    """Replace `footmark` through `swap` right after the footmark check passes it, as a race would.

    Only `footmark` is swapped, so footmarks listed beside it still reach the step under test;
    the block fails unless the swap fired exactly once.
    """
    checked = storage._obj_checked_footmark
    swapped: list[str] = []

    def check_then_swap(rel: str) -> str:
        full = checked(rel)
        if os.path.basename(rel) == footmark.name:
            footmark.unlink()
            swap()
            swapped.append(rel)
        return full

    monkeypatch.setattr(storage, "_obj_checked_footmark", check_then_swap)
    yield
    assert len(swapped) == 1, swapped


@pytest.mark.parametrize("where", ["outside", "inside"])
def test_transaction_forget_orphans_never_follows_a_planted_symlink(
    storage: StorageFS, tmp_path: Path, caplog: pytest.LogCaptureFixture, where: str
) -> None:
    """A footmark name is mintable, so a sweep must unlink the link, not its target."""
    victim = _plant_victim(storage, tmp_path, where)
    # Anyone who can write into the repo can mint a token with the public API.
    token = _orphan_model().footmarks[ObjectOperation.PUT.value]
    Path(storage.base_dir).mkdir(parents=True, exist_ok=True)
    link = Path(storage.base_dir, f".attack.{token}")
    link.symlink_to(victim)

    # The sweep classifies it (the token decodes) but must refuse the delete.
    assert storage.find_orphaned_footmarks([]) == [link.name]
    with caplog.at_level(logging.WARNING):
        assert storage.transaction_forget_orphans([]) == []

    assert victim.read_bytes() == b"keep me"
    assert link.is_symlink()
    if where == "inside":
        assert "Refusing non-regular footmark" in caplog.text


@pytest.mark.parametrize("where", ["outside", "inside"])
def test_discard_never_follows_a_planted_symlink(
    storage: StorageFS, tmp_path: Path, where: str
) -> None:
    """Discard deletes the same listed paths a reclaim does, so it is confined the same way."""
    victim = _plant_victim(storage, tmp_path, where)
    model = storage.transaction_begin()
    storage.put("pool/a.deb", b"data")
    # The live transaction's tokens sit on its own hidden objects, so a writer
    # watching the repository can copy one onto a link before the discard.
    link = Path(storage.base_dir, f".attack.{model.footmarks[ObjectOperation.PUT.value]}")
    link.symlink_to(victim)

    with pytest.raises(StorageException, match=r"\.attack\.") as info:
        storage.transaction_discard()

    assert victim.read_bytes() == b"keep me"
    assert link.is_symlink()
    if where == "inside":
        assert "Refusing non-regular footmark" in str(info.value)


@pytest.mark.parametrize("reclaim", ["forget-orphans", "discard"])
def test_a_footmark_swapped_for_a_symlink_after_the_check_is_unlinked_not_followed(
    storage: StorageFS, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reclaim: str
) -> None:
    """The check and the delete are two calls, so `_obj_delete` must unlink the link itself."""
    victim = _plant_victim(storage, tmp_path, "outside")
    if reclaim == "discard":
        model = storage.transaction_begin()
    else:
        model = _orphan_model()
    Path(storage.base_dir).mkdir(parents=True, exist_ok=True)
    footmark = Path(storage.base_dir, f".swapped.{model.footmarks[ObjectOperation.PUT.value]}")
    footmark.write_bytes(b"")
    with _swap_after_check(storage, monkeypatch, footmark, partial(footmark.symlink_to, victim)):
        if reclaim == "discard":
            storage.transaction_discard()
        else:
            assert storage.transaction_forget_orphans([]) == [footmark.name]

    assert victim.read_bytes() == b"keep me"
    assert not os.path.lexists(footmark)


def test_transaction_forget_orphans_refuses_a_footmark_it_cannot_inspect(
    storage: StorageFS, caplog: pytest.LogCaptureFixture
) -> None:
    """An `lstat` failure other than a missing file is a refusal, never a footmark gone."""
    token = _orphan_model().footmarks[ObjectOperation.PUT.value]
    Path(storage.base_dir).mkdir(parents=True, exist_ok=True)
    Path(storage.base_dir, "d").write_bytes(b"keep")  # a file where a directory is named: ENOTDIR
    orphan = f"d/.x.{token}"

    with caplog.at_level(logging.WARNING):
        assert storage.transaction_forget_orphans([], orphans=[orphan]) == []

    assert f"Refusing non-regular footmark: {orphan}" in caplog.text


def test_transaction_forget_counts_a_footmark_gone_since_the_listing_as_removed(
    storage: StorageFS, caplog: pytest.LogCaptureFixture
) -> None:
    """A vanished footmark is reclaimed, not reported as resisting removal → STORAGE.md."""
    model = commit_transaction(storage, "a.deb")
    paths = storage.find_transaction_footmarks([model])
    Path(storage.base_dir, paths[0]).unlink()

    with caplog.at_level(logging.WARNING):
        assert storage.transaction_forget([model], paths=paths) == sorted(paths)

    assert "Failed to remove footmark" not in caplog.text


@pytest.mark.parametrize("where", ["outside", "inside"])
def test_commit_never_follows_a_planted_delete_footmark_link(
    storage: StorageFS, tmp_path: Path, where: str
) -> None:
    """The original is named by the listed footmark, never by the link's target."""
    victim = _plant_victim(storage, tmp_path, where)
    model = storage.transaction_begin()
    link = Path(storage.base_dir, f".attack.{model.footmarks[ObjectOperation.DELETE.value]}")
    link.symlink_to(victim)

    storage.transaction_commit()

    assert victim.read_bytes() == b"keep me"


# Each case returns the token to plant at, the call that must refuse it, and the live `a.txt` the
# refusal leaves: copy sources are checked before the first write, so that is the pre-call object
# or nothing, never the PUT staged in a footmark.
_CopyCase = Callable[[StorageFS], tuple[str, Callable[[], object], bytes | None]]


def _commit_put(storage: StorageFS) -> tuple[str, Callable[[], object], bytes | None]:
    """Commit copies a PUT footmark onto its original."""
    model = storage.transaction_begin()
    storage.put("a.txt", b"new")
    return model.footmarks[ObjectOperation.PUT.value], storage.transaction_commit, None


def _commit_backup(storage: StorageFS) -> tuple[str, Callable[[], object], bytes | None]:
    """Commit only checks a BACKUP footmark, so its revert can restore it."""
    storage.put("a.txt", b"old")
    model = storage.transaction_begin()
    storage.put("a.txt", b"new")
    return model.footmarks[ObjectOperation.BACKUP.value], storage.transaction_commit, b"old"


def _revert_backup(storage: StorageFS) -> tuple[str, Callable[[], object], bytes | None]:
    """Revert copies a BACKUP footmark onto its original."""
    storage.put("a.txt", b"old")
    model = commit_transaction(storage, "a.txt", b"new")
    token = model.footmarks[ObjectOperation.BACKUP.value]
    return token, partial(storage.transaction_revert, model), b"new"


_COPY_CASES = [
    pytest.param(_commit_put, id="commit-put"),
    pytest.param(_commit_backup, id="commit-backup"),
    pytest.param(_revert_backup, id="revert-backup"),
]
# An outside target fails path confinement; an inside one the regular-file check.
_REFUSED_FOOTMARK = r"non-regular footmark: \.stolen\.txt\."
_LINK_REFUSALS = {"outside": "resolves outside storage root", "inside": _REFUSED_FOOTMARK}


def _read(storage: StorageFS, rel: str) -> bytes | None:
    path = Path(storage.base_dir, rel)
    return path.read_bytes() if path.exists() else None


@pytest.mark.parametrize("case", _COPY_CASES)
def test_a_footmark_gone_since_the_listing_is_refused(
    storage: StorageFS, monkeypatch: pytest.MonkeyPatch, case: _CopyCase
) -> None:
    """A missing copy source is a refusal, never the caller's own object reported missing."""
    token, apply, live = case(storage)
    categorize = storage._categorize

    def vanish_after_listing(footmarks: Sequence[str] | None = None) -> Any:
        cat = categorize(footmarks)
        Path(storage.base_dir, f".a.txt.{token}").unlink()
        return cat

    monkeypatch.setattr(storage, "_categorize", vanish_after_listing)
    with pytest.raises(StorageException, match="Footmark gone since the listing") as info:
        apply()

    assert not isinstance(info.value, StorageNotFoundException)
    assert _read(storage, "a.txt") == live


@pytest.mark.parametrize("where", ["outside", "inside"])
@pytest.mark.parametrize("case", _COPY_CASES)
def test_a_planted_footmark_link_is_never_copied_from(
    storage: StorageFS, tmp_path: Path, where: str, case: _CopyCase
) -> None:
    """A link at a footmark commit or revert copies from would copy its target."""
    victim = _plant_victim(storage, tmp_path, where)
    token, apply, live = case(storage)
    Path(storage.base_dir, f".stolen.txt.{token}").symlink_to(victim)

    with pytest.raises(StorageException, match=_LINK_REFUSALS[where]):
        apply()

    assert _read(storage, "stolen.txt") is None
    assert _read(storage, "a.txt") == live
    assert victim.read_bytes() == b"keep me"


@pytest.mark.parametrize("case", _COPY_CASES)
def test_a_planted_fifo_footmark_is_never_opened(storage: StorageFS, case: _CopyCase) -> None:
    """Opening a FIFO to copy from it would block the commit or revert forever."""
    token, apply, live = case(storage)
    os.mkfifo(Path(storage.base_dir, f".stolen.txt.{token}"))

    with deadline(5), pytest.raises(StorageException, match=_REFUSED_FOOTMARK):
        apply()

    assert _read(storage, "a.txt") == live


@pytest.mark.parametrize(
    "case",
    [pytest.param(_commit_put, id="commit-put"), pytest.param(_revert_backup, id="revert-backup")],
)
def test_a_footmark_swapped_for_a_fifo_after_the_check_is_never_opened(
    storage: StorageFS, monkeypatch: pytest.MonkeyPatch, case: _CopyCase
) -> None:
    """The path check and the copy's open are two calls; a FIFO between them must not hang.

    The swap is caught at the open, inside the copy loop, so copies listed earlier may already
    have landed: `a.txt` is not asserted.
    """
    token, apply, _ = case(storage)
    footmark = Path(storage.base_dir, f".stolen.txt.{token}")
    footmark.write_bytes(b"")
    swap = partial(os.mkfifo, footmark)
    with _swap_after_check(storage, monkeypatch, footmark, swap), deadline(5):
        with pytest.raises(StorageException, match="Not a regular file"):
            apply()

    assert _read(storage, "stolen.txt") is None


def test_transaction_forget_orphans_refuses_a_planted_fifo_footmark(
    storage: StorageFS, caplog: pytest.LogCaptureFixture
) -> None:
    """A sweep deletes only regular files, as commit and revert copy only from them."""
    token = _orphan_model().footmarks[ObjectOperation.PUT.value]
    Path(storage.base_dir).mkdir(parents=True, exist_ok=True)
    fifo = Path(storage.base_dir, f".attack.{token}")
    os.mkfifo(fifo)

    with caplog.at_level(logging.WARNING):
        assert storage.transaction_forget_orphans([]) == []

    assert "Refusing non-regular footmark" in caplog.text
    assert fifo.exists()


def test_discard_refuses_a_planted_fifo_footmark(storage: StorageFS) -> None:
    """Discard deletes the same listed paths a sweep does, so it refuses the same files."""
    token = storage.transaction_begin().footmarks[ObjectOperation.PUT.value]
    Path(storage.base_dir).mkdir(parents=True, exist_ok=True)
    fifo = Path(storage.base_dir, f".attack.{token}")
    os.mkfifo(fifo)

    with pytest.raises(StorageException, match=r"non-regular footmark: \.attack\."):
        storage.transaction_discard()

    assert fifo.exists()


def test_delete_refuses_a_fifo_planted_at_its_delete_marker(storage: StorageFS) -> None:
    """The DELETE marker name derives from the live tokens; a FIFO there must not hang `delete`."""
    storage.put("a.txt", b"old")
    model = storage.transaction_begin()
    os.mkfifo(Path(storage.base_dir, f".a.txt.{model.footmarks[ObjectOperation.DELETE.value]}"))

    with deadline(5), pytest.raises(StorageException, match="DELETE marker"):
        storage.delete("a.txt")


def test_commit_lands_a_planted_setuid_footmark_without_special_bits(storage: StorageFS) -> None:
    """A footmark name is mintable, so promoting one must not hand out the txstore uid."""
    model = storage.transaction_begin()
    Path(storage.base_dir).mkdir(parents=True, exist_ok=True)
    footmark = Path(storage.base_dir, f".target.{model.footmarks[ObjectOperation.PUT.value]}")
    footmark.write_bytes(b"")  # Empty, so no write after the copy's chmod clears the bit.
    footmark.chmod(0o4755)

    storage.transaction_commit()

    assert Path(storage.base_dir, "target").stat().st_mode & 0o7777 == 0o755


def test_commit_refuses_a_delete_footmark_whose_original_leaves_the_root(
    storage: StorageFS, tmp_path: Path
) -> None:
    victim = _plant_victim(storage, tmp_path, "outside")
    Path(storage.base_dir, "escape").symlink_to(victim)
    model = storage.transaction_begin()
    Path(storage.base_dir, f".escape.{model.footmarks[ObjectOperation.DELETE.value]}").touch()

    with pytest.raises(StorageException, match="resolves outside storage root"):
        storage.transaction_commit()

    assert victim.read_bytes() == b"keep me"


def test_commit_refuses_a_put_footmark_for_a_reserved_object(storage: StorageFS) -> None:
    storage.put("a.txt", b"a")
    model = storage.transaction_begin()
    token = model.footmarks[ObjectOperation.PUT.value]
    Path(storage.base_dir, f"..transactions.json.{token}").write_bytes(b"forged")

    with pytest.raises(StorageException, match="reserved"):
        storage.transaction_commit()

    assert not Path(storage.base_dir, ".transactions.json").exists()


def test_revert_refuses_a_put_footmark_whose_original_leaves_the_root(
    storage: StorageFS, tmp_path: Path
) -> None:
    victim = _plant_victim(storage, tmp_path, "outside")
    model = commit_transaction(storage, "a.txt")
    Path(storage.base_dir, "escape").symlink_to(victim)
    Path(storage.base_dir, f".escape.{model.footmarks[ObjectOperation.PUT.value]}").touch()

    with pytest.raises(StorageException, match="resolves outside storage root"):
        storage.transaction_revert(model)

    assert victim.read_bytes() == b"keep me"


def _replace_by_directory(storage: StorageFS, rel: str) -> None:
    """Put a directory where the object `rel` is, as a writer outside the transaction can."""
    path = Path(storage.base_dir, rel)
    path.unlink()
    path.mkdir()


# `a.deb` sits at the root and the conflict under `pool/`, so `a.deb` lists first: a check that ran
# only when its own object is written would come after `a.deb` was already changed.
@pytest.mark.parametrize(
    "occupy",
    [
        pytest.param(lambda s: s.put("pool/d/child", b"child"), id="put-child"),
        pytest.param(lambda s: s.mkdir("pool/d"), id="mkdir"),
    ],
)
def test_commit_refuses_a_staged_write_whose_path_became_a_directory(
    storage: StorageFS, occupy: Callable[[StorageFS], None]
) -> None:
    storage.put("a.deb", b"orig")
    storage.transaction_begin()
    storage.put("a.deb", b"new")
    storage.put("pool/d", b"file")
    occupy(storage)

    with pytest.raises(StorageException, match="that is a directory: pool/d"):
        storage.transaction_commit()

    assert storage.in_transaction()
    assert Path(storage.base_dir, "a.deb").read_bytes() == b"orig"


def test_commit_succeeds_once_the_write_onto_a_directory_is_dropped(storage: StorageFS) -> None:
    storage.put("a.deb", b"orig")
    storage.transaction_begin()
    storage.put("a.deb", b"new")
    storage.put("pool/d", b"file")
    storage.put("pool/d/child", b"child")
    with pytest.raises(StorageException, match="that is a directory: pool/d"):
        storage.transaction_commit()

    storage.delete("pool/d")
    storage.transaction_commit()

    assert sorted(storage.list()) == ["a.deb", "pool/d/child"]
    assert storage.get("a.deb") == b"new"
    assert storage.get("pool/d/child") == b"child"


def test_commit_refuses_a_staged_delete_whose_original_became_a_directory(
    storage: StorageFS,
) -> None:
    storage.put("a.deb", b"orig")
    storage.put("pool/d", b"file")
    storage.transaction_begin()
    storage.put("a.deb", b"new")
    storage.delete("pool/d")
    _replace_by_directory(storage, "pool/d")

    with pytest.raises(StorageException, match="that is a directory: pool/d"):
        storage.transaction_commit()

    assert storage.in_transaction()
    assert Path(storage.base_dir, "a.deb").read_bytes() == b"orig"


@pytest.mark.parametrize("existing", [False, True], ids=["created", "modified"])
def test_revert_refuses_an_original_that_became_a_directory(
    storage: StorageFS, existing: bool
) -> None:
    """Revert deletes, then restores; `pool/d` follows `a.new` if created, `a.deb` if modified."""
    storage.put("a.deb", b"orig")
    if existing:
        storage.put("pool/d", b"file")
    model = storage.transaction_begin()
    storage.put("a.deb", b"new")
    storage.put("a.new", b"created")
    storage.put("pool/d", b"file 2")
    storage.transaction_commit()
    _replace_by_directory(storage, "pool/d")
    storage.put("pool/d/child", b"child")
    footmarks = storage.hidden_objects()

    with pytest.raises(StorageException, match="that is a directory: pool/d"):
        storage.transaction_revert(model)

    assert storage.get("a.deb") == b"new"
    assert storage.get("a.new") == b"created"
    assert storage.get("pool/d/child") == b"child"
    assert storage.hidden_objects() == footmarks


def test_commit_refuses_a_backup_whose_original_became_a_directory(storage: StorageFS) -> None:
    """Deleting the staged write leaves its BACKUP, so only removing the directory helps."""
    storage.put("a.deb", b"orig")
    storage.put("pool/d", b"file")
    model = storage.transaction_begin()
    storage.put("a.deb", b"new")
    storage.put("pool/d", b"file 2")
    _replace_by_directory(storage, "pool/d")
    with pytest.raises(StorageException, match="that is a directory: pool/d"):
        storage.transaction_commit()

    storage.delete("pool/d")
    with pytest.raises(StorageException, match="that is a directory: pool/d"):
        storage.transaction_commit()
    assert storage.in_transaction()
    assert Path(storage.base_dir, "a.deb").read_bytes() == b"orig"

    storage.rmdir("pool/d")
    storage.transaction_commit()
    assert storage.list() == ["a.deb"]
    assert storage.get("a.deb") == b"new"

    storage.transaction_revert(model)
    assert storage.get("a.deb") == b"orig"
    assert storage.get("pool/d") == b"file"


def test_revert_refuses_a_deleted_original_that_became_a_directory(storage: StorageFS) -> None:
    """Only the BACKUP names `pool/d` here: revert reads no DELETE footmark."""
    storage.put("a.deb", b"orig")
    storage.put("pool/d", b"file")
    model = storage.transaction_begin()
    storage.put("a.deb", b"new")
    storage.delete("pool/d")
    storage.transaction_commit()
    storage.put("pool/d/child", b"child")
    footmarks = storage.hidden_objects()

    with pytest.raises(StorageException, match="that is a directory: pool/d"):
        storage.transaction_revert(model)

    assert storage.get("a.deb") == b"new"
    assert storage.get("pool/d/child") == b"child"
    assert storage.hidden_objects() == footmarks


_CHANGES: dict[str, Callable[[StorageFS], object]] = {
    "modified": lambda s: s.put("pool/d", b"file 2"),
    "deleted": lambda s: s.delete("pool/d"),
}


@pytest.mark.parametrize("change", _CHANGES.values(), ids=_CHANGES)
def test_revert_restores_over_a_directory_that_holds_no_file(
    storage: StorageFS, change: Callable[[StorageFS], object]
) -> None:
    """Also one `mkdir` made: nothing tells it from the directory of a reverted write."""
    storage.put("pool/d", b"file")
    model = storage.transaction_begin()
    change(storage)
    storage.transaction_commit()
    Path(storage.base_dir, "pool/d").unlink(missing_ok=True)
    storage.mkdir("pool/d/x/y")
    storage.mkdir("pool/d/z")

    storage.transaction_revert(model)

    assert storage.list() == ["pool/d"]
    assert storage.get("pool/d") == b"file"
    assert storage.hidden_objects() == []


def test_revert_of_a_created_object_removes_a_directory_that_holds_no_file(
    storage: StorageFS,
) -> None:
    model = commit_transaction(storage, "pool/d")
    _replace_by_directory(storage, "pool/d")
    storage.mkdir("pool/d/x/y")
    storage.mkdir("pool/other")

    storage.transaction_revert(model)

    assert not Path(storage.base_dir, "pool/d").exists()
    assert Path(storage.base_dir, "pool/other").is_dir()
    assert storage.hidden_objects() == []


def _link_to_an_empty_directory(path: Path) -> None:
    (path.parent / "real").mkdir()
    path.symlink_to("real", target_is_directory=True)


_REVERT_REFUSAL = r"that is a directory: d \(it holds a file, hidden ones count, or is a symlink\)"

_LEFT_BEHIND: dict[str, Callable[[Path], object]] = {
    "dotfile": lambda path: path.write_bytes(b"mine"),
    "footmark": lambda path: path.with_name(
        f".x.{_orphan_model().footmarks[ObjectOperation.BACKUP.value]}"
    ).write_bytes(b"only copy"),
    "link-to-directory": _link_to_an_empty_directory,
    "fifo": os.mkfifo,
}


@pytest.mark.parametrize("parent", ["d", "d/sub"])
@pytest.mark.parametrize("leave", _LEFT_BEHIND.values(), ids=_LEFT_BEHIND)
def test_revert_refuses_a_directory_that_lists_no_object_but_is_not_empty(
    storage: StorageFS, leave: Callable[[Path], object], parent: str
) -> None:
    storage.put("d", b"file")
    storage.put("a.deb", b"orig")
    with maybe_transaction(storage):
        storage.put("a.deb", b"new")
        storage.delete("d")
    storage.mkdir(parent)
    leave(Path(storage.base_dir, parent, ".x"))
    history = TransactionHistory(storage)
    records = history.load()
    tree = sorted(Path(storage.base_dir).rglob("*"))

    with pytest.raises(StorageException, match=_REVERT_REFUSAL):
        history.revert_last()

    assert sorted(Path(storage.base_dir).rglob("*")) == tree
    assert storage.get("a.deb") == b"new"
    assert history.load() == records


def test_a_refused_revert_keeps_the_empty_directories_at_other_originals(
    storage: StorageFS,
) -> None:
    """The refused `pool/d` lists between the two others, and only its PUT names it."""
    storage.put("a", b"file")
    storage.put("pool/sub/z", b"file")
    model = storage.transaction_begin()
    for rel in ("a", "pool/d", "pool/sub/z"):
        storage.put(rel, b"new")
    storage.transaction_commit()
    for rel in ("a", "pool/d", "pool/sub/z"):
        _replace_by_directory(storage, rel)
    storage.put("pool/d/child", b"child")
    tree = sorted(Path(storage.base_dir).rglob("*"))

    with pytest.raises(StorageException, match="that is a directory: pool/d"):
        storage.transaction_revert(model)

    assert sorted(Path(storage.base_dir).rglob("*")) == tree


def test_revert_refuses_a_link_to_an_empty_directory(storage: StorageFS) -> None:
    """The full path resolves to the target, which must not be removed in place of the link."""
    storage.put("d", b"file")
    model = storage.transaction_begin()
    storage.delete("d")
    storage.transaction_commit()
    storage.mkdir("real")
    link = Path(storage.base_dir, "d")
    link.symlink_to("real", target_is_directory=True)
    footmarks = storage.hidden_objects()

    with pytest.raises(StorageException, match=_REVERT_REFUSAL):
        storage.transaction_revert(model)

    assert link.is_symlink()
    assert Path(storage.base_dir, "real").is_dir()
    assert storage.hidden_objects() == footmarks


@pytest.mark.parametrize("after_scan", [False, True], ids=["before-the-scan", "after-the-scan"])
def test_a_file_written_after_the_revert_check_is_kept(
    storage: StorageFS, after_scan: bool
) -> None:
    storage.put("a.deb", b"orig")
    storage.put("d", b"file")
    model = storage.transaction_begin()
    storage.put("a.deb", b"new")
    storage.delete("d")
    storage.transaction_commit()
    storage.mkdir("d")
    late = Path(storage.base_dir, "d", "late")
    target, name = (os, "rmdir") if after_scan else (storage, "_obj_remove_empty_container")
    remove = getattr(target, name)

    def write_then_remove(path: str) -> None:
        late.write_bytes(b"late")
        remove(path)

    with (
        patch.object(target, name, side_effect=write_then_remove),
        pytest.raises(StorageException, match="Failed to remove the empty directory at d"),
    ):
        storage.transaction_revert(model)
    assert late.read_bytes() == b"late"
    assert storage.get("a.deb") == b"new"

    late.unlink()
    storage.transaction_revert(model)
    assert storage.get("a.deb") == b"orig"
    assert storage.get("d") == b"file"


def _replace_by_directory_link(storage: StorageFS, rel: str) -> Path:
    """Put a symlink where the object `rel` is, to a sibling directory that holds an object."""
    storage.put("pool/real/x", b"x")
    link = Path(storage.base_dir, rel)
    link.unlink()
    link.symlink_to("real")
    return link


def test_commit_refuses_an_original_that_became_a_link_to_a_directory(storage: StorageFS) -> None:
    """Every call resolves the link, so none finds the write staged at `pool/d` until it is gone."""
    storage.put("a.deb", b"orig")
    storage.put("pool/d", b"file")
    model = storage.transaction_begin()
    storage.put("a.deb", b"new")
    storage.put("pool/d", b"file 2")
    link = _replace_by_directory_link(storage, "pool/d")
    footmarks = storage.hidden_objects()

    with pytest.raises(StorageException, match="that is a directory: pool/d"):
        storage.transaction_commit()
    with pytest.raises(StorageNotFoundException):
        storage.delete("pool/d")

    assert storage.in_transaction()
    assert link.is_symlink()
    assert Path(storage.base_dir, "a.deb").read_bytes() == b"orig"
    assert storage.hidden_objects() == footmarks

    link.unlink()
    storage.transaction_commit()
    assert storage.get("a.deb") == b"new"
    assert storage.get("pool/d") == b"file 2"
    assert storage.get("pool/real/x") == b"x"

    storage.transaction_revert(model)
    assert storage.get("pool/d") == b"file"


def test_revert_refuses_an_original_that_became_a_link_to_a_directory(storage: StorageFS) -> None:
    storage.put("a.deb", b"orig")
    storage.put("pool/d", b"file")
    model = storage.transaction_begin()
    storage.put("a.deb", b"new")
    storage.put("pool/d", b"file 2")
    storage.transaction_commit()
    link = _replace_by_directory_link(storage, "pool/d")
    footmarks = storage.hidden_objects()

    with pytest.raises(StorageException, match="that is a directory: pool/d"):
        storage.transaction_revert(model)

    assert link.is_symlink()
    assert storage.get("a.deb") == b"new"
    assert storage.hidden_objects() == footmarks

    link.unlink()
    storage.transaction_revert(model)
    assert storage.get("a.deb") == b"orig"
    assert storage.get("pool/d") == b"file"
    assert storage.get("pool/real/x") == b"x"


_WRITES: dict[str, Callable[[StorageFS, str], object]] = {
    "put": lambda s, name: s.put(name, b"file 3"),
    "put_stream": lambda s, name: s.put_stream(name, io.BytesIO(b"file 3")),
}


@pytest.mark.parametrize("write", _WRITES.values(), ids=_WRITES)
def test_a_write_onto_a_directory_with_its_backup_staged_is_refused_by_the_commit(
    storage: StorageFS, write: Callable[[StorageFS, str], object]
) -> None:
    """Its BACKUP is not copied again, so nothing at staging reads the directory."""
    storage.put("pool/d", b"file")
    storage.transaction_begin()
    storage.put("pool/d", b"file 2")
    _replace_by_directory(storage, "pool/d")

    write(storage, "pool/d")

    assert storage.get("pool/d") == b"file 3"
    with pytest.raises(StorageException, match="that is a directory: pool/d"):
        storage.transaction_commit()
    assert Path(storage.base_dir, "pool/d").is_dir()


@pytest.mark.parametrize("write", _WRITES.values(), ids=_WRITES)
def test_a_write_onto_a_link_to_a_directory_is_refused_at_staging(
    storage: StorageFS, write: Callable[[StorageFS, str], object]
) -> None:
    """The call resolves the link, so it finds no BACKUP and fails to copy the directory."""
    storage.put("pool/d", b"file")
    storage.transaction_begin()
    storage.put("pool/d", b"file 2")
    link = _replace_by_directory_link(storage, "pool/d")
    footmarks = storage.hidden_objects()

    with pytest.raises(StorageException, match="Failed to create backup"):
        write(storage, "pool/d")

    assert link.is_symlink()
    assert storage.hidden_objects() == footmarks


_NOT_FOUND_THROUGH_A_LINK: dict[str, Callable[[StorageFS], object]] = {
    "get": lambda s: s.get("pool/d"),
    "get_stream": lambda s: s.get_stream("pool/d"),
    "get_metadata": lambda s: s.get_metadata("pool/d"),
    "delete": lambda s: s.delete("pool/d"),
    "copy": lambda s: s.copy("pool/d", "e"),
}
_REFUSED_THROUGH_A_LINK: dict[str, Callable[[StorageFS], object]] = {
    "move": lambda s: s.move("pool/d", "e"),
    "add_metadata": lambda s: s.add_metadata("pool/d", {"k": "v"}),
}


@pytest.fixture
def staged_at_a_link(storage: StorageFS) -> StorageFS:
    """An active transaction whose write is staged at `pool/d`, since then a link to `pool/real`."""
    storage.put("pool/d", b"file")
    storage.transaction_begin()
    storage.put("pool/d", b"file 2")
    _replace_by_directory_link(storage, "pool/d")
    return storage


@pytest.mark.parametrize(
    ("call", "error"),
    [
        *((call, StorageNotFoundException) for call in _NOT_FOUND_THROUGH_A_LINK.values()),
        *((call, StorageException) for call in _REFUSED_THROUGH_A_LINK.values()),
    ],
    ids=[*_NOT_FOUND_THROUGH_A_LINK, *_REFUSED_THROUGH_A_LINK],
)
def test_a_call_on_a_link_to_a_directory_does_not_find_the_staged_write(
    staged_at_a_link: StorageFS,
    call: Callable[[StorageFS], object],
    error: type[StorageException],
) -> None:
    storage = staged_at_a_link
    footmarks = storage.hidden_objects()
    assert not storage.exists("pool/d")

    with pytest.raises(StorageException) as excinfo:
        call(storage)

    assert excinfo.type is error
    assert storage.hidden_objects() == footmarks
    assert Path(storage.base_dir, "pool/d").is_symlink()


@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.exists("pool/d"),
        *_NOT_FOUND_THROUGH_A_LINK.values(),
        *_REFUSED_THROUGH_A_LINK.values(),
    ],
    ids=["exists", *_NOT_FOUND_THROUGH_A_LINK, *_REFUSED_THROUGH_A_LINK],
)
def test_a_call_on_a_link_out_of_the_root_is_refused(
    staged_at_a_link: StorageFS, tmp_path: Path, call: Callable[[StorageFS], object]
) -> None:
    storage = staged_at_a_link
    (tmp_path / "outside").mkdir()
    link = Path(storage.base_dir, "pool/d")
    link.unlink()
    link.symlink_to(tmp_path / "outside")
    footmarks = storage.hidden_objects()

    with pytest.raises(StorageException) as excinfo:
        call(storage)

    assert excinfo.type is StorageException
    assert storage.hidden_objects() == footmarks
    assert link.is_symlink()


@pytest.mark.parametrize("step", ["commit", "revert"])
def test_a_failing_directory_check_raises_storage_exception(storage: StorageFS, step: str) -> None:
    storage.put("a.deb", b"orig")
    model = storage.transaction_begin()
    storage.put("a.deb", b"new")
    finish: Callable[[], object] = storage.transaction_commit
    if step == "revert":
        storage.transaction_commit()
        finish = partial(storage.transaction_revert, model)
    original = Path(storage.base_dir, "a.deb")
    before = original.read_bytes()
    footmarks = storage.hidden_objects()

    with (
        patch.object(storage, "_obj_is_container", side_effect=OSError("lib")),
        pytest.raises(StorageException, match="Failed to check a.deb: lib") as excinfo,
    ):
        finish()

    assert isinstance(excinfo.value.__cause__, OSError)
    assert original.read_bytes() == before
    assert storage.hidden_objects() == footmarks


@pytest.mark.parametrize(
    ("primitive", "message"),
    [
        ("_obj_is_empty_container", "Failed to check d: lib"),
        ("_obj_remove_empty_container", "Failed to remove the empty directory at d: lib"),
    ],
)
def test_a_failing_empty_directory_step_changes_no_object(
    storage: StorageFS, primitive: str, message: str
) -> None:
    storage.put("d", b"file")
    model = storage.transaction_begin()
    storage.put("z.new", b"created")
    storage.delete("d")
    storage.transaction_commit()
    storage.mkdir("d")
    footmarks = storage.hidden_objects()

    with (
        patch.object(storage, primitive, side_effect=OSError("lib")),
        pytest.raises(StorageException, match=message) as excinfo,
    ):
        storage.transaction_revert(model)

    assert isinstance(excinfo.value.__cause__, OSError)
    assert storage.get("z.new") == b"created"
    assert storage.hidden_objects() == footmarks


def test_a_stat_error_at_the_removal_fails_the_revert_before_any_change(
    storage: StorageFS,
) -> None:
    """Taking the error for "no directory" would fail the revert later, with objects changed."""
    storage.put("d", b"file")
    model = storage.transaction_begin()
    storage.put("a.new", b"created")
    storage.delete("d")
    storage.transaction_commit()
    storage.mkdir("d")
    footmarks = storage.hidden_objects()
    remove = storage._obj_remove_empty_container
    real_stat = os.stat

    def failing_stat(path: str, **kwargs: Any) -> os.stat_result:
        if path == os.path.join(storage.base_dir, "d"):
            raise OSError(errno.EIO, "io")
        return real_stat(path, **kwargs)

    def remove_with_failing_stat(rel: str) -> None:
        with patch("os.stat", side_effect=failing_stat):
            remove(rel)

    with (
        patch.object(storage, "_obj_remove_empty_container", side_effect=remove_with_failing_stat),
        pytest.raises(StorageException, match="Error checking .*io"),
    ):
        storage.transaction_revert(model)

    assert storage.get("a.new") == b"created"
    assert storage.hidden_objects() == footmarks

    storage.transaction_revert(model)
    assert storage.list() == ["d"]
    assert storage.get("d") == b"file"


def test_a_failing_symlink_check_at_an_original_keeps_the_target(storage: StorageFS) -> None:
    """Taking the error for "no symlink" would remove the empty directories in the target."""
    storage.put("d", b"file")
    model = storage.transaction_begin()
    storage.put("a.new", b"created")
    storage.delete("d")
    storage.transaction_commit()
    storage.mkdir("real/empty")
    link = Path(storage.base_dir, "d")
    link.symlink_to("real", target_is_directory=True)
    footmarks = storage.hidden_objects()
    real_lstat = os.lstat

    def failing_lstat(path: Any, **kwargs: Any) -> os.stat_result:
        if path == str(link):
            raise OSError(errno.EIO, "io")
        return real_lstat(path, **kwargs)

    with (
        patch("os.lstat", side_effect=failing_lstat),
        pytest.raises(StorageException, match="Failed to check d: .*io") as excinfo,
    ):
        storage.transaction_revert(model)

    assert isinstance(excinfo.value.__cause__, OSError)
    assert link.is_symlink()
    assert Path(storage.base_dir, "real/empty").is_dir()
    assert storage.get("a.new") == b"created"
    assert storage.hidden_objects() == footmarks


def test_dropping_a_moved_write_keeps_the_delete_of_its_source(storage: StorageFS) -> None:
    storage.put("a.deb", b"orig")
    storage.transaction_begin()
    storage.move("a.deb", "pool/d")
    storage.mkdir("pool/d")
    with pytest.raises(StorageException, match="that is a directory: pool/d"):
        storage.transaction_commit()

    storage.delete("pool/d")
    storage.transaction_commit()

    assert storage.list() == []


@pytest.mark.parametrize("child", ["d/child", "d/a/b/child"])
def test_walking_back_over_a_leftover_directory_restores_the_original(
    storage: StorageFS, child: str
) -> None:
    """Revert removes files only, so the directories of a reverted write stay until needed."""
    storage.put("d", b"file")
    with maybe_transaction(storage):
        storage.delete("d")
    with maybe_transaction(storage):
        storage.put(child, b"child")
    history = TransactionHistory(storage)
    history.revert_last()
    assert Path(storage.base_dir, child).parent.is_dir()

    history.revert_last()

    assert storage.list() == ["d"]
    assert storage.get("d") == b"file"
    assert history.load() == []


@pytest.mark.parametrize("delete_first", [False, True], ids=["staged", "deleted-first"])
def test_rmdir_over_a_staged_footmark_refuses_the_commit(
    storage: StorageFS, delete_first: bool
) -> None:
    """`rmdir` acts at once and takes the footmarks in the directory along."""
    storage.transaction_begin()
    storage.put("a.deb", b"new")
    storage.put("pool/new", b"x")
    if delete_first:
        storage.delete("pool/new")
    storage.rmdir("pool")

    if delete_first:
        storage.transaction_commit()
        assert storage.list() == ["a.deb"]
    else:
        with pytest.raises(StorageException, match="staged footmark gone"):
            storage.transaction_commit()
        assert storage.in_transaction()
        assert not Path(storage.base_dir, "a.deb").exists()


@pytest.mark.parametrize("linked", [False, True], ids=["directory", "link-to-directory"])
@pytest.mark.parametrize(
    ("rel", "operation"),
    [
        pytest.param("a.txt", ObjectOperation.PUT, id="put"),
        pytest.param("a.txt", ObjectOperation.BACKUP, id="backup"),
        pytest.param("b.txt", ObjectOperation.DELETE, id="delete"),
    ],
)
def test_commit_refuses_a_staged_footmark_replaced_by_a_directory(
    storage: StorageFS, rel: str, operation: ObjectOperation, linked: bool
) -> None:
    """The listing skips a directory, so taking it for the footmark would lose the change."""
    storage.put("a.txt", b"olda")
    storage.put("b.txt", b"oldb")
    storage.mkdir("target")
    storage.transaction_begin()
    storage.put("a.txt", b"a")
    storage.delete("b.txt")
    footmark = Path(storage._add_footmark(storage._obj_full(rel), operation))
    if linked:
        footmark.unlink()
        footmark.symlink_to(Path(storage.base_dir, "target"), target_is_directory=True)
    else:
        _replace_by_directory(storage, footmark.name)

    with pytest.raises(StorageException, match=re.escape(f"staged footmark gone: {footmark}")):
        storage.transaction_commit()

    assert storage.in_transaction()
    assert Path(storage.base_dir, "a.txt").read_bytes() == b"olda"
    assert Path(storage.base_dir, "b.txt").read_bytes() == b"oldb"


def test_a_new_object_written_again_after_rmdir_commits(storage: StorageFS) -> None:
    storage.transaction_begin()
    storage.put("pool/new", b"x")
    storage.rmdir("pool")
    storage.put("pool/new", b"y")

    storage.transaction_commit()

    assert storage.get("pool/new") == b"y"


def test_an_object_with_an_original_written_again_after_rmdir_is_refused(
    storage: StorageFS,
) -> None:
    """Its BACKUP is gone, so a commit would leave a revert nothing to restore."""
    storage.put("pool/x", b"orig")
    storage.transaction_begin()
    storage.put("pool/x", b"new")
    storage.rmdir("pool")
    storage.put("pool/x", b"newer")

    with pytest.raises(StorageException, match="staged footmark gone"):
        storage.transaction_commit()

    assert storage.in_transaction()
    assert not Path(storage.base_dir, "pool/x").exists()


def test_a_discard_keeps_what_mkdir_and_rmdir_did(storage: StorageFS) -> None:
    storage.put("old/x", b"x")
    storage.transaction_begin()
    storage.mkdir("made")
    storage.rmdir("old")

    storage.transaction_discard()

    assert Path(storage.base_dir, "made").is_dir()
    assert not Path(storage.base_dir, "old").exists()


@pytest.mark.parametrize(
    ("original", "in_transaction", "left"),
    [
        pytest.param(True, True, {ObjectOperation.BACKUP, ObjectOperation.DELETE}, id="original"),
        pytest.param(False, True, set(), id="only-staged"),
        pytest.param(True, False, set(), id="no-transaction"),
    ],
)
def test_a_move_out_of_a_directory_leaves_the_footmarks_of_an_original(
    storage: StorageFS, original: bool, in_transaction: bool, left: set[ObjectOperation]
) -> None:
    if original:
        storage.put("d/x", b"x")
    model = storage.transaction_begin() if in_transaction else None
    if not original:
        storage.put("d/x", b"x")

    storage.move("d/x", "x")
    if model:
        storage.transaction_commit()

    tokens = [model.footmarks[operation.value] for operation in left] if model else []
    assert sorted(os.listdir(Path(storage.base_dir, "d"))) == sorted(f".x.{t}" for t in tokens)
    assert storage.get("x") == b"x"


def test_a_rerun_after_rmdir_goes_on_without_what_it_removed(storage: StorageFS) -> None:
    def block(*, move: bool) -> None:
        with maybe_transaction(storage):
            storage.put("k", b"k")
            if move:
                storage.move("old/app", "new/app")
                storage.rmdir("old")

    storage.put("old/app", b"app")
    with pytest.raises(StorageException, match="staged footmark gone"):
        block(move=True)
    left = [rel for rel in storage.hidden_objects() if rel.startswith("new/.app.")]

    with pytest.raises(StorageNotFoundException):
        block(move=True)
    block(move=False)

    assert storage.list() == ["k"]
    assert [Path(storage.base_dir, rel).read_bytes() for rel in left] == [b"app"]


def test_a_rerun_that_runs_rmdir_over_its_footmarks_is_refused_again(storage: StorageFS) -> None:
    def block() -> None:
        with maybe_transaction(storage):
            storage.put("pool/new", b"x")
            storage.rmdir("pool")

    for _ in range(2):
        with pytest.raises(StorageException, match="staged footmark gone"):
            block()
    assert storage.list() == []


@pytest.mark.parametrize("other", [True, False], ids=["some-left", "none-left"])
def test_a_revert_after_rmdir_restores_only_what_kept_its_footmarks(
    storage: StorageFS, caplog: pytest.LogCaptureFixture, other: bool
) -> None:
    storage.put("a.deb", b"orig")
    storage.put("pool/x", b"orig")
    model = storage.transaction_begin()
    storage.put("pool/x", b"new")
    if other:
        storage.put("a.deb", b"new")
    storage.transaction_commit()
    storage.rmdir("pool")

    with caplog.at_level(logging.WARNING):
        storage.transaction_revert(model)

    assert storage.list() == ["a.deb"]
    assert storage.get("a.deb") == b"orig"
    assert ("has no footmarks left" in caplog.text) is not other


def _raise_in_the_body(storage: StorageFS) -> None:
    with maybe_transaction(storage):
        storage.put("d/child", b"child")
        raise RuntimeError("boom")


def _refuse_the_commit(storage: StorageFS) -> None:
    with maybe_transaction(storage):
        storage.put("d", b"file")
        storage.put("d/child", b"child")


@pytest.mark.parametrize(
    ("fail", "error"),
    [
        pytest.param(_raise_in_the_body, RuntimeError, id="body-raised"),
        pytest.param(_refuse_the_commit, StorageException, id="commit-refused"),
    ],
)
def test_the_directory_of_a_failed_block_stays_and_refuses_a_write_to_its_path(
    storage: StorageFS, fail: Callable[[StorageFS], None], error: type[Exception]
) -> None:
    with pytest.raises(error):
        fail(storage)
    assert Path(storage.base_dir, "d").is_dir()
    assert storage.list() == []

    with (
        pytest.raises(StorageException, match="Failed to create backup"),
        maybe_transaction(storage),
    ):
        storage.put("d", b"file")
    with maybe_transaction(storage):
        storage.put("d/other", b"other")
    assert storage.list() == ["d/other"]


def test_transaction_forget_orphans_reclaims_real_footmarks(storage: StorageFS) -> None:
    """The symlink refusal must not block an ordinary nested footmark."""
    token = _orphan_model().footmarks[ObjectOperation.PUT.value]
    nested = Path(storage.base_dir, "pool", "sub", f".real.{token}")
    nested.parent.mkdir(parents=True, exist_ok=True)
    nested.write_bytes(b"")

    assert storage.transaction_forget_orphans([]) == ["pool/sub/" + nested.name]
    assert not nested.exists()


def test_find_orphaned_footmarks_spares_reserved_and_foreign_dotfiles(storage: StorageFS) -> None:
    """Only decodable footmark tokens are orphans; other dotfiles are untouchable."""
    recorded = commit_transaction(storage, "kept.deb")
    Path(storage.base_dir, ".transactions.json").write_bytes(b"[]")
    Path(storage.base_dir, ".transactions.lock").write_bytes(b"")
    Path(storage.base_dir, ".hidden.txt").write_bytes(b"mine")

    assert storage.find_orphaned_footmarks([recorded.footmarks]) == []


def test_lock_file_planted_as_a_symlink_is_refused(storage: StorageFS, tmp_path: Path) -> None:
    """The flock must never land on a file outside the root (VALIDATION.md#filename-safety)."""
    victim = tmp_path / "victim"
    victim.write_bytes(b"keep")
    (Path(storage.base_dir) / ".transactions.lock").symlink_to(victim)

    with pytest.raises(StorageException, match="Failed to open history lock"):
        with storage._obj_lock():
            pass
    assert victim.read_bytes() == b"keep"


def test_list_hides_a_temp_file_left_by_a_crashed_write(storage: StorageFS) -> None:
    storage.put("pool/a.deb", b"a")
    leftover = Path(storage.base_dir) / "pool" / f".a.deb.tmp.{'0' * 16}"
    leftover.write_bytes(b"partial")
    (Path(storage.base_dir) / "pool" / "notes.tmp.txt").write_bytes(b"kept")

    assert sorted(storage.list()) == ["pool/a.deb", "pool/notes.tmp.txt"]


@pytest.mark.parametrize("in_transaction", [False, True], ids=["direct", "in-transaction"])
def test_a_key_shaped_like_a_temp_file_is_listed(storage: StorageFS, in_transaction: bool) -> None:
    """Temp files are dotfiles, so no object key collides with one."""
    key = f"a.txt.tmp.{'0' * 16}"
    if in_transaction:
        storage.transaction_begin()
    storage.put(key, b"v")

    assert storage.list() == [key]
    if in_transaction:
        storage.transaction_commit()
        assert storage.list() == [key]


@pytest.mark.parametrize("in_transaction", [False, True], ids=["direct", "in-transaction"])
@pytest.mark.parametrize("operation", ["put", "copy", "move"])
def test_parent_that_cannot_be_created_maps_to_storage_exception(
    storage: StorageFS, operation: str, in_transaction: bool
) -> None:
    """A regular file in place of a parent directory never escapes as a raw `OSError`."""
    storage.put("a.deb", b"a")
    (Path(storage.base_dir) / "pool").write_bytes(b"not a directory")
    if in_transaction:
        storage.transaction_begin()
    calls = {
        "put": lambda: storage.put("pool/sub/x.deb", b"x"),
        "copy": lambda: storage.copy("a.deb", "pool/sub/x.deb"),
        "move": lambda: storage.move("a.deb", "pool/sub/x.deb"),
    }

    with pytest.raises(
        StorageException, match="Failed to create parent of pool/sub/x.deb"
    ) as raised:
        calls[operation]()

    assert isinstance(raised.value.__cause__, OSError)


@pytest.mark.parametrize(
    ("in_transaction", "mode"),
    [pytest.param(False, 0o2755, id="native-rename"), pytest.param(True, 0o755, id="staged")],
)
def test_move_keeps_attributes_only_as_a_native_rename(
    storage: StorageFS, in_transaction: bool, mode: int
) -> None:
    """A rename moves the inode with its bits; a staged move is a copy, which sanitizes them."""
    storage.put("a.txt", b"")
    make_setgid(Path(storage.base_dir, "a.txt"))
    if in_transaction:
        storage.transaction_begin()
    storage.move("a.txt", "b.txt")
    if in_transaction:
        storage.transaction_commit()

    assert Path(storage.base_dir, "b.txt").stat().st_mode & 0o7777 == mode


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_revert_with_an_unreadable_directory_changes_nothing_and_keeps_the_record(
    storage: StorageFS,
) -> None:
    """A partial revert would drop the record of objects it never saw → STORAGE.md."""
    with maybe_transaction(storage):
        storage.put("a/x", b"new")
        storage.put("b/y", b"new")
    history = TransactionHistory(storage)
    locked = Path(storage.base_dir, "a")
    locked.chmod(0o000)
    try:
        with pytest.raises(StorageException, match="Cannot list"):
            history.revert_last()
    finally:
        locked.chmod(0o755)
    assert sorted(storage.list()) == ["a/x", "b/y"]
    assert len(history.load()) == 1

    history.revert_last()

    assert storage.list() == []
    assert history.load() == []


def test_commit_and_revert_keep_the_metadata_of_a_read_only_object(storage: StorageFS) -> None:
    skip_without_user_xattrs(Path(storage.base_dir))
    path = Path(storage.base_dir, "k")
    storage.put("k", b"old", metadata={"v": "old"}, acl="0444")

    model = storage.transaction_begin()
    storage.put("k", b"new", metadata={"v": "new"}, acl="0444")
    storage.transaction_commit()
    assert (storage.get("k"), storage.get_metadata("k")) == (b"new", {"v": "new"})
    assert path.stat().st_mode & 0o7777 == 0o444

    storage.transaction_revert(model)
    assert (storage.get("k"), storage.get_metadata("k")) == (b"old", {"v": "old"})
    assert path.stat().st_mode & 0o7777 == 0o444


@contextmanager
def _unlistable(path: Path) -> Iterator[None]:
    """Deny only listing: stats and writes still work, so just the walk can notice."""
    path.chmod(0o300)
    try:
        yield
    finally:
        path.chmod(0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
@pytest.mark.parametrize("finish", ["transaction_commit", "transaction_discard"])
def test_commit_and_discard_with_an_unlistable_directory_change_nothing(
    storage: StorageFS, finish: str
) -> None:
    storage.put("a/x", b"old")
    storage.transaction_begin()
    storage.put("a/x", b"new")
    storage.put("b/y", b"new")
    root = Path(storage.base_dir)

    with _unlistable(root / "a"), pytest.raises(StorageException, match="Cannot list"):
        getattr(storage, finish)()

    assert storage.in_transaction()
    assert (root / "a/x").read_bytes() == b"old"
    assert not (root / "b/y").exists()

    getattr(storage, finish)()  # The kept transaction can be retried.

    committed = finish == "transaction_commit"
    assert storage.get("a/x") == (b"new" if committed else b"old")
    assert storage.exists("b/y") is committed


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_orphan_sweep_with_an_unlistable_directory_deletes_nothing(storage: StorageFS) -> None:
    storage.put("a/x", b"old")
    storage.transaction_begin()
    storage.put("a/x", b"new")
    storage.put("b/y", b"new")
    storage.transaction_commit()  # Unrecorded, so its footmarks are orphans.
    orphans = storage.find_orphaned_footmarks([])
    assert orphans

    with (
        _unlistable(Path(storage.base_dir, "a")),
        pytest.raises(StorageException, match="Cannot list"),
    ):
        TransactionHistory(storage).prune(HistoryRetention(keep=1, max_age_days=90), orphans=True)

    assert storage.find_orphaned_footmarks([]) == orphans


class _UntypedEntry:
    """A directory entry whose type needs a stat, as on some NFS and FUSE mounts, that fails."""

    def __init__(self, entry: os.DirEntry[str]) -> None:
        self.path = entry.path

    def is_dir(self, *, follow_symlinks: bool = True) -> bool:
        raise OSError(errno.EIO, "stat", self.path)


@contextmanager
def _untyped(directory: Path) -> Iterator[None]:
    """Fail reading the entry type of `directory` in its parent's listing."""
    real_scandir = os.scandir

    @contextmanager
    def scandir(path: str) -> Iterator[Iterator[os.DirEntry[str] | _UntypedEntry]]:
        with real_scandir(path) as entries:
            yield (_UntypedEntry(e) if e.path == str(directory) else e for e in entries)

    with patch("txstore.storage_fs.os.scandir", side_effect=scandir):
        yield


def test_revert_with_an_entry_of_unknown_type_changes_nothing_and_keeps_the_record(
    storage: StorageFS,
) -> None:
    """Taking the directory for a file would hide its footmarks → STORAGE.md."""
    with maybe_transaction(storage):
        storage.put("a/x", b"new")
        storage.put("b/y", b"new")
    history = TransactionHistory(storage)

    with (
        _untyped(Path(storage.base_dir, "a")),
        pytest.raises(StorageException, match="Cannot list .*/a"),
    ):
        history.revert_last()

    assert sorted(storage.list()) == ["a/x", "b/y"]
    assert len(history.load()) == 1


@pytest.mark.parametrize("finish", ["transaction_commit", "transaction_discard"])
def test_commit_and_discard_with_an_entry_of_unknown_type_change_nothing(
    storage: StorageFS, finish: str
) -> None:
    storage.put("a/x", b"old")
    storage.transaction_begin()
    storage.put("a/x", b"new")
    storage.put("b/y", b"new")
    root = Path(storage.base_dir)

    with _untyped(root / "a"), pytest.raises(StorageException, match="Cannot list .*/a"):
        getattr(storage, finish)()

    assert storage.in_transaction()
    assert (root / "a/x").read_bytes() == b"old"
    assert not (root / "b/y").exists()


@contextmanager
def _failing_directory_fsync(directory: Path, err: int = errno.EIO) -> Iterator[None]:
    """Fail the fsync of `directory` itself with `err`, after the rename into it landed."""
    target = directory.stat()

    def fsync(fd: int) -> None:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode) and os.path.samestat(st, target):
            raise OSError(err, os.strerror(err))

    with patch("txstore._fs_paths.os.fsync", side_effect=fsync):
        yield


@pytest.mark.parametrize(
    "err",
    [errno.EIO, errno.EACCES, errno.EPERM, errno.ENOENT],
    ids=["EIO", "EACCES", "EPERM", "ENOENT"],
)
def test_a_history_append_whose_directory_fsync_fails_is_recorded_with_a_warning(
    storage: StorageFS, caplog: pytest.LogCaptureFixture, err: int
) -> None:
    """Objects lie below the root, so only the history write fails → STORAGE.md.

    The warning names the fsync whatever its errno, those of a refused or missing file included.
    """
    with maybe_transaction(storage):
        storage.put("a/x", b"old")

    with (
        caplog.at_level(logging.WARNING, logger="txstore.history"),
        _failing_directory_fsync(Path(storage.base_dir), err),
        maybe_transaction(storage),
    ):
        storage.put("a/x", b"new")

    assert storage.get("a/x") == b"new"
    assert [model.id for model in TransactionHistory(storage).load()] == [1, 2]
    assert "failed but is in place" in caplog.text
    assert "Directory fsync failed" in caplog.text


@pytest.mark.parametrize(
    ("drop", "body"),
    [
        pytest.param(TransactionHistory.revert_last, b"v2", id="revert"),
        pytest.param(TransactionHistory.pop_last, b"v3", id="pop"),
    ],
)
def test_a_drop_whose_history_directory_fsync_fails_returns_the_one_record_it_dropped(
    storage: StorageFS,
    caplog: pytest.LogCaptureFixture,
    drop: Callable[[TransactionHistory], TransactionModel | None],
    body: bytes,
) -> None:
    for version in (b"v1", b"v2", b"v3"):
        with maybe_transaction(storage):
            storage.put("a/x", version)
    history = TransactionHistory(storage)
    last = history.load()[-1]

    with (
        caplog.at_level(logging.WARNING, logger="txstore.history"),
        _failing_directory_fsync(Path(storage.base_dir)),
    ):
        assert drop(history) == last

    assert storage.get("a/x") == body
    assert [model.id for model in history.load()] == [1, 2]
    assert "failed but is in place" in caplog.text


def test_a_backup_whose_directory_fsync_fails_is_removed(storage: StorageFS) -> None:
    """A commit overwrites the original, so an unproven BACKUP must fail the staging."""
    storage.put("a/x", b"old")
    storage.transaction_begin()
    directory = Path(storage.base_dir, "a")

    with (
        _failing_directory_fsync(directory),
        pytest.raises(StorageException, match="Failed to create backup"),
    ):
        storage.put("a/x", b"new")

    assert [path.name for path in directory.iterdir()] == ["x"]
    assert (directory / "x").read_bytes() == b"old"
