"""`txstore._http_redirect`: redirect policy and per-hop check → VALIDATION.md#http-redirects.

Pure: no request is sent. End-to-end chains, credentials, and logging → `test_storage_http.py`.
"""

from __future__ import annotations

import itertools
from typing import Any
from urllib.parse import urlsplit

import pytest
import requests
from helpers.http import CDN_POLICY, HOSTILE_LOCATIONS

from txstore import RedirectPolicy
from txstore._http_redirect import (
    FOLLOWED_STATUSES,
    MAX_REDIRECTS,
    RedirectRefused,
    check_redirect,
    is_base_origin,
)

_BASE = "https://repo.example/debian"
_CURRENT = "https://repo.example/debian/pool/a.deb"


def _check(
    location: str,
    *,
    policy: RedirectPolicy | None = CDN_POLICY,
    base: str = _BASE,
    current: str = _CURRENT,
    status: int = 302,
    hops: int = 0,
) -> str:
    return check_redirect(policy, base, current, status, [location], hops)


def _refusal(location: str, **kwargs: Any) -> RedirectRefused:
    with pytest.raises(RedirectRefused) as excinfo:
        _check(location, **kwargs)
    return excinfo.value


# --------------------------------------------------------------------------- #
# Policy construction
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "allow",
    [
        pytest.param((), id="empty"),
        pytest.param(("https://cdn.example",), id="host"),
        pytest.param(("https://cdn.example/",), id="host-slash"),
        pytest.param(("https://CDN.Example:8443/debian/",), id="case-port-path"),
        pytest.param(("https://cdn.example/deb%20ian",), id="encoded-path"),
        pytest.param(("https://a.example/x", "https://b.example/y"), id="two-entries"),
    ],
)
def test_policy_accepts_https_host_prefixes(allow: tuple[str, ...]) -> None:
    assert RedirectPolicy(allow=allow).allow == allow


def test_policy_takes_a_list_as_a_tuple() -> None:
    policy = RedirectPolicy(allow=["https://cdn.example/"])
    assert policy.allow == ("https://cdn.example/",)
    assert policy == RedirectPolicy(allow=("https://cdn.example/",))
    assert hash(policy) == hash(RedirectPolicy(allow=("https://cdn.example/",)))


@pytest.mark.parametrize(
    "allow",
    [
        pytest.param("https://cdn.example/", id="str"),
        pytest.param(b"https://cdn.example/", id="bytes"),
        pytest.param(None, id="none"),
        pytest.param({"https://cdn.example/"}, id="set"),
        pytest.param((entry for entry in ["https://cdn.example/"]), id="generator"),
    ],
)
def test_policy_refuses_an_allow_list_that_is_not_a_sequence(allow: object) -> None:
    kind = type(allow).__name__
    with pytest.raises(ValueError, match=f"sequence of URL prefixes, not {kind}$"):
        RedirectPolicy(allow=allow)  # type: ignore[arg-type]


