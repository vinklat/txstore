# Class model

The `Storage` hierarchy: the abstract base, the transaction mixin, the capability stubs, and the
four backends. This page is a class diagram plus commentary rather than a flow. Every rule shown is
owned by [STORAGE.md](../../STORAGE.md), except the HTTP redirect policy and read-only HTTP settings
→ [VALIDATION.md](../../VALIDATION.md#http-redirects); the user view is
[backends.md](../guides/backends.md).

## Code map

| Concern | Module | Notes |
| -- | -- | -- |
| ABI and shared types | `txstore/base.py` | `Storage`, `StorageException`, `StorageNotFoundException`, `StorageTooLargeException`, `StorageNotSupportedException`, `StorageLockTimeoutException`, `StorageHTTPStatusException`, `StorageType`, `transfer()`, `get_digests()` |
| Read streams | `txstore/_streams.py` | `GuardedStream`, the body every backend's `get_stream` returns → [STORAGE.md](../../STORAGE.md#storage-abi) |
| Transactions | `txstore/transaction.py` | `FootmarkMixin`, `TransactionModel`, `is_transactional` |
| Reclamation | `txstore/_reclaim.py` | `ReclaimMixin`, inherited by `FootmarkMixin` |
| Capability stubs | `txstore/_capabilities.py` | `ReadOnlyStorageMixin`, `WriteOnlyStorageMixin`, `TransactionNotSupportedMixin` |
| Backends | `txstore/storage_fs.py`, `storage_s3.py`, `storage_http.py`, `storage_null.py` | Concrete classes |
| HTTP redirects | `txstore/_http_redirect.py` | `RedirectPolicy`, held read-only by `StorageHTTP` with `verify` → [VALIDATION.md](../../VALIDATION.md#http-redirects) |

## Class diagram

![Class diagram](diagrams/class-storage.svg)

### Details that matter

- `maybe_transaction` and `is_transactional` test `isinstance(storage, FootmarkMixin)`, not a
  structural check: `TransactionNotSupportedMixin` exposes the same method names as
  `StorageNotSupportedException` stubs, so a structural check would also match the HTTP and null
  backends.
- The algorithm and the overlay live once in `FootmarkMixin`; a backend's public methods route
  through the overlay helpers, and the backend only maps relative paths to its own keys and supplies
  the primitives → [STORAGE.md](../../STORAGE.md#backend-primitives).
- `put` is shared: `Storage.put` is a `put_stream` of the bytes, so the byte count lives in one
  place per backend; the reserved-path guard is the `_obj_check_reserved` primitive, its callers →
  [STORAGE.md](../../STORAGE.md#backend-primitives); FS overrides it to resolve symlinks and refuse
  the root → [VALIDATION.md](../../VALIDATION.md#filename-safety).
- `format()` differs per backend on purpose: deleting a local tree is too easy to misuse, while
  recreating a bucket is the S3-native reset; with a prefix, `format()` and `delete_bucket()` are
  refused, since the bucket holds keys outside the root →
  [STORAGE.md](../../STORAGE.md#backend-specifics).
- `StorageS3.put_stream` keeps the ABI signature; the post-write public probe is a constructor flag,
  not a write argument → [STORAGE.md](../../STORAGE.md#s3-acl-rules).
- `StorageHTTP` exposes `base_url`, `verify`, and `redirects` as read-only properties, unlike the
  plain attributes of FS and S3: a redirect policy holds only with `verify`, so no assignment may
  bypass the URL and TLS checks → [VALIDATION.md](../../VALIDATION.md#http-redirects).

## Testing notes

`tests/test_capabilities.py` proves the stubs; `tests/test_base.py` the shared `put`, `get`,
`get_digests`, and `transfer`, size cap included; `tests/test_streams.py` `GuardedStream`;
`tests/test_storage_*.py` each backend; `tests/test_http_redirect.py` the redirect policy and the
per-hop check; `tests/test_transactions.py` the mixin on the in-memory `MemoryTxnStorage` from
`tests/helpers/storage.py` as well as on FS and S3; `tests/test_transaction.py` `maybe_transaction`
with stubs.

## Related contracts

- [STORAGE.md](../../STORAGE.md#storage-abi) owns the ABI and every backend row.
- [EXCEPTIONS.md](../../EXCEPTIONS.md#storage-exceptions) owns the exception classes.
- [VALIDATION.md](../../VALIDATION.md#http-redirects) owns the redirect policy and the read-only
  HTTP settings.
- Sibling pages: [architecture.md](architecture.md), [transactions.md](transactions.md),
  [s3.md](s3.md), [footmark.md](footmark.md).
