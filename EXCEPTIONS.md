# Exception contract

Owns: exception classes, the conditions that raise them, and raising and chaining rules. Routing →
[AGENTS.md](AGENTS.md#canonical-sources).

## Rules

- Contracts write a failure as `condition → ExceptionClass`.
- Backend and storage-format failures raise `StorageException` or its subclass; a caller handling
  `StorageException` handles every storage failure.
- Wrap a library error (`ClientError`, `BotoCoreError`, `OSError`, `requests` errors) in
  `StorageException` with `raise ... from exc`, except as the next rule says; never let it escape a
  public `Storage` method. Errors from a `put_stream` source stream →
  [STORAGE.md](STORAGE.md#storage-abi).
- A `requests` error raised while sending a request for a URL with a query → `StorageException`
  raised after the handler, with no cause and no context: its text quotes the query, which a
  redirect target may carry as a bearer signature.
- Invalid arguments and configuration raise `ValueError`, except a URL that parses but cannot name a
  storage (empty, HTTP or S3 without host, `s3://` without resolved keys) or an AWS environment that
  botocore rejects: `make_storage` or the backend constructor raises `StorageException` →
  [STORAGE.md](STORAGE.md#construction); a malformed `s3://` path stays `ValueError` →
  [Other errors](#other-errors).
- Unsupported backend operations → [Storage exceptions](#storage-exceptions).
- An attribute an exception adds, such as `status` or `key`, survives `copy` and `pickle`.
- Messages state the condition and the object; secrets never appear →
  [CONFIG.md](CONFIG.md#secrets).

## Storage exceptions

| Exception | Module | Raised when |
| -- | -- | -- |
| `StorageException` | `txstore/base.py` | A backend operation, transaction, history, or lock step fails → [STORAGE.md](STORAGE.md#failure-semantics). |
| `StorageNotFoundException` | `txstore/base.py` | The named object is missing → [STORAGE.md](STORAGE.md#storage-abi); subclass of `StorageException`. |
| `StorageHTTPStatusException` | `txstore/base.py` | `StorageHTTP` gets an error status other than 404, carried in `status` → [STORAGE.md](STORAGE.md#backend-specifics); subclass of `StorageException`. |
| `StorageTooLargeException` | `txstore/base.py` | An object read with `max_size` is larger → [STORAGE.md](STORAGE.md#storage-abi), or a history `load()` on a non-transactional storage passes its cap → [VALIDATION.md](VALIDATION.md#read-size-cap); subclass of `StorageException`. |
| `StorageNotSupportedException` | `txstore/base.py` | A read-only, write-only, or non-transactional backend is asked for an operation it lacks → [STORAGE.md](STORAGE.md#backends); subclass of `StorageException` and `NotImplementedError`. |
| `StorageLockTimeoutException` | `txstore/base.py` | The S3 history lock is not acquired within the acquire timeout → [STORAGE.md](STORAGE.md#locking); subclass of `StorageException`. |

## Other errors

| Error | Raised when |
| -- | -- |
| `ValueError` | Unsupported URL scheme, an authority that does not parse, an `s3://` URL holding `@`, an `fs://` URL with an authority or a path that is not absolute, or a storage URL holding `?` or `#` → [VALIDATION.md](VALIDATION.md#storage-urls). |
| `ValueError` | Empty S3 bucket, or an S3 prefix with an empty segment → [VALIDATION.md](VALIDATION.md#s3-url-path-split). |
| `ValueError` | Unsafe HTTP join passed to `join_url`, or an `http(s)` base path refused by `StorageHTTP` or `make_storage` → [VALIDATION.md](VALIDATION.md#http-url-join-safety). |
| `StorageException` | A key join `StorageHTTP` rejects, which `join_url` alone raises as `ValueError` → [VALIDATION.md](VALIDATION.md#http-url-join-safety). |
| `ValueError` | Invalid canned ACL → [VALIDATION.md](VALIDATION.md#s3-canned-acls). |
| `ValueError` | Invalid redirect allow-list or allow-list entry, or a redirect policy with TLS verification off → [VALIDATION.md](VALIDATION.md#http-redirects). |
| `ValueError` | Invalid environment value → [VALIDATION.md](VALIDATION.md#environment-values). |
| `ValueError` | Out-of-range retention, or a naive or non-`datetime` `now` passed to `select_expired` or `prune` → [VALIDATION.md](VALIDATION.md#history-retention). |
| `ValueError` | Invalid `max_size` passed to a capped read → [VALIDATION.md](VALIDATION.md#read-size-cap). |
| `io.UnsupportedOperation` | `seek`, `tell`, or `fileno` on a non-`fs` `get_stream` body → [STORAGE.md](STORAGE.md#storage-abi); also a `ValueError`. |
| `ValueError` | Out-of-range timestamp passed to `Timestamp`; one in a history record raises `StorageException` instead → [STORAGE.md](STORAGE.md#timestamps). |
| `ValueError` | Out-of-range transaction id → [STORAGE.md](STORAGE.md#lifecycle). |

## Maintenance

A new exception class adds a row to [Storage exceptions](#storage-exceptions) in the same change;
`scripts/check_docs.py` fails when the table and the `class *Exception` definitions differ.