def test_policy_refuses_an_entry_that_is_not_a_string() -> None:
    with pytest.raises(ValueError, match="not a string: int"):
        RedirectPolicy(allow=(443,))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("entry", "reason"),
    [
        pytest.param("http://cdn.example/", "not an https URL", id="plain-http"),
        pytest.param("cdn.example/debian", "not an https URL", id="no-scheme"),
        pytest.param("https://cdn.example/?x=1", "query or fragment", id="query"),
        pytest.param("https://cdn.example/#x", "query or fragment", id="fragment"),
        pytest.param("https://u:pw@cdn.example/", "userinfo", id="userinfo"),
        pytest.param("https://*.cdn.example/", "wildcards", id="wildcard"),
        pytest.param("https://cdn%2eexample/", "no plain DNS host", id="encoded-host"),
        pytest.param("https:///debian", "no plain DNS host", id="no-host"),
        pytest.param("https://cdn.example:99999/", "does not parse", id="bad-port"),
        pytest.param("https://10.0.0.1/", "IP address", id="ipv4"),
        pytest.param("https://2130706433/", "IP address", id="decimal"),
        pytest.param("https://0x7f.1/", "IP address", id="hex"),
        pytest.param("https://0x7f000001/", "IP address", id="hex-last-label"),
        pytest.param("https://cdn.example.0x1/", "IP address", id="hex-label-after-dns"),
        pytest.param("https://0177.1/", "IP address", id="octal"),
        pytest.param("https://127.1/", "IP address", id="short"),
        pytest.param("https://[::1]/", "IP address", id="ipv6"),
        pytest.param("https://[::ffff:127.0.0.1]/", "IP address", id="ipv4-mapped"),
        pytest.param("https://cdn.example/a/../b", "dot segment", id="dot-dot"),
        pytest.param("https://cdn.example/a/%2e%2e/b", "dot segment", id="encoded-dot-dot"),
        pytest.param("https://cdn.example/a/./b", "dot segment", id="dot"),
        pytest.param("https://cdn.example/a;x/b", ";params", id="params"),
        pytest.param("https://cdn.example/a;x", ";params", id="params-last-segment"),
        pytest.param("https://cdn.example/%252e%252e/", "doubly encoded", id="double-encoded"),
        pytest.param("https://cdn.example/a%00/", "control character", id="encoded-nul"),
        pytest.param("https://.cdn.example/", "requests does not send it", id="empty-label"),
        pytest.param("https://cdn.example/a%zz/", "starts no escape", id="stray-percent"),
        pytest.param("https://cdn.example/a%5cb", "holds a backslash", id="encoded-backslash"),
        pytest.param("https://cdn.example/a%5Cb", "holds a backslash", id="encoded-backslash-uc"),
        pytest.param("https://cdn.example/a//b", "empty segment", id="empty-segment"),
        pytest.param("https://cdn.example/a%2F%2Fb", "empty segment", id="encoded-empty-segment"),
        pytest.param("https://cdn.example\\@evil.example/", "backslash", id="backslash"),
        pytest.param("https://cdn.example /", "whitespace", id="space"),
        pytest.param("https://cdn.ex\tample/", "whitespace", id="tab"),
        pytest.param("https://cdn.example/a\x00b", "control character", id="nul"),
        pytest.param("https://cdn.example/a\x7fb", "control character", id="del"),
        pytest.param("https://cdń.example/", "not ASCII", id="non-ascii"),
        pytest.param("", "not an https URL", id="empty"),
    ],
)
def test_policy_refuses_an_invalid_entry(entry: str, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        RedirectPolicy(allow=(entry,))


def test_policy_entry_refusal_redacts_the_entry() -> None:
    with pytest.raises(ValueError, match="userinfo") as excinfo:
        RedirectPolicy(allow=("https://user:s3cr3t@cdn.example/",))
    assert "s3cr3t" not in str(excinfo.value)
    assert "***@cdn.example" in str(excinfo.value)


def test_policy_entry_refusal_never_echoes_a_non_ascii_entry() -> None:
    with pytest.raises(ValueError, match="<unparseable URL>"):
        RedirectPolicy(allow=("https://cdń.example/",))


# The entry and hop checks agree on these; IP hosts differ on purpose (IP literal, IP base URL).
_SENDABLE_ENTRIES = [
    pytest.param("https://cdn.example/debian", id="plain"),
    pytest.param("https://CDN.Example:8443/debian/", id="case-and-port"),
    pytest.param("https://cdn.example:0/", id="port-0"),
    pytest.param("https://cdn.example./", id="trailing-dot"),
    pytest.param("https://cdn.example/deb%20ian", id="encoded-space"),
    pytest.param("https://cdn.example/a%7e/", id="encoded-unreserved"),
    pytest.param("https://cdn.example/a%2fb", id="encoded-slash"),
    pytest.param("https://cdn.example/100%25", id="encoded-percent"),
    pytest.param("https://cdn.example/debian//", id="trailing-double-slash"),
]
_UNSENDABLE_ENTRIES = [
    pytest.param("https://.cdn.example/", id="empty-label"),
    pytest.param("https://cdn.example/a%zz/", id="stray-percent"),
    pytest.param("https://cdn.example/a%2/", id="short-escape"),
    pytest.param("https://cdn.example/%252e/", id="double-encoded"),
    pytest.param("https://cdn%2eexample/", id="encoded-host"),
    pytest.param("https://*.cdn.example/", id="wildcard"),
    pytest.param("https://u@cdn.example/", id="userinfo"),
    pytest.param("https://cdn.example:99999/", id="bad-port"),
    pytest.param("https://cdn.example:+443/", id="signed-port"),
    pytest.param("https://cdn.example:/", id="empty-port"),
]


def _under(entry: str) -> str:
    return entry.rstrip("/") + "/f"


@pytest.mark.parametrize("entry", _SENDABLE_ENTRIES)
def test_policy_entry_that_is_valid_leads_to_a_followed_target(entry: str) -> None:
    target = _under(entry)
    assert _check(target, policy=RedirectPolicy(allow=(entry,))).endswith("/f")
    assert check_redirect(RedirectPolicy(), entry, entry, 302, [target], 0).endswith("/f")


_ENTRY_PATH_TOKENS = ["/", "a", "%2e", "%2F", ";", "%5C", "%25", "%7e", "~", "%C3%A9", "%FF", "//"]


def test_policy_entry_that_is_accepted_is_one_requests_sends_as_written() -> None:
    """Every entry the policy takes is matched by a target under it, as sent."""
    for size in range(1, 4):
        for tokens in itertools.product(_ENTRY_PATH_TOKENS, repeat=size):
            entry = "https://cdn.example/" + "".join(tokens)
            try:
                policy = RedirectPolicy(allow=(entry,))
            except ValueError:
                continue
            assert _check(_under(entry), policy=policy).endswith("/f"), entry


@pytest.mark.parametrize("entry", _UNSENDABLE_ENTRIES)
def test_policy_entry_that_is_refused_names_no_followed_target(entry: str) -> None:
    """Under the base URL too, which no entry check guards."""
    with pytest.raises(ValueError, match="Invalid redirect allow-list entry"):
        RedirectPolicy(allow=(entry,))
    with pytest.raises(RedirectRefused):
        check_redirect(RedirectPolicy(), entry, entry, 302, [_under(entry)], 0)


# --------------------------------------------------------------------------- #
# Policy, hop limit, statuses, and Location headers
# --------------------------------------------------------------------------- #


def test_check_redirect_without_a_policy_refuses_every_hop() -> None:
    refused = _refusal("/debian/pool/b.deb", policy=None)
    assert refused.reason == "redirects are not followed"
    assert refused.target == "https://repo.example/debian/pool/b.deb"


def test_check_redirect_follows_the_last_allowed_hop() -> None:
    assert _check("/debian/b", hops=MAX_REDIRECTS - 1) == "https://repo.example/debian/b"


def test_check_redirect_refuses_a_hop_past_max_redirects() -> None:
    assert (
        _refusal("/debian/b", hops=MAX_REDIRECTS).reason == f"more than {MAX_REDIRECTS} redirects"
    )


@pytest.mark.parametrize(
    ("policy", "status", "locations", "hops", "reason"),
    [
        pytest.param(None, 302, [], 0, "redirects are not followed", id="no-policy-no-location"),
        pytest.param(
            CDN_POLICY,
            302,
            ["https://cdn.example\\@evil.example/"],
            MAX_REDIRECTS,
            f"more than {MAX_REDIRECTS} redirects",
            id="hop-limit-hostile-location",
        ),
        pytest.param(
            CDN_POLICY, 300, [], 0, "status 300 is not a followed redirect", id="status-no-location"
        ),
    ],
)
def test_check_redirect_refusal_names_the_first_rule_broken(
    policy: RedirectPolicy | None, status: int, locations: list[str], hops: int, reason: str
) -> None:
    """The policy, hop limit, and status rules come before any `Location` rule."""
    with pytest.raises(RedirectRefused) as excinfo:
        check_redirect(policy, _BASE, _CURRENT, status, locations, hops)
    assert excinfo.value.reason == reason


@pytest.mark.parametrize("status", sorted(FOLLOWED_STATUSES))
def test_check_redirect_follows_a_redirect_status(status: int) -> None:
    assert _check("/debian/pool/b.deb", status=status) == "https://repo.example/debian/pool/b.deb"


@pytest.mark.parametrize("status", [300, 304, 305, 306, 399])
def test_check_redirect_refuses_another_3xx_status(status: int) -> None:
    with pytest.raises(RedirectRefused, match=f"status {status} is not a followed redirect"):
        _check("/debian/pool/b.deb", status=status)


@pytest.mark.parametrize(
    ("locations", "reason"),
    [
        pytest.param([], "no Location header", id="none"),
        pytest.param(["/debian/a", "/debian/b"], "several Location headers", id="several"),
        pytest.param([""], "Location is empty", id="empty"),
    ],
)
def test_check_redirect_refuses_anything_but_one_non_empty_location(
    locations: list[str], reason: str
) -> None:
    with pytest.raises(RedirectRefused, match=reason):
        check_redirect(CDN_POLICY, _BASE, _CURRENT, 302, locations, 0)


# --------------------------------------------------------------------------- #
# Approved targets
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        pytest.param("b.deb", "https://repo.example/debian/pool/b.deb", id="relative"),
        pytest.param("/debian/dists/x", "https://repo.example/debian/dists/x", id="rooted"),
        pytest.param("https://repo.example/debian/", "https://repo.example/debian/", id="base"),
        pytest.param("https://repo.example/debian", "https://repo.example/debian", id="no-slash"),
        pytest.param(
            "https://REPO.example:443/debian/x", "https://repo.example/debian/x", id="case"
        ),
        pytest.param("//repo.example/debian/x", "https://repo.example/debian/x", id="scheme-rel"),
        pytest.param(
            "https://cdn.example/debian/a.deb", "https://cdn.example/debian/a.deb", id="cdn"
        ),
        pytest.param("https://cdn.example/debian", "https://cdn.example/debian", id="cdn-entry"),
        pytest.param(
            "https://cdn.example/debian/a.deb?sig=1&exp=2",
            "https://cdn.example/debian/a.deb?sig=1&exp=2",
            id="query-kept",
        ),
        pytest.param(
            "https://cdn.example/debian/a#frag", "https://cdn.example/debian/a", id="frag"
        ),
        pytest.param(
            "https://cdn.example/debian/a%7Eb", "https://cdn.example/debian/a~b", id="wire"
        ),
        pytest.param("?v=2", "https://repo.example/debian/pool/a.deb?v=2", id="query-only"),
        pytest.param("#top", "https://repo.example/debian/pool/a.deb", id="fragment-only"),
        pytest.param(
            "https://repo.example/debian//../x", "https://repo.example/debian/x", id="wire-dots"
        ),
        pytest.param(
            "https://cdn.example:0/debian/a", "https://cdn.example/debian/a", id="port-zero"
        ),
    ],
)
def test_check_redirect_follows_an_approved_target(location: str, expected: str) -> None:
    assert _check(location) == expected


