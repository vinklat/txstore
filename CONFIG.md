# Configuration contract

Owns: `make_storage` and `HistoryRetention.from_env` settings, their `TXSTORE_*` environment
variables, resolution order, defaults, secrets, and the TLS trust settings the HTTP and S3 libraries
read. Routing → [AGENTS.md](AGENTS.md#canonical-sources).

txstore's own configuration is keyword arguments and `TXSTORE_*` variables only; an application that
exposes its own flags maps them to the keyword arguments below. The HTTP and S3 clients also honour
their libraries' standard environment → [Secrets](#secrets), [TLS trust](#tls-trust).

## Resolution

| Rule | Behavior |
| -- | -- |
| Order | Explicit keyword argument, then the `TXSTORE_*` variable, then the default. A `None` argument counts as not given. |
| Lazy read | A variable is read only when its argument is `None`, so an invalid value fails only a call that falls back to it. |
| Readers | Only `make_storage` and `HistoryRetention.from_env` read `TXSTORE_*` variables; backend constructors and `HistoryRetention(...)` take explicit values for them. Library environment → [Secrets](#secrets), [TLS trust](#tls-trust). |
| Timing | Variables are read on each call, never at import. |
| Values | Grammar and failures → [VALIDATION.md](VALIDATION.md#environment-values). |

## Storage construction

```python
make_storage(url, *, create_path=False, verify_ssl=None, s3_access=None, s3_secret=None,
             s3_default_acl=None, s3_bucket_acl=None)
```

→ [STORAGE.md](STORAGE.md#construction).

| Argument | Variable | Default | Notes |
| -- | -- | -- | -- |
| `create_path` | none | `False` | Create the S3 bucket or FS root when missing. |
| `verify_ssl` | `TXSTORE_VERIFY_SSL` | `True` | TLS verification for HTTP and S3; resolving to `False` logs a warning. |
| `s3_access` | `TXSTORE_S3_ACCESS` | none | Secret; required for `s3://`. |
| `s3_secret` | `TXSTORE_S3_SECRET` | none | Secret; required for `s3://`. |
| `s3_default_acl` | `TXSTORE_S3_DEFAULT_ACL` | `none` (`NO_ACL`) | Object ACL for writes that pass none → [STORAGE.md](STORAGE.md#s3-acl-rules); values → [VALIDATION.md](VALIDATION.md#s3-canned-acls). |
| `s3_bucket_acl` | `TXSTORE_S3_BUCKET_ACL` | `None` | Bucket ACL at creation → [STORAGE.md](STORAGE.md#construction). |

## History retention

`HistoryRetention.from_env(*, keep=None, max_age_days=None)` → [STORAGE.md](STORAGE.md#retention);
values → [VALIDATION.md](VALIDATION.md#history-retention).

| Argument | Variable | Default | Notes |
| -- | -- | -- | -- |
| `keep` | `TXSTORE_HISTORY_KEEP` | `20` (`HISTORY_KEEP_DEFAULT`) | Floor of protected ids → [STORAGE.md](STORAGE.md#retention). |
| `max_age_days` | `TXSTORE_HISTORY_MAX_AGE_DAYS` | `90` (`HISTORY_MAX_AGE_DAYS_DEFAULT`) | Expiry age → [STORAGE.md](STORAGE.md#retention). |

## Environment variables

| Variable | Read by | Type |
| -- | -- | -- |
| `TXSTORE_VERIFY_SSL` | `make_storage` | Boolean |
| `TXSTORE_S3_ACCESS` | `make_storage` | String, secret |
| `TXSTORE_S3_SECRET` | `make_storage` | String, secret |
| `TXSTORE_S3_DEFAULT_ACL` | `make_storage` | Object canned ACL or `none` |
| `TXSTORE_S3_BUCKET_ACL` | `make_storage` | Bucket canned ACL |
| `TXSTORE_HISTORY_KEEP` | `HistoryRetention.from_env` | Integer |
| `TXSTORE_HISTORY_MAX_AGE_DAYS` | `HistoryRetention.from_env` | Integer |

## Secrets

- `TXSTORE_S3_ACCESS` and `TXSTORE_S3_SECRET`, and the matching arguments, are secrets: never
  logged, never part of `repr`, never written to storage.
- Credentials in a URL's userinfo (`user:password@host`) and its query string are replaced by `***`
  in logs, `repr`, and exception messages; which URLs are accepted →
  [VALIDATION.md](VALIDATION.md#storage-urls).
- `redact_url` is the caller-side helper for the same redaction: it masks userinfo and the query,
  keeps the path, `;params`, and fragment as written, and returns `<unparseable URL>` for a URL that
  breaks the authority, control character, or authority marker rule →
  [VALIDATION.md](VALIDATION.md#storage-urls).
- Percent-encode non-ASCII characters and `/`, `?`, `#`, and `@` in URL credentials; how an
  unencoded one parses → [VALIDATION.md](VALIDATION.md#storage-urls). A URL whose authority does not
  parse appears as `<unparseable URL>`; a password that parses as a host, port, and path is kept out
  of logs only by the encoding.
- Object keys are names, not secrets: backends name them in logs and exception messages, `;params`
  included; HTTP join refusals that name only the base →
  [VALIDATION.md](VALIDATION.md#http-url-join-safety). Carry credentials in URL userinfo, netrc, or
  the S3 settings, never in a key.
- Prefer the variables, or a caller's secret store, to literals in code.
- The HTTP backend sends URL userinfo as Basic auth on URLs stripped of it, so no `requests` error
  or chained cause quotes the credentials.
- The HTTP backend sends `~/.netrc` (or `$NETRC`) credentials for the URL's host, overriding URL
  userinfo, and routes through `HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY`.
- The S3 backend reads botocore's standard environment, `HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY`
  included; CA settings → [TLS trust](#tls-trust).
- Over plain `http://`, URL userinfo and netrc credentials travel as cleartext Basic auth; the HTTP
  backend warns at construction when such a URL carries userinfo, and once per instance when it
  sends netrc credentials. Use `https://` for an authenticated server.

## TLS trust

| Setting | Rule |
| -- | -- |
| Lookup | Each backend keeps its library's CA store lookup. |
| Verification | No CA variable turns verification off. |
| `SSL_CERT_FILE` | Neither backend reads it. |
| HTTP lookup | With `verify_ssl` true: `REQUESTS_CA_BUNDLE`, then `CURL_CA_BUNDLE`, else certifi → [requests](https://requests.readthedocs.io/en/latest/user/advanced/#ssl-cert-verification). |
| HTTP timing | `requests` reads the CA variables again on every request; a change takes effect at the next request. |
| HTTP empty value | An empty variable is skipped; a whitespace-only one is read as a path → [STORAGE.md](STORAGE.md#construction). |
| S3 lookup | With `verify_ssl` true: `AWS_CA_BUNDLE`, then the profile's `ca_bundle`, then `REQUESTS_CA_BUNDLE`, else certifi → [boto3](https://boto3.amazonaws.com/v1/documentation/api/latest/guide/configuration.html). |
| S3 profile | The AWS config profile that `AWS_DEFAULT_PROFILE` (else `AWS_PROFILE`) and `AWS_CONFIG_FILE` select, even with static keys. |
| S3 empty value | The first setting found wins, even when empty; a lower-priority one is then never read; its refusal → [STORAGE.md](STORAGE.md#construction). |
| S3 `verify_ssl` false | botocore reads none of the CA settings above. |
| S3 session | Each S3 construction opens a boto3 session of its own and reads the AWS config file and the variables above again. |
| S3 default session | An S3 construction neither reads nor changes boto3's process-wide default session. |

## Maintenance

A new setting adds its keyword argument, its `_env` read with a `TXSTORE_` literal, and its row here
in the same change; `scripts/check_docs.py` fails when a read variable has no
[Environment variables](#environment-variables) row or a row names no read variable.
