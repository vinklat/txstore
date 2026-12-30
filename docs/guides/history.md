# History and retention

The transaction log at the storage root: listing it, reverting the latest transaction, pruning old
ones, and the lock that serializes writers.

## The log

`maybe_transaction` appends `{"id": ..., "timestamp": ...}` to `.transactions.json` for every commit
that changed something. The file and its lock, `.transactions.lock`, are reserved names, matched
whatever their case: writes, deletes, metadata calls, and `move` refuse them, and `copy` refuses
them as a destination → [VALIDATION.md](../../VALIDATION.md#filename-safety).

```python
from txstore import TransactionHistory

history = TransactionHistory(storage)
history.load()  # [TransactionModel(id=1, timestamp=Timestamp(...)), ...]
history.revert_last()  # undo the newest transaction, drop its record, and return it
history.pop_last()  # drop the newest record without touching objects
```

Revert is latest-only; walk back by calling it repeatedly. On the filesystem, do not revert past an
`rmdir` of a directory that a transaction moved or copied objects out of: they are lost →
[STORAGE.md](../../STORAGE.md#lifecycle), [Transactions](transactions.md#rules-worth-knowing).

With no other writer running, note the last record in the history before `revert_last` or
`pop_last`. If the call raises, load the history again and rerun only if that same record, `id` and
`timestamp`, is still the last one. A failed history write is read back, and one found in place
succeeds with a warning in the `txstore.history` log. On the filesystem, a warning that names
`Directory fsync failed` means a power loss can still restore the old history →
[STORAGE.md](../../STORAGE.md#failure-semantics). The write can still raise although it landed, when
the read back fails too. On S3 it can also land after it raised, even after your check: a rerun
would then drop one transaction more, and any history written since, by you or another writer, is
replaced. Wait before you rerun or write again, and load the history again just before a rerun. That
narrows the risk but does not remove it → [ROADMAP.md](../../ROADMAP.md#known-deviations). The id
alone is not enough, since the next writer reuses a dropped id.

If another writer may have committed since the note, this check is not enough: the call may have
dropped that writer's record, which leaves the noted one last again.

If the commit or history write of a `maybe_transaction` block raises, some or all of its writes may
already be applied, recorded or not. Check the history and the objects before a rerun: a `delete`
that already applied fails, and reverting the rerun restores the objects as the failed run left them
→ [STORAGE.md](../../STORAGE.md#failure-semantics). On S3, wait before this check too: a history
write that lands later can record the block twice, or replace the history written since and drop the
rerun's record → [ROADMAP.md](../../ROADMAP.md#known-deviations).

## Retention

Old records and their footmarks are pruned by age, with a floor of the `keep` highest transaction
ids that never expire:

```python
from txstore import HistoryRetention

policy = HistoryRetention(keep=20, max_age_days=90)  # explicit
policy = HistoryRetention.from_env()  # TXSTORE_HISTORY_* or the defaults
history.prune(policy)  # PruneResult(records, footmark_paths, orphans)
history.prune(policy, orphans=True, dry_run=True)  # also list leftover footmarks, change nothing
```

Passing a policy to `maybe_transaction` prunes after each recorded commit. `max_age_days=0` disables
expiry; an explicit `prune(..., orphans=True)` still sweeps orphans →
[STORAGE.md](../../STORAGE.md#retention). A pruned transaction stays applied; it just cannot be
reverted any more.

The orphan sweep (`orphans=True`) removes footmarks that belong to no record: leftovers of a crashed
writer, a failed or interrupted discard, a failed commit, a raw `transaction_begin` /
`transaction_commit` (which records nothing, so its model stops being revertable), or a history file
you moved away → [STORAGE.md](../../STORAGE.md#retention). It only runs when you ask for it. After a
failed commit, first [save what exists only once](transactions.md#save-what-exists-only-once).

## The writer lock

| Backend | Lock |
| -- | -- |
| Filesystem | `flock` on `.transactions.lock`; waits until free. |
| S3 | A conditional write of `.transactions.lock`; retries until the acquire timeout, and takes over a lock whose TTL has passed → [STORAGE.md](../../STORAGE.md#locking). |

On an endpoint that ignores `If-Match` on deletes, the writer lock can fail to exclude writers →
[STORAGE.md](../../STORAGE.md#locking); what to do → [Backends](backends.md#s3-specifics).

The lock covers the whole `maybe_transaction` block, so a long transfer holds it for its duration.
It is not re-entrant: `maybe_transaction`, `revert_last`, `pop_last`, or `prune` called inside a
block on the same root raises `StorageException` instead of waiting, through any instance of the
root (on S3, with the same endpoint spelling) → [STORAGE.md](../../STORAGE.md#locking).

## Errors you will see

| Error | When |
| -- | -- |
| `StorageException` | Malformed history file or record, a failed history write (which, rarely, may still have landed → [The log](#the-log)), lock failure, a nested lock on the same root, revert on a non-transactional backend. |
| `StorageException` (unlistable directory) | On the filesystem, a call that lists footmarks meets a directory it cannot list, such as a root-owned `lost+found`; no object changes, but `maybe_transaction` leaves its footmarks to an orphan sweep. Make it readable, or use a subdirectory as the root → [STORAGE.md](../../STORAGE.md#failure-semantics). |
| `StorageException` (path is a directory) | On the filesystem, reverting a transaction that wrote, moved, or deleted `d`, or changed its metadata, while a directory `d` is there, left by `mkdir("d")`, by a write to `d/child` outside a transaction, by a later one that was reverted or whose block failed, or by another program, which can also leave a symlink to a directory. If a block failed, first [save what exists only once](transactions.md#save-what-exists-only-once). Then [clear the directory](transactions.md#clear-the-directory) and revert again. Do not sweep orphans: that also deletes backups you may need → [STORAGE.md](../../STORAGE.md#lifecycle). |
| `StorageLockTimeoutException` | The S3 writer lock is not acquired within the acquire timeout; `key` names the lock object → [STORAGE.md](../../STORAGE.md#locking); a `StorageException`. |
| `StorageTooLargeException` | `load()` on a storage without transactions (HTTP) meets a history over the cap → [VALIDATION.md](../../VALIDATION.md#read-size-cap); a `StorageException`. |
| `ValueError` | `keep` or `max_age_days` out of range, a non-integer `TXSTORE_HISTORY_*` value, or a naive or non-`datetime` `now` passed to `prune` → [VALIDATION.md](../../VALIDATION.md#history-retention). |

## FAQ

**The history file is corrupt; how do I recover?** Move it away outside txstore, for example with
`mv` or the S3 console; `storage.move` refuses reserved names. Writes resume, the recorded
transactions can no longer be reverted, and an orphan sweep reclaims their footmarks.

**A process crashed holding the S3 lock.** It expires once its TTL passes →
[STORAGE.md](../../STORAGE.md#locking). To clear it sooner, once you are sure no writer is running,
delete the object a waiter's `StorageLockTimeoutException.key` names (`.transactions.lock` under the
storage prefix) outside txstore, for example with the S3 console or CLI; `storage.delete` refuses
reserved names. A `StorageLockTimeoutException` naming a refused take-over usually means the lock
stayed expired or corrupt while your S3 endpoint refused the conditional overwrite txstore uses to
take it over; clear it as above. This recurs whenever a lock expires, until the endpoint enforces
that conditional overwrite.

## Further reading

- [STORAGE.md](../../STORAGE.md#transaction-history) for records, retention, and locking.
- [STORAGE.md](../../STORAGE.md#failure-semantics) for what a failed history write or listing leaves
  behind.
- [CONFIG.md](../../CONFIG.md#history-retention) for the retention settings.