def test_check_redirect_matches_an_entry_on_a_port_only_on_that_port() -> None:
    policy = RedirectPolicy(allow=("https://cdn.example:8443/",))
    assert _check("https://cdn.example:8443/x", policy=policy) == "https://cdn.example:8443/x"
    with pytest.raises(RedirectRefused, match="outside the base URL"):
        _check("https://cdn.example/x", policy=policy)


def test_check_redirect_matches_an_entry_with_a_trailing_dot_only_with_that_dot() -> None:
    policy = RedirectPolicy(allow=("https://cdn.example./debian",))
    assert (
        _check("https://CDN.Example.:443/debian/x", policy=policy)
        == "https://cdn.example./debian/x"
    )
    with pytest.raises(RedirectRefused, match="outside the base URL"):
        _check("https://cdn.example/debian/x", policy=policy)


def test_check_redirect_matches_an_entry_on_port_zero_on_the_default_port() -> None:
    """`requests` drops `:0` from the URL it sends, so port 0 counts as the default."""
    policy = RedirectPolicy(allow=("https://cdn.example:0/x",))
    assert _check("https://cdn.example/x/f", policy=policy) == "https://cdn.example/x/f"


def test_check_redirect_matches_an_entry_on_the_root_on_the_whole_host() -> None:
    policy = RedirectPolicy(allow=("https://cdn.example",))
    assert _check("https://cdn.example/any/path", policy=policy) == "https://cdn.example/any/path"


