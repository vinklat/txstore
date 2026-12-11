"""Shared HTTP redirect fixtures for the policy and backend tests → TESTING.md#file-layout."""

from __future__ import annotations

import pytest

# Hostile `Location` values: each would reach `evil.example` (or an address) through a parser
# differential, a lenient form, or a lookalike host → VALIDATION.md#http-redirects.
HOSTILE_LOCATIONS = [  # against an allow-list of https://cdn.example/debian
    pytest.param("https://evil.example\\@cdn.example/debian/x", id="backslash-before-at"),
    pytest.param("https://cdn.example\\@evil.example/debian/x", id="backslash-host"),
    pytest.param("https://cdn.example@evil.example/debian/x", id="userinfo"),
    pytest.param("https://cdn.example:443@evil.example/debian/x", id="userinfo-port"),
    pytest.param("https://cdn.example%2eevil.example/debian/x", id="encoded-dot-host"),
    pytest.param("https://cdn.example%40evil.example/debian/x", id="encoded-at-host"),
    pytest.param("https://cdn.example.evil.example/debian/x", id="suffix-host"),
    pytest.param("https://evil.example/cdn.example/debian/x", id="host-in-path"),
    pytest.param("https:evil.example/debian/x", id="scheme-no-slashes"),
    pytest.param("https:/evil.example/debian/x", id="scheme-one-slash"),
    pytest.param("HTTPS:evil.example/x", id="upper-scheme-no-slashes"),
    pytest.param("//evil.example/debian/x", id="protocol-relative"),
    pytest.param("/\\evil.example/debian/x", id="slash-backslash"),
    pytest.param("\\\\evil.example/debian/x", id="double-backslash"),
    pytest.param("https://cdn\u00e9.example/debian/x", id="non-ascii-host"),
    pytest.param("https://xn--cd-xja.example/debian/x", id="punycode-lookalike"),
    pytest.param("https://cdn.ex\tample/debian/x", id="tab-in-host"),
    pytest.param("https://cdn.example\n.evil.example/x", id="newline-in-host"),
    pytest.param(" https://evil.example/debian/x", id="leading-space"),
    pytest.param("https://cdn.example /debian/x", id="space-in-host"),
    pytest.param("https://evil.example?https://cdn.example/debian/x", id="host-in-query"),
    pytest.param("https://[::1%25lo]/debian/x", id="ipv6-zone"),
    pytest.param("https://evil.example:443/debian/x", id="explicit-port"),
]
