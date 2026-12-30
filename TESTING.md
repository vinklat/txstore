# Required test contract

Owns: required test coverage, harness rules, and gates. Routing →
[AGENTS.md](AGENTS.md#canonical-sources). Tests assert the owning contract directly; definitions are
not copied here.

## Harness and gates

- Run with `make test` → [SETUP.md](SETUP.md#test).
- Keep tests offline: no real network and no real cloud account. S3 tests use the session-scoped
  `moto_server` fixture; HTTP tests use `responses`.
- `tests/conftest.py` clears every `TXSTORE_*` variable before each test; a test sets one with
  `monkeypatch.setenv`.
- `tests/conftest.py` also clears the AWS profile, data path, CA bundle, client-side monitoring
  (`AWS_CSM_*`), and proxy variables, points the AWS config and credentials files at an empty file,
  and pins `AWS_DEFAULT_REGION` to `us-east-1`, so no test reads the caller's AWS config,
  credentials, data path, region, trust store, client-side monitoring, or proxy.
- Shared stubs, the in-memory `MemoryTxnStorage` backend, and history helpers live in
  `tests/helpers/storage.py`; prefer them over ad-hoc setup.
- Build moto-backed storages with `s3_bucket` / `s3_storage`, botocore errors with `client_error`, a
  breakable S3 lock body with `expired_lock_body`, endpoints that match `IfMatch` in only one ETag
  form with `bare_if_match_only` / `quoted_if_match_only`, another endpoint's HEAD with
  `patch_head`, tags with `tag_object` / `object_tags`, the over-header set `LONG_TAGS`, the refused
  and lost late tag writes with `tag_write_failures`, and the default ACL that moto 5.2 omits on a
  multipart upload with `set_default_acl`, all from `tests/helpers/s3.py`.
- Import a `scripts/` module with `load_script` from `tests/helpers/scripts.py`.
- Take hostile redirect `Location` values, each with its refusal reason, from `HOSTILE_LOCATIONS` in
  `tests/helpers/http.py`.
- Import only the private module a test covers; route every other import through the façade.
- Name test functions `test_<subject>_<scenario>`; parameterize cases that differ only in input,
  with readable ids.
- Keep every parameter set non-empty: `empty_parameter_set_mark = "fail_at_collect"` in
  `pyproject.toml` turns an empty set into a collection error, not a skip.
- Skip a test whose backend is missing (moto server, user xattrs, POSIX ACL xattrs, setgid bits, an
  S3 server that ignores `If-Match`) through `tests/helpers/backends.py`; `--strict-backends` turns
  those skips into failures; CI use → [SETUP.md](SETUP.md#quality-gates).

| Gate | Contract |
| -- | -- |
| Validation | Every rule in `VALIDATION.md` has a success and a failure case. |
| Coverage | `make test` → [SETUP.md](SETUP.md#test) measures the `[tool.coverage.run]` source package and fails below its branch-coverage `fail_under` in `pyproject.toml`. |
| Scripts | `scripts/` is outside the coverage source; the Contract docs, Diagrams, and Debian floors rows hold its tests. |
| Configuration | Every `CONFIG.md` setting is asserted in the [resolution order](CONFIG.md#resolution). |
| Schemes | Every URL-routable storage scheme has direct backend tests. |
| Public methods | Every public function and method has a success case; every one that raises has a case per raising condition → [EXCEPTIONS.md](EXCEPTIONS.md#rules). |
| Contract docs | `tests/test_check_docs.py` runs `scripts/check_docs.py` against the repository. |
| Debian floors | `tests/test_check_debian_floors.py` runs `scripts/check_debian_floors.py`'s check and entry point on faked installed versions → [SETUP.md](SETUP.md#dependency-policy). |
| Diagrams | `tests/test_render_diagrams.py` runs `scripts/render_diagrams.py --check` against the repository → [SETUP.md](SETUP.md#diagrams). |
| Package contracts | `tests/test_package.py` → [Package contracts](#package-contracts). |

## Required coverage

| Area | Required assertion |
| -- | -- |
| Storage backends | Shared `Storage` contract, backend-specific behavior, the error mapping of every library failure with its metric, and the transaction lifecycle (begin, commit, discard, revert, staged metadata) where supported, including a primitive failing mid-commit, mid-revert, mid-discard, and mid-staging. |
| Failed staging copy | A BACKUP, staged metadata copy, or new copy destination failing or interrupted after it wrote: no footmark left, and a retry and commit succeed; a destination already staged kept; a failed removal logged → [STORAGE.md](STORAGE.md#lifecycle). |
| Copy onto itself | On every transactional backend, in and out of a transaction: nothing copied and the object kept; a missing source still refused; on `fs` a `./`, symlink, or hard-link alias; on S3 a tagged large object sending no copy and keeping its tags → [STORAGE.md](STORAGE.md#storage-abi). |
| `fs` listing | An unreadable directory failing `list`, a commit, discard, revert, and orphan sweep, with nothing changed and the record kept; one gone during the walk skipped; paths under root `/` → [STORAGE.md](STORAGE.md#failure-semantics). |
| `fs` entry types | An entry whose type cannot be read failing a commit, discard, and revert like an unreadable directory; symlinks to a directory skipped, broken and looping ones listed → [STORAGE.md](STORAGE.md#failure-semantics). |
| `fs` directory original on commit | A commit of a staged write, a delete, or a BACKUP alone, whose original became a directory, refused with nothing applied, and succeeding once the staged write is deleted, or, with a BACKUP, once the directory is removed → [STORAGE.md](STORAGE.md#lifecycle). |
| `fs` directory original on revert | A revert of a created, modified, or deleted object, whose original became a directory holding an object, refused with nothing applied → [STORAGE.md](STORAGE.md#lifecycle). |
| `fs` empty directory original | A revert of a created, modified, or deleted object removing a directory of empty directories at its path; a revert refused over another original keeping the empty directories; a file written after the check kept, and the retry succeeding once it is gone → [STORAGE.md](STORAGE.md#lifecycle). |
| `fs` nearly empty directory original | A revert over a directory holding only a dotfile, footmark, FIFO, or symlink to a directory, at any depth, refused with nothing changed and the record kept → [STORAGE.md](STORAGE.md#lifecycle). |
| `fs` link at a directory original | A commit of a modified object and its revert, whose original became a symlink to a directory in the root, refused with nothing applied, and succeeding once only the link is removed → [STORAGE.md](STORAGE.md#lifecycle). |
| `fs` link at an empty directory original | A revert over a link to an empty directory refused with the link and target kept → [STORAGE.md](STORAGE.md#lifecycle). |
| `fs` calls on a link at a directory original | `exists`, reads, `delete`, `copy`, `move`, and a metadata change not finding the staged write, for a link to a directory in and outside the root, with the footmarks and the link kept → [STORAGE.md](STORAGE.md#backend-specifics), [VALIDATION.md](VALIDATION.md#filename-safety). |
| `fs` write onto a directory original | With its BACKUP staged, a `put` and a `put_stream` onto a directory staged and refused by the commit, and onto a symlink to one refused at staging; outside a transaction, both refused onto a directory → [VALIDATION.md](VALIDATION.md#filename-safety). |
| `fs` walk back over a directory | A `revert_last` of a delete restoring its original over the directories a later, reverted write created → [STORAGE.md](STORAGE.md#lifecycle). |
| `fs` `rmdir` in a transaction | `rmdir` over a staged footmark refusing the commit, also when an object that had an original is written again after; the commit succeeding when a new object was deleted first or written again after → [STORAGE.md](STORAGE.md#lifecycle). |
| `fs` footmark replaced by a directory | A commit whose staged PUT, BACKUP, or DELETE footmark became a directory, or a symlink to one, refused with nothing applied → [STORAGE.md](STORAGE.md#lifecycle). |
| `fs` `mkdir` and `rmdir` under a discard | A directory made and one removed in a transaction staying so after its discard → [STORAGE.md](STORAGE.md#storage-abi). |
| `fs` move out of a directory | The footmarks it leaves in the source's directory for an object with an original, and none for one only staged or one moved outside a transaction → [STORAGE.md](STORAGE.md#lifecycle). |
| `fs` rerun after `rmdir` | A refused block failing again at a `move` whose source is gone, and at the commit; one that commits leaving the moved object only in the refused run's footmarks → [STORAGE.md](STORAGE.md#failure-semantics). |
| `fs` `rmdir` through a symlink | The directory it resolves to removed with its objects and dotfiles → [STORAGE.md](STORAGE.md#storage-abi). |
| `fs` revert after `rmdir` | A revert whose committed footmarks `rmdir` removed restoring the rest, and warning only when none is left → [STORAGE.md](STORAGE.md#lifecycle). |
| `fs` moved write dropped | A commit refused over a directory at a `move` destination succeeding, with the source deleted, once the destination's write is deleted → [STORAGE.md](STORAGE.md#lifecycle). |
| Failing directory check | A library error of the check on commit and revert, and of the symlink check, empty-directory check, and removal on revert → `StorageException` chained from it, with no object or footmark changed → [STORAGE.md](STORAGE.md#backend-primitives). |
| S3 key under another key | A commit writing `d` and `d/child`, with no request sent for the directory check → [STORAGE.md](STORAGE.md#backend-primitives). |
| `fs` directory left behind | The directory of a failed or refused block staying, with a write to its path refused and one below it working → [STORAGE.md](STORAGE.md#failure-semantics). |
| `fs` read-only mode | Metadata and mode kept by a put, commit, and revert of an object without owner-write, and by a write with an octal `acl` under a umask that masks owner-write → [STORAGE.md](STORAGE.md#storage-abi). |
| `fs` fsync | File, rename, directory in that order for a history write and a copy, none for a `put` or a native `move`; a failed file fsync or directory open keeping the destination → [STORAGE.md](STORAGE.md#failure-semantics). |
| `fs` directory fsync failure | A history append, `revert_last`, and `pop_last` succeeding with a warning, which names the fsync whatever its errno, and only their own record changed; a new BACKUP removed with the original intact → [STORAGE.md](STORAGE.md#failure-semantics). |
| S3 lost history response | A history append, `revert_last`, and `pop_last` whose write landed, then failed in transport or with a 5xx, succeeding with a warning and only their own record changed → [STORAGE.md](STORAGE.md#failure-semantics). |
| Failed history write | A write not in place failing a history append, `revert_last`, `pop_last`, and `prune`, with the records unchanged → [STORAGE.md](STORAGE.md#failure-semantics). |
| History write read back | A write not in place, or whose read back fails, raising its own failure after one read; an interrupt propagating and a clean write succeeding with nothing read back; a prune whose rewrite landed returning its result → [STORAGE.md](STORAGE.md#failure-semantics). |
| S3 5xx not-found code | A 5xx with a not-found code failing `get`, `get_metadata`, and a commit's history read, with the records and objects unchanged → [STORAGE.md](STORAGE.md#backend-specifics). |
| S3 reserved body read | An error botocore passes through, such as a TLS failure, while the body is read: the history read → `StorageException` → [STORAGE.md](STORAGE.md#backend-primitives); the lock read retried → [STORAGE.md](STORAGE.md#locking). |
| Stream reads | A failure while a `get_stream` body is read, and seeking where the backend seeks → [STORAGE.md](STORAGE.md#storage-abi). |
| Listed sizes | On every transactional backend, `list_sizes` matching `list` and the bytes read, with staged writes and deletes and after their commit; on S3 the same listing requests sent as by `list` and no other, across pages and under a prefix → [STORAGE.md](STORAGE.md#storage-abi). |
| Path that names no object | With such a key stored, off `fs`: `exists`, every read verb, a `copy` source, and both listings not showing it, in and out of a transaction; on S3 with and without a prefix → [STORAGE.md](STORAGE.md#storage-abi), and kept by a commit → [STORAGE.md](STORAGE.md#backend-specifics). |
| `fs` path with a trailing `/` or dot segment | `pool/`, `pool/.`, and `pool/x/..` reading the object `pool`, in and out of a transaction → [STORAGE.md](STORAGE.md#backend-specifics). |
| `fs` listed sizes | A symlink dangling, looping, or out of the root, a file gone since the listing, and one that is not regular, sized 0 with the rest listed; an unreadable directory, file size, or symlink target failing the call → [STORAGE.md](STORAGE.md#storage-abi), [STORAGE.md](STORAGE.md#failure-semantics). |
| `fs` listed symlink sizes | The size read through the link, with its target's overwrite, creation, or delete staged, through a chain of links and to a hidden target, and the same after the commit → [STORAGE.md](STORAGE.md#storage-abi). |
| `fs` size reads | No size read by `list`, a commit, or a revert, and none of a committed transaction's footmarks by `list_sizes` → [STORAGE.md](STORAGE.md#storage-abi). |
| Size cap | `max_size` at and over its limit on every backend → [STORAGE.md](STORAGE.md#storage-abi). |
| Capability stubs | Read-only, write-only, and non-transactional backends prove every unsupported operation raises `StorageNotSupportedException` and is caught as each of its bases → [EXCEPTIONS.md](EXCEPTIONS.md#storage-exceptions). |
| Construction | URL dispatch, missing-host and empty-URL refusal, `create_path`, credential resolution and refusal, a default ACL never becoming the bucket ACL, `NO_ACL`, and URL credential redaction, chained causes included. |
| Construction TLS | TLS verification for S3 and HTTP, the TLS-off warning, each backend's CA lookup, and the per-construction S3 session → [CONFIG.md](CONFIG.md#tls-trust) and its shared data loader → [STYLE.md](STYLE.md#performance). |
| Construction CA refusals | The empty CA bundle refusal and an unusable bundle path wrapped on each backend → [STORAGE.md](STORAGE.md#construction). |
| HTTP backend | Without a redirect policy, redirects refused for every read method; header allowlist; credentials absent from `repr`, logs, and messages; a `+` sent as `%2B` by every read method → [STORAGE.md](STORAGE.md#backend-specifics). |
| HTTP error statuses | The exception class and its `status` for refusals, server errors, and 1xx and 600+ answers from every read method and `transfer` → [STORAGE.md](STORAGE.md#backend-specifics), kept through copy and pickle → [EXCEPTIONS.md](EXCEPTIONS.md#rules). |
| HTTP failures without a status | Plain `StorageException` for a failed request → [EXCEPTIONS.md](EXCEPTIONS.md#rules) and a refused redirect → [VALIDATION.md](VALIDATION.md#http-redirects), from every read method. |
| HTTP redirects | Approved chains for every read method; each hostile `Location` form in `tests/helpers/http.py` never requested; credentials and cookies only where the Credentials and Cookies rows allow → [VALIDATION.md](VALIDATION.md#http-redirects). |
| HTTP redirect responses | Redirect bodies unread and closed, and a `HEAD` answer closed → [VALIDATION.md](VALIDATION.md#http-redirects). |
| HTTP redirect refusals | Refusal message and warning → [VALIDATION.md](VALIDATION.md#http-redirects). |
| Transaction wiring | `maybe_transaction` commits on success, discards on failure, is a no-op on a non-transactional storage, and passes its retention policy to the prune. |
| History records | Appended only for non-empty commits and removed on revert; a malformed record, including one that is no real instant, rejected on load; an id outside the [Record](STORAGE.md#record) `id` range or a bool refused with `ValueError` by `TransactionModel` and `transaction_begin`. |
| History locking | Acquisition and expiry per backend; a transactional backend without a lock refused; a prune blocked by a peer's in-flight transaction; on `s3`, a second instance refused at once. |
| History lock take-over | On `s3`, a take-over and release on an endpoint matching only the unquoted ETag; a lost race on one rejecting the unquoted ETag as malformed still waiting; a refused take-over waiting out the timeout that names it, unless a later read retired it. |
| History lock lost response | On `s3`, a create and a take-over that landed but failed in transport or with a 5xx held and released; one landing after its first read back held; one that did not land retried, then raising its own failure, or the timeout past the deadline, with a peer's lock untouched. |
| History lock deadline | On `s3`, a write refused at the deadline read back, or warned of when no read succeeds; a stale lock first seen past it taken over. |
| History lock read-back bounds | On `s3`, reads back after a lost response bounded; a definite 3xx or 4xx refusal neither read back nor warned of, and a write without an ETag not read back; a 5xx with the error code of a lost race, a refusal, or an absent object bounded like any other. |
| History lock interrupt | On `s3`, `KeyboardInterrupt` or `SystemExit` in the create, take-over, read back, or retry sleep after a lost response, or in the release, warned of with the key; one while waiting on a peer whose lock was read not warned of; one right after the acquire releasing the lock. |
| History lock nesting | Every lock taker refused, not left waiting, inside an active transaction, begun by hand or by `maybe_transaction`, and on an `fs` root the thread already locked through another instance, symlink, or case alias. |
| History retention | Age expiry with the keep-count floor by id; a record exactly at the age limit kept; a young record sharing an expired record's id kept; a malformed history fails before any delete; a committed write never fails. |
| History reclaim | Expired footmarks reclaimed from the commit's own listing with the removed paths reported; dry run reports the same paths; a footmark matched only on its exact `.<token>` tail. |
| History orphans and forget | Orphans swept only when asked; a symlinked footmark refused on reclaim as on discard; a forget handed found paths lists nothing and deletes only its own footmarks. |
| Footmark wire | Golden vectors captured from a protobuf runtime for encode and decode, including negative and boundary values; proto3 decoding of absent, repeated, unknown, and wrong-wire-type fields; every rejection rule → [STORAGE.md](STORAGE.md#footmarks). |
| Footmark operation byte | The last decoded byte of a BACKUP, PUT, and DELETE token giving its operation, for every base64 padding → [STORAGE.md](STORAGE.md#footmarks). |
| Timestamps | Golden text forms for every fraction width and range edge; accepted and rejected parse inputs; range refusal; datetime round trip → [STORAGE.md](STORAGE.md#timestamps). |
| S3 client | Bucket and object operations against moto; replace-only metadata rewrite, lowercase keys on read → [STORAGE.md](STORAGE.md#s3-metadata-rewrites). |
| S3 copy attributes | On the single and the multipart copy: user metadata, content and storage headers, and tags kept → [STORAGE.md](STORAGE.md#s3-copies); the canned ACL kept → [STORAGE.md](STORAGE.md#s3-acl-rules). |
| S3 rewrite attributes | On the metadata rewrite: content headers kept → [STORAGE.md](STORAGE.md#s3-metadata-rewrites); storage headers and class kept → [STORAGE.md](STORAGE.md#s3-copies); the canned ACL kept → [STORAGE.md](STORAGE.md#s3-acl-rules). |
| S3 untagged rewrite | A multipart metadata rewrite of an untagged source writes no tags → [STORAGE.md](STORAGE.md#s3-copies). |
| S3 multipart tags | On the multipart copy and rewrite: no `Tagging` on `CreateMultipartUpload`, and the tags, the over-header set `LONG_TAGS` included, written after the completion → [STORAGE.md](STORAGE.md#s3-copies). |
| S3 lost copy response | A single copy that landed, then met a 412 on its resend, raising with the destination holding the source → [STORAGE.md](STORAGE.md#s3-copies). |
| S3 late tag failure | On the multipart copy and rewrite: a late tag write refused or losing its connection, raised chained with the object untagged; one that landed before its response was lost, raised with the tags kept → [STORAGE.md](STORAGE.md#s3-copies). |
| S3 lost completion | On the multipart copy and rewrite: a completion that landed, then failed in transport or with a 412, neither aborted nor raised, with the tags written → [STORAGE.md](STORAGE.md#s3-copies). |
| S3 unproven completion ListParts | Aborted and raised: a landed completion whose `ListParts` is refused or lost; a failed completion whose part ETags are not hex, before `ListParts` is asked → [STORAGE.md](STORAGE.md#s3-copies). |
| S3 unproven completion HEAD | Aborted and raised: a gone upload whose HEAD is refused or lost → [STORAGE.md](STORAGE.md#s3-copies). |
| S3 unproven completion match | Aborted and raised: an upload aborted elsewhere, tagged or not, or of an ACL-only rewrite; one over a key rewritten before from the same bytes → [STORAGE.md](STORAGE.md#s3-copies). |
| S3 pending completion | Aborted and raised: a still pending upload over a destination that already matched; an ACL-only rewrite keeping its old ACL → [STORAGE.md](STORAGE.md#s3-copies). |
| S3 late tag failure copy ACL | In a transaction, a `copy` onto a staged public-read destination, from a source with or without a recorded ACL, whose late tag write is refused or loses its connection: commit applies the ACL the copy landed with → [STORAGE.md](STORAGE.md#s3-acl-rules). |
| S3 late tag failure rewrite ACL | In a transaction, an `add_metadata` whose late tag write is refused or loses its connection: commit applies an explicit `acl`, and the recorded one without `acl` → [STORAGE.md](STORAGE.md#s3-acl-rules). |
| S3 late tag failure ACL outside a transaction | A late tag failure outside a transaction recording no entry → [STORAGE.md](STORAGE.md#s3-acl-rules). |
| S3 interrupted late tag ACL | In a transaction, a `copy` onto a staged public-read destination and an `add_metadata` with `acl="private"`, interrupted by `KeyboardInterrupt` or `SystemExit` in the late tag write: the stale entry dropped, so commit leaves the object private → [STORAGE.md](STORAGE.md#s3-acl-rules). |
| S3 failed copy ACL | A copy onto a staged destination refused before it landed dropping the destination's entry, with commit applying its group grants → [STORAGE.md](STORAGE.md#s3-acl-rules). |
| S3 refused landed copy ACL | A private copy onto a staged public-read destination that landed, then met a 412 on its resend: the entry dropped, so commit leaves the object private → [STORAGE.md](STORAGE.md#s3-acl-rules). |
| S3 unsent copy ACL | In a transaction, a `copy` onto a staged `bucket-owner-full-control` destination failing its source preparation or ACL read, and a `copy` or `add_metadata` with that `acl` failing at or above 5 GiB in its tag read, upload start, or a part: the entry kept and applied by commit; a failed completion not shown landed dropping it → [STORAGE.md](STORAGE.md#s3-acl-rules). |
| S3 sidecar on delete | A staged delete, and the removal of a new copy destination after its late tag failure, leaving no entry for the deleted footmark → [STORAGE.md](STORAGE.md#s3-acl-rules). |
| S3 copy archive class | An archive class not passed on by a copy or a metadata rewrite, single or multipart → [STORAGE.md](STORAGE.md#s3-copies). |
| S3 copy requests | A single copy sending one HEAD and no tag read → [STORAGE.md](STORAGE.md#s3-copies). |
| S3 multipart ranges | The default range size up to the part limit and larger ranges above it, copied in no more parts than the limit → [STORAGE.md](STORAGE.md#s3-copies). |
| S3 multipart failures | The multipart copy and rewrite aborted on a part or completion failure; a `move` of an upload aborted elsewhere keeping its source; a tag-read failure raised before any upload starts → [STORAGE.md](STORAGE.md#s3-copies). |
| S3 copy condition | On the copy and the metadata rewrite: the HEAD's ETag as `CopySourceIfMatch` on the single copy and every part; on a copy, none on the destination → [STORAGE.md](STORAGE.md#s3-copies). |
| S3 copy refusal | A source refused on the single copy or a part, naming the changed source, failing `copy` and `move` with the destination and source unchanged → [STORAGE.md](STORAGE.md#s3-copies). |
| S3 copy kept ETag | A source given new metadata after the HEAD, keeping its ETag, passing the guard on `copy` and `move`: the single copy carrying the new metadata, the multipart copy the HEAD's, and the move deleting the changed source → [STORAGE.md](STORAGE.md#s3-copies). |
| S3 copy incomplete HEAD | A HEAD without an ETag or content length, naming the missing field, failing `copy` and `move` before any write → [STORAGE.md](STORAGE.md#s3-copies). |
| S3 metadata keys | `add_metadata` and `delete_metadata_fields` matching keys case-insensitively and keys differing only in case → [STORAGE.md](STORAGE.md#s3-metadata-rewrites). |
| S3 metadata rewrite condition | The HEAD's ETag as `IfMatch` on the single copy and the multipart completion → [STORAGE.md](STORAGE.md#s3-metadata-rewrites). |
| S3 metadata rewrite race | A write before the copy, during the single copy, or before the completion failing every metadata verb with the other writer's data kept → [STORAGE.md](STORAGE.md#s3-metadata-rewrites). |
| S3 metadata too large | On the single and multipart rewrite, `add_metadata` refused with `MetadataTooLarge` rewriting only the new entries from the same HEAD and ACL read, with a warning and no abort → [STORAGE.md](STORAGE.md#s3-metadata-rewrites). |
| S3 metadata fallback | On the single rewrite, the fallback applying an explicit `acl`, a failed fallback keeping the metadata, and a change before the fallback refused → [STORAGE.md](STORAGE.md#s3-metadata-rewrites). |
| S3 conditional write ETag form | The retry helper's quoted, unquoted, empty, and wildcard ETags and its retry failures, a 5xx to either form included → [STORAGE.md](STORAGE.md#s3-conditional-writes). |
| S3 rewrite on unquoted-only endpoint | A metadata rewrite's single copy and multipart completion on an endpoint matching only the unquoted ETag, both succeeding and refusing a concurrent write → [STORAGE.md](STORAGE.md#s3-conditional-writes). |
| Environment | Variable grammar, refusal messages naming the variable, unprefixed names ignored, secrets absent from logs. |
| Digests | Streamed and in-memory digests, `get_digests` on every backend and in a transaction, normalization, and the comparison rules → [STORAGE.md](STORAGE.md#digests). |

## Package contracts

`tests/test_package.py` walks `src/txstore` and `tests/` with `ast` for the boundary checks.

| Area | Required assertion |
| -- | -- |
| Surface | `txstore.__all__` equals the expected list in the test, every name resolves, `__version__` is read from the distribution and not exported, and `py.typed` ships. |
| Runtime dependencies | Every runtime import is the standard library or a declared dependency, and the declared list is exact → [STRUCTURE.md](STRUCTURE.md#dependencies). |
| Environment | Only `_env` reads the environment. |
| Import directions | Every row of [STRUCTURE.md](STRUCTURE.md#dependencies) has an assertion, including the empty deferred-import set. |
| Test imports | A name in `txstore.__all__` is imported from `txstore`; a submodule only by the file that covers it (`test_<m>.py` covers `<m>` or `_<m>`), with named exceptions in the test → [Harness and gates](#harness-and-gates). |
| Exceptions | Every `EXCEPTIONS.md` class is, alone, the first argument of a `pytest.raises` under `tests/`; a tuple credits none. |

## File layout

One file per source module or contract surface, named `test_<module>.py`; the backends keep their
module names (`test_storage_fs.py`). `src/txstore/__init__.py` is covered by the package contracts
alone. Files that cover a contract surface rather than one module:

| File | Covers |
| -- | -- |
| `test_transactions.py` | Transaction lifecycle and reclamation shared by every `FootmarkMixin` backend, parametrized over `MemoryTxnStorage`, `StorageFS`, and `StorageS3`, with failure injection. |
| `test_fs_transactions.py`, `test_s3_transactions.py` | Backend-specific transaction behavior: symlink confinement and the per-path reclaim; ACL carry-over, the batched S3 reclaim, and a locked `prune`. |
| `test_package.py` | Package contracts → [Package contracts](#package-contracts). |
| `test_check_docs.py` | `scripts/check_docs.py` checks and a clean run on the repository. |
| `test_check_debian_floors.py` | `scripts/check_debian_floors.py` within, below floor, above ceiling, missing, and extras skipped; its exit status, failing on absent requirement metadata. |
| `test_render_diagrams.py` | `scripts/render_diagrams.py` stamp, checks, render with Docker faked, command line, and a clean check on the repository. |
| `test_harness.py` | The `--strict-backends` switch of `tests/helpers/backends.py` and its `tests/conftest.py` wiring. |

## Maintenance

For each change: update the owning contract, add success and failure tests, then update only the
distinct assertion here. Prefer parameterization over repeated narratives; do not copy values from
the owning contracts.