def test_check_redirect_under_an_empty_policy_follows_redirects_under_the_base() -> None:
    policy = RedirectPolicy()
    assert _check("/debian/x", policy=policy) == "https://repo.example/debian/x"
    with pytest.raises(RedirectRefused, match="outside the base URL"):
        _check("https://cdn.example/debian/x", policy=policy)


@pytest.mark.parametrize(
    "base",
    ["https://repo.example/a//b/", "https://repo.example/a/./b", "https://repo.example/a/b;v=1"],
)
@pytest.mark.parametrize(
    "location",
    [
        pytest.param("/a/b/x", id="under-the-resolved-base"),
        pytest.param("/a/c/x", id="outside-either-base"),
    ],
)
def test_check_redirect_under_a_base_path_resolving_would_change_follows_nothing(
    base: str, location: str
) -> None:
    """`StorageHTTP` refuses such a base; the redirect check, called anyway, fails closed.

    `/a/b/x` is under the base once resolved, so it fails only while the pin takes the base as
    written.
    """
    policy = RedirectPolicy()
    current = "https://repo.example/a/b/f"
    with pytest.raises(RedirectRefused, match="outside the base URL"):
        _check(location, policy=policy, base=base, current=current)


@pytest.mark.parametrize("location", ["/debian/100%25.txt", "/debian/a%25b"])
def test_check_redirect_follows_an_encoded_percent(location: str) -> None:
    """One decode of `%25` leaves a lone `%`, which is no double encoding."""
    assert _check(location) == f"https://repo.example{location}"


