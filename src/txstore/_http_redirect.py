"""Redirect policy of the HTTP backend → [VALIDATION.md](VALIDATION.md#http-redirects).

`RedirectPolicy` names the URL prefixes a redirect may lead to besides the base URL, and
`check_redirect` decides whether one hop may be followed. Nothing here touches the network:
`StorageHTTP` sends each hop itself, with `requests` never following a redirect on its own.

Every target is validated as the string `requests` will send, not only as urllib reads it: the two
parsers disagree on a backslash before `@` and on a percent-encoded host, so the target must parse
the same in both, and only plain hosts, without userinfo, are followed.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final, NamedTuple
from urllib.parse import SplitResult, urljoin, urlsplit, urlunsplit

import requests

from txstore.url import (
    decode_path,
    has_query_or_fragment,
    has_unsafe_encoding,
    parse_url,
    redact_url,
    shown_url,
    strip_userinfo,
    url_path_prefix,
    url_path_under,
)

# Hops one read may follow; the next redirect is refused.
MAX_REDIRECTS: Final = 5
# Redirect statuses a policy may follow; any other 3xx is refused.
FOLLOWED_STATUSES: Final = frozenset({301, 302, 303, 307, 308})
_UNPARSEABLE: Final = "<unparseable URL>"
# What a refusal shows for a target no single `Location` resolves to; its reason names the first
# rule the hop breaks, which can come before `Location`.
_UNRESOLVED: Final = "<unresolved>"

_DEFAULT_PORTS: Final = {"http": 80, "https": 443}
# A DNS name or a bracketed IPv6 literal, lowercased; `%` is excluded, since `requests` decodes a
# percent-encoded host that urllib keeps as written.
_HOST = re.compile(r"[a-z0-9.-]+|\[[0-9a-f:.]+\]", re.ASCII)
# A URL scheme at the start of a `Location` value.
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:", re.ASCII)
# Whitespace, C0 controls, DEL, and backslash: none appears in a `Location` that is followed. It is
# `url`'s C0-and-DEL set plus space and backslash, a rule of its own; non-ASCII is refused first.
_UNSAFE_CHARS = re.compile(r"[\x00-\x20\x7f\\]")
# A `%` that starts no `%XX` escape: `requests` re-quotes it to `%25`, so the path sent is not the
# one written.
_STRAY_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")
# A last host label resolvers read as a number: `127.1`, `2130706433`, `0x7f.1`.
_NUMERIC_LABEL = re.compile(r"[0-9]+|0x[0-9a-f]*", re.ASCII | re.IGNORECASE)

_Origin = tuple[str, str, int | None]


class RedirectRefused(Exception):
    """A hop `check_redirect` refuses; `StorageHTTP` raises it as `StorageException`.

    Attributes:
        reason: Why the hop is refused; it never names the target.
        target: The target as a message shows it: `shown_url`, or `<unresolved>`.
        origin: Scheme, host, and default-filled port of the target, or `<unresolved>`.
    """

    def __init__(self, reason: str, target: str, origin: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.target = target
        self.origin = origin


class _Refusal(Exception):
    """A reason to refuse a hop, raised inside this module and never past `check_redirect`.

    It may chain a library error that quotes the target; `check_redirect` keeps only its text.
    """


class _Prefix(NamedTuple):
    """An https origin and the decoded path prefix under it."""

    host: str
    port: int
    path: str

    def covers(self, target: _Target) -> bool:
        """Return True when `target` is on this origin and its path stays under the prefix."""
        return (target.host, target.port) == (self.host, self.port) and url_path_under(
            target.path, self.path
        )


class _Target(NamedTuple):
    """A redirect target as `requests` sends it, after urllib agreed on its origin.

    Attributes:
        url: The URL `requests` prepares, without fragment.
        host: Lowercased host, bracketed for IPv6.
        port: Port, the https default filled in.
        path: Path as sent, dot segments resolved and escapes normalized by `requests`.
        query: Query as sent.
    """

    url: str
    host: str
    port: int
    path: str
    query: str


@dataclass(frozen=True)
class RedirectPolicy:
    """Which HTTP redirects `StorageHTTP` follows → [VALIDATION.md](VALIDATION.md#http-redirects).

    A policy always allows the upgrade of a plain `http` URL to the same URL over `https`, and an
    `https` target under the base URL. `allow` adds further targets.

    Attributes:
        allow: `https://host[:port][/path]` prefixes a redirect may also lead to; a target matches
            an entry on the same host and port, with its path on a segment boundary under the
            entry's path. Any sequence of strings is kept as a tuple.
    """

    allow: Sequence[str] = ()
    _prefixes: tuple[_Prefix, ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        """Validate every allow-list entry → [VALIDATION.md](VALIDATION.md#http-redirects).

        Raises:
            ValueError: If `allow` is a string or not a sequence, or an entry is not an `https`
                URL naming a DNS host, or carries userinfo, a query, a fragment, a dot segment,
                or `;params`; the message names the entry redacted.
        """
        if isinstance(self.allow, str | bytes) or not isinstance(self.allow, Sequence):
            kind = type(self.allow).__name__
            raise ValueError(f"redirect allow-list must be a sequence of URL prefixes, not {kind}")
        # Frozen: the dataclass idiom for fields set after `__init__`.
        object.__setattr__(self, "allow", tuple(self.allow))
        object.__setattr__(self, "_prefixes", tuple(_parse_entry(entry) for entry in self.allow))

    def _allows(self, target: _Target) -> bool:
        """Return True when an allow-list entry covers `target`."""
        return any(prefix.covers(target) for prefix in self._prefixes)


def _host_of(netloc: str) -> str:
    """Return the lowercased host of an authority: bracketed for IPv6, without port or userinfo."""
    netloc = strip_userinfo(netloc)
    if netloc.startswith("["):
        return netloc[: netloc.find("]") + 1].lower()
    return netloc.partition(":")[0].lower()


def _is_ip_literal(host: str) -> bool:
    """Return True when a resolver reads `host` as an address rather than a name to look up.

    Covers dotted IPv4, the decimal, hex, octal, and short forms (`2130706433`, `0x7f.1`, `127.1`)
    a resolver also accepts, and bracketed IPv6. No public DNS name ends in a numeric label.
    """
    if host.startswith("["):
        return True
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return bool(_NUMERIC_LABEL.fullmatch(host.rstrip(".").rpartition(".")[2]))
    return True


def _origin(parts: SplitResult) -> _Origin:
    """Return `(scheme, host, port)` of a split URL, its default port filled in.

    Port 0 counts as the default port, as `requests` drops it from the URL it sends.
    """
    scheme = parts.scheme.lower()
    return scheme, _host_of(parts.netloc), parts.port or _DEFAULT_PORTS.get(scheme)


def _https_form(origin: _Origin) -> tuple[str, int] | None:
    """Return the `(host, port)` an origin reaches over `https`, or None when it has no such form.

    An `https` origin is its own form; a plain `http` origin on its default port has the upgrade to
    the `https` default port; any other origin has none.
    """
    scheme, host, port = origin
    if scheme == "https" and port is not None:
        return host, port
    if scheme == "http" and port == _DEFAULT_PORTS["http"]:
        return host, _DEFAULT_PORTS["https"]
    return None


def _base_https(base_url: str) -> _Prefix | None:
    """Return the https origin and path prefix of the base URL, or None when it has none."""
    parts = urlsplit(base_url.rstrip("/") + "/")
    https = _https_form(_origin(parts))
    return None if https is None else _Prefix(*https, url_path_prefix(parts.path))


def is_base_origin(base_url: str, url: str) -> bool:
    """Return True when `url` is on the base URL's origin or on its `https` upgrade.

    Credentials go to these origins only → [CONFIG.md](CONFIG.md#secrets).
    """
    target = _origin(urlsplit(url))
    if target == _origin(urlsplit(base_url)):
        return True
    https = _base_https(base_url)
    return https is not None and target == ("https", https.host, https.port)


def _parse_entry(entry: object) -> _Prefix:
    """Return the prefix an allow-list entry names.

    Raises:
        ValueError: If the entry is not a valid `https` URL prefix; the message names it redacted.
    """
    if not isinstance(entry, str):
        raise ValueError(f"redirect allow-list entry is not a string: {type(entry).__name__}")
    reason = _entry_problem(entry)
    if reason:
        shown = redact_url(entry) if entry.isascii() else _UNPARSEABLE
        raise ValueError(f"Invalid redirect allow-list entry {shown!r}: {reason}")
    parts = urlsplit(entry)
    port = parts.port or _DEFAULT_PORTS["https"]
    return _Prefix(_host_of(parts.netloc), port, _entry_path(parts.path))


def _entry_path(path: str) -> str:
    """Return the decoded path prefix an entry path names, ending in `/`."""
    return decode_path(path).rstrip("/") + "/"


def _entry_problem(entry: str) -> str:
    """Return why an allow-list entry is refused, or `""` when it is valid.

    The scheme, userinfo, and host rules mirror `_resolve`, with messages worded for an entry; an
    entry also takes no query, no IP host, and no dot segment. Last, the entry goes through
    `_resolve` itself and must lie under its own prefix, so an entry no target could match, one
    `requests` parses or encodes differently or one whose path normalizes to another (an encoded
    backslash, an empty segment), is refused here rather than at every hop.
    """
    if not entry.isascii() or _UNSAFE_CHARS.search(entry):
        return "it is not ASCII, or holds whitespace, a control character, or a backslash"
    if has_query_or_fragment(entry):
        return "it carries a query or fragment"
    try:
        parse_url(entry)
    except ValueError:
        return "it does not parse"
    parts = urlsplit(entry)
    if parts.scheme.lower() != "https":
        return "it is not an https URL"
    if "@" in parts.netloc:
        return "it carries userinfo"
    host = _host_of(parts.netloc)
    if not _HOST.fullmatch(host):
        return "it names no plain DNS host (wildcards are not supported)"
    if _is_ip_literal(host):
        return "it names an IP address; name a DNS host"
    if has_unsafe_encoding(parts.path):
        return "its path is doubly encoded or holds a control character"
    if _has_dot_segment(parts.path) or ";" in decode_path(parts.path):
        return "its path holds a dot segment or ;params"
    try:
        sent = _resolve(entry)
    except _Refusal:
        return "requests does not send it as written, so no target can match it"
    if not url_path_under(sent.path, _entry_path(parts.path)):
        return (
            "its path normalizes to another path (an encoded backslash or an empty segment), "
            "so no target can match it"
        )
    return ""


def check_redirect(
    policy: RedirectPolicy | None,
    base_url: str,
    current_url: str,
    status: int,
    locations: Sequence[str],
    hops: int,
) -> str:
    """Return the URL of the next hop, or refuse it → [VALIDATION.md](VALIDATION.md#http-redirects).

    Args:
        policy: The redirect policy of the storage; `None` refuses every hop.
        base_url: Base URL of the storage, without userinfo.
        current_url: URL the redirect answered.
        status: Redirect status code.
        locations: Every `Location` header value of the response.
        hops: Redirects already followed for this read.

    Returns:
        The next URL to request, as `requests` prepares it: `https`, no userinfo or fragment.

    Raises:
        RedirectRefused: With the reason, and the target as a message shows it.
    """
    try:
        return _decide(policy, base_url, current_url, status, locations, hops)
    except _Refusal as exc:
        reason = str(exc)
    # Raised after the handler, so no refusal chains a library error that quotes the target.
    raise RedirectRefused(reason, *_shown(current_url, locations))


def _decide(
    policy: RedirectPolicy | None,
    base_url: str,
    current_url: str,
    status: int,
    locations: Sequence[str],
    hops: int,
) -> str:
    """Return the next URL, or raise `_Refusal` with the first rule the hop breaks."""
    if policy is None:
        raise _Refusal("redirects are not followed")
    if hops >= MAX_REDIRECTS:
        raise _Refusal(f"more than {MAX_REDIRECTS} redirects")
    if status not in FOLLOWED_STATUSES:
        raise _Refusal(f"status {status} is not a followed redirect")
    target = _resolve(_join(current_url, locations))
    # First hop only: every target `_resolve` returns is https.
    if urlsplit(current_url).scheme.lower() == "http":
        if not _is_upgrade(current_url, target):
            raise _Refusal("plain http redirects only to the same URL over https")
        return target.url
    base = _base_https(base_url)
    if base is not None and base.covers(target):
        return target.url
    # Allow-list entries name no IP host, so `_allows` refuses it too; this names the reason.
    if _is_ip_literal(target.host):
        raise _Refusal("target host is an IP address outside the base URL")
    if policy._allows(target):
        return target.url
    raise _Refusal("target is outside the base URL and every allowed prefix")


def _join(current_url: str, locations: Sequence[str]) -> str:
    """Return the single `Location` resolved against the URL it answered, fragment dropped.

    The URL answered is `current_url` as `requests` sent it, which turns `%2e` into `.`.

    Raises:
        _Refusal: If there is no single `Location`, or it breaks a form rule or does not parse.
    """
    if not locations:
        raise _Refusal("no Location header")
    if len(locations) > 1:
        raise _Refusal("several Location headers")
    location = locations[0]
    if not location or not location.isascii() or _UNSAFE_CHARS.search(location):
        raise _Refusal(
            "Location is empty, not ASCII, or holds whitespace, a control character, or a backslash"
        )
    scheme = _SCHEME.match(location)
    # `https:host/x` is a path relative to the current URL to urllib, and a host to others.
    if scheme and not location[scheme.end() :].startswith("//"):
        raise _Refusal("Location names a scheme without '//'")
    try:
        joined = urljoin(_prepared(current_url).geturl(), location).partition("#")[0]
        parse_url(joined)
    except ValueError as exc:
        raise _Refusal("target does not parse") from exc
    return joined


def _shown(current_url: str, locations: Sequence[str]) -> tuple[str, str]:
    """Return the target a refusal shows and the origin its warning is keyed on.

    Both come from `_join`, the one parse the decision reads, so a refusal never shows or keys a
    target other than the one refused; both are `<unresolved>` when no single `Location` resolves.
    """
    try:
        joined = _join(current_url, locations)
    except _Refusal:
        return _UNRESOLVED, _UNRESOLVED
    scheme, host, port = _origin(urlsplit(joined))
    return shown_url(joined), f"{scheme}://{host}:{port}"


def _is_upgrade(current_url: str, target: _Target) -> bool:
    """Return True when `target` is `current_url` over `https`, both as `requests` sends them."""
    wire = _prepared(current_url)
    return (
        _https_form(_origin(urlsplit(current_url))) == (target.host, target.port)
        and decode_path(target.path) == decode_path(wire.path or "/")
        and target.query == wire.query
    )


def _resolve(url: str) -> _Target:
    """Validate a resolved target and return it as `requests` will send it.

    Raises:
        _Refusal: With the reason the target is refused.
    """
    parts = urlsplit(url)
    if parts.scheme.lower() != "https":
        raise _Refusal("target is not https")
    if "@" in parts.netloc:
        raise _Refusal("target carries userinfo")
    host = _host_of(parts.netloc)
    if not _HOST.fullmatch(host):
        raise _Refusal("target host is not a plain DNS name or IP literal")
    if _STRAY_PERCENT.search(parts.path):
        raise _Refusal("target path holds a % that starts no escape")
    port = parts.port or _DEFAULT_PORTS["https"]
    netloc = host if port == _DEFAULT_PORTS["https"] else f"{host}:{port}"
    wire = _prepared(urlunsplit(("https", netloc, parts.path or "/", parts.query, "")))
    if _origin(wire) != ("https", host, port):
        raise _Refusal("urllib and requests disagree on the target origin")
    # The wire path is the one checked: `requests` re-quotes a stray `%` that urllib keeps.
    path = wire.path or "/"
    if has_unsafe_encoding(path):
        raise _Refusal("target path is doubly encoded or holds a control character")
    # `requests` turns `%2e` into `.` and removes dot segments only when it prepares the URL again,
    # as the session does to send it; refusing them keeps the URL checked the one sent.
    if _has_dot_segment(path):
        raise _Refusal("target path holds a dot segment")
    return _Target(wire.geturl(), host, port, path, wire.query)


def _has_dot_segment(path: str) -> bool:
    """Return True when a segment of the URL path, percent-decoded once, is `.` or `..`."""
    return any(segment in (".", "..") for segment in decode_path(path).split("/"))


def _prepared(url: str) -> SplitResult:
    """Return `url` split as `requests` prepares it for the wire.

    Raises:
        _Refusal: If `requests` refuses the URL.
    """
    try:
        prepared = requests.Request("GET", url).prepare().url
    except (requests.RequestException, ValueError) as exc:
        raise _Refusal("target does not parse") from exc
    return urlsplit(prepared or "")
