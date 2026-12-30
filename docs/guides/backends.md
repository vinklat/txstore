# Backends

The four storage backends, how a URL picks one, how to configure them with arguments or `TXSTORE_*`
environment variables, and how to list objects with their sizes.

## What each backend does

| URL | Backend | Reads | Writes | Transactions |
| -- | -- | -- | -- | -- |
| `fs:///path` | `StorageFS` | yes | yes | yes |
| `s3://endpoint/bucket[/prefix]` | `StorageS3` | yes | yes | yes |
| `http://...`, `https://...` | `StorageHTTP` | yes | no | no |
| none | `StorageNull` | no | yes (discarded) | no |

`StorageNull` swallows writes. Construct it directly: `StorageNull()`. To digest an object without
keeping a copy, call `get_digests` on its storage; no sink is needed.

## Building a storage

`make_storage(url, ...)` picks the backend from the URL scheme. An omitted or `None` setting falls
back to its `TXSTORE_*` variable, where one exists, then to its default:

```python
from txstore import make_storage

fs = make_storage("fs:///srv/data", create_path=True)
s3 = make_storage(
    "s3://s3.example.com/releases/stable",  # keys from TXSTORE_S3_ACCESS / TXSTORE_S3_SECRET
    s3_default_acl="private",
)
web = make_storage("https://downloads.example.com/releases", verify_ssl=True)
```