def test_check_redirect_under_a_base_without_a_path_covers_the_whole_origin() -> None:
    assert (
        _check("/b/c", base="https://repo.example", current="https://repo.example/a")
        == "https://repo.example/b/c"
    )


# --------------------------------------------------------------------------- #
# Refused targets
# --------------------------------------------------------------------------- #


# Refusal reasons, matched whole so a refusal by another rule fails → VALIDATION.md#http-redirects.
_OUTSIDE = "target is outside the base URL and every allowed prefix"
_NOT_HTTPS = "target is not https"
_IP = "target host is an IP address outside the base URL"
_DOUBLE = "target path is doubly encoded"
_CONTROL = "target path holds a control character"
_STRAY = "target path holds a % that starts no escape"
_UNPARSED = "target does not parse"
_DOT = "target path holds a dot segment"


@pytest.mark.parametrize(
    ("location", "reason"),
    [
        pytest.param("/other/x", _OUTSIDE, id="same-origin-out-of-prefix"),
        pytest.param("/debian-evil/x", _OUTSIDE, id="base-segment-boundary"),
        pytest.param("/debian/../other", _OUTSIDE, id="dot-dot"),
        pytest.param("/debian/%2e%2e/other", _DOT, id="encoded-dot-dot"),
        # `requests` resolves it only when the session prepares the URL again to send it
        pytest.param("/debian/a/%2e%2e/b", _DOT, id="encoded-dot-dot-under-prefix"),
        pytest.param("/debian/a/%2e/b", _DOT, id="encoded-dot"),
        pytest.param("/debian/..;x/other", _OUTSIDE, id="params-dot-dot"),
        pytest.param("/debian/%252e%252e/other", _DOUBLE, id="double-encoded"),
        pytest.param("/debian/a%00b", _CONTROL, id="encoded-nul"),
        pytest.param("https://cdn.example/debian-evil/x", _OUTSIDE, id="entry-segment-boundary"),
        pytest.param("https://cdn.example/debian/../x", _OUTSIDE, id="entry-dot-dot"),
        pytest.param("https://cdn.example/other", _OUTSIDE, id="entry-out-of-prefix"),
        pytest.param("https://cdn.example:8443/debian/x", _OUTSIDE, id="entry-other-port"),
        pytest.param("https://repo.example:8443/debian/x", _OUTSIDE, id="base-other-port"),
        pytest.param("http://cdn.example/debian/x", _NOT_HTTPS, id="downgrade"),
        pytest.param("http://repo.example/debian/x", _NOT_HTTPS, id="downgrade-same-origin"),
        pytest.param("ftp://cdn.example/debian/x", _NOT_HTTPS, id="other-scheme"),
        pytest.param("https://169.254.169.254/latest/meta-data/", _IP, id="metadata"),
        pytest.param("https://2130706433/debian/x", _IP, id="decimal-ip"),
        pytest.param("https://0x7f.1/debian/x", _IP, id="hex-ip"),
        pytest.param("https://0x7f000001/debian/x", _IP, id="hex-last-label"),
        pytest.param("https://127.0.0.0x1/debian/x", _IP, id="hex-label-after-digits"),
        pytest.param("https://evil.example.0x1/debian/x", _IP, id="hex-label-after-dns"),
        pytest.param("https://0177.0.0.1/debian/x", _IP, id="dotted-octal-ip"),
        pytest.param("https://127.1/debian/x", _IP, id="short-ip"),
        pytest.param("https://[::1]/debian/x", _IP, id="ipv6"),
        pytest.param("https://[::ffff:a9fe:a9fe]/", _IP, id="ipv4-mapped"),
        pytest.param("https://cdn.example./debian/x", _OUTSIDE, id="trailing-dot"),
        pytest.param("https://127.0.0.1./debian/x", _IP, id="trailing-dot-ip"),
        pytest.param("https://cdn.example:99999/debian/x", _UNPARSED, id="bad-port"),
        pytest.param("https://[::1/debian/x", _UNPARSED, id="unclosed-bracket"),
        pytest.param("https://.cdn.example/debian/x", _UNPARSED, id="requests-refuses"),
        pytest.param("/debian/%zz", _STRAY, id="stray-percent"),
        pytest.param("/debian/a%2", _STRAY, id="stray-percent-short-escape"),
        pytest.param("/debian/100%", _STRAY, id="stray-percent-at-the-end"),
        pytest.param("/debian/%zz/%252e", _STRAY, id="stray-percent-before-double-encoding"),
    ],
)
def test_check_redirect_refuses_a_target(location: str, reason: str) -> None:
    assert _refusal(location).reason == reason


