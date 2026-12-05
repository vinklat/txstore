# Architecture

How the modules of `txstore` depend on each other, why no import is deferred, and where
configuration enters. The rules are owned by [STRUCTURE.md](../../STRUCTURE.md#dependencies) and
[CONFIG.md](../../CONFIG.md#resolution), and the library environment by
[CONFIG.md](../../CONFIG.md#secrets) and [TLS trust](../../CONFIG.md#tls-trust); the user view is
[introduction.md](../guides/introduction.md).

## Code map

| Concern | Module | Notes |
| -- | -- | -- |
| Public surface | `txstore/__init__.py` | Re-exports; `__all__` is the API. |
| ABI | `txstore/base.py` | `Storage`, exceptions, `transfer()`. |
| Read streams | `txstore/_streams.py` | `GuardedStream`, the body every backend's `get_stream` returns. |
| Construction | `txstore/factory.py` | `make_storage()`; reads `TXSTORE_*` through `_env`. |
| Transactions | `txstore/transaction.py` | `FootmarkMixin` owns the algorithm; backends supply primitives. |
| Reclamation | `txstore/_reclaim.py` | `ReclaimMixin`: footmark classification and reclamation. |
| History | `txstore/history.py` | Records, retention, `history_lock`. |
| Wire and time | `txstore/_footmark_wire.py`, `txstore/_timestamp.py` | Pure, dependency-free. |
| Environment | `txstore/_env.py` | The single `os.environ` reader → [STRUCTURE.md](../../STRUCTURE.md#layout); `requests` and botocore read their own → [CONFIG.md](../../CONFIG.md#secrets), [TLS trust](../../CONFIG.md#tls-trust). |

## Module graph

![Module graph](diagrams/architecture-modules.svg)

### Details that matter

- The graph leaves out the edges from each backend and `factory` into `base` and `url`; every other
  import is drawn → [STRUCTURE.md](../../STRUCTURE.md#dependencies).
- `maybe_transaction` lives in `history` beside `TransactionHistory` and `history_lock`, so the
  dependency runs one way, `history` → `transaction`, and no import is deferred;
  `tests/test_package.py` fails on a new one.
- `history_lock` enters the backend's `_obj_lock` primitive (`flock` in `storage_fs`, `s3_lock` from
  `_s3_lock` in `storage_s3`), and the reserved-object ACL belongs to `StorageS3`, so `history`
  imports no backend and no `_s3_*` module → [STRUCTURE.md](../../STRUCTURE.md#dependencies).
- Configuration never enters at import: `_env` is read by `make_storage` and
  `HistoryRetention.from_env` on each call, so a test or caller can set variables at any time.
- `_env` reads only `TXSTORE_*`. Each `StorageS3` construction opens a fresh boto3 session that
  reads the AWS config file and the profile, CA, and proxy variables again →
  [CONFIG.md](../../CONFIG.md#secrets), [TLS trust](../../CONFIG.md#tls-trust); which values refuse
  construction → [STORAGE.md](../../STORAGE.md#construction).
- The `mypy_boto3_s3` stubs appear only under `TYPE_CHECKING`; the runtime dependency set stays
  small enough for Debian testing → [SETUP.md](../../SETUP.md#dependency-policy).

## Testing notes

`tests/test_package.py` walks the source with `ast` and asserts every rule of the graph above: the
leaves, the façade direction, who may import a backend, the deferred-import set, the runtime
dependency allowlist, and the single environment reader.

## Related contracts

- [STRUCTURE.md](../../STRUCTURE.md) owns layout and import directions;
  [STYLE.md](../../STYLE.md#python-baseline) owns the deferred-import rule.
- [CONFIG.md](../../CONFIG.md) owns the settings `make_storage` resolves and, under
  [Secrets](../../CONFIG.md#secrets) and [TLS trust](../../CONFIG.md#tls-trust), what the HTTP and
  S3 libraries read themselves.
- Sibling pages: [class.md](class.md), [transactions.md](transactions.md), [s3.md](s3.md),
  [footmark.md](footmark.md).
