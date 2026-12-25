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

Revert is latest-only; walk back by calling it repeatedly.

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
writer, a failed or interrupted discard, a failed commit, a commit applied but left unrecorded, a
raw `transaction_begin` / `transaction_commit` (which records nothing, so its model stops being
revertable), or a history file you moved away → [STORAGE.md](../../STORAGE.md#retention). It only
runs when you ask for it.

## The writer lock

| Backend | Lock |
| -- | -- |
| Filesystem | `flock` on `.transactions.lock`; waits until free. |
| S3 | A conditional write of `.transactions.lock`; renewed while held; retries until the acquire timeout, and takes over a lock nobody renews → [STORAGE.md](../../STORAGE.md#locking). |

On an endpoint that ignores `If-Match` on deletes, the writer lock can fail to exclude writers →
[STORAGE.md](../../STORAGE.md#locking); what to do → [Backends](backends.md#s3-specifics).

On S3 a background thread renews the lock. The lock counts as lost while S3 stays unreachable for
too long to renew it, and for good once a renewal finds that someone took or deleted it →
[STORAGE.md](../../STORAGE.md#locking). A block that ends with its lock lost raises
`StorageException`, and its staged writes are discarded where possible; run it again. A lock found
lost later, between the commit and the history write, leaves the writes applied but unrecorded, so
they cannot be reverted → [STORAGE.md](../../STORAGE.md#failure-semantics).

When the history write itself fails, the block raises with its writes applied, and on S3 its record
may still have been saved. Before you run the block again, look through `load()` for a record whose
`timestamp` is when the block began, not only at the newest: another writer may have committed
since. If it is there, the block is complete → [STORAGE.md](../../STORAGE.md#failure-semantics).

`revert_last`, `pop_last`, and `prune` also raise `StorageException` when the lock is lost or the
history write fails, and can be run again. A `revert_last` stopped partway may have reverted only
some objects; a rerun finishes it → [STORAGE.md](../../STORAGE.md#lifecycle). Check `load()` first:
`revert_last` and `pop_last` act on the newest record. Rerun them only if that is still the one you
meant: another writer may have committed, or, when S3 failed during the history write, your record
may already be gone → [STORAGE.md](../../STORAGE.md#locking).

The lock covers the whole `maybe_transaction` block, so a long transfer holds it for its duration.
It is not re-entrant: `maybe_transaction`, `revert_last`, `pop_last`, or `prune` called inside a
block on the same root raises `StorageException` instead of waiting, through any instance of the
root (on S3, with the same endpoint spelling) → [STORAGE.md](../../STORAGE.md#locking).

## Errors you will see

| Error | When |
| -- | -- |
| `StorageException` | Malformed history file or record, lock failure or a lost S3 lock, a nested lock on the same root, revert on a non-transactional backend. |
| `StorageException` (changed history) | On S3, `.transactions.json` was changed, also by hand, while a block, `revert_last`, `pop_last`, or `prune` ran; a block's writes may then be applied but unrecorded → [STORAGE.md](../../STORAGE.md#locking). |
| `StorageLockTimeoutException` | The S3 writer lock is not acquired within the acquire timeout; `key` names the lock object → [STORAGE.md](../../STORAGE.md#locking); a `StorageException`. |
| `StorageTooLargeException` | `load()` on a storage without transactions (HTTP) meets a history over the cap → [VALIDATION.md](../../VALIDATION.md#read-size-cap); a `StorageException`. |
| `ValueError` | `keep` or `max_age_days` out of range, a non-integer `TXSTORE_HISTORY_*` value, or a naive or non-`datetime` `now` passed to `prune` → [VALIDATION.md](../../VALIDATION.md#history-retention). |

## FAQ

**The history file is corrupt; how do I recover?** Stop all writers first, then move it away outside
txstore, for example with `mv` or the S3 console; `storage.move` refuses reserved names. Writes
resume, the recorded transactions can no longer be reverted, and an orphan sweep reclaims their
footmarks → [STORAGE.md](../../STORAGE.md#failure-semantics).

**A process crashed holding the S3 lock.** The next writer takes it over within a few minutes,
inside its own acquire timeout → [STORAGE.md](../../STORAGE.md#locking). It can take longer if the
waiting process's clock runs behind → [ROADMAP.md](../../ROADMAP.md#known-deviations); run a writer
that timed out again. If the crashed process ran txstore up to 0.1.6, its lock lasts up to 12 hours
and every writer times out until then, so clear it by hand. To clear the lock sooner, once you are
sure no writer is running, delete the object a waiter's `StorageLockTimeoutException.key` names
(`.transactions.lock` under the storage prefix) outside txstore, for example with the S3 console or
CLI; `storage.delete` refuses reserved names. A `StorageLockTimeoutException` naming a refused
take-over usually means the lock stayed expired or corrupt while your S3 endpoint refused the
conditional overwrite txstore uses to take it over; clear it as above. This recurs whenever a lock
expires, until the endpoint enforces that conditional overwrite.

## Further reading

- [STORAGE.md](../../STORAGE.md#transaction-history) for records, retention, and locking.
- [CONFIG.md](../../CONFIG.md#history-retention) for the retention settings.