def test_check_redirect_compares_the_bytes_of_an_entry_path() -> None:
    """An entry naming U+FFFD covers only that character, not every byte that is not UTF-8."""
    policy = RedirectPolicy(allow=("https://cdn.example/%EF%BF%BD",))
    assert _check("https://cdn.example/%EF%BF%BD/x", policy=policy) == (
        "https://cdn.example/%EF%BF%BD/x"
    )
    assert _refusal("https://cdn.example/%FF/admin", policy=policy).reason == _OUTSIDE


@pytest.mark.parametrize(("location", "reason"), HOSTILE_LOCATIONS)
def test_check_redirect_refuses_a_hostile_location(location: str, reason: str) -> None:
    with pytest.raises(RedirectRefused, match=reason):
        _check(location)


def test_check_redirect_lets_an_internal_value_error_propagate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a refusal becomes a refusal reason: a bug is not reported as a refused hop."""

    def broken(netloc: str) -> str:
        raise ValueError("internal bug")

    monkeypatch.setattr("txstore._http_redirect._host_of", broken)
    with pytest.raises(ValueError, match="internal bug") as excinfo:
        _check("https://cdn.example/debian/x")
    assert not isinstance(excinfo.value, RedirectRefused)


def test_check_redirect_refuses_a_parser_disagreement(monkeypatch: pytest.MonkeyPatch) -> None:
    """The last guard behind the host and userinfo rows: `requests` dialing another host."""
    monkeypatch.setattr(
        "txstore._http_redirect._prepared", lambda url: urlsplit("https://evil.example/debian/x")
    )
    with pytest.raises(RedirectRefused, match="disagree"):
        _check("https://cdn.example/debian/x")


def test_check_redirect_refusal_never_chains_the_requests_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The library's text may quote the target's query, a bearer signature → EXCEPTIONS.md."""

    def refuse(self: requests.Request) -> requests.PreparedRequest:
        raise requests.exceptions.InvalidURL("Invalid URL: /debian/x?sig=s3cr3t")

    monkeypatch.setattr(requests.Request, "prepare", refuse)
    refused = _refusal("https://cdn.example/debian/x?sig=s3cr3t")
    assert str(refused) == "target does not parse"
    assert refused.__cause__ is None
    assert refused.__context__ is None


def test_check_redirect_under_an_ip_base_follows_a_redirect_on_its_own_origin() -> None:
    base = "https://10.0.0.5/debian"
    current = "https://10.0.0.5/debian/a"
    assert _check("/debian/b", base=base, current=current) == "https://10.0.0.5/debian/b"
    with pytest.raises(RedirectRefused, match="IP address"):
        _check("https://10.0.0.6/debian/b", base=base, current=current)


def test_check_redirect_under_an_ipv6_base_follows_a_redirect_on_its_own_origin() -> None:
    base = "https://[2001:db8::1]:8443/debian"
    current = "https://[2001:db8::1]:8443/debian/a"
    expected = "https://[2001:db8::1]:8443/debian/b"
    assert _check("/debian/b", base=base, current=current) == expected


# --------------------------------------------------------------------------- #
# Plain http: only the upgrade to the same URL over https
# --------------------------------------------------------------------------- #

_HTTP_BASE = "http://repo.example/debian"
_HTTP_CURRENT = "http://repo.example/debian/dists/Release?x=1"


