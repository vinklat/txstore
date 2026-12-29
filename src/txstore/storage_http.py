"""StorageHTTP: read-only HTTP/HTTPS storage backend.

Read-only access to HTTP resources. Write/delete/metadata/copy/move
operations are inherited from `ReadOnlyStorageMixin` and raise
`StorageNotSupportedException`. Transaction methods raise `StorageNotSupportedException`
via `TransactionNotSupportedMixin`.

Redirects are refused unless a `RedirectPolicy` approves each hop: `join_url` pins only the first
request, so an unchecked 3xx would lead a fetch off the configured origin or prefix
→ [VALIDATION.md](VALIDATION.md#http-redirects). URLs are redacted with
`redact_url` wherever they reach a log line or a message → [CONFIG.md](CONFIG.md#secrets), and
a request URL, which a redirect lets the server choose, is capped by `shown_url` too.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from http.cookiejar import DefaultCookiePolicy
from typing import IO, Any, NoReturn, cast
from urllib.parse import unquote, urlsplit, urlunsplit

import requests

from txstore._capabilities import ReadOnlyStorageMixin, TransactionNotSupportedMixin
from txstore._http_redirect import RedirectPolicy, RedirectRefused, check_redirect, is_base_origin
from txstore._streams import GuardedStream
from txstore.base import (
    CHUNK_SIZE,
    REQUEST_TIMEOUT,
    Storage,
    StorageException,
    StorageHTTPStatusException,
    StorageNotFoundException,
    StorageNotSupportedException,
    StorageType,
)
from txstore.url import (
    has_query_or_fragment,
    join_url,
    parse_url,
    redact_url,
    shown_url,
    strip_userinfo,
    url_path_problem,
)

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

# Response headers `get_metadata` returns; anything else (cookies, server
# internals) stays out of the caller's metadata dict.
METADATA_HEADERS: tuple[str, ...] = (
    "Content-Type",
    "Content-Length",
    "Content-Encoding",
    "Last-Modified",
    "ETag",
    "Cache-Control",
)

# Refused redirect origins one instance remembers having warned about; past it, every refusal warns,
# so a server that names ever new origins cannot silence the warning for a later one.
_WARNED_ORIGINS_MAX = 64


class _NoRedirectSession(requests.Session):
    """A session that keeps no cookie and never resolves a redirect, not even for `Response.next`.

    With `allow_redirects=False`, `requests` still walks the first redirect to set `Response.next`,
    and reads the whole redirect body to release its connection, however large it is. A target of
    `None` ends that walk before the read. Its cookie jar refuses every cookie, so no cookie crosses
    a hop however long the session lives → [VALIDATION.md](VALIDATION.md#http-redirects).
    """

    def __init__(self) -> None:
        """Open a session whose cookie jar stores nothing."""
        super().__init__()
        self.cookies.set_policy(DefaultCookiePolicy(allowed_domains=()))

    def get_redirect_target(self, resp: requests.Response) -> None:
        """Report no redirect target: `StorageHTTP` reads `Location` itself."""
        return None


_AuthHook = Callable[[requests.PreparedRequest], requests.PreparedRequest]


def _no_auth(request: requests.PreparedRequest) -> requests.PreparedRequest:
    """Send no credentials: a non-None `auth` keeps `requests` from falling back to netrc."""
    return request


def _encode_plus(url: str) -> str:
    """Return url with each `+` of its path sent as `%2B`.

    Amazon S3 does not serve an object at a raw `+`, and `requests` leaves one as written
    → [STORAGE.md](STORAGE.md#backend-specifics).
    """
    parts = urlsplit(url)
    return urlunsplit(parts._replace(path=parts.path.replace("+", "%2B")))


class _ContentReader:
    """Readable view of a streamed response body, decoded by `iter_content`.

    `iter_content` raises urllib3's read errors as `requests.RequestException`, so the body never
    leaks a urllib3 class → [STORAGE.md](STORAGE.md#storage-abi).
    """

    def __init__(self, response: requests.Response) -> None:
        self._response = response
        self._chunks = response.iter_content(CHUNK_SIZE)
        self._buffer = bytearray()

    def read(self, size: int = -1) -> bytes:
        """Read up to `size` decoded bytes, or to the end when `size` is negative."""
        if size < 0:
            # One copy of the whole body, not a slice and then its copy.
            for chunk in self._chunks:
                self._buffer += chunk
            data = bytes(self._buffer)
            self._buffer.clear()
            return data
        while len(self._buffer) < size:
            chunk = next(self._chunks, None)
            if chunk is None:
                break
            self._buffer += chunk
        data = bytes(self._buffer[:size])
        del self._buffer[:size]
        return data

    def close(self) -> None:
        """Release the connection."""
        self._response.close()


class StorageHTTP(TransactionNotSupportedMixin, ReadOnlyStorageMixin, Storage):
    """Read-only storage backend for HTTP/HTTPS resources.

    Implements `get_stream` (and so the shared `get`), `get_metadata`, `exists` against an
    HTTP server; `list` and `list_sizes` raise `StorageNotSupportedException` (HTTP has
    no listing API). Every write, delete, metadata, copy, move, format, mkdir, and
    rmdir method is inherited from `ReadOnlyStorageMixin` and raises
    `StorageNotSupportedException`. Transaction methods raise `StorageNotSupportedException`
    via `TransactionNotSupportedMixin`.

    Attributes:
        base_url (str): The base URL for the requested documents; read-only.
        verify (bool): Whether to verify HTTPS certificates; read-only.
        redirects (RedirectPolicy | None): Redirects to follow; `None` refuses every redirect;
            read-only, since a policy holds only with `verify`.
    """

    def __init__(
        self, base_url: str, verify: bool = True, redirects: RedirectPolicy | None = None
    ) -> None:
        """Initialize the StorageHTTP instance.

        The URL's userinfo becomes Basic auth and leaves the URL, so no URL `requests` sees, and
        so no library error or chained cause, holds the credentials
        → [CONFIG.md](CONFIG.md#secrets).

        Args:
            base_url (str): The base URL for the requested documents.
            verify (bool): Whether to verify the HTTPS certificate. Default is True.
            redirects (RedirectPolicy | None): Redirects to follow; `None`, the default, refuses
                every redirect → [VALIDATION.md](VALIDATION.md#http-redirects).

        Raises:
            ValueError: If the authority of `base_url` does not parse, or it carries a query or
                fragment; the message never names it → [VALIDATION.md](VALIDATION.md#storage-urls).
                Also if `redirects` is given with `verify` false, or the base path fails
                `url_path_problem` → [VALIDATION.md](VALIDATION.md#http-url-join-safety).
            StorageException: If `base_url` names no host → [STORAGE.md](STORAGE.md#construction).
        """
        super().__init__()
        # A followed redirect is trusted on its TLS certificate alone → VALIDATION.md.
        if redirects is not None and not verify:
            raise ValueError("HTTP redirects need TLS verification: a redirect policy needs verify")
        parsed = parse_url(base_url)
        if has_query_or_fragment(base_url):
            raise ValueError("HTTP base URL carries a query or fragment: it takes neither")
        self._shown = redact_url(base_url)
        # The host, not the authority: `:80` and `u@:80` hold a port but name no host.
        if not parsed.hostname:
            raise StorageException(f"Invalid HTTP URL: {self._shown}")
        # `join_url` refuses such a base on every read; refusing it here names the cause once.
        path_problem = url_path_problem(parsed.path)
        if path_problem:
            raise ValueError(f"HTTP base URL path {path_problem}: {self._shown}")
        self._base_url = urlunsplit(parsed._replace(netloc=strip_userinfo(parsed.netloc)))
        self._auth = (
            None
            if parsed.username is None
            else (unquote(parsed.username), unquote(parsed.password or ""))
        )
        self._verify = verify
        self._redirects = redirects
        self._warned_redirects: set[str] = set()
        # Basic auth over plain http is cleartext → [CONFIG.md](CONFIG.md#secrets).
        if parsed.scheme == "http" and parsed.username is not None:
            logger.warning("Credentials in %s are sent unencrypted over plain http", self._shown)
        self._warned_cleartext_netrc = False
        logger.debug("Init HTTP storage class: %s (verify=%s)", self._shown, self.verify)

    @property
    def base_url(self) -> str:
        """The base URL for the requested documents, without userinfo."""
        return self._base_url

    @property
    def verify(self) -> bool:
        """Whether to verify HTTPS certificates."""
        return self._verify

    @property
    def redirects(self) -> RedirectPolicy | None:
        """Redirects to follow; `None` refuses every redirect."""
        return self._redirects

    def __repr__(self) -> str:
        """Return a string representation of the storage."""
        return f"{self.get_type()} {self._shown}"

    def get_type(self) -> StorageType:
        """Return the storage backend type identifier."""
        return StorageType.http

    def _request(self, method: str, path: str) -> requests.Response:
        """Send a request for *path*, following only the redirects the policy approves.

        Each hop is one streamed request with `requests`' own redirect handling off; a redirect
        response is closed unread → [VALIDATION.md](VALIDATION.md#http-redirects).

        Args:
            method: `GET` or `HEAD`.
            path: Path relative to `base_url`.

        Returns:
            The streamed response, whatever its non-redirect status; the caller closes it.

        Raises:
            StorageException: If the join is rejected, a request fails, or a redirect is refused.
        """
        try:
            url = _encode_plus(join_url(self.base_url, path))
        except ValueError as exc:
            raise StorageException(str(exc)) from exc
        hops = 0
        while True:
            response = self._send(method, url)
            # Every 3xx, not just `is_redirect`: a 300 or 304, or one without `Location`, too.
            if not 300 <= response.status_code < 400:
                return response
            response.close()
            url = self._next_hop(method, url, response, hops)
            hops += 1

    def _send(self, method: str, url: str) -> requests.Response:
        """Send one streamed request for *url*, never following a redirect.

        Raises:
            StorageException: If the request fails.
        """
        shown = shown_url(url)
        auth = self._auth_for(url, shown)
        logger.debug("%s %s...", method, shown)
        try:
            # Streamed, so a redirect body is never downloaded.
            with _NoRedirectSession() as session:
                return session.request(
                    method,
                    url,
                    auth=auth,
                    stream=True,
                    verify=self.verify,
                    timeout=REQUEST_TIMEOUT,
                    allow_redirects=False,
                )
        # `RequestException` subclasses `OSError`, so it is caught first.
        except requests.RequestException as exc:
            failure = exc
        except OSError as exc:
            # The one bare `OSError` requests raises here: a CA bundle path that does not resolve,
            # named in its text → [STORAGE.md](STORAGE.md#construction).
            raise StorageException(
                f"HTTP {method} {shown} failed: unusable CA bundle: {exc}"
            ) from exc
        # The library's text may quote the URL; `url` holds no credentials, but its query or a
        # malformed form still never reaches the message. A query, which a redirect target may
        # carry as a bearer signature, reaches neither the cause nor the context either: raised
        # after the handler → [EXCEPTIONS.md](EXCEPTIONS.md#rules).
        message = f"HTTP {method} {shown} failed: {type(failure).__name__}"
        raise StorageException(message) from (None if urlsplit(url).query else failure)

    def _auth_for(self, url: str, shown: str) -> tuple[str, str] | _AuthHook | None:
        """Return the credentials for *url*: none off the base origin and its https upgrade.

        A netrc entry for the host wins over URL userinfo → [CONFIG.md](CONFIG.md#secrets). The
        first netrc entry sent over plain http also logs a warning, naming *shown*.
        """
        if not is_base_origin(self.base_url, url):
            # Not `None`: `requests` would fill a `None` auth from netrc.
            return _no_auth
        netrc_auth = requests.utils.get_netrc_auth(url)
        plain_http = urlsplit(url).scheme.lower() == "http"
        if netrc_auth and plain_http and not self._warned_cleartext_netrc:
            self._warned_cleartext_netrc = True
            logger.warning("netrc credentials for %s are sent unencrypted over plain http", shown)
        return netrc_auth or self._auth

    def _next_hop(self, method: str, url: str, response: requests.Response, hops: int) -> str:
        """Return the URL a redirect *response* to *url* leads to, if the policy approves it.

        Raises:
            StorageException: If the redirect is refused → `_refuse`.
        """
        status = response.status_code
        # The raw urllib3 headers: `response.headers` joins a repeated `Location` with `, `.
        locations: list[str] = response.raw.headers.getlist("Location")
        try:
            target = check_redirect(self.redirects, self.base_url, url, status, locations, hops)
        except RedirectRefused as refused:
            self._refuse(method, url, status, refused)
        logger.debug("Redirect %d to %s followed", status, shown_url(target))
        return target

    def _refuse(self, method: str, url: str, status: int, refused: RedirectRefused) -> NoReturn:
        """Raise for a refused redirect, warning once per target origin.

        Raises:
            StorageException: Always; the message names the redacted target and the reason.
        """
        message = (
            f"HTTP {method} {shown_url(url)}: redirect {status} to {refused.target} refused: "
            f"{refused.reason}"
        )
        if refused.origin not in self._warned_redirects:
            if len(self._warned_redirects) < _WARNED_ORIGINS_MAX:
                self._warned_redirects.add(refused.origin)
            logger.warning("%s", message)
        raise StorageException(message) from None

    @staticmethod
    def _raise_for_status(method: str, response: requests.Response) -> None:
        """Raise for a non-2xx *response*: 404 as not found, anything else as a failure.

        Raises:
            StorageNotFoundException: On HTTP 404.
            StorageHTTPStatusException: On any other error status, which it carries.
        """
        # Not `response.ok`: it takes a 1xx or a 600 and above for success.
        if 200 <= response.status_code < 300:
            return
        response.close()
        shown = shown_url(response.url)
        if response.status_code == 404:
            raise StorageNotFoundException(f"HTTP object not found: {shown}")
        raise StorageHTTPStatusException(
            f"HTTP {method} {shown}: status {response.status_code}", status=response.status_code
        )

    def list(self) -> list[str]:
        """List documents from HTTP server (not supported)."""
        raise StorageNotSupportedException("HTTP servers do not provide a directory listing API.")

    def list_sizes(self) -> dict[str, int]:
        """List document sizes from HTTP server (not supported)."""
        raise StorageNotSupportedException("HTTP servers do not provide a directory listing API.")

    def get_metadata(self, path: str) -> dict[str, Any]:
        """Get document metadata from HEAD headers at the specified path.

        Returns:
            ``http_status_code`` plus the `METADATA_HEADERS` the server sent.

        Raises:
            StorageNotFoundException: If the object is missing (HTTP 404).
            StorageHTTPStatusException: If the server answers another error status, so a 403, 405,
                or 429 never reads as absent → [STORAGE.md](STORAGE.md#backend-specifics).
            StorageException: If the request fails or a redirect is refused.
        """
        # Streamed like every hop, so it holds its connection until it is closed.
        with self._request("HEAD", path) as response:
            self._raise_for_status("HEAD", response)
            ret: dict[str, Any] = {"http_status_code": response.status_code}
            for name in METADATA_HEADERS:
                value = response.headers.get(name)
                if value is not None:
                    ret[name] = value
        return ret

    def exists(self, path: str) -> bool:
        """Check if a document exists at the specified path."""
        try:
            self.get_metadata(path)
        except StorageNotFoundException:
            return False
        return True

    def get_stream(self, path: str) -> IO[bytes]:
        """Get file stream of HTTP content.

        Args:
            path: The path to stream the content from.

        A content encoding such as gzip is decoded, and a read failure → `StorageException`
        → [STORAGE.md](STORAGE.md#storage-abi).

        Raises:
            StorageNotFoundException: If the object is missing (HTTP 404).
            StorageHTTPStatusException: If the server answers any other error status.
            StorageException: If the request fails or a redirect is refused.

        Returns:
            IO[bytes]: A readable stream of the content at *path*; it does not seek.
        """
        try:
            response = self._request("GET", path)
            self._raise_for_status("GET", response)
        except StorageException:
            self.metrics.read_errors_inc()
            raise

        self.metrics.read_objects_inc()
        guarded = GuardedStream(
            cast(IO[bytes], _ContentReader(response)),
            errors=(requests.RequestException,),
            path=shown_url(response.url),
            metrics=self.metrics,
        )
        return cast(IO[bytes], guarded)
