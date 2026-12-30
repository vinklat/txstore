# Changelog

Released changes and their upgrade notes. Planned work → [ROADMAP.md](ROADMAP.md); entry format and
release steps → [SETUP.md](SETUP.md#release).

## Unreleased

| Change | Migration |
| -- | -- |
| `Storage.list_sizes()` | New: the size in bytes of every object `list()` names, without a request per object → [STORAGE.md](STORAGE.md#storage-abi). |
| New abstract method | A `Storage` subclass outside txstore cannot be constructed until it defines `list_sizes`; subclasses of the shipped backends inherit it → [STORAGE.md](STORAGE.md#storage-abi). |
| `StorageHTTPStatusException` | New: `StorageHTTP` raises it for an error status other than 404, with the code in `status` → [STORAGE.md](STORAGE.md#backend-specifics). It is a `StorageException` with the same message, so only code that compares the exact class needs a change. |
| HTTP 1xx and 600+ answers | `StorageHTTP` raises `StorageHTTPStatusException` → [STORAGE.md](STORAGE.md#backend-specifics), and every read but `exists` and `get_metadata` counts a read error → [STORAGE.md](STORAGE.md#storage-abi); it took them for success, so `exists` answered `True` and `transfer` stored an empty object or the error body. |
| History write that failed but landed | A history write found in place after a lost S3 response or a failed `fs` directory fsync succeeds with a warning in the `txstore.history` log instead of raising, so a rerun no longer drops or records one transaction more. To act on a failed fsync, watch that log for `Directory fsync failed` → [STORAGE.md](STORAGE.md#failure-semantics). |
| S3 history and lock reads | A TLS failure while the body is read no longer escapes as a `urllib3` error: the history read raises `StorageException` → [STORAGE.md](STORAGE.md#backend-primitives), and the lock acquire retries → [STORAGE.md](STORAGE.md#locking). |
| S3 5xx with a not-found code | A read raises `StorageException` instead of taking the object for missing; a history read that did so let the next commit replace the whole history. Code that catches `StorageNotFoundException` no longer sees such an answer → [STORAGE.md](STORAGE.md#backend-specifics). |
| `fs` footmark replaced by a directory | A commit raises `StorageException` before any write when something outside txstore replaced a staged footmark with a directory, or a symlink to one, instead of skipping its change and succeeding. Remove the directory or symlink and run the transaction again; after your own `transaction_commit()`, call `transaction_discard()` first, which a refused `maybe_transaction` block does not need → [STORAGE.md](STORAGE.md#failure-semantics). |
| `fs` revert over an empty directory | A revert removes a directory that holds no file, only directories, at the path of an object it restores or drops, instead of raising `StorageException`, so walking back no longer stops at the directory a later, reverted write left. One you made with `mkdir` goes too; put a file in it to keep it, which refuses the revert → [STORAGE.md](STORAGE.md#lifecycle). |
| S3 folder markers | Breaking: a key ending in `/`, such as a console folder marker, or in a `.` or `..` segment names no object for reads, as for writes: `exists` answers `False`, reads and a `copy` source raise `StorageNotFoundException`, and `list` and `list_sizes` leave it out. The key stays in the bucket; to use data stored under one, rename it with an S3 client → [STORAGE.md](STORAGE.md#storage-abi). |

## 0.1.8 - 2026-12-28

Filesystem commits and reverts refuse a directory over an original before any write, copies and
history writes are fsynced, unlistable directories raise, and HTTP requests send `+` as `%2B`.
Release → [v0.1.8](https://github.com/vinklat/txstore/releases/tag/v0.1.8).

| Change | Migration |
| -- | -- |
| HTTP `+` sent as `%2B` | `StorageHTTP` sends each `+` in the base path and key as `%2B`, so an S3-hosted repository serves such an object instead of answering 404; keys are unchanged. A test mock or proxy rule that matches the raw `+` URL needs `%2B` too → [STORAGE.md](STORAGE.md#backend-specifics). |
| HTTP `+` in a shown URL | Log lines and messages that name a request URL spell its `+` as sent → [STORAGE.md](STORAGE.md#backend-specifics), so a match on the raw `+` may need `%2B`; redaction and length → [CONFIG.md](CONFIG.md#secrets). |
| Unreadable `fs` directory | `list`, commit, discard, revert, and a `prune` that has expired records or sweeps orphans raise `StorageException` when a directory under the root cannot be listed, instead of skipping it; make it readable to the txstore user. A root on a mount point holding a root-owned `lost+found` needs a subdirectory as its root → [STORAGE.md](STORAGE.md#failure-semantics). |
| `fs` metadata on read-only modes | A `put` with an `acl` such as `0444`, and a copy, commit, or revert of such an object, keep its metadata instead of dropping it with a warning. Restore lost metadata with a new `put` passing `metadata` and `acl`; `add_metadata` fails without owner-write → [STORAGE.md](STORAGE.md#storage-abi). |
| `fs` `delete_metadata` on read-only modes | In a transaction, `delete_metadata` on an object without owner-write raises `StorageException`, as outside one; it only seemed to work because the staged copy had lost the metadata. `put` the object with its `acl` and no `metadata` instead → [STORAGE.md](STORAGE.md#storage-abi). |
| `fs` fsync | History writes and every copy, transaction backups, commits, and reverts included, are fsynced, so they take longer; a `put` outside a transaction is not → [STORAGE.md](STORAGE.md#failure-semantics). |
| `fs` copy into an unreadable directory | A `copy` into a directory the txstore user can write but not read raises `StorageException`, since it cannot be fsynced; make the directory readable → [STORAGE.md](STORAGE.md#failure-semantics). |
| `fs` directory over an original | A commit or revert whose original became a directory, as after a `put` to a new `d` and then `d/child` in one transaction, raises `StorageException` before any write instead of part-way. Write only one of the two; how to finish a refused commit or revert → [transactions guide](docs/guides/transactions.md#a-directory-left-by-a-refused-commit). |
| `fs` directory over a backed-up original | A commit that used to succeed is refused when a path it only backed up is a directory, as when the original became one and its staged write was then deleted: its revert would have failed. How to recover → [transactions guide](docs/guides/transactions.md#a-directory-left-by-a-refused-commit). |
| `fs` directory over a backed-up original in `maybe_transaction` | The refused block is abandoned and cannot be committed again. Its BACKUP footmark is the only copy of the original, so save it before an orphan sweep → [transactions guide](docs/guides/transactions.md#save-what-exists-only-once). |

## 0.1.7 - 2026-12-26

S3 copies and metadata rewrites are conditional and keep storage headers and tags, and the S3
history lock survives lost responses and unquoted-ETag endpoints. Release →
[v0.1.7](https://github.com/vinklat/txstore/releases/tag/v0.1.7).

| Change | Migration |
| -- | -- |
| S3 copies keep storage headers | `copy`, `move`, and transaction copies keep the storage headers and class instead of resetting them; a restored archive object lands in the endpoint's default class → [STORAGE.md](STORAGE.md#s3-copies). |
| Serial large S3 copies | At or above 5 GiB, `copy`, `move`, and transaction copies copy one range of 256 MiB or more at a time instead of boto3's ten concurrent parts, so very large copies, metadata calls in a transaction, and commits take longer → [STORAGE.md](STORAGE.md#s3-copies). |
| S3 copies at 8 MiB and above | No longer boto3's managed copy: below 5 GiB one `CopyObject` keeps tags, and on s3transfer before 0.18 (Debian) the user metadata and content headers, which a copy at or above 8 MiB used to drop → [STORAGE.md](STORAGE.md#s3-copies), [ROADMAP.md](ROADMAP.md#internal-design). |
| Large S3 copies and rewrites keep tags | At or above 5 GiB, a copy or metadata rewrite reads the source's tags and writes them again with a second request after the copy; grant `s3:GetObjectTagging`, and `s3:PutObjectTagging` when the source has tags → [STORAGE.md](STORAGE.md#s3-copies). |
| Late S3 tag failure | At or above 5 GiB, a copy or metadata call whose tag write after the copy fails raises `StorageException` with the copy landed, untagged unless only the tag response was lost; a transaction's backup, staged metadata copy, or new destination is removed instead → [STORAGE.md](STORAGE.md#s3-copies). |
| Lost S3 completion response | At or above 5 GiB, a copy or metadata rewrite whose completion landed with its response lost, as `ListParts` and a HEAD prove, writes the tags and succeeds instead of raising; grant `s3:ListMultipartUploadParts`, without which it raises as before → [STORAGE.md](STORAGE.md#s3-copies). |
| S3 ACL after a failed copy | In a transaction, a copy, or a metadata rewrite with `acl`, that fails once it sent its `CopyObject` or multipart completion, other than by a late tag write, or is interrupted there, no longer leaves the destination's earlier canned ACL; commit uses the destination's group grants. One failing before, in a read, the upload start, or a part, keeps it → [STORAGE.md](STORAGE.md#s3-acl-rules). |
| Copy onto itself | `copy` onto the same object is a no-op, as `move` already was: S3 no longer refuses it below 8 MiB or rewrites the object at or above, `fs` no longer replaces a hard-linked alias with a separate copy, and in a transaction nothing is staged → [STORAGE.md](STORAGE.md#storage-abi). |
| Failed staging copies leave no footmark | A backup, staged metadata copy, or new `copy` or `move` destination whose copy fails or is interrupted after it wrote is removed, so a retry copies again; a destination already staged is kept → [STORAGE.md](STORAGE.md#lifecycle). |
| Guarded S3 copy source | A copy is conditional on its HEAD's ETag: a source whose ETag changes before the copy's last read raises `StorageException`, where the endpoint enforces it; a change that keeps the ETag, such as new metadata on an unencrypted or SSE-S3 object, is not detected → [STORAGE.md](STORAGE.md#s3-copies). |
| Lock take-over on Ceph RGW | An expired S3 history lock is taken over, and released, on an endpoint that matches `IfMatch` only against the unquoted ETag; a 412 against the quoted ETag is retried once unquoted → [STORAGE.md](STORAGE.md#s3-conditional-writes). |
| Refused take-over | A refused take-over is logged as a warning once per acquire and named in the acquire timeout unless a later read found the lock absent or live → [STORAGE.md](STORAGE.md#locking). |
| Lock timeout cause | The acquire timeout names, and chains from, only a failed read or refused take-over that no later read retired, or the lost write its last read followed, so a failed read followed by a successful one is no longer named → [STORAGE.md](STORAGE.md#locking). |
| Lost lock write response | An S3 history lock write that landed while its response was lost is read back and held, instead of aborting the acquire and blocking every writer until the lock expires; one that did not land is retried a bounded number of times → [STORAGE.md](STORAGE.md#locking). |
| Interrupted S3 history lock | A `KeyboardInterrupt` or `SystemExit` that may leave the S3 history lock behind, in its acquire or release, logs a warning naming the key, to delete only once no writer is running → [STORAGE.md](STORAGE.md#locking). |
| Conditional S3 metadata rewrite | Rewrites copy only the version their HEAD read → [STORAGE.md](STORAGE.md#s3-copies); a content change after the HEAD, even mid-copy, raises `StorageException` → [STORAGE.md](STORAGE.md#s3-metadata-rewrites); `IfMatch` retries the unquoted ETag → [STORAGE.md](STORAGE.md#s3-conditional-writes). |
| Lowercase S3 metadata keys | Breaking: metadata rewrites match S3 metadata keys case-insensitively and write them lowercase, so `delete_metadata_fields(path, ["Content-Hash"])` removes `content-hash`; `get_metadata` returns lowercase keys on an endpoint that keeps their case → [STORAGE.md](STORAGE.md#s3-metadata-rewrites). |
| Lowercase keys on large S3 copies | A copy at or above 5 GiB writes the user metadata keys lowercase, as a metadata rewrite does, on an endpoint that keeps their case too → [STORAGE.md](STORAGE.md#s3-copies). |
| Kept S3 headers | A metadata rewrite keeps `Expires` → [STORAGE.md](STORAGE.md#s3-metadata-rewrites), and, in or outside a transaction, the storage headers and class a copy keeps → [STORAGE.md](STORAGE.md#s3-copies), instead of resetting them. |
| S3 rewrites above 2,500 GiB | A metadata rewrite of an object that would need more than S3's 10,000 parts of 256 MiB no longer fails: the multipart copy grows its ranges to fit → [STORAGE.md](STORAGE.md#s3-copies). |
| Single-read size-limit fallback | The `MetadataTooLarge` fallback no longer reads the object and its ACL a second time → [STORAGE.md](STORAGE.md#s3-metadata-rewrites). |

## 0.1.6 - 2026-12-20

A timed-out S3 history lock raises `StorageLockTimeoutException`, and history, transaction, and
storage-root edge cases are fixed. Release →
[v0.1.6](https://github.com/vinklat/txstore/releases/tag/v0.1.6).

| Change | Migration |
| -- | -- |
| Lock timeout | A timed-out S3 history lock acquire raises `StorageLockTimeoutException`, a `StorageException` subclass exported from `txstore` that carries the lock `key` → [STORAGE.md](STORAGE.md#locking); catch it instead of matching `Timed out acquiring history lock` → [EXCEPTIONS.md](EXCEPTIONS.md#storage-exceptions). |
| pyxattr | Accepts pyxattr 0.9, which Debian testing ships; no code change → [SETUP.md](SETUP.md#dependency-policy). |
| `verify_public` in a transaction | `StorageS3.verify_public` probes the staged write, not the committed original → [STORAGE.md](STORAGE.md#s3-acl-rules). |
| Public probe | A 403 or a missing-key 404 from the ACL read fails the probe at once instead of after two retries; the 404 raises `StorageNotFoundException` from `verify_public` and `StorageException` after a write → [STORAGE.md](STORAGE.md#s3-acl-rules). |
| Interrupted rollback | A `KeyboardInterrupt` during the discard in `maybe_transaction` no longer leaves the storage stuck in the transaction → [STORAGE.md](STORAGE.md#failure-semantics). |
| Naive prune time | Breaking: `prune(now=...)` and `select_expired(now=...)` refuse a naive `datetime`, or a value that is no `datetime`, with `ValueError`, instead of a `TypeError` once a record was old enough; pass an aware one such as `datetime.now(UTC)` → [VALIDATION.md](VALIDATION.md#history-retention). |
| HTTP history cap | `TransactionHistory.load()` on an HTTP storage (`StorageHTTP`) refuses a history over 64 MiB → `StorageTooLargeException` → [VALIDATION.md](VALIDATION.md#read-size-cap). |
| `delete_bucket` prefix guard | Breaking: `StorageS3.delete_bucket()` on a prefixed storage raises `StorageException`, as `format()` did; delete a shared bucket through an unprefixed storage → [STORAGE.md](STORAGE.md#backend-specifics). |
| Strict timestamp text | Breaking: `Timestamp.from_json` refuses text that is not zero-padded, such as `2024-1-2T3:4:5Z`, and a `.` without digits → `ValueError`, as history `load` already did → [STORAGE.md](STORAGE.md#timestamps). |
| fs `exists` on a directory | Breaking: `StorageFS.exists()` answers `False` for anything but a regular file, the root `""` included; `get`, `get_stream`, `delete`, or `copy` of a directory, FIFO, or device raises `StorageNotFoundException`, where it raised `StorageException` or, for a FIFO `delete`, removed it; `get_metadata` of one raises `StorageNotFoundException` instead of returning its xattrs; a metadata change of one raises `StorageException` instead of changing its xattrs; check a directory with `os.path.isdir` on `base_dir` → [STORAGE.md](STORAGE.md#backend-specifics). |
| S3 root | `StorageS3.exists("")` answers `False`, and `get`, `get_stream`, `get_metadata`, `verify_public`, or a `copy` source of `""` raises `StorageNotFoundException`; they raised `StorageException` on an unprefixed storage, and read a `<prefix>/` folder-marker key on a prefixed one → [STORAGE.md](STORAGE.md#storage-abi). |
| Prune warning | The footmark warning names `prune(..., orphans=True)` instead of a nonexistent `prune --orphans` command. |

## 0.1.5 - 2026-12-12

HTTP storage follows redirects a `RedirectPolicy` approves, and unsafe HTTP base paths and keys are
refused. Release → [v0.1.5](https://github.com/vinklat/txstore/releases/tag/v0.1.5).

| Change | Migration |
| -- | -- |
| Redirect policy | `RedirectPolicy` is exported; `StorageHTTP(redirects=...)` and `make_storage(http_redirects=...)` follow the redirects it approves → [VALIDATION.md](VALIDATION.md#http-redirects). |
| Redirect refusal | Breaking: `redirect <status> not followed` now reads `redirect <status> to <target> refused: <reason>`, and each refused target origin logs a warning; update a match on the old text → [VALIDATION.md](VALIDATION.md#http-redirects). |
| Redirect body | A redirect response is closed unread; `requests` read it whole before the refusal. |
| HTTP settings | Breaking: `StorageHTTP.base_url` and `verify` are read-only, as the new `redirects` is; build a new storage instead of assigning one → [VALIDATION.md](VALIDATION.md#http-redirects). |
| HTTP failure cause | A request failure for a URL with a query no longer chains the `requests` error, as cause or context, whose text quotes the query → [EXCEPTIONS.md](EXCEPTIONS.md#rules). |
| HTTP shown URL | A requested URL or redirect target in an HTTP log line or message is cut after 256 characters and marked `...`; a match on a longer URL matches its first 256 characters → [CONFIG.md](CONFIG.md#secrets). |
| HTTP join decoding | `join_url` compares percent-decoded paths byte for byte, so a non-UTF-8 escape no longer matches a different one through U+FFFD; a key that left a non-UTF-8 base prefix this way is now refused → [VALIDATION.md](VALIDATION.md#http-url-join-safety). |
| HTTP join path parameters | Security: `join_url` now checks the last segment's `;params` too, so a key such as `x;%2F..%2F..%2Fetc%2Fpasswd` that left the base prefix, or one holding a control character or double encoding there, is refused → [VALIDATION.md](VALIDATION.md#http-url-join-safety). |
| Storage URL path parameters | `parse_storage_url` keeps the last segment's `;params` in an `http(s)` path; it dropped them. An `fs` path, an `s3` bucket and prefix, and a `StorageS3` endpoint already kept them → [VALIDATION.md](VALIDATION.md#storage-urls). |
| HTTP base path | Breaking: `StorageHTTP` and `make_storage` refuse an `http(s)` base path holding `;params`, a dot segment, a backslash, or an empty segment, raw or encoded, double encoding, an encoded control character, or a stray `%` → `ValueError`; remove them, writing a literal `%` as `%25`, except before two hex digits, as in `50%ab`, which stays refused as double encoding → [VALIDATION.md](VALIDATION.md#http-url-join-safety). |
| HTTP base path reads | Reads from most of these base paths failed already; three read and now fail at construction: a `make_storage` URL whose trailing `;params` were dropped, an encoded `/` at the start of the path (`/%2Fa`), and a stray `%`, which `requests` sent as `%25` → [VALIDATION.md](VALIDATION.md#http-url-join-safety). |
| `join_url` base path | Breaking: `join_url` refuses the same base paths as `Cannot join URLs: base path ...`; it joined two of them, a leading encoded `/` (`/%2Fa`) and a stray `%` → [VALIDATION.md](VALIDATION.md#http-url-join-safety). |
| `%25` keys | A key or URL path holding `%25`, such as `100%25.txt`, is no longer refused as doubly encoded by `join_url` and `is_unsafe_path`; one still holding a `%XX` escape after one decode is → [VALIDATION.md](VALIDATION.md#http-url-join-safety). |
| Stray `%` in a key | Security: `join_url` refuses a `%` that starts no escape as `Rejected stray percent URL join`, since `requests` re-quotes the whole path around it; write a literal `%` as `%25`, except before two hex digits, as in `50%ab`, which stays refused as double encoding → [VALIDATION.md](VALIDATION.md#http-url-join-safety). |

## 0.1.4 - 2026-12-05

S3 TLS trust follows boto3's CA bundle lookup, and invalid AWS or CA settings raise
`StorageException`. Release → [v0.1.4](https://github.com/vinklat/txstore/releases/tag/v0.1.4).

| Change | Migration |
| -- | -- |
| S3 CA bundle | Breaking: with `verify_ssl` true, S3 follows boto3's CA bundle lookup instead of always certifi; check the CA variables and profile `ca_bundle` you set for other tools → [CONFIG.md](CONFIG.md#tls-trust). |
| S3 AWS environment | Breaking: AWS settings botocore refuses, such as an unknown profile or, with `verify_ssl` true, an empty CA bundle setting → `StorageException` from the constructor; catch it → [STORAGE.md](STORAGE.md#construction). |
| S3 construction | Breaking: each `StorageS3` opens its own boto3 session, so `boto3.setup_default_session` settings no longer apply; use the AWS profile, variables, or config file → [CONFIG.md](CONFIG.md#tls-trust). |
| HTTP CA bundle | Breaking: a CA bundle path that does not resolve → `StorageException` from the HTTPS request instead of a raw `OSError`; catch it → [STORAGE.md](STORAGE.md#construction). |
| botocore | Breaking: requires botocore 1.43.54 or later; upgrade an older pin → [SETUP.md](SETUP.md#dependency-policy). |

## 0.1.3 - 2026-11-21

Bounded reads for untrusted sources: a size cap on `get`, `transfer`, and `get_digests`. Release →
[v0.1.3](https://github.com/vinklat/txstore/releases/tag/v0.1.3).

| Change | Migration |
| -- | -- |
| Exports | `StorageNotSupportedException` and `StorageTooLargeException` are exported from `txstore`. |
| Size cap | `get`, `transfer`, and the new `get_digests` take `max_size` → [STORAGE.md](STORAGE.md#storage-abi). |
| Unsupported operation | Breaking: an operation the backend lacks → `StorageNotSupportedException` instead of a bare `NotImplementedError` → [EXCEPTIONS.md](EXCEPTIONS.md#storage-exceptions). |
| `get_stream` | Breaking: returns a wrapper without backend attributes such as `iter_chunks` or `raw`; iterating it yields lines, not S3's 1 KiB chunks → [STORAGE.md](STORAGE.md#storage-abi). |
| `tell` and `fileno` | Breaking: `tell` on `s3` and `http`, and `fileno` on `http` → `io.UnsupportedOperation` → [STORAGE.md](STORAGE.md#storage-abi). |
| Stream reads | Breaking: body read failures and HTTP `get` streaming change → [STORAGE.md](STORAGE.md#storage-abi). |
| urllib3 | Requires urllib3 2.6 or later → [SETUP.md](SETUP.md#dependency-policy). |

## 0.1.2 - 2026-11-08

`redact_url` and stricter storage URLs. Release →
[v0.1.2](https://github.com/vinklat/txstore/releases/tag/v0.1.2).

| Change | Migration |
| -- | -- |
| Exports | `redact_url` is exported from `txstore`. |
| Storage URLs | A URL holding a control character, or `@` with no `//` authority, is refused → [VALIDATION.md](VALIDATION.md#storage-urls). |

## 0.1.1 - 2026-11-07

Renamed environment variable prefix. Release →
[v0.1.1](https://github.com/vinklat/txstore/releases/tag/v0.1.1).

| Change | Migration |
| -- | -- |
| Variables | `TX_STORE_*` variables are renamed to `TXSTORE_*`; the old names are no longer read → [CONFIG.md](CONFIG.md#environment-variables). |

## 0.1.0 - 2026-11-07

Initial public release: fs, S3, HTTP, and null backends; transactions, history, and retention;
configuration by arguments or `TX_STORE_*` variables; Debian testing floors. Release →
[v0.1.0](https://github.com/vinklat/txstore/releases/tag/v0.1.0).