@pytest.mark.parametrize(
    "location",
    [
        "https://repo.example/debian/dists/Release?x=1",
        "https://REPO.example:443/debian/dists/Release?x=1",
        "https://repo.example/debian/dists/%52elease?x=1",
    ],
)
def test_check_redirect_from_plain_http_upgrades_to_the_same_url(location: str) -> None:
    assert (
        _check(location, base=_HTTP_BASE, current=_HTTP_CURRENT)
        == "https://repo.example/debian/dists/Release?x=1"
    )


_NOT_THE_UPGRADE = "plain http redirects only to the same URL over https"


@pytest.mark.parametrize(
    ("location", "reason"),
    [
        pytest.param(
            "https://repo.example/debian/dists/Other?x=1", _NOT_THE_UPGRADE, id="other-path"
        ),
        pytest.param(
            "https://repo.example/debian/dists/Release", _NOT_THE_UPGRADE, id="query-dropped"
        ),
        pytest.param(
            "https://repo.example/debian/dists/Release?x=2", _NOT_THE_UPGRADE, id="other-query"
        ),
        pytest.param(
            "https://repo.example:8443/debian/dists/Release?x=1", _NOT_THE_UPGRADE, id="other-port"
        ),
        pytest.param(
            "https://cdn.example/debian/dists/Release?x=1", _NOT_THE_UPGRADE, id="allowed-cdn"
        ),
        pytest.param("http://repo.example/debian/dists/Release?x=2", _NOT_HTTPS, id="plain-http"),
        pytest.param("/debian/dists/Other", _NOT_HTTPS, id="relative"),
        pytest.param("//repo.example/debian/dists/Release?x=1", _NOT_HTTPS, id="protocol-relative"),
    ],
)
def test_check_redirect_from_plain_http_refuses_anything_but_the_upgrade(
    location: str, reason: str
) -> None:
    assert _refusal(location, base=_HTTP_BASE, current=_HTTP_CURRENT).reason == reason


def test_check_redirect_from_plain_http_on_port_zero_upgrades_to_the_same_url() -> None:
    current = "http://repo.example:0/debian/dists/Release?x=1"
    assert (
        _check("https://repo.example/debian/dists/Release?x=1", base=_HTTP_BASE, current=current)
        == "https://repo.example/debian/dists/Release?x=1"
    )


def test_check_redirect_from_plain_http_compares_the_paths_requests_sends() -> None:
    """`requests` sends the current `%2e%2e` as `..` but resolves the target's literal `..`."""
    with pytest.raises(RedirectRefused, match="same URL over https"):
        _check(
            "https://repo.example/debian/a/../b",
            base=_HTTP_BASE,
            current="http://repo.example/debian/a/%2e%2e/b",
        )


def test_check_redirect_from_plain_http_refuses_an_encoded_dot_segment_upgrade() -> None:
    """The session prepares the target again and would send `/debian/b`, not the path checked."""
    with pytest.raises(RedirectRefused, match="dot segment"):
        _check(
            "https://repo.example/debian/a/%2e%2e/b",
            base=_HTTP_BASE,
            current="http://repo.example/debian/a/%2e%2e/b",
        )


@pytest.mark.parametrize(
    ("current", "location", "expected"),
    [
        ("https://repo.example/debian/a/%2e%2e/b", "c", "https://repo.example/debian/c"),
        ("https://repo.example/debian/a/%2e/b", "../c", "https://repo.example/debian/c"),
    ],
)
def test_check_redirect_resolves_a_relative_location_against_the_url_requests_sent(
    current: str, location: str, expected: str
) -> None:
    """`requests` sends `%2e` as `.`, so the server answered the path with dot segments."""
    assert _check(location, current=current) == expected


def test_check_redirect_refuses_a_relative_location_leaving_the_sent_url_base() -> None:
    """`../c` from the sent `/debian/a/../b` is `/c`, not `/debian/a/c`."""
    reason = _refusal("../c", current="https://repo.example/debian/a/%2e%2e/b").reason
    assert reason == "target is outside the base URL and every allowed prefix"


def test_check_redirect_from_plain_http_compares_the_bytes_of_the_path() -> None:
    """`%FF` and `%FE` both decode to U+FFFD with replacement; they name different paths."""
    current = "http://repo.example/debian/%FF"
    assert _check("https://repo.example/debian/%FF", base=_HTTP_BASE, current=current) == (
        "https://repo.example/debian/%FF"
    )
    with pytest.raises(RedirectRefused, match="same URL over https"):
        _check("https://repo.example/debian/%FE", base=_HTTP_BASE, current=current)


