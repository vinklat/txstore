# Storage contract

Owns: the `Storage` ABI and backend primitives, backends and construction, transaction, footmark,
timestamp, and history semantics, and digests; S3 copy, ACL, and metadata rules. Routing →
[AGENTS.md](AGENTS.md#canonical-sources).

Callers import from the `txstore` façade, never from a submodule →
[STRUCTURE.md](STRUCTURE.md#layout). Failure classes →
[EXCEPTIONS.md](EXCEPTIONS.md#storage-exceptions).

## Storage ABI

Every backend implements the abstract methods; `put` is shared over `put_stream`, and `get`,
`transfer`, and `get_digests` over `get_stream`.

| Method | Contract |
| -- | -- |
| `get_type()` | Backend `StorageType` (`fs`, `s3`, `http`, `null`). |
| `list()` | Relative paths of regular objects; footmarks, hidden objects, and stored keys that name no object → [VALIDATION.md](VALIDATION.md#filename-safety) are excluded. |
| `list_sizes()` | Dict of each path `list()` returns → its size in bytes, without a request per object. |
| `list_sizes()` in a transaction | Sees staged changes, sizes included → [Footmarks](#footmarks). |
| `list_sizes()` on `s3` | Sizes come from the listing `list()` makes; no further request is sent. |
| `list_sizes()` on `fs` | One `lstat` per returned path; a symlink costs path resolutions and an `lstat` more, and up to two footmark probes in a transaction. |
| `list_sizes()` of an `fs` symlink | The size of the file a read through it gets; in a transaction, a write staged on its target counts. |
| `list_sizes()` size 0 on `fs` | Besides an empty file: a file gone since the listing, one that is not regular, and a symlink that is broken, loops, leads to a staged delete or to no regular file, or resolves outside the root, where a read is refused → [VALIDATION.md](VALIDATION.md#filename-safety). |
| `list_sizes()` failures on `fs` | Any other failure to read the size of a file or of a symlink's target, a target name too long for the filesystem included → `StorageException`. |
| Size reads on `fs` | Only `list_sizes()` reads file sizes; `list()`, commit, discard, and revert read none. |
| `get(path, *, max_size=None)` / `get_stream(path)` | Object bytes / binary stream; missing object → `StorageNotFoundException`. |
| `get_stream` body reads | A backend error raised while the body is read → `StorageException` chained from it. |
| `get_stream` body encoding | On `http`, the body is decoded per its `Content-Encoding`. |
| `get_stream` seeking | Only an `fs` stream seeks and has `tell` and `fileno`. |
| `seek`, `tell`, or `fileno` on a non-`fs` stream | → `io.UnsupportedOperation`, as on an unseekable `io` stream. |
| `get_stream` iteration | Yields lines, as any binary `io` stream does; read a binary body in chunks with `read(n)`. |
| `exists(path)` | Object existence probe; backend errors other than "not found" → `StorageException`; directory answers → [Backend specifics](#backend-specifics). |
| Path that names no object on a transactional backend | The root `""`, and off `fs` the paths of the Object name row → [VALIDATION.md](VALIDATION.md#filename-safety), whether or not such a key is stored. |
| Reading a path that names no object | `exists` → `False`; `get`, `get_stream`, `get_metadata`, a `copy` source, and `verify_public` → `StorageNotFoundException`. |
| Changing a path that names no object | Any mutator, a `move` source included → [VALIDATION.md](VALIDATION.md#filename-safety). |
| `get_metadata(path)` | Backend metadata dict (FS xattrs, S3 user metadata; HTTP: `http_status_code` plus `Content-Type`, `Content-Length`, `Content-Encoding`, `Last-Modified`, `ETag`, `Cache-Control` when sent). |
| `get_metadata` failures | Missing object → `StorageNotFoundException`. On `fs`, a filesystem without xattr support yields `{}`; any other xattr failure → `StorageException`. |
| `get_metadata` on `fs` | An xattr whose name or value is not UTF-8, set outside txstore, is left out. |
| Metadata keys on `fs` | Key `k` is the xattr `user.k`, on every OS, with its case kept; `get_metadata` returns only `user.` xattrs with the prefix dropped, and `delete_metadata` removes only those, so a key never reaches `security.`, `trusted.`, or `system.`. |
| `put(path, data, metadata=None, acl=None)` / `put_stream(...)` | Write bytes / stream with optional metadata and a backend ACL (`fs` octal mode → [VALIDATION.md](VALIDATION.md#filename-safety), `s3` canned ACL → [S3 ACL rules](#s3-acl-rules)). |
| `put` metadata on `fs` | Best-effort: an xattr failure is logged, not raised, and the object is still written. |
| `put` metadata with an octal `acl` on `fs` | Set before the mode is applied, so the metadata is kept even when the mode lacks owner-write or the umask masks it. |
| `put` metadata without an octal `acl` on `fs` | Lost, as an xattr failure, when the umask masks owner-write. |
| `put_stream` from a failing stream | → `StorageException` chained from the stream's error. |
| `put_stream` from a stream raising `StorageException` | The exception propagates unchanged; a `transfer` source's failed read or size-cap refusal arrives this way. |
| `put_stream` cleanup after a stream failure | One write error is counted and no object or temp file is left, whatever the stream raised. |
| `add_metadata(path, metadata, acl=None)` | Merge metadata onto an existing object. |
| `add_metadata` failures | On a readable backend, a missing object or any backend failure → `StorageException`. On `fs`, a filesystem without xattr support skips the write with a warning. |
| `delete(path)` / `delete_metadata(path)` / `delete_metadata_fields(path, keys)` | Remove the object / all metadata / named keys; on a readable backend, `delete` of a missing object → `StorageNotFoundException`. |
| `delete_metadata` / `delete_metadata_fields` on `fs` | A filesystem without xattr support removes nothing, with a warning; any other xattr failure, a missing object included, → `StorageException`. |
| `delete_metadata_fields` keys | Absent keys are ignored; an empty `keys` list is a no-op that returns before any path, reserved, missing, or staged-delete check. |
| `copy(path_src, path_dst)` / `move(path_src, path_dst)` | Same-backend copy / move; a missing parent of `path_dst` is handled as by `put`, so on `fs` the instance `auto_mkdir` decides. A missing parent with `auto_mkdir=False` → `StorageException`. |
| `copy` / `move` source | A missing source, as an active transaction sees it, → `StorageNotFoundException`, whatever the destination. Checked after the path refusals of [VALIDATION.md](VALIDATION.md#filename-safety) and before the destination's parent is created, so a refused call or a missing source creates no directory; a copy or rename that fails later keeps the parent it created. |
| `copy` / `move` onto itself | Paths that name one object (same key, or on `fs` a `./` segment, symlink, hard link, or case or Unicode alias the filesystem folds) make `copy` and `move` a no-op after the source check, in or out of a transaction, so a case-only rename on a case-insensitive filesystem does nothing. |
| `copy` / `move` onto an alias in a transaction | The no-op holds only when the paths name one object as the transaction sees it; a write staged on only one of them, or a staged delete of the destination, makes the call real. |
| `mkdir(path)` / `rmdir(path)` | Directory lifecycle; no-ops where the backend has no directories. A file at the `mkdir` path, or on `fs` a missing `rmdir` directory, → `StorageException`. |
| `mkdir` / `rmdir` on `fs` | Both act at once, in a transaction too, and neither discard nor revert undoes them; a revert may remove an empty directory → [Lifecycle](#lifecycle). |
| `rmdir` scope on `fs` | Follows a symlink at `path` and removes everything under the directory it resolves to: footmarks, other dotfiles, and, under an alias, objects that `list()` does not show under `path`. |
| `format()` | Destructive reset of the whole storage root; see per-backend rows below. |
| `transfer(path_src, storage_dst, path_dst=None, acl=None, *, max_size=None)` | Streams one object into another storage in a single pass and returns its digests → [Digests](#digests). |
| Size cap | `max_size` caps `get`, `transfer`, and `get_digests` in bytes; `None` reads any size; valid values → [VALIDATION.md](VALIDATION.md#read-size-cap). |
| Over the size cap | A larger object → `StorageTooLargeException` once `max_size + 1` bytes are read from the backend stream, never more. |
| Size cap below the stream | Buffering below the backend stream can pull up to `CHUNK_SIZE` more from the source. |
| Size cap on a compressed `http` body | Counts decoded bytes; urllib3 at its declared floor → [SETUP.md](SETUP.md#dependency-policy) decodes each read only to its requested size, so a gzip bomb is refused without being decoded whole. |
| Read metrics: objects | A read counts its object when `get_stream` opens it. |
| Read metrics: bytes | Counted only through `get`, `get_digests`, or a `transfer` source; a caller reading `get_stream` itself counts none. |
| Read metrics: errors | A failed open, a failed body read, or a size-cap refusal counts a read error, as any refusal made after the backend answered does. |

Streaming: `CHUNK_SIZE` is 1 MiB. HTTP requests use `REQUEST_TIMEOUT` of 30 s per connect and per
socket read, with no total deadline → [ROADMAP.md](ROADMAP.md#features). `StorageMetrics` counts
read/write/delete objects, bytes, and errors per instance; each backend counts its own written bytes
in `put_stream`, so a `transfer` counts the source's read and the destination's write once each;
reads count as the Read metrics rows say. Only the public verbs count: history and lock I/O and the
commit, discard, and revert primitives do not.

## Backends

| Scheme | Backend | Reads | Writes | Transactions | Metadata | Notes |
| -- | -- | -- | -- | -- | -- | -- |
| `fs` | `StorageFS` | yes | yes | yes | xattr | Root is the URL path, `fs:///<absolute path>`; authority and relative path → [VALIDATION.md](VALIDATION.md#storage-urls). Key layout and `format()` → [Backend specifics](#backend-specifics). |
| `s3` | `StorageS3` | yes | yes | yes | user metadata + canned ACL | URL `s3://<endpoint>/<bucket>[/<prefix>]` → [VALIDATION.md](VALIDATION.md#s3-url-path-split). Listings, directories, and `format()` → [Backend specifics](#backend-specifics). |
| `http`, `https` | `StorageHTTP` | yes | no | no | none | `ReadOnlyStorageMixin` + `TransactionNotSupportedMixin`; operations → [Backend specifics](#backend-specifics). Redirects → [VALIDATION.md](VALIDATION.md#http-redirects); URL redaction → [CONFIG.md](CONFIG.md#secrets). |
| `null` | `StorageNull` | no | yes | no | none | `WriteOnlyStorageMixin` + `TransactionNotSupportedMixin`; write-only sink for digest-only transfers; operations → [StorageNull operations](#storagenull-operations). Not URL-routable → [VALIDATION.md](VALIDATION.md#storage-urls). |

An unsupported operation → `StorageNotSupportedException`, never `AttributeError`; the capability
mixins in `txstore/_capabilities.py` provide the stubs.

### Backend specifics

| Backend | Rule |
| -- | -- |
| `fs` key layout | Key `k` lives at `join_path(root, k)`, the real path of `root/k`; paths and an octal `acl` → [VALIDATION.md](VALIDATION.md#filename-safety). |
| `fs` `exists` | Anything but a regular file → `False`. |
| `fs` non-file objects | `get`, `get_stream`, `get_metadata`, `delete`, or a `copy` source that is a directory, FIFO, or device → `StorageNotFoundException`, as `exists` answers. |
| `fs` non-file metadata | `add_metadata`, `delete_metadata`, or `delete_metadata_fields` on a directory, FIFO, or device → `StorageException`, as for a missing object; its xattrs stay unchanged. |
| `fs` `format()` | → `StorageException`; remove the directory out of band. |
| `s3` `exists` | Checks the exact key; a path that names no object → [Storage ABI](#storage-abi). |
| `s3` folder markers | The key ending in `/` that a console creates for a folder is a path that names no object → [Storage ABI](#storage-abi). No txstore call removes it except a whole-bucket deletion, as the `s3` `format()` and `delete_bucket()` rows below allow. |
| `s3` missing object | Only a 4xx not-found answer. A 5xx → `StorageException`, whatever its error code: it never reads as a missing object, an `exists` of `False`, or an empty history. |
| `s3` listings | Listings, and so `list`, `list_sizes`, and reclamation, see only keys under `<prefix>/`. |
| `s3` directories | `mkdir` and `rmdir` are no-ops. |
| `s3` bucket features | Use a bucket without versioning or Object Lock; txstore is not designed for either. |
| `s3` consistency | Use an endpoint with strong read-after-write consistency for writes, overwrites, and deletes, in reads and listings alike; staged reads, commit, history, and the public probe rely on it → [Lifecycle](#lifecycle), [S3 ACL rules](#s3-acl-rules). |
| `s3` `format()` | Deletes and recreates the bucket through `delete_bucket()`; with a prefix → `StorageException`. |
| `s3` `delete_bucket()` | Deletes the bucket and every key in it; with a prefix → `StorageException`, since the bucket holds keys outside the root. |
| `http` request path | Each `+` in the base path and key is sent as `%2B`, since Amazon S3 does not serve an object at a raw `+`; a `+` in a redirect target is not re-encoded → [VALIDATION.md](VALIDATION.md#http-redirects). |
| `http` `exists` | Any 2xx answer to `HEAD` → `True`, so the base URL (`""`) or a directory index can answer `True`; HTTP has no directories. |
| `http` error status | Any status outside 2xx and 3xx. 404 → `StorageNotFoundException`, which `exists` answers as `False`; any other → `StorageHTTPStatusException` with the code in `status`, from every read and `exists`: a refusal such as 403 or 410 does not prove the object absent. |
| `http` unsupported operations | `list`, `list_sizes`, `format()`, and every write, metadata-changing, copy, move, directory, and transaction method → `StorageNotSupportedException`. |
| `http` `in_transaction()` | Returns `False`. |

### StorageNull operations

| Operation | Behavior |
| -- | -- |
| Writes, metadata methods, `delete`, `format()`, `rmdir` | No-ops; a write drains its stream and counts the bytes. |
| Every read, `list`, `list_sizes`, `copy`, `move`, `mkdir`, and transaction method except `in_transaction()`, which returns `False` | → `StorageNotSupportedException`. |
| A capped read with an invalid `max_size` | → `ValueError` before `StorageNotSupportedException` → [VALIDATION.md](VALIDATION.md#read-size-cap). |

## Construction

`make_storage(url, *, create_path=False, ...)` in `txstore/factory.py` instantiates every URL-routed
backend; `StorageNull` is constructed directly. Resolution order and which callers read variables →
[CONFIG.md](CONFIG.md#resolution); settings → [CONFIG.md](CONFIG.md#storage-construction).

| Input | Rule |
| -- | -- |
| Scheme | Routed by `parse_storage_url()`; accepted URLs and their refusals → [VALIDATION.md](VALIDATION.md#storage-urls). |
| Empty URL | → `StorageException`; class choice → [EXCEPTIONS.md](EXCEPTIONS.md#rules). |
| HTTP redirect policy | `StorageHTTP(..., redirects=)` or `make_storage(..., http_redirects=)`; meaning and default → [CONFIG.md](CONFIG.md#storage-construction), rules → [VALIDATION.md](VALIDATION.md#http-redirects). |
| HTTP URL without host | No hostname (a port or userinfo alone names none) → `StorageException` from the `StorageHTTP` constructor; class choice → [EXCEPTIONS.md](EXCEPTIONS.md#rules). |
| HTTP base path | Refused at construction → [VALIDATION.md](VALIDATION.md#http-url-join-safety). |
| S3 endpoint without host | No hostname (`s3:///bucket`, `s3://:9000/bucket`) → `StorageException` from the `StorageS3` constructor; class choice → [EXCEPTIONS.md](EXCEPTIONS.md#rules). |
| `create_path` | Unset → nothing is created; meaning → [CONFIG.md](CONFIG.md#storage-construction). |
| FS directories | `auto_mkdir=True` creates written objects' parents; `create_base` creates the root itself. |
| FS root | A directly constructed `StorageFS` takes a relative `base_dir`, resolved against the working directory; a relative or empty `fs` URL path → [VALIDATION.md](VALIDATION.md#storage-urls). |
| `verify_ssl` | Meaning and default → [CONFIG.md](CONFIG.md#storage-construction). |
| S3 AWS environment | Any AWS environment or config file botocore rejects (an unknown AWS profile, a config file that does not parse, an invalid region, a CSM port that is not a number) → `StorageException` from the `StorageS3` constructor, whatever `verify_ssl` is; class choice → [EXCEPTIONS.md](EXCEPTIONS.md#rules). |
| S3 empty CA bundle | With `verify_ssl` true, a CA bundle setting that wins the lookup with an empty or whitespace-only value → `StorageException` from the `StorageS3` constructor; which settings are read → [CONFIG.md](CONFIG.md#tls-trust). |
| CA bundle path check | Construction opens no bundle file; HTTP opens it at each HTTPS request, S3 at each new HTTPS connection; which settings name the path, and when they are read → [CONFIG.md](CONFIG.md#tls-trust). |
| CA bundle path refusal | A bundle path that does not resolve → `StorageException` from the request that reads it, the constructor's when `create_bucket` sends one. |
| S3 credentials | Missing or empty access or secret key → `StorageException` naming the missing settings; class choice → [EXCEPTIONS.md](EXCEPTIONS.md#rules). |
| S3 endpoint | `<scheme>://<host[:port]>` from the URL authority; `make_storage` refuses an `s3://` URL holding `@` → [VALIDATION.md](VALIDATION.md#storage-urls). A directly constructed `StorageS3` drops any userinfo from its endpoint, since the keys come from `s3_access` / `s3_secret`. |
| S3 bucket and prefix | Split from the URL path by `parse_s3_url_path()` in `txstore/url.py` → [VALIDATION.md](VALIDATION.md#s3-url-path-split). |
| S3 `default_acl` | Applied to writes that pass no ACL → [S3 ACL rules](#s3-acl-rules); default → [CONFIG.md](CONFIG.md#storage-construction); values → [VALIDATION.md](VALIDATION.md#s3-canned-acls). |
| S3 `bucket_acl` | Applied at bucket creation and never derived from `default_acl`; default → [CONFIG.md](CONFIG.md#storage-construction). |
| S3 bucket ACL scope | A canned ACL grants more on a bucket than on an object: `public-read` lets anyone list every key, and `public-read-write` lets anyone write, overwrite, and delete objects. |

## Transactions

`StorageFS` and `StorageS3` mix in `FootmarkMixin`; `is_transactional(storage)` is the capability
test, an `isinstance` check against `FootmarkMixin`: the `TransactionNotSupportedMixin` stubs carry
the same method names, so a structural (`hasattr`) check would match them. Pending changes are
parked on hidden sibling objects (`<dir>/.<file>.<token>`) until commit. One token per
`ObjectOperation` member (`NOOP`, `BACKUP`, `PUT`, `DELETE`) is a pure function of
`(transaction_id, begin timestamp)`, the frozen `TransactionModel`; only the latter three are ever
written, and `NOOP` keeps the tokens aligned with the wire schema → [Footmarks](#footmarks).

### Lifecycle

| Method | Behavior |
| -- | -- |
| `in_transaction()` | `True` iff a transaction is active on this instance. |
| `transaction_begin(transaction_id=0)` | Materializes the tokens; `0` auto-increments the instance id, which may repeat a recorded id. Returns the frozen `TransactionModel`. Active transaction → `StorageException`; an explicit or auto-incremented id outside the [Record](#record) `id` range → `ValueError`, nothing begun. |
| Transaction identity | The tokens encode the id and the begin timestamp to the microsecond, so two transactions that share an id never share a footmark. |
| `transaction_commit()` | Applies staged PUTs over originals and removes DELETE-marked originals; footmarks stay so revert can undo. Returns `True` iff any PUT, DELETE, or BACKUP footmark existed. No active transaction → `StorageException`. |
| Failed commit | A failing copy or delete → `StorageException`; the transaction stays active, so the commit can be retried. |
| Staged footmark gone at commit | A footmark this transaction staged and missing from a commit attempt's listing and from storage → `StorageException` before any write, with the transaction kept, so no attempt skips its PUT, DELETE, or BACKUP. |
| Staged footmark replaced by a directory | On `fs`, a staged footmark replaced outside txstore by a directory, or by a symlink to one, counts as gone at commit. |
| Staged footmarks | Kept on the instance, the only stager of its transaction, and empty at `transaction_begin`. |
| Staging per verb | A write or metadata change stages its PUT and BACKUP; a delete drops its PUT and, for an original, stages its DELETE and BACKUP. |
| Staging cut short | A call refused by a check stages nothing, since its checks precede its first write; one failing later keeps the steps it completed: its BACKUP, a delete's dropped PUT (losing that staged write), or a move's copy leg. |
| Failed staging copy | A BACKUP, a staged metadata copy, or a copy destination's new PUT footmark whose copy fails or is interrupted, even after it wrote, is removed, so a retry copies again. |
| Failed footmark removal | A removal of a failed staging copy's footmark that fails is logged as a warning, and the footmark stays → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Failed copy onto a staged write | A `copy` or `move` that fails onto a PUT footmark already staged keeps it, since it may still hold the staged write. |
| Staged footmark under an alias | A footmark staged under one spelling and listed under another that the backend folds to it (a case or Unicode alias on `fs` → [Storage ABI](#storage-abi)) counts as present; dropping it under either spelling unstages both. |
| Staged footmark gone at staging | A metadata change whose staged PUT is gone, or any staging call whose staged BACKUP is gone → `StorageException` before the original is copied, since that copy would replace the staged change. |
| Refused original | Commit checks the original of every listed PUT, DELETE, and BACKUP footmark → [VALIDATION.md](VALIDATION.md#filename-safety) before its first write; a refused original → `StorageException` with nothing applied, since a retry alone meets the same refusal. |
| Directory original on commit | On `fs`, a commit whose original is a directory → [VALIDATION.md](VALIDATION.md#filename-safety) stays refused until that directory is gone or, where the path has no BACKUP, `delete(path)` drops its staged write. |
| Dropped write of a `move` | After `delete` drops the write a `move` staged at its destination, the delete of a source that has an original stays staged, so a commit removes the source too. |
| Directory removed in a transaction | On `fs`, a commit after `rmdir` removed a footmark staged in the directory → `StorageException`, as for any staged footmark gone, unless it was that of a new object written again since. A new object deleted before the `rmdir` has none left to miss. |
| Footmark as the only copy | On `fs`, the BACKUP of an original replaced by a directory or by a symlink to one, and the staged copy of an object moved or copied out of a directory that `rmdir` then removed, are the only copies left; a discard or an orphan sweep → [Retention](#retention) deletes them. |
| Finding a BACKUP footmark | Its token is `model.footmarks[ObjectOperation.BACKUP.value]`, `model` being what `transaction_begin` returned or a record of `TransactionHistory.load()`; its path, and telling it from the staged PUT footmark that `hidden_objects()` also lists → [Footmarks](#footmarks). |
| Symlink at a directory original | On `fs`, while the path is a symlink to a directory, calls on it answer as for that directory → [Backend specifics](#backend-specifics), [VALIDATION.md](VALIDATION.md#filename-safety), and do not find the write staged there. Once the link is removed they do, and the commit can be retried. |
| Footmarks in a directory original | On `fs`, any footmark keeps the directory from being empty. Committed ones serve the revert of their transaction; uncommitted ones undo nothing once their transaction is over, so deleting one is safe unless it is the only copy. |
| Committed footmarks under `rmdir` | On `fs`, a later revert restores nothing whose footmarks `rmdir` removed, and warns only if no footmark of the transaction is left. |
| Revert of a `move` or `copy` after `rmdir` | On `fs`, once `rmdir` removed the source's directory, the revert deletes the destination, or restores what it held before, without bringing the source back, so the object is lost → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Discard after a failed commit | Deletes the BACKUPs of originals the commit already overwrote, so those changes can no longer be reverted. |
| `transaction_revert(transaction)` | Reverses a committed transaction: drops new objects, restores backups, removes its footmarks. Active transaction → `StorageException`. |
| Revert cleanup order | Revert and `transaction_forget` remove BACKUP footmarks after every other footmark of their original, and keep one whose sibling resisted, so a revert retried after a crash never takes a restored original for a created one. |
| Revert without footmarks | A transaction with no footmarks left in storage reverts as a no-op and logs a warning. |
| Failed revert | A failing directory removal, delete, or restore → `StorageException` with the footmarks kept, so the revert can be retried; empty directories already removed stay removed. |
| Refused original on revert | Revert checks the original of every PUT and BACKUP footmark → [VALIDATION.md](VALIDATION.md#filename-safety) before its first write; a refused original → `StorageException` with nothing reverted and the footmarks kept. |
| Directory original on revert | On `fs`, a directory at the original that holds a file at any depth, footmarks, other dotfiles, and symlinks included → `StorageException` until it is gone or empty, and a symlink to any directory until the link is gone; how one is left behind → [Failure semantics](#failure-semantics). |
| Empty directory original on revert | On `fs`, a directory at the original that holds nothing but directories is removed with them after every check and before the first other write, one from `mkdir` included. A file written into it meanwhile → `StorageException` with the file kept. |
| Object at the original on revert | Revert deletes or overwrites whatever object is at an original without checking who wrote it, one written outside the transaction since the commit or during the revert included. |
| Moving objects out of a directory original | On `fs`, a `move` inside a transaction leaves the footmarks of an object that has an original in the directory, so it does not become empty; a `move` of an object only staged in that transaction, or one outside a transaction, leaves none. |
| Footmark gone on commit or revert | Commit's PUT footmark or revert's BACKUP footmark gone between the listing and its copy → `StorageException` with the transaction or its footmarks kept; on `fs` before the first write, elsewhere when copying it fails. |
| BACKUP gone on commit | On `fs`, a BACKUP footmark gone after the listing → `StorageException` before the first write; elsewhere commit goes on → [ROADMAP.md](ROADMAP.md#known-deviations). |
| BACKUP removed outside txstore | Revert loses the original instead of restoring it → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Footmark gone on reclamation or discard | Counted as deleted. |
| `transaction_discard()` | Drops every staged footmark without touching originals. No active transaction → `StorageException`; a failing delete → `StorageException` with the transaction still active. |
| Discard deletes | One `_obj_reclaim_delete_many` call, then each path it failed on retried through `_reclaim_footmark`; every retry runs, the first failure is the one raised, and later ones are logged as warnings. |
| `hidden_objects()` | Returns every hidden object once, sorted: footmarks, reserved objects, and foreign dotfiles alike. The two `find_*` methods below accept it as `listing`, and the matching forget takes the paths they find; reuse rule → [STYLE.md](STYLE.md#performance). |
| `find_transaction_footmarks(models, *, listing=None)` | Footmark objects of committed transactions: hidden, not reserved, footmark path carrying one of the models' tokens; the split `_categorize` classifies with → [Footmarks](#footmarks), so reclaim and revert agree on what a token owns. Active transaction → `StorageException`. |
| `transaction_forget(models, *, paths=None)` | Deletes the models' footmarks; originals are untouched, the transactions stay committed and stop being revertable. Returns the paths deleted; a failed delete is logged and left out. Active transaction → `StorageException`. |
| `transaction_forget` `paths` | The paths `find_transaction_footmarks` returned: re-checked against the models' tokens without listing, and a path that is not theirs is spared. `None` finds them with one listing. |
| `find_orphaned_footmarks(known, *, listing=None)` | Footmark objects of no recorded transaction: hidden, not reserved, footmark path whose token passes acceptance → [Footmarks](#footmarks) and is in no `known` token list. Active transaction → `StorageException`. |
| `find_orphaned_footmarks` matching | A sweep has no token to match, so it decodes; the caller excludes concurrent writers. |
| `transaction_forget_orphans(known, *, orphans=None)` | Deletes the orphaned footmarks and returns the paths deleted. `orphans` are the paths `find_orphaned_footmarks` returned: they are re-checked without listing, and a recorded or foreign path is spared; `None` finds them with one listing. Active transaction → `StorageException`. |

### Footmarks

| Rule | Behavior |
| -- | -- |
| Token | Base64 of the wire encoding below, with `/` replaced by `@` so the token is a valid path segment; it holds no `.`. |
| Operation byte | The last byte of a decoded BACKUP, PUT, or DELETE token is its `ObjectOperation` value, so a user with no model can tell them apart. |
| Path | `<dir>/.<file>.<token>`, built by `footmark_path` and split by `split_footmark_path`, the one reading every classifier shares. A hidden name with an empty `<file>` (`.<token>`) or no trailing segment has no original and is not a footmark. |
| Wire format | Protocol-buffers encoding of `Footmark` in [footmark.proto](docs/reference/footmark.proto): `header` (field 1, `int32`), `timestamp` (field 2, `{seconds int64, nanos int32}`), `transaction_id` (field 3, `int32`), `operation` (field 4, enum). Zero scalars are omitted; `timestamp` is always written. |
| Wire compatibility | `txstore/_footmark_wire.py` encodes byte-identically to protobuf and decodes as proto3 does: last scalar wins, unknown fields and fields of an unexpected wire type are skipped; no protobuf runtime is needed. |
| Wire rejections | Groups, tags above 32 bits, field number 0, truncation, and varints over 10 bytes. |
| Token acceptance | `parse_footmark_token` accepts a segment iff it is strict base64 of a well-formed wire message with matching `header`, positive id, known operation, and valid timestamp, and re-serializing those fields yields the segment exactly; anything else → `None`. |
| Token strictness | Only a segment this build could have written is accepted, so an orphan sweep deletes nothing else. |
| Overlay | Reads, `exists`, `list`, and `list_sizes` see staged changes while a transaction is active; `list` and `list_sizes` under an alias → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Reading a staged delete | `get` / `get_stream` of a DELETE-marked object → `StorageException` and counts a read error. |
| Staged delete as a source | `get_metadata`, `copy`, or `move` of a DELETE-marked object → `StorageException`; no read error is counted. |
| Metadata change of a staged delete | `add_metadata`, `delete_metadata`, or `delete_metadata_fields` with non-empty `keys` on a DELETE-marked object → `StorageException`; no footmark is staged. |
| Staged delete | Deleting an object with neither an original nor a staged PUT → `StorageNotFoundException`. |
| DELETE then DELETE | A no-op that keeps the object deleted, unlike a second direct `delete`. |
| PUT then DELETE | Collapses to "no object". |
| DELETE then PUT | Collapses to "new object". |
| DELETE then failed write | A `put`, `copy`, or `move` onto a staged delete that fails keeps the delete staged. |
| DELETE then failed write and restore | If restoring the dropped marker fails too, a warning is logged, the write's own error is raised, and the delete is lost. |
| Metadata change | Stages a BACKUP of the original before mutating metadata. |
| Other dotfiles | `_categorize()` classifies only footmark paths → [Footmarks](#footmarks); `.transactions.json` and `.transactions.lock` are ignored. |
| Reclaim exclusions | Reserved objects and every other dotfile are never deleted. |
| Reclaim confinement | A reclaim or a discard deletes a listed path, not a validated argument, and anyone who can write into the root can create a validly named footmark; the `StorageFS` checks → [VALIDATION.md](VALIDATION.md#filename-safety). |
| Concurrency | One active transaction per instance; instances are not thread-safe. Cross-process serialization → [Locking](#locking). |

### Timestamps

`Timestamp(seconds, nanos)` is the begin instant every token and the history record share.

| Rule | Behavior |
| -- | -- |
| Range | `seconds` within `0001-01-01T00:00:00Z`..`9999-12-31T23:59:59Z`, `0 <= nanos < 10^9`; outside → `ValueError`. |
| `to_json()` | UTC RFC 3339 ending in `Z`, with 0, 3, 6, or 9 fraction digits: the fewest that represent `nanos` exactly. |
| `from_json(text)` | ASCII only: date and time as zero-padded `YYYY-MM-DDTHH:MM:SS`, an optional `.` and 1 to 9 fraction digits, then `Z` or `±HH:MM` with hours `00`–`23` and minutes `00`–`59`; a lowercase `t`, trailing data, or anything else → `ValueError`. |
| Frozen form | History stores `to_json` text and revert rebuilds tokens from it, so `to_json` output, and the instant `from_json` gives every text history `load` accepts, never change. |
| Protobuf mapping | `to_json` matches the protobuf `Timestamp` JSON mapping; `from_json` is stricter, per the `from_json(text)` row. |
| `now()` | Current UTC time at microsecond precision. |

### Backend primitives

`FootmarkMixin` owns the algorithm: the lifecycle, `_categorize`, `_backup`, and the overlay that a
backend's public methods go through (`_read_target`, `_source_target`, `_overlay_exists`,
`_overlay_list`, `_overlay_view`, `_overlay_sizes`, `_stage_write`, `_stage_delete`,
`_metadata_target`, `_copy_object`, `_move_object`), and `_reclaim_footmark(rel)`, the final
per-footmark delete of reclamation and discard: `_obj_delete(_obj_checked_footmark(rel))`; one
already gone → [Lifecycle](#lifecycle). A backend gains transactions by inheriting the mixin and
implementing the primitives below; those without a default are abstract, so a backend missing one
cannot be constructed:

| Primitive | Purpose |
| -- | -- |
| `_obj_full(rel) -> str` | Relative path → backend full path or key. |
| `_obj_iter_rel_all() -> Iterable[str]` | Every relative path, regular and hidden alike; a failed listing → `StorageException`, never a partial result. FS directories → [Failure semantics](#failure-semantics). |
| `_obj_exists(full) -> bool` | "Not found" → `False`; any other backend error → `StorageException`. |
| `_obj_exists` callers | Footmark probes other than those `_obj_is_object` makes, and the write backup, so the first backup of a container → `StorageException` at staging. Refusal of a write onto a directory → [VALIDATION.md](VALIDATION.md#filename-safety). |
| `_obj_is_object(full) -> bool` | As `_obj_exists`, for an original read, deleted, or metadata-changed as an object, and for a staged footmark the commit listing lacks. Defaults to `_obj_exists`; `fs` → [Backend specifics](#backend-specifics). |
| `_obj_is_container(full) -> bool` | `full` is a directory; `_checked_full` refuses such an original on commit → [VALIDATION.md](VALIDATION.md#filename-safety), and on revert unless it is empty → [Lifecycle](#lifecycle). Defaults to `False`, which S3 keeps, sending no request; on FS, errors as `_obj_exists`. |
| `_obj_is_empty_container(rel) -> bool` | The container at `rel` holds nothing but containers, at any depth; asked by revert alone. Defaults to `False`. Takes `rel`, since `_obj_full` resolves the symlink that FS answers `False` for. |
| `_obj_remove_empty_container(rel) -> None` | Remove the empty container at `rel`, if one is there; one that holds an object by then fails the call and keeps it. Revert calls it for every original → [Lifecycle](#lifecycle). Defaults to a no-op, which S3 keeps. |
| `_obj_same(full_a, full_b) -> bool` | Distinct keys name one stored object (an alias or a hard link); a missing one → `False`. Defaults to `False`; FS uses `os.path.samefile`. |
| `_obj_copy(src_full, dst_full) -> None` | True-replace copy carrying metadata and canned ACL, so a staged `delete_metadata` propagates on commit → [S3 ACL rules](#s3-acl-rules); what an S3 copy also keeps → [S3 copies](#s3-copies); FS fsync → [Failure semantics](#failure-semantics). |
| `_obj_delete(full) -> None` | Hard delete; an absent object is no error, so commit and revert send no existence check first. |
| `_obj_rename(src_full, dst_full) -> bool` | Native rename for a `move` outside a transaction; `False` → copy then delete. Defaults to `False`; FS uses `os.replace`, which changes nothing when it fails, and returns `False` across devices. FS attributes → [VALIDATION.md](VALIDATION.md#filename-safety). |
| `_obj_checked_footmark(rel) -> str` | Full path of a footmark that came from a listing: commit and revert copy from or check it, reclamation and discard delete it. Defaults to `_obj_full(rel)`. |
| `_obj_checked_footmark` on FS | Refusals → [VALIDATION.md](VALIDATION.md#filename-safety); one gone since the listing → `StorageNotFoundException`. |
| `_obj_reclaim_delete_many(rels) -> (removed, failed)` | Best-effort delete of listed footmarks; `failed` holds `(rel, reason)`. Defaults to one `_reclaim_footmark` per path. |
| `_obj_reclaim_delete_many` overrides | Resolve and count every path as `_reclaim_footmark` does. |
| `_obj_reclaim_delete_many` on S3 | `DeleteObjects` in chunks of 1000 on the keys `_obj_checked_footmark` returns; a refused footmark, per-key `Errors`, and a key in neither list are failures; a chunk whose call fails falls back to per-key deletes. |
| `_obj_touch(full) -> None` | Create an empty marker object (DELETE markers). |
| `_obj_prepare_parent(full) -> None` | Create the parent directory of `full` before a write or a native rename where the backend has directories. Defaults to a no-op, which S3 keeps; FS obeys the instance `auto_mkdir`. |
| `_obj_prepare_parent` callers | Every staged write, `_copy_object` included, after the source check; the staged copy of a metadata change; `_move_object` also before a native rename. |
| `_obj_check_transfer(verb, src_rel, dst_rel) -> None` | Refuses a `copy` / `move` pair the backend cannot carry; `_copy_object` and `_move_object` call it after their reserved checks and before the source check. Defaults to a no-op; FS refuses directories → [VALIDATION.md](VALIDATION.md#filename-safety). |
| `_obj_lock() -> context manager` | The cross-process writer lock of the root; not re-entrant → [Locking](#locking). No default; abstract. |
| `_obj_lock_identity() -> Hashable` | Equal for every instance of one root's lock; `history_lock` claims it for the thread before `_obj_lock` → [Locking](#locking). No default; abstract. |
| `_obj_get_reserved(rel) -> bytes \| None` | Read the exact bytes of a reserved root object outside the overlay, `None` only when it is missing. FS symlink rule → [VALIDATION.md](VALIDATION.md#filename-safety). |
| `_obj_get_reserved` callers | `TransactionHistory` alone: `load`, and `save` after a failed write → [Failure semantics](#failure-semantics). |
| `_obj_put_reserved(rel, data) -> None` | Write a reserved root object outside the overlay → [Files](#files). A write that raises may have landed; read back and FS fsync → [Failure semantics](#failure-semantics). |
| `_obj_put_reserved` caller | `TransactionHistory.save` alone, which every append, revert, pop, and prune rewrite goes through. |
| `_obj_put_reserved` access | The backend picks it: S3 → [S3 ACL rules](#s3-acl-rules), FS → [VALIDATION.md](VALIDATION.md#filename-safety). |
| `_obj_names_object(rel) -> bool` | `rel` can name an object → [VALIDATION.md](VALIDATION.md#filename-safety); lexical, no request. Reads, `exists`, listings, and the default `_obj_check_reserved` ask it. Defaults to the last-segment rule; FS, which resolves paths, refuses only the root `""`. |
| `_obj_check_reserved(rel) -> None` | The reserved-path guard → [VALIDATION.md](VALIDATION.md#filename-safety). Defaults to the lexical reserved-name check and `_obj_names_object`; FS replaces the object-name check with the resolved-path checks. |
| `_obj_check_reserved` confinement | It is the only root-confinement check commit and revert apply to a footmark's original, so an override in a backend that resolves paths refuses the root and every path resolving outside it. |
| `_obj_check_reserved` callers | `_stage_write`, `_stage_delete`, `_metadata_target`, `_copy_object`, `_move_object`, and commit and revert through `_checked_full` call it; a backend calls it for any mutator that bypasses them (FS `mkdir`, `rmdir`); guarded operations → [VALIDATION.md](VALIDATION.md#filename-safety). |

`_obj_copy`, `_obj_delete`, `_obj_rename`, `_obj_touch`, `_obj_is_container`,
`_obj_is_empty_container`, `_obj_remove_empty_container`, and `_obj_prepare_parent` may raise their
library's error; the mixin raises it → `StorageException`, chained and naming the operation →
[EXCEPTIONS.md](EXCEPTIONS.md#rules), or logs it in best-effort cleanup. A backend error any other
primitive raises → `StorageException` already, since its callers do not translate it.

`transaction_commit()` delegates to `_commit_listed()`, which also returns the hidden objects the
commit listed; `maybe_transaction` calls `_commit_listed()` to pass that listing to the prune, so a
subclass hooks commit there, not in `transaction_commit`. Commit creates and deletes no footmark, so
the listing stays exact for the footmark classifiers; a dotfile original it writes or deletes may
differ. `_transaction_abandon()` forgets the active transaction and keeps its footmarks; when
`maybe_transaction` calls it → [Failure semantics](#failure-semantics). Commit, discard, and revert
each list every key under the root, so a recorded write costs O(root size) under `history_lock` →
[ROADMAP.md](ROADMAP.md#features).

### Failure semantics

`maybe_transaction(storage, retention=None)` is the context manager callers wrap writes in.

| Situation | Result |
| -- | -- |
| Non-`FootmarkMixin` storage | Complete no-op; the body runs without a transaction. Capability test → [Transactions](#transactions). |
| Exception in the body | Staged footmarks are discarded and the exception propagates unchanged; a failing discard is logged and does not mask it, and the transaction is abandoned with its footmarks kept. |
| Interrupted discard | An interrupt the discard raises, meaning anything `except Exception` misses, such as `KeyboardInterrupt` or `SystemExit`, abandons the transaction with its footmarks kept, then propagates in place of the body's exception. |
| Failed commit | → `StorageException` with nothing recorded; the transaction is abandoned, not discarded, so the instance can begin again and the BACKUPs of originals already overwritten survive for an orphan sweep. |
| Refused block over a directory original | On `fs`, the block yields no model, and its footmarks can be the only copy → [Lifecycle](#lifecycle); telling them apart → [Footmarks](#footmarks). |
| Rerun of a refused block | On `fs`, a block that itself made an original a directory → [VALIDATION.md](VALIDATION.md#filename-safety) is refused again until it is changed. |
| Rerun after `rmdir` | On `fs`, a block that ran `rmdir` over its own footmarks reruns without what it removed: a step that needs such an object or directory → [Storage ABI](#storage-abi), a commit that misses a footmark → [Lifecycle](#lifecycle). A rerun that meets neither error commits; the only copies left → [Lifecycle](#lifecycle). |
| `fs` directory left behind | A directory created for a staged write stays after a discard, a failed commit, or a revert, as one from `mkdir` does → [Storage ABI](#storage-abi), until a revert needs its path → [Lifecycle](#lifecycle). |
| Writes at an `fs` directory left behind | While it is there, writes below it work, and a write to its path is refused → [VALIDATION.md](VALIDATION.md#filename-safety). |
| Successful body | Commit; a non-empty commit appends one history record → [Recording rules](#recording-rules), then prunes when a retention policy was passed → [Retention](#retention). |
| Backend unreachable mid-commit or mid-discard | Remote state may be partially updated; atomicity is best-effort → [ROADMAP.md](ROADMAP.md#known-deviations). |
| `fs` directory that cannot be listed, or holds an entry whose type cannot be read | `list`, `list_sizes`, commit, discard, revert, and footmark listing → `StorageException` before any change, so a revert keeps its history record. |
| `fs` directory gone since the walk began | Skipped; the listing continues. |
| `fs` root missing or not a directory | Lists as empty, without an exception. |
| `fs` power loss, fsynced | A history write and every `_obj_copy` (staging, commit, revert, and a plain `copy`) fsync the file before the rename and its directory after it. |
| `fs` power loss, not fsynced | Can be lost: a `put`, a metadata change, a `move` by rename, a DELETE marker, a created directory (including one created for a write), a delete (including those of a commit or revert), and a directory removal, by `rmdir` or by a revert that restores no object there. |
| `fs` power loss, staged changes | A `put` or metadata change in a transaction reaches the original through the commit's fsynced copy. |
| `fs` power loss, history write whose directory fsync failed | Can restore the old history, even after `save` succeeded. |
| `fs` file fsync failure | Raised before the rename, with the destination unchanged and no temp file left. A copy → `StorageException`; a history write is handled as a failed history write, below. |
| `fs` directory that cannot be opened for its fsync, such as one without read permission | Raised before the rename, with the destination unchanged. A copy into it → `StorageException`; a history write is handled as a failed history write, below. |
| `fs` directory fsync failure on a copy | → `StorageException` with the copy in place. |
| `fs` directory fsync failure on a new staging copy | → `StorageException` with the copy removed → [Lifecycle](#lifecycle). |
| `fs` directory fsync failure on a history write | The write is in place and handled as a failed history write, below; the warning, in the `txstore.history` log, contains `Directory fsync failed`. |
| `fs` directory fsync unsupported by the filesystem | Ignored; the write succeeds. |
| Failed history write | `save` reads the file back once, after the `fs` failures above too. |
| Failed history write found in place | The file holds exactly what was written, as after a lost S3 response or when the records did not change: `save` succeeds and logs a warning. |
| Failed history write not found in place | File missing or holding anything else → `StorageException` with the write's failure. |
| Failed read back of a history write | Logged as a warning; → `StorageException` with the write's failure, though the write may have landed → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Interrupted history write | An interrupt, such as `KeyboardInterrupt`, during the write or its read back propagates; one during the write is not read back, though the write may have landed → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Malformed `.transactions.json` | Read before the transaction begins, so every write aborts → `StorageException` with no change staged. Move or delete the file out of band to resume; the `Storage` API refuses reserved paths → [VALIDATION.md](VALIDATION.md#filename-safety). |
| Recovered `.transactions.json` | Recorded transactions are lost and their objects become unrevertable; their footmarks are reclaimed by an orphan sweep → [Retention](#retention). |

## Transaction history

`TransactionHistory` lists, reverts, and prunes committed transactions. The array is rewritten in
full on every write and bounded by [Retention](#retention).

### Files

| Object | Purpose | S3 ACL |
| -- | -- | -- |
| `.transactions.json` | Compact JSON array of committed, non-empty transactions at the storage root; rewritten in full on every append, pop, or prune. | Reserved ACL → [S3 ACL rules](#s3-acl-rules). |
| `.transactions.lock` | Writer lock → [Locking](#locking). | As `.transactions.json`. |

Both names are reserved → [VALIDATION.md](VALIDATION.md#filename-safety), so an ordinary write
cannot replace the lock or the audit log. Writes of `.transactions.json` through `_obj_put_reserved`
→ [Backend primitives](#backend-primitives); the lock object is written by the lock helpers alone,
never through the `Storage` ABI.

### Record

```json
{ "id": 7, "timestamp": "2026-06-08T10:15:30.123456789Z" }
```

| Field | Rule |
| -- | -- |
| `id` | Integer in `1..2^31-1` (`int32`, matching the wire schema). |
| `bool` id | Passed to `TransactionModel` or `transaction_begin` → `ValueError`; read by `load` → `StorageException`. |
| `timestamp` | Strict RFC 3339 string with up to nine fractional digits; control characters rejected; parsed by `Timestamp.from_json` → [Timestamps](#timestamps). |
| Malformed file or record | → `StorageException`: unparseable JSON, non-array root, non-object entry, bad id, or a timestamp that fails the grammar or is no real instant. |
| Tokens | Not stored; `load` parses each record once through `record_to_model()`, which regenerates them from `(id, timestamp)`, bit-identical to the model returned at begin. |

### Operations

Records are `TransactionModel`s; a list passed in is never modified.

| Method | Behavior |
| -- | -- |
| `load() -> list[TransactionModel]` | One read: `_obj_get_reserved` on a transactional storage, else `get` with a size cap → [VALIDATION.md](VALIDATION.md#read-size-cap); missing file → empty list; parses every entry. |
| `next_id(records=None) -> int` | `max(id) + 1`; id space exhausted → `StorageException`. |
| `append(model, records=None)` | Writes the records plus `{id, timestamp}` through `save`; the optional list avoids a re-read. Lock → [Locking](#locking). |
| `record_to_model(record) -> TransactionModel` | Parses one stored record; malformed record → `StorageException`. |
| `revert_last() -> TransactionModel \| None` | Under the lock: reload, revert the latest transaction, save without it. Non-transactional backend → `StorageException`. |
| `pop_last() -> TransactionModel \| None` | Under the lock: drop the last record only, no storage revert. Non-transactional backend → `StorageException`. |
| `prune(retention, *, now=None, orphans=False, dry_run=False)` | Takes the lock, loads, drops expired records and their footmarks → [Retention](#retention); returns `PruneResult(records, footmark_paths, orphans)`. Lists hidden objects once for every step. Non-transactional backend → `StorageException`. |
| Auto-prune | `maybe_transaction` runs the same reclaim and rewrite → [Retention](#retention). |
| `save(records)` | Writes the full array of `{id, timestamp}` through `_obj_put_reserved`; a `TransactionModel` with an id `load` would reject cannot be built → `ValueError`. Non-transactional backend → `StorageException`. Failed write → [Failure semantics](#failure-semantics). |

### Retention

`HistoryRetention(keep, max_age_days)` is the policy; `HistoryRetention.from_env()` builds it from
arguments or variables → [CONFIG.md](CONFIG.md#history-retention); values →
[VALIDATION.md](VALIDATION.md#history-retention). Age decides what expires; `keep` is a floor.

| Rule | Behavior |
| -- | -- |
| Expiry | A record is pruned iff it is older than `max_age_days` and its id is not among the `keep` highest ids. |
| `select_expired(records, now=None)` | `HistoryRetention` method; pure, no I/O. Returns the records the policy expires, in file order; disabled retention or `len(records) <= keep` → empty list. |
| Floor | `keep` is compared by id, not by position, so the record holding `max(id)` always survives and `next_id` stays monotonic. Ids are uniqued before the floor is taken, so a repeated id spends one slot. |
| Duplicate ids | `load` does not require unique ids. Expiry is a function of `(id, timestamp)` and the rewrite drops exactly the records selected, so a young record sharing an expired record's id survives. |
| Disabled | A `max_age_days` of `0` disables expiry: `select_expired` returns an empty list and nothing is listed, deleted, or rewritten. `prune()` still takes the lock and loads the history, and still sweeps when `orphans=True`; `maybe_transaction` skips the prune entirely. |
| Effect order | Footmarks of the expired records are deleted first, then the array is rewritten without them. The reverse order would strand footmarks whose tokens no surviving record can regenerate. |
| Interrupted prune | A crash between the two leaves a record whose footmarks are gone; the next prune expires it again, and reverting it is a no-op with a warning → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Partial reclaim | A footmark delete that fails is logged and left for an orphan sweep, in the cleanup order → [Lifecycle](#lifecycle); the record is still dropped and the result lists only the paths removed. S3 reports per-key `Errors` from one batched call. |
| Not a revert | Committed objects are untouched; the transactions stay applied and stop being revertable. |
| Auto-prune | `maybe_transaction` prunes after a recorded commit when a policy is passed, without orphans, under the lock it already holds, reusing the commit's full `hidden_objects()` listing. |
| Auto-prune failure | Logged and swallowed: the commit is already applied and recorded. |
| Auto-prune no-op | Nothing is listed or rewritten when no record is expirable. |
| Orphan sweep | `prune(..., orphans=True)` also deletes footmark objects of no recorded transaction → `find_orphaned_footmarks` in [Lifecycle](#lifecycle). |
| Orphan origins | A writer that died between begin and commit, a discarded transaction whose cleanup failed or was interrupted, a commit that failed inside `maybe_transaction`, a raw `transaction_begin` / `transaction_commit`, which records nothing, or a history file moved away to recover from corruption. |
| Orphan scope | Only an explicit `prune(..., orphans=True)` sweeps. `maybe_transaction` never does: auto-prune already runs under `history_lock`, so this is a scope choice that keeps deletes of unrecorded objects explicit, not a locking limitation. |
| Nested roots | Roots do not nest: a sweep lists the whole subtree and `history_lock` excludes only its own root's writers, so a sweep of an outer root deletes an inner root's footmarks, committed and in flight. |
| Dry run | A prune decides everything before it deletes anything, and orphans are classified against every record, expiring ones included, so a dry run reports the same records, footmark paths, and orphan paths as a real run and changes nothing. |
| Dry-run lock | The lock is still taken, since orphan classification is only sound with writers excluded. |
| Malformed history | Every record is parsed on `load`, so a malformed one fails a real run where it fails the dry run: before anything is deleted. |

### Locking

`history_lock(storage)` holds the backend's `_obj_lock` and serializes the whole `maybe_transaction`
critical section (id allocation through history append), `revert_last` / `pop_last`, and a `prune`
run (listing through the last footmark delete). `append` and `save` take no lock; a caller outside
those holds `history_lock` around them, or a concurrent writer's record can be lost. The span
includes the body's transfers and sweeps, so a peer writer can exhaust the S3 acquire timeout →
[ROADMAP.md](ROADMAP.md#known-deviations). The S3 lock requires an endpoint that enforces
conditional writes: `IfNoneMatch` and `IfMatch` on `PutObject`, and `IfMatch` on `DeleteObject`; a
non-conforming endpoint → the table below.

| Backend | Mechanism | Bounds |
| -- | -- | -- |
| `fs` | Exclusive `flock` on `.transactions.lock` under the root; a lock file that cannot be created or locked → `StorageException`. | Blocks until acquired. |
| `s3` | Conditional `put_object` with `IfNoneMatch=*`, body `{owner, expires_at}`, reserved ACL → [S3 ACL rules](#s3-acl-rules). | TTL 12 h; acquire timeout 300 s → `StorageLockTimeoutException`; retry every 0.25 s. |
| Non-transactional backends | No-op: they keep no history. | — |
| Transactional backend without `_obj_lock` or `_obj_lock_identity` | Cannot be constructed (abstract primitive), so never an unlocked section. | — |

| Re-entry | Behavior |
| -- | -- |
| Active transaction | `history_lock` on an instance with an active transaction → `StorageException`, before the lock is taken. |
| Holding thread | The lock is not re-entrant: a thread acquiring a root's lock it already holds, through any instance of the root (on `fs` also any spelling) → `StorageException`, instead of waiting on itself. |
| Lock identity | `fs` keys the root by the root directory's device and inode; `s3` by endpoint as written, bucket, and lock key, so another spelling of the endpoint waits out the acquire timeout. |
| Other threads and processes | Wait within the bounds above. |

| S3 lock step | Behavior |
| -- | -- |
| Pass | Each pass writes at most once, then reads the lock once unless that write won or aborted the acquire, so a write that lost a race or whose response was lost is read back before the acquire gives up, even past the acquire timeout. |
| Refused write | A precondition failure (412) and a concurrent-write conflict (409) both mean "retry", until the acquire timeout. Any other 3xx or 4xx → `StorageException`. A 5xx is never a refusal, whatever its error code. |
| Lost write response | A write that fails without a refusal, such as in transport or with a 5xx, may have landed, so no other write is sent until a read succeeds; a read that finds no own body lets the acquire retry. |
| Lost write warning | Each lost write response is logged as a warning. |
| Read-back cap | The third read of an acquire that follows a lost write response and finds no own body → `StorageException` with the write's failure, or the acquire timeout once that has passed. |
| Late take-over | A pass past the acquire timeout that finds a breakable lock, and did not itself try a take-over, is followed by one that does, unless the read-back cap ends the acquire. |
| Unread write | An acquire that gives up before any read succeeded after a lost write response or a lost race logs a warning naming the key that may be left. |
| Interrupted acquire | An interrupt, such as `KeyboardInterrupt`, during a lock write, or before a read succeeds after a lost write response or a lost race, propagates after the same warning. |
| Interrupted release | An interrupt during the release propagates after the same warning; the lock may be left to its TTL. |
| Take-over | One `get_object` yields body and ETag together; a breakable body is overwritten by `put_object` with `IfMatch` on that ETag, so breaking and acquiring are one step and no delete is issued while breaking. |
| Vanished lock | An object deleted between the take-over read and write retries, as a refused write does. |
| ETag form | The take-over and the release retry the unquoted ETag → [S3 conditional writes](#s3-conditional-writes). |
| Refused take-over | Logged as a warning once per acquire. |
| Own body | Each acquire writes a fresh owner id; a body carrying it is held, not waited on, since a write can land while its response is lost. |
| Expiry | Only a successful read of a missing, corrupt, or past-TTL body is breakable. |
| Stamp cap | An `expires_at` more than two TTLs ahead of the breaker's clock is corrupt, so a far-future body blocks peers for at most that long. |
| Read refused | A 403 on the read aborts the acquire → `StorageException`, as for a refused write; a 5xx does not, whatever its error code. |
| Read failure | Any other read failure, a 5xx with a not-found code included, keeps waiting, up to the acquire timeout or the read-back cap, logged as a warning once per acquire. |
| Timeout key | The acquire timeout's `StorageLockTimeoutException.key` holds the lock object's S3 key under the storage prefix. |
| Timeout cause | The acquire timeout names the lost write response its last read followed, and the last failed read and the last refused take-over that no later read retired. |
| Timeout chain | The acquire timeout chains from the most recent of the failures it names. |
| Retired read failure | A successful read retires a failed read. |
| Retired refusal | A read finding the lock absent or live retires a refused take-over, which lost a race. |
| Clocks | The holder stamps `expires_at` from its UTC clock and the breaker judges it by its own → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Write without ETag | → `StorageException`; the lock body is already written, so it is deleted best-effort before the failure surfaces rather than left to block peers. |
| Release | `delete_object` with `IfMatch` on the ETag the holder acquired; a changed version or an absent object is left alone. A failing delete, any 5xx included, is tried 3 times, 0.5 s apart, before the lock is left to its TTL. |

| Non-conforming endpoint | Effect |
| -- | -- |
| Unconditional delete | An endpoint that ignores `IfMatch` on `DeleteObject` deletes regardless, so a release there can delete a peer's lock: one taken over after the TTL, or one acquired before a delete resent after a lost response → [ROADMAP.md](ROADMAP.md#known-deviations). |

### Recording rules

- Only `maybe_transaction` records history; raw `transaction_begin` / `transaction_commit` leave
  footmarks but no record.
- An empty commit (no PUT, DELETE, or BACKUP footmark) writes nothing.
- `revert_last` is latest-only and removes the reverted record; the file lists the transactions
  still revertable by walking back, minus whatever [Retention](#retention) has expired.
- History append after commit, `save` after revert, and the forget-then-rewrite of a prune are not
  atomic with the footmark lifecycle → [ROADMAP.md](ROADMAP.md#known-deviations).

## S3 conditional writes

| Rule | Behavior |
| -- | -- |
| Scope | The `IfMatch` requests of [Locking](#locking) and [S3 metadata rewrites](#s3-metadata-rewrites). |
| ETag form | A request refused with 412 against a quoted ETag other than `""` or `"*"` is retried once with the ETag unquoted, which Ceph RGW requires; both name the same version. |
| Malformed unquoted ETag | A 400 `InvalidArgument` on the ETag-form retry, as s3s-based servers answer, keeps the 412. |
| Server error | A 5xx to either ETag form is raised, whatever its error code: it is neither retried in the other form nor replaced by the 412. |
| Endpoint | Every request in scope needs an endpoint that matches or rejects an unquoted `IfMatch` as well as a quoted one. |
| Ignored unquoted ETag | An endpoint that ignores an unquoted `IfMatch`, instead of matching or rejecting it, makes the ETag-form retry unconditional, so the request can overwrite a peer's write. |
| Ignored condition | An endpoint that ignores a condition a request in scope carries, in either ETag form, drops that guard, so the request writes or deletes regardless → [ROADMAP.md](ROADMAP.md#known-deviations). |

## S3 ACL rules

`S3Client.object_copy_source` prepares a copy with the canned ACL it is given, else with the
source's group canned ACL. `StorageS3` remembers the verbatim canned ACL written to each key in the
active transaction (its ACL sidecar), so `_copy_with_acl` hands it to the copy.

| Situation | ACL / behavior |
| -- | -- |
| `put`, `put_stream` with `acl=None` | `default_acl` from construction is applied; `None` sends no ACL. |
| `add_metadata` with `acl=None` | The object keeps its group canned ACL, as on every metadata rewrite → [S3 metadata rewrites](#s3-metadata-rewrites); `default_acl` is not applied. |
| Metadata rewrite other grants | Not carried → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Bucket creation | `bucket_acl` from construction. |
| History and lock objects | `private` when a `default_acl` is set; no ACL under `NO_ACL`, and `bucket-owner-full-control` under that default, since a bucket that enforces bucket-owner ownership refuses every other ACL. |
| Copy in a transaction | The ACL the sidecar recorded for the source wins and is recorded for the destination; covers `_backup`, the staged metadata copy, commit of a PUT footmark, and `copy`. |
| Copy without a sidecar entry | Outside a transaction, for a key not written in it, or for one whose entry a failed copy or rewrite dropped, the copy carries the source's group grants as one canned ACL. |
| Group-grant mapping | The broadest canned ACL the grants make up, in any order: AllUsers WRITE → `public-read-write`, else AllUsers READ → `public-read`, else AuthenticatedUsers READ → `authenticated-read`. |
| Other grants | Not carried by a copy without a sidecar entry → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Sidecar lifetime | Recorded only while a transaction is active; cleared when the next transaction begins. |
| Sidecar overwrite | A later content write of the same key without a canned ACL drops its entry, so commit copies it with the bucket default, as outside a transaction; a metadata rewrite with `acl` records it, and one without keeps the entry. |
| Sidecar on delete | A single-key delete in the transaction, such as of a staged write's footmark a `delete` drops or of a failed staging copy's footmark, drops its entry. |
| Sidecar after footmark removal | The batched footmark removal of discard and forget may leave the entries until the next transaction begins. |
| Sidecar after a late tag failure | A copy or a metadata rewrite whose late tag write fails has landed, so it updates the sidecar as a success does → [S3 copies](#s3-copies). |
| Sidecar after a failed copy | A copy that fails otherwise once it sent its write, the `CopyObject` or at or above 5 GiB the multipart completion, or is interrupted there, drops the destination's entry, since it may have landed → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Sidecar before a copy's write | A copy or a metadata rewrite that fails or is interrupted before sending its write, in its source HEAD, ACL or tag read, upload start, or a part, wrote nothing, so it keeps the entry. |
| Sidecar after a failed rewrite | A metadata rewrite with `acl` that fails otherwise once it sent its write, or is interrupted there, drops the key's entry, since it may have landed → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Public probe | After `put` / `put_stream` only (inside a transaction, on the staged footmark), when the effective ACL is `public-read` or `public-read-write`; a non-public grant → `StorageException`. The `StorageS3` argument `verify_public_acl=False` turns it off; `make_storage` keeps it on. |
| Probe retries | The probe tries 3 times, sleeping 0.5 s then 1 s; exhaustion → `StorageException`. |
| Probe refused | Any 403 is final and not retried → `StorageException`. |
| Probe on a missing key | A missing-key 404 is final and not retried → `StorageNotFoundException`, as for `get_metadata`. |
| Probe after a write on a missing key | The key a `put` or `put_stream` just wrote is gone → `StorageException`. |
| Unprobed writes | `add_metadata`, `copy`, `move`, and commit copies are not probed; `verify_public(path)` runs the probe ad hoc. |
| `verify_public` in a transaction | Probes the staged PUT footmark when `path` has one, else the original, as every read does → [Footmarks](#footmarks); a path marked for deletion → `StorageException`. |
| `fs` | No canned ACLs; how `acl` is applied → [VALIDATION.md](VALIDATION.md#filename-safety). |

## S3 copies

`copy`, `move`, and every transaction copy (backup, staged metadata change, commit, revert) go
through `S3Client.object_copy_from` in `txstore/_s3_client.py`, after one HEAD of the source that
supplies the ETag, size, user metadata, and headers; a metadata rewrite starts from the same HEAD.

| Rule | Behavior |
| -- | -- |
| Single copy | Below 5 GiB, one `CopyObject` keeps the user metadata, content headers, and tags. |
| Storage headers | `WebsiteRedirectLocation`, `ServerSideEncryption`, `SSEKMSKeyId`, and `BucketKeyEnabled` are passed again; every copy would otherwise reset them. |
| KMS key policy | A key policy that refuses the copy → `StorageException`. |
| KMS encryption context | Not carried over → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Storage class | A `StorageClass` other than `STANDARD` and the archive classes is passed again; otherwise none is sent and the copy takes the endpoint's default class (`STANDARD` on AWS). |
| Archive classes | `GLACIER` and `DEEP_ARCHIVE`; with none sent, no copy lands archived. |
| Archived source | A copy of a source still archived, a commit or revert included → `StorageException`. |
| ACL | → [S3 ACL rules](#s3-acl-rules). |
| Source guard | `CopySourceIfMatch` with the HEAD's ETag on the copy and on every multipart part fails the copy, on an endpoint that enforces it, if the source's ETag changes before the copy's last read of it → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Kept source ETag | A source change that keeps the ETag, such as a metadata rewrite → [S3 metadata rewrites](#s3-metadata-rewrites), passes the guard → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Kept-ETag storage headers | After a source change that keeps the ETag, a copy carries the storage headers its HEAD read. |
| Kept-ETag single copy | The single copy carries the source's current user metadata and content headers. |
| Kept-ETag multipart copy | The multipart copy carries the user metadata and content headers its HEAD read. |
| Late source change | A change after the copy's last read of the source leaves the copy with the version the HEAD read. |
| Late change on a move | A `move` deletes its source unconditionally after the copy, so a change that landed after the copy's last read of it is lost → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Destination | A copy onto another key is not conditional: it replaces whatever the destination holds. |
| Incomplete HEAD | A HEAD without an ETag or content length → `StorageException` before the copy writes anything; staging steps already taken → [Lifecycle](#lifecycle). |
| Condition failure | A refused source condition (412) on `copy`, `move`, or a transaction copy → `StorageException` naming the changed source, with the destination unchanged unless the copy landed before a lost response, as below; a rewrite's → [S3 metadata rewrites](#s3-metadata-rewrites). |
| Copy failure | Any other error before the copy completes → `StorageException` with the destination unchanged; a multipart completion that landed unproven → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Lost copy response | A single copy whose response is lost and whose resend fails, a 412 included → `StorageException`, though the copy may have landed → [ROADMAP.md](ROADMAP.md#known-deviations). |
| SSE-C | A copy of an SSE-C object → `StorageException`; the HEAD carries no customer key. |
| Large objects | At or above 5 GiB, the single-request copy limit, the copy is a multipart copy of serial ranges. |
| Large-object ranges | 256 MiB; the last range holds the remainder. |
| Part limit | A source that would need more than S3's 10,000 parts of the default range size is copied in ranges of its size divided by 10,000, rounded up. |
| Large-object metadata | A multipart upload starts empty, so it is given the user metadata (the source's on a copy, keys lowercased as a rewrite's are → [S3 metadata rewrites](#s3-metadata-rewrites), the new set on a rewrite) and the content headers. |
| Large-object checksum | The multipart copy sends no `ChecksumAlgorithm` → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Large-object tags | Before the upload, a multipart copy reads the source's tags with `GetObjectTagging`, and writes them with `PutObjectTagging` after the completion → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Tags off the header | No tags go on `CreateMultipartUpload`: with the user metadata and the content and storage headers they could pass S3's 8 KB of request headers. |
| Large-object permissions | A multipart copy needs `s3:GetObjectTagging`, and `s3:PutObjectTagging` when the source has tags. |
| Lost-completion permission | Telling a lost completion response from a failure needs `s3:ListMultipartUploadParts`; without it, no failed completion counts as landed → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Large-object failure | A failure of a part, or a completion not shown to have landed, an upload another client or a lifecycle rule aborted included, aborts the upload → `StorageException`, so a `move` keeps its source. |
| Lost completion response | A failed completion is shown to have landed when `ListParts` answers `NoSuchUpload` for its upload and a HEAD of the destination then shows the multipart ETag its parts make and the metadata it was given → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Landed completion | A completion shown to have landed is not aborted, and the tags are written, as on success. |
| Pending upload after a failed completion | An upload `ListParts` still lists has not landed, even when the destination already holds the same ETag and metadata, as after an earlier identical copy or an ACL-only rewrite. |
| Failed abort | An abort that fails is logged as a warning, and the incomplete upload stays until a bucket lifecycle rule removes it → [ROADMAP.md](ROADMAP.md#known-deviations); the part or completion failure still → `StorageException`. |
| Late tag write failure | A `PutObjectTagging` after the completion that fails, with any backend error, a lost connection included → `StorageException`; the copy's destination, or the rewritten object, is left without tags, or may hold them when only the response was lost. |
| Late tag failure on a move | A `move` whose late tag write fails keeps its source. |
| Rewrite retry after a late tag failure | A retried rewrite reads the object as the failed one left it, so it does not restore tags that did not land → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Copy retry after a late tag failure | A retried `copy` or `move` reads its source again. |
| Late tag failure while staging | Handled as a failed staging copy → [Lifecycle](#lifecycle). |
| Late tag failure on a staged object | The staged copy a metadata change rewrites, or a staged `copy` or `move` destination kept → [Lifecycle](#lifecycle), may stay untagged, and commit applies it → [ROADMAP.md](ROADMAP.md#known-deviations). |

## S3 metadata rewrites

S3 metadata is immutable, so `add_metadata`, `delete_metadata`, and `delete_metadata_fields` copy
the object onto itself with `MetadataDirective="REPLACE"`; source HEAD → [S3 copies](#s3-copies).

| Rule | Behavior |
| -- | -- |
| Keys | User metadata keys are lowercase, as S3 stores them. |
| Key input | Keys passed in any case are lowercased before the merge and the removal. |
| Case collision | Of keys differing only in case, the last wins. |
| Key read | `get_metadata` lowercases keys an endpoint returns in another case. |
| Merge and removal | `add_metadata`, `delete_metadata`, and `delete_metadata_fields` semantics → [Storage ABI](#storage-abi), applied to the key set the HEAD read. |
| Content headers | `ContentType`, `ContentEncoding`, `ContentDisposition`, `ContentLanguage`, `CacheControl`, and `Expires` are passed again on top of the storage headers and class → [S3 copies](#s3-copies); `REPLACE` would otherwise reset them. |
| ACL | An explicit `acl` wins; otherwise the object's group canned ACL is carried over as on a copy. |
| ACL read | The carried ACL comes from a separate `GetObjectAcl` that the ETag condition does not cover → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Object Lock | Retention and legal hold are not carried over; Object Lock buckets → [Backend specifics](#backend-specifics). |
| KMS | Key policy and encryption context → [S3 copies](#s3-copies). |
| Tags | Kept → [S3 copies](#s3-copies). |
| Read guard | The source guard → [S3 copies](#s3-copies). |
| Write guard | `IfMatch` with the HEAD's ETag on the single copy and on the multipart completion fails the write, on an endpoint that enforces it, if the object changed during the copy → [S3 conditional writes](#s3-conditional-writes). |
| Condition failure | A refused condition (412) → `StorageException` with the metadata unchanged, unless the rewrite landed before a lost response, as below. |
| Lost rewrite response | A single copy that landed with its response lost and whose resend failed, a 412 included, or a multipart completion landed unproven → `StorageException` with the new metadata stored → [ROADMAP.md](ROADMAP.md#known-deviations); a completion shown to have landed succeeds → [S3 copies](#s3-copies). |
| Kept ETag | A rewrite that changes only metadata can keep the ETag, so it need not trip the condition → [ROADMAP.md](ROADMAP.md#known-deviations). |
| Over the size limit | When the merge in `add_metadata` exceeds the S3 user-metadata limit (`MetadataTooLarge`), the existing keys are dropped and only the new entries are written in one rewrite, with a warning. |
| Fallback source | The `MetadataTooLarge` fallback rewrite reuses the first attempt's HEAD, ACL, and ETag condition. |
| Rewrite failure | Any other error, including in that fallback rewrite, → `StorageException` with the metadata unchanged, except after a lost response, as above, or a failed late tag write → [S3 copies](#s3-copies). |
| Large objects | The rewrite's single or multipart copy, and the threshold between them → [S3 copies](#s3-copies). |
| Client | Connect and read timeout 60 s, pool of 10, 3 total attempts; uploads switch to a 10-thread multipart upload of 50 MiB parts above 100 MiB. |

## Digests

`txstore/hexdigest.py` owns the digest helpers and the algorithm lists.

| Item | Rule |
| -- | -- |
| Digest dict | Keys `MD5Sum`, `SHA1`, `SHA256`, `SHA512` (hex strings) and `Size` (decimal string), as `ChecksumOpen.get_digests`, `calc_digests`, `transfer`, and `get_digests` return them. |
| Key spellings | Debian `Release` field names, so digest dicts interoperate with apt index tooling; `Size` is a decimal string for the same reason. Renaming is an API break. |
| `MD5Sum` | Kept because Debian indices still carry it; never decides a match on its own. |
| `SUPPORT_HASH_LIST`, `COMPARE_HASH_LIST` | The algorithm keys in order, and the same list without `MD5Sum`; `compare_digests` iterates the first and counts a match only on the second, `normalize_digests` keeps only the second. |
| `ChecksumOpen` | Wraps a stream and computes every digest and the size while it is read; reused by `transfer` and `get_digests`. |
| `get_digests(path, *, max_size=None)` | Reads one object only to digest it; no sink storage is needed. Size cap → [Storage ABI](#storage-abi). |
| `compare_digests(expected, incoming)` | `True` only when at least one algorithm other than `MD5Sum` is shared and every shared value, `MD5Sum` included, matches: MD5 can refuse a match but never make one. |
| Non-overlapping, unknown, or mismatched digests | `compare_digests` returns `False`. |
| `normalize_digests` | Canonicalizes algorithm names before comparison and drops unsupported ones and `MD5Sum`. |

## Maintenance

Add a backend by inheriting `Storage` (plus `FootmarkMixin` for transactions, or the capability
mixins for partial support), implementing the [backend primitives](#backend-primitives), and
registering it in `txstore/factory.py` and in the scheme table of `txstore/url.py`; export new
public names → [STRUCTURE.md](STRUCTURE.md#maintenance); update [Backends](#backends),
[VALIDATION.md](VALIDATION.md#storage-urls), and [TESTING.md](TESTING.md#file-layout) in the same
change. A change to the wire format or the timestamp text form breaks stored footmarks and is
refused. Keep this file and the module docstrings of `txstore/transaction.py`, `txstore/history.py`,
`txstore/_s3_acl.py`, and `txstore/_footmark_wire.py` in agreement.
