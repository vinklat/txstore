# Transactions

How to group writes on a filesystem or S3 storage so they land together, and how to undo them.

## How it works

Inside a transaction, `put`, `delete`, and metadata changes are written to hidden footmark objects
next to their targets. Reads through the same storage instance see the staged state; another
instance, even in the same process, sees the originals until commit. Commit copies the footmarks
over the originals and deletes what was marked for deletion; discard drops the footmarks. Footmarks
stay after commit so the transaction can be reverted, until retention reclaims them.

## The usual way: `maybe_transaction`

```python
from txstore import HistoryRetention, make_storage, maybe_transaction

storage = make_storage("s3://s3.example.com/releases")
with maybe_transaction(storage, HistoryRetention.from_env()):
    storage.put("v1.3/app.tar.gz", payload)
    storage.delete("v1.0/app.tar.gz")
```

- On success the transaction commits and, if it changed anything, is recorded in the history.
- On an exception in the block's body the staged writes are discarded and the exception propagates
  unchanged, unless the discard itself is interrupted (Ctrl-C), which then propagates instead →
  [STORAGE.md](../../STORAGE.md#failure-semantics).
- If the commit raises, some writes may already be applied, with nothing recorded or discarded; if
  the history write after it raises, all of them stay applied and may be recorded. Either way, check
  the history and the objects before running the block again → [history.md](history.md#the-log),
  [STORAGE.md](../../STORAGE.md#failure-semantics).
- On a backend without transactions (HTTP, null) the body simply runs.
- Writers on the same storage root are serialized by a lock for the whole block →
  [history.md](history.md#the-writer-lock).

## Lower level: begin, commit, revert

```python
model = storage.transaction_begin()
storage.put("a.txt", b"1")
storage.transaction_commit()
storage.transaction_revert(model)  # later, with the same model
```

Raw calls leave no history record, so `TransactionHistory.revert_last` cannot see them. Prefer
`maybe_transaction` unless you manage the model yourself.

## Rules worth knowing

| Situation | Result |
| -- | -- |
| `put` then `delete` of the same path | No object after commit. |
| `delete` then `put` | A new object after commit. |
| Metadata change | The original is backed up first, so revert restores it. |
| On the filesystem, `put` to a new `d`, then to `d/child` or `mkdir("d")` | The commit is refused with nothing applied, since `d` cannot be a file and a directory; if `d` already was a file, the second call raises instead. Write only one of the two → [A directory left by a refused commit](#a-directory-left-by-a-refused-commit). |
| `rmdir("d")` on the filesystem | Acts at once, even in a transaction, and is never undone. After a move or copy out of `d`, a body that raises or a later revert deletes the only copy left; after a move or change in `d` in the same block, the commit is refused. Call it on its own, once you no longer need to revert → [STORAGE.md](../../STORAGE.md#storage-abi), [Lifecycle](../../STORAGE.md#lifecycle). |
| Two transactions on one instance | Refused: one active transaction per instance. |
| Backend fails during commit | Atomicity is best-effort; some objects may already be applied. |

## A directory left by a refused commit

After a refused `maybe_transaction` block, the directory `d` and the block's hidden footmarks stay;
after a block whose body raised, only the directory does →
[STORAGE.md](../../STORAGE.md#failure-semantics). A later block that writes only below `d` needs no
cleanup. One that writes the file `d` raises `StorageException` until the directory is cleared.

### Save what exists only once

Usually nothing is at risk: a refused commit applied nothing. In these cases, act before you delete
a footmark, discard, or sweep orphans → [STORAGE.md](../../STORAGE.md#lifecycle):

- **Another program replaced the file `d` with a directory, or with a symlink to one.** The original
  exists only in its backup, the hidden object `.d.<token>`. The staged write has nearly the same
  name, and `get("d")` never returns the original. Remove a symlink itself, not its target.
- **You moved or copied an object out of a directory and then called `rmdir` on it.** The copy
  staged at the new path, the hidden object `.e.<token>` for `e`, is the only one left, and the call
  cannot be repeated.
- **A commit failed part-way, on any backend.** Each original it overwrote or deleted exists only in
  its backup, the hidden object `.a.<token>` for `a`.

Copy the hidden objects instead of reading them with `get`, so that metadata and file modes survive.
`copy` and `move` replace whatever is at the destination, so for each incident use a new, empty
folder in place of `kept`, here and below. With raw calls, `model` from `transaction_begin` finds
the hidden objects:

```python
from pathlib import PurePosixPath

from txstore import ObjectOperation, make_storage

other = make_storage("fs:///srv/data")  # a second instance, so the copies are not staged


def save(operation, folder):  # `d` becomes `<folder>/d.saved`
    suffix = f".{model.footmarks[operation.value]}"
    for path in map(PurePosixPath, other.hidden_objects()):
        if path.name.endswith(suffix):
            name = path.name[1:].removesuffix(suffix)
            other.copy(str(path), str(folder / path.with_name(f"{name}.saved")))


save(ObjectOperation.BACKUP, "kept/originals")
save(ObjectOperation.PUT, "kept/staged")  # staged writes, moved and copied objects included
```

A `maybe_transaction` block gives you no model. The dry run in
[Clear the directory](#clear-the-directory) lists what it left, such as `.d.<token>` for `d`. Of two
names that differ in one character, the first is the backup and the second the staged write or
delete, even if both have the same content. If several blocks left such names, choose between them
by content and `get_metadata`. Save the one you need with `storage.copy(path, "kept/d.saved")`.

### Clear the directory

With raw calls, these steps fail while the transaction is active: start at
[Finish the work](#finish-the-work), which says when to take them.

1. Delete the footmarks the refused commit left in `d`. This dry run changes nothing and lists the
   footmarks of no recorded transaction:

   ```python
   from txstore import HistoryRetention, TransactionHistory

   history = TransactionHistory(storage)
   print(history.prune(HistoryRetention(), orphans=True, dry_run=True).orphans)
   ```

   Delete those under `d/` one by one, unless one is the only copy, with
   `storage.delete("d/.child.<token>")`. The list also holds the footmarks of raw transactions and
   of commits that failed part-way: keep these. If you cannot tell them apart, delete none.

2. If `d` holds an object and you need the path `d` itself, as a revert does, move the object out
   first, outside a transaction: `storage.move("d/child", "kept/child")`.

3. Remove the directory outside txstore, only if it is empty:

   ```sh
   find /srv/data/d -depth -type d -empty -delete
   ```

If `d` is still there, something in it is in use: keep it, and write to another path. A revert then
stays refused as a whole, so undo it by hand: save the originals as above, with
`model = history.load()[-1]` for `revert_last`, move each back, `d` to another path, and delete what
the transaction created. After that, `history.pop_last()` drops the record, so `revert_last` can go
on with older ones.

Do not use `storage.rmdir("d")` to clear the directory: it deletes everything in `d`, follows a
symlink, and cannot be reverted → [STORAGE.md](../../STORAGE.md#storage-abi).

### Finish the work

After a `maybe_transaction` block, put back what you saved, then change the block before you run it
again: write only one of `d` and `d/child`, and do not call `rmdir` on a directory in which the
block changed something. Unchanged, it is refused again, or commits without the objects that `rmdir`
removed.

With raw calls the transaction is still active. Do not discard it yet: that drops every staged
write, and the originals that an earlier commit attempt overwrote or deleted before it failed
part-way.

To keep `d/child` when `d` is new and written with `put`, drop it with `storage.delete("d")` and
retry the commit. Otherwise move what you staged below `d` elsewhere, for example
`storage.move("d/child", "kept/child")`, clear the directory from a second storage instance on the
same root, and retry the commit.

Start over only if the directory cannot be cleared, or `rmdir` removed what you staged in it:

1. Save the originals and the staged writes as above: the discard drops them all, not only `d` and
   `d/child`.
2. Call `storage.transaction_discard()`.
3. Clear the directory.
4. Put back first, on their own, `d` if it was a file before, every original that an earlier commit
   attempt already changed, and at its new path each object you moved or copied out of a removed
   directory.
5. Redo the other writes, moves, and deletes in a new transaction, using only one of `d` and
   `d/child`.

## Errors you will see

| Error | When |
| -- | -- |
| `StorageException` | Begin or revert while a transaction is active, commit or discard with none active, reading, copying, moving, or changing the metadata of an object deleted earlier in the same transaction, a malformed history file, a backend failure. |
| `StorageException` (path is a directory) | On the filesystem, committing a write to `d` when `d` has become a directory, or writing to `d` while a directory is there → [A directory left by a refused commit](#a-directory-left-by-a-refused-commit). |
| `StorageLockTimeoutException` | On S3, `maybe_transaction`, `revert_last`, `pop_last`, or `prune` cannot acquire the writer lock within the acquire timeout → [STORAGE.md](../../STORAGE.md#locking); a `StorageException`. |
| `StorageNotFoundException` | Deleting an object with neither an original nor a staged write, or copying or moving a source that does not exist as the transaction sees it; the root `""`, or on the filesystem a directory, as a `move` source raises `StorageException` instead → [STORAGE.md](../../STORAGE.md#storage-abi), [VALIDATION.md](../../VALIDATION.md#filename-safety). |
| `StorageNotSupportedException` | Transaction calls on HTTP or null storage, except `in_transaction()`, which returns `False` → [STORAGE.md](../../STORAGE.md#backends); also a `NotImplementedError` → [EXCEPTIONS.md](../../EXCEPTIONS.md#storage-exceptions). |

## Further reading

- [STORAGE.md](../../STORAGE.md#transactions), including the failure semantics, and
  [STORAGE.md](../../STORAGE.md#backends) for backends without transactions.
- [EXCEPTIONS.md](../../EXCEPTIONS.md#storage-exceptions) for the error classes.
- [ROADMAP.md](../../ROADMAP.md#known-deviations) for the atomicity limits.