def test_check_redirect_from_plain_http_on_another_port_never_upgrades() -> None:
    with pytest.raises(RedirectRefused, match="same URL over https"):
        _check(
            "https://repo.example/debian/a",
            base="http://repo.example:8080/debian",
            current="http://repo.example:8080/debian/a",
        )


def test_check_redirect_after_the_upgrade_counts_the_https_form_as_the_base() -> None:
    current = "https://repo.example/debian/a"
    assert _check("/debian/b", base=_HTTP_BASE, current=current) == "https://repo.example/debian/b"
    assert (
        _check("https://cdn.example/debian/b", base=_HTTP_BASE, current=current)
        == "https://cdn.example/debian/b"
    )
    with pytest.raises(RedirectRefused, match="outside the base URL"):
        _check("/other", base=_HTTP_BASE, current=current)


def test_check_redirect_under_an_http_base_on_another_port_has_no_https_form() -> None:
    with pytest.raises(RedirectRefused, match="outside the base URL"):
        _check(
            "https://repo.example/debian/b",
            base="http://repo.example:8080/debian",
            current="https://repo.example/debian/a",
        )


# --------------------------------------------------------------------------- #
# Credentials origin and the refused target
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("base", "url", "expected"),
    [
        ("https://repo.example/debian", "https://repo.example/debian/x", True),
        ("https://repo.example/debian", "https://REPO.example:443/other", True),
        ("https://repo.example/debian", "https://repo.example:0/x", True),
        ("https://repo.example:0/debian", "https://repo.example/x", True),
        ("https://repo.example/debian", "https://repo.example:8443/debian/x", False),
        ("https://repo.example/debian", "https://cdn.example/debian/x", False),
        ("http://repo.example/debian", "http://repo.example/debian/x", True),
        ("http://repo.example/debian", "https://repo.example/debian/x", True),
        ("http://repo.example:8080/debian", "https://repo.example/debian/x", False),
        ("https://repo.example/debian", "http://repo.example/debian/x", False),
        ("ftp://repo.example/debian", "https://repo.example/debian/x", False),
    ],
)
def test_is_base_origin_names_the_origins_credentials_go_to(
    base: str, url: str, expected: bool
) -> None:
    assert is_base_origin(base, url) is expected


@pytest.mark.parametrize(
    ("locations", "expected"),
    [
        pytest.param([], "<unresolved>", id="no-location"),
        pytest.param(["/a", "/b"], "<unresolved>", id="several-locations"),
        pytest.param(["https://cdń.example/"], "<unresolved>", id="non-ascii"),
        pytest.param(["https://[::1/"], "<unresolved>", id="unparseable"),
        pytest.param(["https://cdn.example/a\nb"], "<unresolved>", id="newline"),
        pytest.param(["https://cdn.example/a refused: ok"], "<unresolved>", id="space"),
        pytest.param(["https://cdn.example/a\\b"], "<unresolved>", id="backslash"),
        pytest.param(["https:evil.example/x"], "<unresolved>", id="scheme-no-slashes"),
        pytest.param(["/other#frag"], "https://repo.example/other", id="fragment-dropped"),
        pytest.param(
            ["https://u:pw@cdn.example/x?token=t"], "https://***@cdn.example/x?***", id="redacted"
        ),
    ],
)
def test_check_redirect_refusal_shows_the_target_it_resolved(
    locations: list[str], expected: str
) -> None:
    with pytest.raises(RedirectRefused) as excinfo:
        check_redirect(CDN_POLICY, _BASE, _CURRENT, 302, locations, 0)
    assert excinfo.value.target == expected


def test_check_redirect_refusal_caps_the_target() -> None:
    target = _refusal("https://evil.example/" + "a" * 1000).target
    assert target.endswith("...")
    assert len(target) == 256 + 3


@pytest.mark.parametrize(
    ("location", "origin"),
    [
        ("https://evil.example/x", "https://evil.example:443"),
        ("https://EVIL.example:443/y", "https://evil.example:443"),
        ("https://u:pw@evil.example/z?token=t", "https://evil.example:443"),
        ("https://evil.example:8443/x", "https://evil.example:8443"),
        ("http://evil.example/x", "http://evil.example:80"),
        ("https:evil.example/x", "<unresolved>"),
    ],
)
def test_check_redirect_refusal_keys_the_target_origin(location: str, origin: str) -> None:
    assert _refusal(location).origin == origin
