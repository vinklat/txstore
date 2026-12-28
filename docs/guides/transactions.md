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
| Two transactions on one instance | Refused: one active transaction per instance. |
| Backend fails during commit | Atomicity is best-effort; some objects may already be applied. |

## A directory left by a refused commit

After a refused `maybe_transaction` block, the directory `d` and the block's hidden footmarks stay;
after a block whose body raised, only the directory does →
[STORAGE.md](../../STORAGE.md#failure-semantics). A later block that writes only below `d` needs no
cleanup. One that writes the file `d` raises `StorageException` until the directory is cleared.

If the block replaced a file `d` that has since become a directory, or called `rmdir`, a footmark
may be the only copy of an object. Save it before you delete any footmark or sweep orphans →
[STORAGE.md](../../STORAGE.md#failure-semantics).

To clear the directory:

1. Delete the refused block's own footmarks in it, by the paths `storage.hidden_objects()` returns:
   `storage.delete("d/.child.<token>")`. The block applied nothing, so they undo nothing. Keep the
   footmarks of any other transaction.

2. Remove it outside txstore, only if it is empty:

   ```sh
   find /srv/data/d -depth -type d -empty -delete
   ```

If `d` is still there, something in it is in use: keep it, and write to another path. Do not use
`storage.rmdir("d")` for this: it deletes everything in `d`, follows a symlink, and cannot be
reverted → [STORAGE.md](../../STORAGE.md#lifecycle).

With raw calls the transaction is still active. Unless an earlier commit attempt failed part-way →
[STORAGE.md](../../STORAGE.md#lifecycle), start over:

1. Read what you still need with `storage.get` and `storage.get_metadata`: the discard drops every
   staged write, not only `d` and `d/child`. If `d` was a file before, include its backup footmark.
   Note file modes too, which `get_metadata` does not return.
2. Call `storage.transaction_discard()`.
3. Clear the directory as above.
4. If `d` was a file before, put it back first, on its own.
5. Redo the writes, moves, and deletes in a new transaction, using only one of `d` and `d/child`.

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
