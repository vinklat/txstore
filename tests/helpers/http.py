"""Shared HTTP redirect fixtures for the policy and backend tests → TESTING.md#harness-and-gates."""

from __future__ import annotations

import pytest

from txstore import RedirectPolicy

_FORM = "not ASCII, or holds whitespace"
_HOST = "not a plain DNS name"
_OUTSIDE = "outside the base URL and every allowed prefix"
_NO_SLASHES = "scheme without '//'"

# The allow-list the policy and backend tests redirect under.
CDN_POLICY = RedirectPolicy(allow=("https://cdn.example/debian",))

# Hostile `Location` values and the reason each is refused: each would reach `evil.example` (or an
# address) through a parser differential, a lenient form, or a lookalike host
# → VALIDATION.md#http-redirects.
HOSTILE_LOCATIONS = [  # against CDN_POLICY
    pytest.param("https://evil.example\\@cdn.example/debian/x", _FORM, id="backslash-before-at"),
    pytest.param("https://cdn.example\\@evil.example/debian/x", _FORM, id="backslash-host"),
    pytest.param("https://cdn.example@evil.example/debian/x", "userinfo", id="userinfo"),
    pytest.param("https://cdn.example:443@evil.example/debian/x", "userinfo", id="userinfo-port"),
    pytest.param("https://cdn.example%2eevil.example/debian/x", _HOST, id="encoded-dot-host"),
    pytest.param("https://cdn.example%40evil.example/debian/x", _HOST, id="encoded-at-host"),
    pytest.param("https://cdn.example.evil.example/debian/x", _OUTSIDE, id="suffix-host"),
    pytest.param("https://evil.example/cdn.example/debian/x", _OUTSIDE, id="host-in-path"),
    pytest.param("https:evil.example/debian/x", _NO_SLASHES, id="scheme-no-slashes"),
    pytest.param("https:/evil.example/debian/x", _NO_SLASHES, id="scheme-one-slash"),
    pytest.param("HTTPS:evil.example/x", _NO_SLASHES, id="upper-scheme-no-slashes"),
    pytest.param("//evil.example/debian/x", _OUTSIDE, id="protocol-relative"),
    pytest.param("/\\evil.example/debian/x", _FORM, id="slash-backslash"),
    pytest.param("\\\\evil.example/debian/x", _FORM, id="double-backslash"),
    pytest.param("https://cdné.example/debian/x", _FORM, id="non-ascii-host"),
    pytest.param("https://xn--cd-xja.example/debian/x", _OUTSIDE, id="punycode-lookalike"),
    pytest.param("https://cdn.ex\tample/debian/x", _FORM, id="tab-in-host"),
    pytest.param("https://cdn.example\n.evil.example/x", _FORM, id="newline-in-host"),
    pytest.param(" https://evil.example/debian/x", _FORM, id="leading-space"),
    pytest.param("https://cdn.example/debian/a\x7fb", _FORM, id="del-in-path"),
    pytest.param("https://cdn.example /debian/x", _FORM, id="space-in-host"),
    pytest.param("https://evil.example?https://cdn.example/debian/x", _OUTSIDE, id="host-in-query"),
    pytest.param("https://[::1%25lo]/debian/x", _HOST, id="ipv6-zone"),
    pytest.param("https://evil.example:443/debian/x", _OUTSIDE, id="explicit-port"),
]
