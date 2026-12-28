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
| On the filesystem, `put` to a new `d`, then to `d/child` or `mkdir("d")` | The commit is refused with nothing applied, since `d` cannot be a file and a directory; if `d` already was a file, the second call raises instead. Write only one of the two → [A directory left by a refused commit](#a-directory-left-by-a-refused-commit), [VALIDATION.md](../../VALIDATION.md#filename-safety). |
| `rmdir("d")` on the filesystem | Acts at once, even in a transaction, and is never undone. After a move or copy out of `d`, a body that raises or a later revert deletes the only copy left; after a move or change in `d` in the same block, the commit is refused. Call it on its own, once you no longer need to revert → [STORAGE.md](../../STORAGE.md#storage-abi), [Lifecycle](../../STORAGE.md#lifecycle). |
| Two transactions on one instance | Refused: one active transaction per instance. |
| Backend fails during commit | Atomicity is best-effort; some objects may already be applied. |

## A directory left by a refused commit

After a refused `maybe_transaction` block, the directory `d` and the block's hidden footmarks stay;
after a block whose body raised, only the directory does, unless the discard failed too →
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

Stop every other writer first, and keep them stopped until you have finished. `save` copies
footmarks to `kept/`, which must be empty before, with their metadata and file mode, which `get`
would lose. It reads the operation from the last byte of the token →
[STORAGE.md](../../STORAGE.md#footmarks):

```python
from base64 import b64decode
from pathlib import PurePosixPath

from txstore import ObjectOperation, TransactionHistory, history_lock, make_storage

other = make_storage("fs:///srv/data")  # a second instance, so the copies are not staged


def save(footmarks):  # `a/.d.<token>` becomes `kept/<operation>/a/_d.<token>`
    for path in map(PurePosixPath, footmarks):
        token = path.name.rpartition(".")[2]
        operation = ObjectOperation(b64decode(token.replace("@", "/"))[-1])
        copy = PurePosixPath("kept", operation.name, path.with_name(f"_{path.name[1:]}"))
        other.copy(str(path), str(copy))
```

With raw calls, or for a refused revert, save what that one transaction left. `model` is what
`transaction_begin` returned, or `TransactionHistory(other).load()[-1]` for `revert_last`:

```python
save(other.find_transaction_footmarks([model]))
```

A `maybe_transaction` block yields no model, so save every footmark of no recorded transaction:

```python
with history_lock(other):  # another writer's staged changes would look like leftovers
    records = TransactionHistory(other).load()
    save(other.find_orphaned_footmarks([record.footmarks for record in records]))
```

`kept/BACKUP` then holds the originals, `kept/PUT` the staged writes, moved and copied objects
included, and `kept/DELETE` an empty object for each staged delete.

After a `maybe_transaction` block, `kept` can also hold what older failed blocks and raw
transactions left, and such a copy can be older than the object there now. Choose by content,
`get_metadata`, and file mode, and put back only what this incident lost: the original of a `d` that
became a directory, an object moved or copied out of a removed directory, or an original that a
commit which failed part-way overwrote or deleted.

### Clear the directory

If `d` is a symlink to a directory, remove only the link, outside txstore, instead of these steps:
they would move objects out of its target and leave the link in place.

After a raw `transaction_commit` that was refused or failed part-way, these steps fail, since the
transaction is still active: start at [Finish the work](#finish-the-work), which says when to take
them.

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
   first, outside a transaction, to a free path outside `kept/`, since `move` replaces what is
   there: `storage.move("d/child", "moved/child")`.

3. Remove the directory outside txstore, only if it is empty:

   ```sh
   find /srv/data/d -depth -type d -empty -delete
   ```

After a refused revert, call the revert again. If it succeeds and a failed block had left `d`, put
back what that block lost, to a free path if its new path is below `d`. Only then delete the objects
in `kept/`, if you saved any.

If `d` is still there, something in it is in use: keep it, and write to another path. A revert that
needs `d` then stays refused as a whole. Undo that transaction by hand, in this order:

1. Save its copies with `model` as above. Before you move any, delete what the transaction created:
   each object in `kept/PUT` with none for the same path in `kept/BACKUP`, except `d`. Keep one you
   still need: after a move or copy out of a directory since removed, it is the only copy.
2. Move each original in `kept/BACKUP` back, `d` to another path.
3. After a refused `revert_last`, check that `history.load()[-1]` is still `model`, then drop the
   record with `history.pop_last()`. An older record that wrote, deleted, or changed the metadata of
   `d` is refused in the same way. Raw calls leave no record: skip this step.

Do not use `storage.rmdir("d")` to clear the directory: it deletes everything in `d`, follows a
symlink, and cannot be reverted → [STORAGE.md](../../STORAGE.md#storage-abi).

### Finish the work

After a raw `transaction_commit` that was refused or failed part-way, the transaction is still
active. Retry the commit if one of these is enough:

- `d` is new, written with `put`, and now a directory, not a symlink, and you want what you staged
  below it: drop the write of `d` with `storage.delete("d")`.
- You staged nothing below `d`: remove the symlink itself, or the directory if it is empty, outside
  txstore.

Otherwise [save the copies](#save-what-exists-only-once) first, since a discard deletes the
footmarks they come from, and call `storage.transaction_discard()`. The rest is the same as after a
`maybe_transaction` block:

1. Clear the directory, if you need the path `d`.
2. If a commit failed part-way, delete each new object it created: one your work wrote that is in
   `kept/PUT` with none for the same path in `kept/BACKUP`. A rerun would take it for an original,
   and a revert would then keep it.
3. Only then put back what this incident lost. An object moved or copied out of a removed directory
   goes to its new path. No later revert undoes this step, so first copy what is at a path if you
   may want it back.
4. Run the work again in a new transaction, with only one of `d` and `d/child`, and without the
   `rmdir` and the steps on objects it removed. Unchanged, it can fail again, or commit without
   those objects.

When the result is right, delete the objects in `kept/`, which `list()` shows. The hidden footmarks
of a failed block or of a dropped record stay until an orphan sweep, which covers the whole root →
[history.md](history.md#retention).

## Errors you will see

| Error | When |
| -- | -- |
| `StorageException` | Begin or revert while a transaction is active, commit or discard with none active, reading, copying, moving, or changing the metadata of an object deleted earlier in the same transaction, a malformed history file, a backend failure. |
| `StorageException` (path is a directory) | On the filesystem, committing or reverting a transaction that wrote or deleted `d`, or changed its metadata, when `d` has become a directory, or writing to `d` while a directory is there → [A directory left by a refused commit](#a-directory-left-by-a-refused-commit), [VALIDATION.md](../../VALIDATION.md#filename-safety). |
| `StorageLockTimeoutException` | On S3, `maybe_transaction`, `revert_last`, `pop_last`, or `prune` cannot acquire the writer lock within the acquire timeout → [STORAGE.md](../../STORAGE.md#locking); a `StorageException`. |
| `StorageNotFoundException` | Deleting an object with neither an original nor a staged write, or copying or moving a source that does not exist as the transaction sees it; the root `""`, or on the filesystem a directory, as a `move` source raises `StorageException` instead → [STORAGE.md](../../STORAGE.md#storage-abi), [VALIDATION.md](../../VALIDATION.md#filename-safety). |
| `StorageNotSupportedException` | Transaction calls on HTTP or null storage, except `in_transaction()`, which returns `False` → [STORAGE.md](../../STORAGE.md#backends); also a `NotImplementedError` → [EXCEPTIONS.md](../../EXCEPTIONS.md#storage-exceptions). |

## Further reading

- [STORAGE.md](../../STORAGE.md#transactions), including the failure semantics, and
  [STORAGE.md](../../STORAGE.md#backends) for backends without transactions.
- [EXCEPTIONS.md](../../EXCEPTIONS.md#storage-exceptions) for the error classes.
- [ROADMAP.md](../../ROADMAP.md#known-deviations) for the atomicity limits.