Arguments, `TXSTORE_*` variables, and defaults → [CONFIG.md](../../CONFIG.md#storage-construction).

Percent-encode `/`, `?`, `#`, `@`, and non-ASCII characters in credentials in an `http(s)` URL: an
unencoded `/` can parse part of a password as the host and path instead of raising →
[CONFIG.md](../../CONFIG.md#secrets).

## Listing objects with their sizes

`list()` returns the object paths, and `list_sizes()` a dict of the same paths and their sizes in
bytes. Use it to compare many objects with an index without opening them:

```python
expected = {"v1.2/app.tar.gz": 1048576}  # your index: path and size in bytes
sizes = fs.list_sizes()
# wrong size, not in the index, or missing from the storage
differs = [p for p in sizes.keys() | expected.keys() if sizes.get(p) != expected.get(p)]
```

On S3 it costs the same requests as `list()`. On the filesystem it reads each file's size, not its
content. There, size 0 can also mean that no file can be read at the path: it was deleted during the
call, or it is a symlink that is broken or leads out of the root. If your index expects an empty
file, read the path to check: an empty file returns `b""`, the others raise `StorageException`. If a
size cannot be read for another reason, such as a directory you may not enter, the whole call raises
`StorageException` → [STORAGE.md](../../STORAGE.md#storage-abi).

## S3 specifics

- The URL names the endpoint host, then the bucket, then an optional key prefix. Every key you pass
  is placed under the prefix. A trailing slash on the prefix is ignored, so `.../releases/stable/`
  and `.../releases/stable` reach the same keys, and an empty segment (`//`) is refused →
  [VALIDATION.md](../../VALIDATION.md#s3-url-path-split).
- A key ending in `/`, such as the folder marker a web console creates, or in `/.` or `/..` is not
  an object: `list()` leaves it out, `exists()` answers `False`, and reading it raises
  `StorageNotFoundException` → [STORAGE.md](../../STORAGE.md#storage-abi). Writing, moving, or
  deleting it raises `StorageException`, so remove or rename it with an S3 client →
  [VALIDATION.md](../../VALIDATION.md#filename-safety).
- `put`, `put_stream`, and `transfer` apply `s3_default_acl` unless the call passes `acl=`;
  `add_metadata` keeps the object's group canned ACL unless it passes one. Inside a transaction,
  `copy` and `move` reuse the ACL the source was written with in that transaction, unless a failed
  copy onto it or a failed `add_metadata` with `acl=` dropped it; otherwise, and in those cases,
  they carry the source's group ACL → [STORAGE.md](../../STORAGE.md#s3-acl-rules). By default no ACL
  is sent, so the bucket's policy and ownership settings decide access; a public mirror passes
  `s3_default_acl="public-read"`. A bucket created with `create_path=True` gets no ACL unless
  `s3_bucket_acl` names one; a canned bucket ACL grants more than the same object ACL →
  [STORAGE.md](../../STORAGE.md#construction).
- A `put`, `put_stream`, or `transfer` whose effective ACL is public (`public-read` or
  `public-read-write`, from `acl=` or the default) re-reads the object's ACL and fails if it is not
  public; `add_metadata`, `copy`, and `move` are not checked →
  [STORAGE.md](../../STORAGE.md#s3-acl-rules).
- `mkdir` and `rmdir` do nothing; `format()` deletes and recreates the bucket; `format()` and
  `delete_bucket()` are refused when the URL has a prefix →
  [STORAGE.md](../../STORAGE.md#backend-specifics).
- Transaction copies are the copies a transaction makes: the backup a `put`, `put_stream`,
  `transfer`, `delete`, `copy`, `move`, or metadata call takes of an existing object, the staged
  copy a metadata call then changes, and the copies of commit and revert. They, `copy`, and `move`
  keep the metadata, content headers, website redirect, server-side encryption (SSE-S3, or SSE-KMS
  with its key but not a custom encryption context), tags, and a storage class other than
  `STANDARD`, `GLACIER`, or `DEEP_ARCHIVE`; a copy of an object encrypted with a customer-provided
  key (SSE-C) fails with `StorageException`, and so does any copy of a `GLACIER` or `DEEP_ARCHIVE`
  object not yet restored, those of commit and revert included. A restored `GLACIER` or
  `DEEP_ARCHIVE` object, copied or given new metadata by `add_metadata`, `delete_metadata`, or
  `delete_metadata_fields`, lands in the endpoint's default class (`STANDARD` on AWS). At or above 5
  GiB they, and the three metadata calls, also need `s3:GetObjectTagging`, `s3:PutObjectTagging`
  when the source has tags, and `s3:ListMultipartUploadParts`, without which a copy whose last
  request landed but whose answer was lost fails as below →
  [STORAGE.md](../../STORAGE.md#s3-copies).
- At or above 5 GiB, tags are written in a second request once a copy or metadata call has copied
  the object, so it is briefly untagged; mind bucket policies, lifecycle rules, or replication
  filtered by tags. If that request fails, for example without `s3:PutObjectTagging`, or a landed
  copy is not recognized as landed, for example without `s3:ListMultipartUploadParts`, the call
  raises `StorageException` and the object is left untagged, or, when only the answer to the tag
  request was lost, possibly tagged; a transaction's backup, staged metadata copy, or new `copy` or
  `move` destination is removed instead. Retrying a `copy` or `move` copies the tags again. Retrying
  a metadata call does not, since txstore does not report the tags it read; check the object's tags
  and re-apply missing ones from your own records. Inside a transaction a failed metadata call, or a
  `copy` or `move` onto a path the transaction already wrote, can leave the staged object untagged,
  and commit would apply it; discard the transaction and run it again →
  [STORAGE.md](../../STORAGE.md#s3-copies).
- The writer lock needs an endpoint that enforces conditional writes (`If-None-Match` and `If-Match`
  on writes, `If-Match` on deletes) → [STORAGE.md](../../STORAGE.md#locking). The lock,
  `add_metadata`, `delete_metadata`, and `delete_metadata_fields` also need one that matches or
  rejects an unquoted `If-Match`, never ignoring it →
  [STORAGE.md](../../STORAGE.md#s3-conditional-writes).
- Some Ceph RGW deployments ignore some of these conditions, and the source check
  (`CopySourceIfMatch`) on the part copies of a copy, move, transaction copy, or metadata call on an
  object of 5 GiB or more; txstore does not detect it. Use an endpoint that enforces them, or let
  one writer at a time write the root, serialized outside txstore →
  [ROADMAP.md](../../ROADMAP.md#known-deviations). There:
  - an ignored delete condition can let the writer lock fail to exclude writers;
  - an ignored copy or completion condition can lose a write landing during a metadata call;
  - an ignored part-copy source check can mix two versions of an object of 5 GiB or more into a
    copy, move, or transaction copy, and, with an ignored completion condition, into a metadata
    call.
- The endpoint must be strongly consistent: reads and listings see every write, overwrite, and
  delete at once → [STORAGE.md](../../STORAGE.md#backend-specifics).
- Metadata keys are lowercase: `add_metadata`, `delete_metadata`, and `delete_metadata_fields`
  lowercase the keys you pass, so `add_metadata` of `Foo` replaces `foo`, and `get_metadata` returns
  lowercase keys → [STORAGE.md](../../STORAGE.md#s3-metadata-rewrites). A `copy`, `move`, or
  transaction copy of 5 GiB or more writes the source's keys lowercase too, on an endpoint that
  keeps their case → [STORAGE.md](../../STORAGE.md#s3-copies).
- `add_metadata`, `delete_metadata`, and `delete_metadata_fields` fail with `StorageException` if
  another writer changes the object meanwhile, and `copy`, `move`, and transaction copies if it
  changes the source before they finish reading it (a later change leaves the destination with the
  version they started from, and `move` then deletes the changed source; a change that keeps the
  ETag, such as new metadata on an unencrypted or SSE-S3 object, is not noticed at all: a copy of 5
  GiB or more carries the metadata it first read, so a `move` loses the change). The metadata or
  destination is unchanged, unless the copy landed but its answer was lost and the resent request
  failed: a `copy` or `move` destination then holds the source as first read, and an object given
  new metadata holds that metadata; either way, retry the failed call, commit, or revert. Inside
  `maybe_transaction`, a failure in the block's body discards the transaction, so rerun the whole
  block; a failed commit may already have applied other objects, so check before a rerun →
  [history.md](history.md#the-log), [STORAGE.md](../../STORAGE.md#lifecycle),
  [STORAGE.md](../../STORAGE.md#failure-semantics). An endpoint that ignores the conditions above
  can miss such a change → [STORAGE.md](../../STORAGE.md#s3-metadata-rewrites),
  [STORAGE.md](../../STORAGE.md#s3-copies).

## Filesystem specifics

- Paths are confined to the root; `..` and symlinks out of the root are refused.
- Metadata is stored in extended attributes, key `k` as `user.k`; keys keep their case, unlike on
  S3. On a filesystem without xattr support, `get_metadata` returns `{}` and metadata writes and
  removals are skipped with a warning, not raised → [STORAGE.md](../../STORAGE.md#storage-abi).
- `format()` is refused: remove the directory yourself.
- `exists()` answers `False` for anything but a regular file, the root included, and reading a
  directory raises `StorageNotFoundException` → [STORAGE.md](../../STORAGE.md#backend-specifics).

## Errors you will see

| Error | When |
| -- | -- |
| `StorageException` | Empty URL, HTTP or S3 URL without a host, missing S3 credentials, or any backend failure. |
| `StorageException` (AWS or CA settings) | AWS settings botocore rejects, at S3 construction; with `verify_ssl` true, an empty or whitespace-only CA bundle setting that wins the lookup, also at S3 construction, or a CA bundle path that does not resolve, at the request that reads it → [STORAGE.md](../../STORAGE.md#construction). |
| `StorageNotFoundException` | A read or `delete` of a missing object, or a missing `copy` or `move` source; on HTTP, a read answered 404. `exists()` answers `False` instead. It is a `StorageException` → [STORAGE.md](../../STORAGE.md#storage-abi). Deleting or moving the root `""` or an S3 folder marker, or moving a directory on the filesystem, raises plain `StorageException` → [VALIDATION.md](../../VALIDATION.md#filename-safety). |
| `StorageHTTPStatusException` | On HTTP, the server answers an error status other than 404; `exists()` raises it too. Read `status` to tell a refusal (403, 410) from a failure worth a retry (429, 5xx); a `StorageException` → [STORAGE.md](../../STORAGE.md#backend-specifics). |
| `StorageException` (HTTP, may pass) | A timeout or a failed connection → [EXCEPTIONS.md](../../EXCEPTIONS.md#rules), or a body cut off part-way → [STORAGE.md](../../STORAGE.md#storage-abi). It has no `status` and is often worth a retry. |
| `StorageException` (HTTP, needs a fix) | A refused redirect → [VALIDATION.md](../../VALIDATION.md#http-redirects), a rejected key → [VALIDATION.md](../../VALIDATION.md#http-url-join-safety), or a TLS failure → [EXCEPTIONS.md](../../EXCEPTIONS.md#rules). It has no `status` either; `SSLError` in the message usually means a bad certificate or an invalid CA bundle file → [CONFIG.md](../../CONFIG.md#tls-trust). |
| `ValueError` | Unsupported scheme, a URL authority that does not parse, a URL holding a raw control character (tab, line break, DEL), a URL query or fragment, an `s3://` URL holding `@`, an `fs://` URL naming a host or a relative path, a missing bucket name or an empty S3 prefix segment (`//`), an invalid ACL, an invalid redirect allow-list or allow-list entry, a redirect policy with TLS verification off (`http_redirects` with `verify_ssl` resolving false, or `StorageHTTP(redirects=...)` with `verify=False`), an invalid environment value, or an invalid `max_size` → [EXCEPTIONS.md](../../EXCEPTIONS.md#other-errors). |
| `ValueError` (HTTP base path) | `StorageHTTP` or `make_storage` with a base path holding `;params`, a dot segment, a backslash, or an empty segment (`/a//b`, `/a%2F`), raw or percent-encoded; plain trailing `/`s are dropped first, so `/a//` is accepted. Double encoding (an escape that decodes to another escape, such as `%2541` → `%41`), an encoded control character, or a stray `%` is refused too. Remove them from the base URL; write a literal `%` as `%25`, except before two hex digits, as in `50%ab`, which is refused as double encoding → [VALIDATION.md](../../VALIDATION.md#http-url-join-safety). |
| `StorageTooLargeException` | `get`, `transfer`, or `get_digests` with `max_size` meets a larger object → [STORAGE.md](../../STORAGE.md#storage-abi), or a history `load()` on HTTP meets a history over its cap → [VALIDATION.md](../../VALIDATION.md#read-size-cap). |
| `StorageLockTimeoutException` | On S3, the writer lock is not acquired within the acquire timeout → [STORAGE.md](../../STORAGE.md#locking); a `StorageException`. |
| `io.UnsupportedOperation` | `seek`, `tell`, or `fileno` on a `get_stream` body from S3 or HTTP; only a filesystem stream seeks. It is also a `ValueError` → [STORAGE.md](../../STORAGE.md#storage-abi). |
| `StorageNotSupportedException` | `list`, `list_sizes`, a write, a metadata change, `copy`, `move`, `format()`, or a directory call on HTTP; a read, `list`, `list_sizes`, `copy`, `move`, or `mkdir` on the null sink; a transaction call on either, except `in_transaction()`, which returns `False`; also a `NotImplementedError` → [STORAGE.md](../../STORAGE.md#backends). |

## FAQ

**Can I construct a backend class directly?** Yes; backend constructors take explicit arguments and
never read `TXSTORE_*` variables, which for a backend apply only through `make_storage` →
[CONFIG.md](../../CONFIG.md#resolution). The HTTP and S3 backends still follow their libraries' own
variables: `requests`' proxies, netrc, and CA bundles for HTTP; botocore's proxies, AWS profile, and
CA bundles for S3, the two CA lookups overlapping → [CONFIG.md](../../CONFIG.md#secrets),
[TLS trust](../../CONFIG.md#tls-trust). Which AWS settings refuse S3 construction →
[STORAGE.md](../../STORAGE.md#construction).

**Why does an HTTP read refuse some paths?** Keys are joined onto the base URL with SSRF guards: a
path that would leave the base origin or prefix, or that `requests` would send as another path (a
stray `%`; write a literal `%` as `%25`, unless two hex digits follow it, as in `50%ab`, which no
key can name), is rejected as `StorageException` →
[VALIDATION.md](../../VALIDATION.md#http-url-join-safety), and a redirect is refused unless a
redirect policy approves it → [VALIDATION.md](../../VALIDATION.md#http-redirects).

**Why are redirect checks so strict?** The join guards pin only the first request; the server
chooses every `Location` after it. Followed blindly, a redirect could:

- reach a host the caller never named, such as an internal service or a cloud metadata address
  (SSRF);
- send the base URL's credentials, URL userinfo or netrc, to that host;
- downgrade to plain `http`, exposing the body and credentials;
- slip past a check through a URL that urllib and `requests` read differently.

So every hop is checked before it is requested: `https` only, under the base URL (or its `https`
upgrade) or an allow-list prefix, no IP address outside those, credentials only on the base origin
and its `https` upgrade, and a bounded number of hops. A policy needs TLS verification, since a body
from another host is trusted only on its certificate. What the checks leave open, such as an allowed
host whose DNS points into your network →
[VALIDATION.md](../../VALIDATION.md#redirect-residual-risks).

**How do I read from a server that redirects to a CDN?** Pass a `RedirectPolicy` naming the CDN
prefix. The refusal message and its warning name the target to allow:

```python
from txstore import RedirectPolicy, make_storage

web = make_storage(
    "https://downloads.example.com/releases",
    http_redirects=RedirectPolicy(allow=("https://cdn.example.net/releases",)),
)
```

A policy also follows `https` redirects under the base URL, and the upgrade of a plain `http` URL on
port 80 to the same URL over `https`. Keep each entry as narrow as the path of the logged target
allows: the server chooses any path and query under it. Rules →
[VALIDATION.md](../../VALIDATION.md#http-redirects).

## Further reading

- [STORAGE.md](../../STORAGE.md#backends), [STORAGE.md](../../STORAGE.md#construction), and
  [STORAGE.md](../../STORAGE.md#storage-abi) for reads, listing with sizes, and the size cap.
- [STORAGE.md](../../STORAGE.md#locking), [STORAGE.md](../../STORAGE.md#s3-conditional-writes),
  [STORAGE.md](../../STORAGE.md#s3-acl-rules), [STORAGE.md](../../STORAGE.md#s3-copies), and
  [STORAGE.md](../../STORAGE.md#s3-metadata-rewrites) for the S3 lock, ACLs, copies, and metadata.
- [CONFIG.md](../../CONFIG.md#tls-trust) for which CA store each backend trusts.
- [CONFIG.md](../../CONFIG.md), [VALIDATION.md](../../VALIDATION.md#storage-urls), and
  [VALIDATION.md](../../VALIDATION.md#read-size-cap).
- [VALIDATION.md](../../VALIDATION.md#http-url-join-safety) and
  [VALIDATION.md](../../VALIDATION.md#http-redirects) for HTTP path guards and redirect rules.
- [EXCEPTIONS.md](../../EXCEPTIONS.md) for the full error list.
