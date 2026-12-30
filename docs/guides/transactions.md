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
footmarks to `kept/`, with their metadata and file mode, which `get` would lose. If `kept/` is in
use, change the name in the snippet. The operation is the last byte of the token →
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

A `maybe_transaction` block yields no model, so save every footmark of no recorded transaction. Do
this for a refused revert too, if a later block failed:

```python
with history_lock(other):  # another writer's staged changes would look like leftovers
    records = TransactionHistory(other).load()
    save(other.find_orphaned_footmarks([record.footmarks for record in records]))
```

`kept/BACKUP` then holds the originals, `kept/PUT` the staged writes, moved and copied objects
included, and `kept/DELETE` an empty object for each staged delete.

**`kept/` is your safety net for the rest of this page.** Before you overwrite or delete an object,
compare it with the copies there, and copy it aside if it is in none of them. Keep `kept/` until you
have checked the result. Older failed blocks and raw transactions can have left copies in it too, so
choose by content, `get_metadata`, and file mode.

### Clear the directory

If `d` is a symlink to a directory, remove only the link, outside txstore, instead of these steps:
they would move objects out of its target and leave the link in place.

While a raw transaction is active, these steps fail: see [Try again](#try-again) first.

1. Delete the footmarks the refused commit left in `d`. This dry run changes nothing and lists the
   footmarks of no recorded transaction:

   ```python
   from txstore import HistoryRetention, TransactionHistory

   history = TransactionHistory(storage)
   print(history.prune(HistoryRetention(), orphans=True, dry_run=True).orphans)
   ```

   Once they are saved, delete those under `d/` one by one, with
   `storage.delete("d/.child.<token>")`. Keep those of a raw transaction you may still revert.

2. If you need the path `d` itself, as a revert does, empty it; `find /srv/data/d ! -type d` lists
   what is left, hidden files and symlinks included. Remove each symlink outside txstore first, and
   note its target: `storage.move` never takes out the link itself. Clear each FIFO, socket, and
   device outside txstore too: `move` refuses them. Then move each file that is no footmark, outside
   a transaction, to a free path outside `kept/`, since `move` replaces what is there:
   `storage.move("d/child", "moved/child")`.

3. Before a revert, skip this step: the revert removes an empty `d` itself. Otherwise, remove the
   directory outside txstore, only if it is empty:

   ```sh
   find /srv/data/d -depth -type d -empty -delete
   ```

If `d` is still there after step 3, something in it is in use: keep it, and write to another path.

Do not use `storage.rmdir("d")` to clear the directory: it deletes everything in `d`, follows a
symlink, and cannot be reverted → [STORAGE.md](../../STORAGE.md#storage-abi).

### Try again

**A refused revert:** call it again once `d` holds nothing but directories, or, if `d` is itself a
symlink, once that link is gone → [Clear the directory](#clear-the-directory),
[STORAGE.md](../../STORAGE.md#lifecycle). If a later committed transaction wrote below `d`, its
footmarks there block the revert too: revert that transaction first. Until `d` is clear, the revert
stays refused as a whole, and you can only copy what you need out of `kept/`.

**A raw `transaction_commit`:** the transaction is still active. Call `transaction_commit()` again
if one of these is enough:

- The commit failed part-way, and the cause is gone.
- You staged nothing below `d`, and removed the symlink itself, or the empty directory, outside
  txstore.
- `d` is new, written with `put`, and now a directory, not a symlink, and you want what you staged
  below it: drop the write of `d` with `storage.delete("d")` first.

Otherwise save the footmarks, call `storage.transaction_discard()`, which deletes them, and go on as
after a block.

**A `maybe_transaction` block:** clear `d` if you need that path, and run the block again with only
one of `d` and `d/child`, and without an `rmdir` or the steps on objects it removed. If the commit
failed part-way, an `rmdir` ran, or another program replaced `d`, first compare the storage with
`kept/`: some writes may be applied, and some objects gone. A revert of the new run restores what
that run found.

The hidden footmarks of a failed block stay until an orphan sweep, which covers the whole root →
[history.md](history.md#retention).

## Errors you will see

| Error | When |
| -- | -- |
| `StorageException` | Begin or revert while a transaction is active, commit or discard with none active, reading, copying, moving, or changing the metadata of an object deleted earlier in the same transaction, a malformed history file, a backend failure. |
| `StorageException` (path is a directory) | On the filesystem, committing or reverting a transaction that wrote or deleted `d`, or changed its metadata, when `d` has become a directory (for a revert, one that holds a file, or a symlink to any directory), or writing to `d` while a directory is there → [A directory left by a refused commit](#a-directory-left-by-a-refused-commit), [STORAGE.md](../../STORAGE.md#lifecycle), [VALIDATION.md](../../VALIDATION.md#filename-safety). |
| `StorageLockTimeoutException` | On S3, `maybe_transaction`, `revert_last`, `pop_last`, or `prune` cannot acquire the writer lock within the acquire timeout → [STORAGE.md](../../STORAGE.md#locking); a `StorageException`. |
| `StorageNotFoundException` | Deleting an object with neither an original nor a staged write, or copying or moving a source that does not exist as the transaction sees it. Deleting or moving the root `""` or, on S3, a path ending in `/`, `/.`, or `/..`, or moving a directory on the filesystem, raises `StorageException` instead → [STORAGE.md](../../STORAGE.md#storage-abi), [VALIDATION.md](../../VALIDATION.md#filename-safety). |
| `StorageNotSupportedException` | Transaction calls on HTTP or null storage, except `in_transaction()`, which returns `False` → [STORAGE.md](../../STORAGE.md#backends); also a `NotImplementedError` → [EXCEPTIONS.md](../../EXCEPTIONS.md#storage-exceptions). |

## Further reading

- [STORAGE.md](../../STORAGE.md#transactions), including the failure semantics, and
  [STORAGE.md](../../STORAGE.md#backends) for backends without transactions.
- [EXCEPTIONS.md](../../EXCEPTIONS.md#storage-exceptions) for the error classes.
- [ROADMAP.md](../../ROADMAP.md#known-deviations) for the atomicity limits.
