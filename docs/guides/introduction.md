# Introduction

txstore gives a filesystem directory and an S3 bucket one storage interface, and lets you group
writes to either into a transaction: the writes are staged and applied together on commit, a failing
block discards them, and a committed transaction can be reverted later. If the backend fails partway
through a commit, some writes may already be applied → [transactions.md](transactions.md).

## The ideas

- **One interface.** `get`, `put`, `delete`, `list`, `copy`, streams, and metadata behave the same
  on every backend that supports them; S3 stores metadata keys lowercase →
  [STORAGE.md](../../STORAGE.md#s3-metadata-rewrites).
- **Footmarks.** Inside a transaction a write goes to a hidden sibling object, a *footmark*. Commit
  copies the footmarks over the originals; discard deletes them. Reads through the same storage
  instance already see the staged state.
- **History.** Each committed transaction is recorded in `.transactions.json` at the storage root,
  so the latest one can be reverted and old ones expire by a retention policy.
- **Streaming digests.** `transfer` copies one object between any two storages in a single pass and
  returns its MD5, SHA-1, SHA-256, and SHA-512 digests; `get_digests` returns them without a copy.
- **Bounded reads.** `max_size` on `get`, `transfer`, and `get_digests` stops an untrusted source at
  the limit with `StorageTooLargeException`, a compressed HTTP body included →
  [STORAGE.md](../../STORAGE.md#storage-abi).

## End-to-end example

```python
from txstore import HistoryRetention, TransactionHistory, make_storage, maybe_transaction

src = make_storage("https://downloads.example.com/releases")
dst = make_storage("fs:///srv/data", create_path=True)

with maybe_transaction(dst, HistoryRetention.from_env()):
    digests = src.transfer("v1.2/app.tar.gz", dst)
    dst.put("v1.2/app.tar.gz.sha256", digests["SHA256"].encode())

history = TransactionHistory(dst)
print([(t.id, t.timestamp.to_json()) for t in history.load()])  # [(1, '...Z')]
history.revert_last()  # both files are gone again
```

If the body raises, nothing is written: the staged footmarks are discarded and the exception
propagates.

## Errors you will see

| Error | When |
| -- | -- |
| `StorageException` | A URL that parses but names no storage, or an AWS environment botocore rejects → [EXCEPTIONS.md](../../EXCEPTIONS.md#rules), or a backend operation, transaction, history, or lock step failed. |
| `StorageNotFoundException` | A missing object → [STORAGE.md](../../STORAGE.md#storage-abi); a `StorageException`. In a transaction → [STORAGE.md](../../STORAGE.md#footmarks). |
| `StorageHTTPStatusException` | `StorageHTTP` gets an error status other than 404; `status` holds the code → [STORAGE.md](../../STORAGE.md#backend-specifics); a `StorageException`. |
| `StorageLockTimeoutException` | The S3 writer lock is not acquired within the acquire timeout → [STORAGE.md](../../STORAGE.md#locking); a `StorageException`. |
| `ValueError` | A bad URL scheme, a malformed `s3://` path (missing bucket, empty prefix segment), an `http(s)` base path keys cannot be joined onto safely (`;params`, a dot or empty segment, a stray `%` → [Backends](backends.md#errors-you-will-see)), an ACL name, environment value, retention value, a naive `prune(now=...)`, or `max_size` → [EXCEPTIONS.md](../../EXCEPTIONS.md#other-errors). |
| `StorageTooLargeException` | An object read with `max_size`, or an HTTP history `load()`, is larger than the cap → [STORAGE.md](../../STORAGE.md#storage-abi), [VALIDATION.md](../../VALIDATION.md#read-size-cap); a `StorageException`. |
| `StorageNotSupportedException` | The backend lacks the operation (writes on HTTP, reads on the null sink) → [STORAGE.md](../../STORAGE.md#backends); both a `StorageException` and a `NotImplementedError` → [EXCEPTIONS.md](../../EXCEPTIONS.md#storage-exceptions). |

## Further reading

- [STORAGE.md](../../STORAGE.md) for the storage, transaction, and history behavior above.
- [VALIDATION.md](../../VALIDATION.md) for the URL, path, and `http(s)` base path rules behind the
  `ValueError` row.
- [EXCEPTIONS.md](../../EXCEPTIONS.md) for the full error list.
