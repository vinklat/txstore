"""Contract test for `StorageHTTP` (read-only HTTP backend).

Uses the `responses` library (installed transitively as a moto dep) to
mock `requests` HTTP calls; no real network.
"""

from __future__ import annotations

import base64
import gzip
import io
import logging
import traceback
import tracemalloc
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import requests
import responses
from helpers.http import CDN_POLICY, HOSTILE_LOCATIONS

from txstore import (
    REQUEST_TIMEOUT,
    RedirectPolicy,
    StorageException,
    StorageHTTP,
    StorageNotFoundException,
    StorageNotSupportedException,
    StorageTooLargeException,
    StorageType,
    calc_digests,
    make_storage,
    storage_http,
)


@pytest.fixture
def storage() -> StorageHTTP:
    return StorageHTTP("http://repo.example.com", verify=False)


_READ_METHODS = pytest.mark.parametrize(
    ("method", "verb"),
    [
        ("get", responses.GET),
        ("get_stream", responses.GET),
        ("get_digests", responses.GET),
        ("get_metadata", responses.HEAD),
        ("exists", responses.HEAD),
    ],
)


def _sent_kwargs() -> list[dict[str, Any]]:
    """The keyword arguments each recorded request was sent with; `responses` adds them."""
    return [call.request.req_kwargs for call in responses.calls]  # type: ignore[attr-defined]


def _warned_targets(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The target each refusal warning names → VALIDATION.md#http-redirects."""
    return [
        record.getMessage().split(" to ", 1)[1].split(" refused: ")[0]
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]


# --------------------------------------------------------------------------- #
# Type + repr
# --------------------------------------------------------------------------- #


def test_storage_http_get_type(storage: StorageHTTP) -> None:
    assert storage.get_type() is StorageType.http


def test_storage_http_repr_contains_base_url(storage: StorageHTTP) -> None:
    assert "http://repo.example.com" in repr(storage)


# --------------------------------------------------------------------------- #
# get / get_stream / get_metadata / exists
# --------------------------------------------------------------------------- #


@responses.activate
def test_storage_http_get_returns_body(storage: StorageHTTP) -> None:
    responses.add(
        responses.GET,
        "http://repo.example.com/Release",
        body=b"Origin: Debian\n",
        status=200,
    )
    assert storage.get("Release") == b"Origin: Debian\n"
    assert storage.metrics.read_objects_total == 1
    assert storage.metrics.read_bytes == len(b"Origin: Debian\n")


@responses.activate
def test_storage_http_sends_a_key_with_path_parameters_as_written(storage: StorageHTTP) -> None:
    """Each segment's `;params`, the last one's included, stay in the URL sent."""
    responses.add(responses.GET, "http://repo.example.com/pool/a;b/c;v=1.deb", body=b"x")
    assert storage.get("pool/a;b/c;v=1.deb") == b"x"
    assert responses.calls[0].request.url == "http://repo.example.com/pool/a;b/c;v=1.deb"


@responses.activate
@_READ_METHODS
def test_storage_http_sends_a_plus_in_a_key_encoded(
    storage: StorageHTTP, method: str, verb: str
) -> None:
    """Amazon S3 answers 404 to a raw `+` → STORAGE.md#backend-specifics."""
    url = "http://repo.example.com/pool/libfoo%2B%2B1_1.0.deb"
    responses.add(verb, url, body=b"x")
    _read(storage, method, "pool/libfoo++1_1.0.deb")
    assert [call.request.url for call in responses.calls] == [url]


@responses.activate
@pytest.mark.parametrize(
    ("base", "key", "sent"),
    [
        pytest.param("https://h/deb", "a%2Bb", "https://h/deb/a%2Bb", id="encoded-key"),
        pytest.param("https://h/c++", "a", "https://h/c%2B%2B/a", id="base-path"),
    ],
)
def test_storage_http_encodes_each_plus_of_the_path_once(base: str, key: str, sent: str) -> None:
    responses.add(responses.GET, sent, body=b"x")
    storage = StorageHTTP(base)
    assert storage.get(key) == b"x"
    assert responses.calls[0].request.url == sent
    assert storage.base_url == base


@pytest.mark.parametrize(
    ("base_url", "reason"),
    [
        pytest.param("https://repo.example.com/debian;v=1", ";params", id="params"),
        pytest.param("https://repo.example.com//debian", "empty segment", id="empty-segment"),
        pytest.param("https://h/a/./b", "dot segment", id="dot"),
        pytest.param("https://h/a/%2e%2e/b", "dot segment", id="encoded-dot-dot"),
        pytest.param("https://h/a%5Cb", "backslash", id="encoded-backslash"),
        pytest.param("https://h/a%00/", "control character", id="control-character"),
        pytest.param("https://h/100%/x", "starts no escape", id="stray-percent"),
    ],
)
def test_storage_http_refuses_a_base_path_resolving_would_change(
    base_url: str, reason: str
) -> None:
    """`join_url` would refuse every key under it → VALIDATION.md#http-url-join-safety."""
    with pytest.raises(ValueError, match=f"HTTP base URL path .*{reason}"):
        StorageHTTP(base_url)


def test_storage_http_base_path_refusal_redacts_the_userinfo() -> None:
    with pytest.raises(ValueError, match="HTTP base URL path holds ;params") as excinfo:
        StorageHTTP("https://user:s3cr3t@h.example/debian;v=1")
    assert "s3cr3t" not in str(excinfo.value)
    assert "***@h.example" in str(excinfo.value)


@pytest.mark.parametrize("verify", [True, False])
@responses.activate
def test_storage_http_passes_verify_to_requests(verify: bool) -> None:
    """The fixture runs with verification off, so only this pins the setting to the request."""
    responses.add(responses.GET, "https://repo.example.com/Release", body=b"x", status=200)
    StorageHTTP("https://repo.example.com", verify=verify).get("Release")
    assert _sent_kwargs()[0]["verify"] is verify


@pytest.mark.parametrize(
    ("verify", "env", "sent"),
    [
        (True, {"REQUESTS_CA_BUNDLE": "/corp/ca.pem"}, "/corp/ca.pem"),
        (True, {"CURL_CA_BUNDLE": "/corp/ca.pem"}, "/corp/ca.pem"),
        (True, {"REQUESTS_CA_BUNDLE": ""}, True),
        (False, {"REQUESTS_CA_BUNDLE": "/corp/ca.pem"}, False),
    ],
    ids=["requests-ca-bundle", "curl-ca-bundle", "empty-skipped", "never-turns-verify-on"],
)
@responses.activate
def test_storage_http_follows_the_requests_ca_lookup(
    verify: bool, env: dict[str, str], sent: bool | str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CA store `requests` sends with → CONFIG.md#tls-trust."""
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    responses.add(responses.GET, "https://repo.example.com/Release", body=b"x", status=200)
    StorageHTTP("https://repo.example.com", verify=verify).get("Release")
    assert _sent_kwargs()[0]["verify"] == sent


@pytest.mark.parametrize(
    "bundle", ["/nonexistent/ca.pem", "  "], ids=["missing-path", "whitespace-only"]
)
def test_storage_http_wraps_an_unusable_ca_bundle(
    bundle: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """requests raises a bare `OSError` for the path; the message names the CA bundle and the
    cause stays chained → STORAGE.md#construction."""
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", bundle)
    with pytest.raises(StorageException, match="unusable CA bundle") as excinfo:
        StorageHTTP("https://repo.example.com").get("Release")
    assert type(excinfo.value.__cause__) is OSError


@pytest.mark.parametrize(
    ("method", "verb"),
    [
        ("get", responses.GET),
        ("get_stream", responses.GET),
        ("get_metadata", responses.HEAD),
        ("exists", responses.HEAD),
    ],
)
@responses.activate
def test_storage_http_request_carries_the_timeout(
    storage: StorageHTTP, method: str, verb: str
) -> None:
    """A stalled server cannot hang a read → STORAGE.md#storage-abi."""
    responses.add(verb, "http://repo.example.com/Release", status=200)
    getattr(storage, method)("Release")
    assert _sent_kwargs()[0]["timeout"] == REQUEST_TIMEOUT


@responses.activate
def test_storage_http_sends_netrc_credentials_for_its_host(
    storage: StorageHTTP, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The client honours the standard environment → CONFIG.md#secrets."""
    netrc = tmp_path / "netrc"
    netrc.write_text("machine repo.example.com login user password pass\n")
    monkeypatch.setenv("NETRC", str(netrc))
    responses.add(responses.GET, "http://repo.example.com/Release", body=b"x", status=200)

    storage.get("Release")

    assert responses.calls[0].request.headers["Authorization"] == "Basic dXNlcjpwYXNz"


@responses.activate
@pytest.mark.parametrize(("scheme", "warned"), [("http", 1), ("HTTP", 1), ("https", 0)])
def test_storage_http_netrc_over_plain_http_warns_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    scheme: str,
    warned: int,
) -> None:
    """netrc credentials over `http://` travel in cleartext, like userinfo → CONFIG.md#secrets."""
    netrc = tmp_path / "netrc"
    netrc.write_text("machine repo.example.com login user password s3cr3t-netrc\n")
    monkeypatch.setenv("NETRC", str(netrc))
    url = f"{scheme.lower()}://repo.example.com/Release"
    responses.add(responses.GET, url, body=b"x", status=200)
    storage = StorageHTTP(f"{scheme}://repo.example.com")

    with caplog.at_level(logging.DEBUG, logger="txstore"):
        storage.get("Release")
        storage.get("Release")

    warnings = [r for r in caplog.records if "unencrypted" in r.getMessage()]
    assert len(warnings) == warned
    assert "s3cr3t-netrc" not in caplog.text
    assert base64.b64encode(b"user:s3cr3t-netrc").decode() not in caplog.text


@pytest.mark.parametrize(
    ("url", "warned"),
    [
        pytest.param("http://u:s3cr3t-url@h.example/base/", True, id="http-userinfo"),
        pytest.param("HTTP://u:s3cr3t-url@h.example/base/", True, id="upper-http-userinfo"),
        pytest.param("http://@h.example/base/", True, id="http-empty-userinfo"),
        pytest.param("https://u:s3cr3t-url@h.example/base/", False, id="https-userinfo"),
        pytest.param("http://h.example/base/", False, id="http-anonymous"),
    ],
)
def test_storage_http_warns_on_url_credentials_over_plain_http(
    url: str, warned: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """Built directly, not only through `make_storage` → CONFIG.md#secrets."""
    with caplog.at_level(logging.DEBUG, logger="txstore"):
        StorageHTTP(url)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("unencrypted over plain http" in m for m in warnings) is warned
    assert "s3cr3t-url" not in caplog.text


@responses.activate
def test_storage_http_get_5xx_raises(storage: StorageHTTP) -> None:
    responses.add(responses.GET, "http://repo.example.com/oops", status=503)
    with pytest.raises(StorageException):
        storage.get("oops")
    assert storage.metrics.read_errors_total == 1


@responses.activate
def test_storage_http_get_404_raises_not_found(storage: StorageHTTP) -> None:
    responses.add(responses.GET, "http://repo.example.com/missing", status=404)
    with pytest.raises(StorageNotFoundException, match="not found"):
        storage.get("missing")


@responses.activate
def test_storage_http_get_stream_404_raises_not_found(storage: StorageHTTP) -> None:
    responses.add(responses.GET, "http://repo.example.com/missing", status=404)
    with pytest.raises(StorageNotFoundException, match="not found"):
        storage.get_stream("missing")


@responses.activate
def test_storage_http_get_stream_403_raises_plain_storage_exception(storage: StorageHTTP) -> None:
    """`get_stream` has no empty-stream sentinel, so every client error raises."""
    responses.add(responses.GET, "http://repo.example.com/denied", status=403)
    with pytest.raises(StorageException, match="status 403") as excinfo:
        storage.get_stream("denied")
    assert not isinstance(excinfo.value, StorageNotFoundException)
    assert storage.metrics.read_errors_total == 1


@responses.activate
def test_storage_http_get_403_raises_plain_storage_exception(storage: StorageHTTP) -> None:
    """A non-404 client error must stay a generic StorageException, not not-found."""
    responses.add(responses.GET, "http://repo.example.com/denied", status=403)
    with pytest.raises(StorageException) as excinfo:
        storage.get("denied")
    assert not isinstance(excinfo.value, StorageNotFoundException)


@responses.activate
def test_storage_http_exists_true(storage: StorageHTTP) -> None:
    responses.add(responses.HEAD, "http://repo.example.com/file", status=200)
    assert storage.exists("file") is True


@responses.activate
def test_storage_http_exists_true_for_a_base_url_that_answers(storage: StorageHTTP) -> None:
    """HTTP has no directories: a 2xx base URL is an object."""
    responses.add(responses.HEAD, "http://repo.example.com/", status=200)
    assert storage.exists("") is True


@responses.activate
def test_storage_http_exists_false_on_404(storage: StorageHTTP) -> None:
    responses.add(responses.HEAD, "http://repo.example.com/missing", status=404)
    assert storage.exists("missing") is False


@responses.activate
@pytest.mark.parametrize("status", [403, 405, 429, 503])
def test_storage_http_exists_raises_on_a_non_404_error(storage: StorageHTTP, status: int) -> None:
    """Only "not found" answers False; anything else is a backend error.

    A HEAD the server refuses says nothing about publication, and reading it
    as absence drops an object the source still serves over GET.
    """
    responses.add(responses.HEAD, "http://repo.example.com/denied", status=status)
    with pytest.raises(StorageException):
        storage.exists("denied")


@responses.activate
def test_storage_http_get_metadata_404_raises_not_found(storage: StorageHTTP) -> None:
    responses.add(responses.HEAD, "http://repo.example.com/missing", status=404)
    with pytest.raises(StorageNotFoundException, match="not found"):
        storage.get_metadata("missing")


@responses.activate
def test_storage_http_exists_true_for_any_2xx(storage: StorageHTTP) -> None:
    responses.add(responses.HEAD, "http://repo.example.com/file", status=204)
    assert storage.exists("file") is True


@responses.activate
def test_storage_http_get_stream_5xx_raises(storage: StorageHTTP) -> None:
    responses.add(responses.GET, "http://repo.example.com/oops", status=503)
    with pytest.raises(StorageException, match="status 503"):
        storage.get_stream("oops")


@responses.activate
def test_storage_http_get_metadata_returns_headers(storage: StorageHTTP) -> None:
    responses.add(
        responses.HEAD,
        "http://repo.example.com/file",
        status=200,
        headers={"Content-Length": "42", "ETag": "abc"},
    )
    md = storage.get_metadata("file")
    assert md["http_status_code"] == 200
    assert md["Content-Length"] == "42"
    assert md["ETag"] == "abc"


@responses.activate
def test_storage_http_get_metadata_drops_headers_outside_the_allowlist(
    storage: StorageHTTP,
) -> None:
    responses.add(
        responses.HEAD,
        "http://repo.example.com/file",
        status=200,
        headers={"Set-Cookie": "session=abc", "Server": "nginx", "Content-Type": "text/plain"},
    )
    assert storage.get_metadata("file") == {
        "http_status_code": 200,
        "Content-Type": "text/plain",
    }


@responses.activate
def test_storage_http_get_stream_returns_raw(storage: StorageHTTP) -> None:
    responses.add(
        responses.GET,
        "http://repo.example.com/big",
        body=b"chunk1chunk2",
        status=200,
    )
    stream = storage.get_stream("big")
    assert stream.read() == b"chunk1chunk2"


class _DroppedConnection(io.RawIOBase):
    """A socket that yields `head`, then fails as a dropped connection does."""

    def __init__(self, head: bytes) -> None:
        self._head = head

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        if not self._head:
            raise OSError("connection reset")
        n = min(len(buffer), len(self._head))
        buffer[:n] = self._head[:n]
        self._head = self._head[n:]
        return n


@pytest.mark.parametrize(
    "read",
    [lambda s: s.get("big"), lambda s: s.get_stream("big").read()],
    ids=["get", "get_stream"],
)
@responses.activate
def test_storage_http_maps_a_body_read_failure(
    storage: StorageHTTP, read: Callable[[StorageHTTP], bytes]
) -> None:
    """→ STORAGE.md#storage-abi: urllib3's read error reaches the caller as `StorageException`."""
    responses.add(
        responses.GET,
        "http://repo.example.com/big",
        body=io.BufferedReader(_DroppedConnection(b"head")),
        headers={"Content-Length": "100"},
    )
    with pytest.raises(StorageException, match="Error reading http://repo.example.com/big") as exc:
        read(storage)
    assert isinstance(exc.value.__cause__, requests.RequestException)
    assert storage.metrics.read_errors_total == 1


@responses.activate
def test_storage_http_body_read_failure_never_names_url_credentials() -> None:
    """→ CONFIG.md#secrets: userinfo stays out of the message and its chained cause."""
    storage = StorageHTTP("https://reader:s3cr3t@repo.example.com/base")
    responses.add(
        responses.GET,
        "https://repo.example.com/base/big",
        body=io.BufferedReader(_DroppedConnection(b"head")),
        headers={"Content-Length": "100"},
    )
    with pytest.raises(StorageException, match="Error reading") as exc:
        storage.get("big")
    for text in (str(exc.value), str(exc.value.__cause__)):
        assert "s3cr3t" not in text
        assert "reader" not in text


@responses.activate
def test_storage_http_get_stream_reads_in_pieces_and_does_not_seek(storage: StorageHTTP) -> None:
    responses.add(responses.GET, "http://repo.example.com/big", body=b"chunk1chunk2")
    with storage.get_stream("big") as stream:
        assert stream.read(3) == b"chu"
        assert stream.read(100) == b"nk1chunk2"
        assert stream.read(1) == b""
        assert not stream.seekable()
        with pytest.raises(io.UnsupportedOperation):
            stream.seek(0)


@responses.activate
def test_storage_http_get_digests_reads_the_decoded_object(storage: StorageHTTP) -> None:
    """→ STORAGE.md#digests: digests of the object, not of its gzip transport."""
    body = b"x" * 5000
    responses.add(
        responses.GET,
        "http://repo.example.com/gz",
        body=gzip.compress(body),
        headers={"Content-Encoding": "gzip"},
    )
    assert storage.get_digests("gz") == calc_digests(body)


@responses.activate
def test_storage_http_get_caps_the_decoded_size(storage: StorageHTTP) -> None:
    """A gzip body far under the cap still decodes past it → STORAGE.md#storage-abi."""
    body = b"x" * 5000
    compressed = gzip.compress(body)
    assert len(compressed) < 100
    responses.add(
        responses.GET,
        "http://repo.example.com/gz",
        body=compressed,
        headers={"Content-Encoding": "gzip"},
    )
    assert storage.get("gz", max_size=5000) == body
    with pytest.raises(StorageTooLargeException, match="gz is larger than 4999 bytes"):
        storage.get("gz", max_size=4999)


@responses.activate
def test_storage_http_get_holds_about_two_copies_of_the_body(storage: StorageHTTP) -> None:
    """An uncapped read to the end copies the decoded body once more, not twice."""
    body = b"x" * (8 * 1024 * 1024)
    responses.add(responses.GET, "http://repo.example.com/big", body=body)
    tracemalloc.start()
    try:
        assert storage.get("big") == body
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 2.5 * len(body)


@pytest.mark.parametrize("layers", [1, 2], ids=["gzip", "gzip-gzip"])
@responses.activate
def test_storage_http_get_refuses_a_gzip_bomb_without_decoding_it(
    storage: StorageHTTP, layers: int
) -> None:
    """A small body decoding to 64 MiB is refused within a few MiB of memory.

    Relies on the urllib3 2.6 floor → STORAGE.md#storage-abi.
    """
    bomb = bytes(64 * 1024 * 1024)
    for _ in range(layers):
        bomb = gzip.compress(bomb)
    responses.add(
        responses.GET,
        "http://repo.example.com/bomb",
        body=bomb,
        headers={"Content-Encoding": ", ".join(["gzip"] * layers)},
    )
    tracemalloc.start()
    try:
        with pytest.raises(StorageTooLargeException):
            storage.get("bomb", max_size=1024)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 16 * 1024 * 1024


@responses.activate
def test_storage_http_get_stream_decodes_a_gzip_transfer(storage: StorageHTTP) -> None:
    """A gzip `Content-Encoding` is transport, so the stream yields the object's own bytes."""
    body = b"x" * 5000
    responses.add(
        responses.GET,
        "http://repo.example.com/gz",
        body=gzip.compress(body),
        headers={"Content-Encoding": "gzip"},
    )
    with storage.get_stream("gz") as stream:
        assert stream.read() == body


@responses.activate
def test_storage_http_refuses_a_key_with_a_raw_query_before_any_request(
    storage: StorageHTTP,
) -> None:
    with pytest.raises(StorageException, match="query or fragment"):
        storage.get("a?x=1")
    assert len(responses.calls) == 0


@responses.activate
def test_storage_http_get_connection_error_raises_storage_exception(
    storage: StorageHTTP,
) -> None:
    responses.add(
        responses.GET,
        "http://repo.example.com/down",
        body=requests.exceptions.ConnectionError("refused"),
    )
    with pytest.raises(StorageException, match="failed: ConnectionError") as excinfo:
        storage.get("down")
    assert isinstance(excinfo.value.__cause__, requests.ConnectionError)
    assert storage.metrics.read_errors_total == 1


# --------------------------------------------------------------------------- #
# Redirects are refused, never followed
# --------------------------------------------------------------------------- #


@responses.activate
@_READ_METHODS
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_storage_http_redirect_raises_without_following(
    storage: StorageHTTP, method: str, verb: str, status: int
) -> None:
    responses.add(
        verb,
        "http://repo.example.com/Release",
        status=status,
        headers={"Location": "http://169.254.169.254/latest/meta-data/"},
    )
    target = responses.add(verb, "http://169.254.169.254/latest/meta-data/", body=b"secret")
    refused = f"redirect {status} to http://169.254.169.254/latest/meta-data/ refused: redirects"
    with pytest.raises(StorageException, match=refused):
        getattr(storage, method)("Release")
    assert target.call_count == 0


@responses.activate
@_READ_METHODS
@pytest.mark.parametrize("status", [300, 304, 302])
def test_storage_http_3xx_without_location_raises(
    storage: StorageHTTP, method: str, verb: str, status: int
) -> None:
    """Every 3xx is refused, not only what `requests` calls a redirect → VALIDATION.md."""
    responses.add(verb, "http://repo.example.com/Release", status=status)
    with pytest.raises(StorageException, match=f"redirect {status} to <unresolved> refused"):
        getattr(storage, method)("Release")


# --------------------------------------------------------------------------- #
# Credentials in the base URL never reach repr, logs, or messages
# --------------------------------------------------------------------------- #

_SECRET_URL = "https://mirror:hunter2@repo.example.com/debian"


def test_storage_http_repr_redacts_credentials() -> None:
    text = repr(StorageHTTP(_SECRET_URL))
    assert "hunter2" not in text
    assert "***@repo.example.com/debian" in text


@pytest.mark.parametrize(
    "base_url", ["https://u:hunter2\n@repo.example.com/debian", "https:u:hunter2@repo.example.com/"]
)
def test_storage_http_refuses_userinfo_urllib_does_not_see(
    base_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG), pytest.raises(ValueError, match="URL holds") as excinfo:
        StorageHTTP(base_url)
    assert "hunter2" not in "".join(traceback.format_exception(excinfo.value))
    assert "hunter2" not in caplog.text


@responses.activate
@pytest.mark.parametrize("status", [403, 503])
def test_storage_http_error_message_redacts_credentials(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    responses.add(responses.GET, "https://mirror:hunter2@repo.example.com/debian/f", status=status)
    with caplog.at_level(logging.DEBUG, logger="txstore.storage_http"):
        with pytest.raises(StorageException) as excinfo:
            StorageHTTP(_SECRET_URL).get("f")
    assert "hunter2" not in str(excinfo.value)
    assert "hunter2" not in caplog.text


@responses.activate
def test_storage_http_transport_error_message_redacts_credentials() -> None:
    responses.add(
        responses.GET,
        "https://mirror:hunter2@repo.example.com/debian/f",
        body=requests.exceptions.ConnectionError(
            "Max retries exceeded with url https://mirror:hunter2@repo.example.com/debian/f"
        ),
    )
    with pytest.raises(StorageException) as excinfo:
        StorageHTTP(_SECRET_URL).get_stream("f")
    assert "hunter2" not in str(excinfo.value)


@pytest.fixture
def no_netrc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's `~/.netrc` entry for the host would otherwise win over URL credentials."""
    monkeypatch.setenv("NETRC", str(tmp_path / "absent-netrc"))


@responses.activate
def test_storage_http_sends_url_credentials_as_basic_auth_not_in_the_url(
    no_netrc: None,
) -> None:
    """No URL `requests` handles holds the password, so no library error can quote it."""
    responses.add(responses.GET, "https://repo.example.com/debian/f", body=b"x")
    StorageHTTP(_SECRET_URL).get("f")
    sent = responses.calls[0].request
    assert sent.url == "https://repo.example.com/debian/f"
    assert sent.headers["Authorization"] == "Basic " + base64.b64encode(b"mirror:hunter2").decode()


@responses.activate
@pytest.mark.parametrize(
    ("machine", "sent"),
    [
        pytest.param("repo.example.com", b"user:pass", id="netrc-for-the-host"),
        pytest.param("other.invalid", b"mirror:hunter2", id="netrc-for-another-host"),
    ],
)
def test_storage_http_netrc_for_the_host_overrides_url_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, machine: str, sent: bytes
) -> None:
    netrc = tmp_path / "netrc"
    netrc.write_text(f"machine {machine} login user password pass\n")
    monkeypatch.setenv("NETRC", str(netrc))
    responses.add(responses.GET, "https://repo.example.com/debian/f", body=b"x")
    StorageHTTP(_SECRET_URL).get("f")
    expected = "Basic " + base64.b64encode(sent).decode()
    assert responses.calls[0].request.headers["Authorization"] == expected


@responses.activate
def test_storage_http_unquotes_percent_encoded_url_credentials(no_netrc: None) -> None:
    responses.add(responses.GET, "https://repo.example.com/f", body=b"x")
    StorageHTTP("https://mi%40rror:pa%2Fss@repo.example.com").get("f")
    expected = "Basic " + base64.b64encode(b"mi@rror:pa/ss").decode()
    assert responses.calls[0].request.headers["Authorization"] == expected


@pytest.mark.parametrize(
    ("call", "expected", "match"),
    [
        # `requests` refuses the scheme before connecting; its error would quote the URL.
        pytest.param(
            lambda: StorageHTTP("ftp://user:hunter2@127.0.0.1:1/b").get("f"),
            StorageException,
            "failed: InvalidSchema",
            id="scheme",
        ),
        pytest.param(
            lambda: StorageHTTP("http://user:hunter2@127.0.0.1:99999/b"),
            ValueError,
            "authority does not parse",
            id="port",
        ),
        pytest.param(
            lambda: make_storage("http://user:hunter2@/b"),
            StorageException,
            "Invalid HTTP URL",
            id="no-host",
        ),
        pytest.param(
            lambda: StorageHTTP("https://h.example/b?token=hunter2"),
            ValueError,
            "query or fragment",
            id="query",
        ),
        pytest.param(
            lambda: StorageHTTP("https://h.example/b#hunter2"),
            ValueError,
            "query or fragment",
            id="fragment",
        ),
        pytest.param(
            lambda: StorageHTTP("http://user:hunter2@:80/b"),
            StorageException,
            "Invalid HTTP URL",
            id="no-host-direct",
        ),
    ],
)
def test_storage_http_malformed_base_url_never_names_credentials(
    call: Callable[[], object], expected: type[Exception], match: str
) -> None:
    """The chained cause and the traceback count too: `logger.exception` prints both."""
    with pytest.raises(expected, match=match) as excinfo:
        call()
    assert type(excinfo.value) is expected
    chain: list[BaseException] = []
    exc: BaseException | None = excinfo.value
    while exc is not None:
        chain.append(exc)
        exc = exc.__cause__ or exc.__context__
    assert not [e for e in chain if "hunter2" in "".join(traceback.format_exception_only(e))]


def test_storage_http_rejected_join_message_redacts_credentials() -> None:
    with pytest.raises(StorageException, match="cross-origin") as excinfo:
        StorageHTTP(_SECRET_URL).get("//evil.invalid/steal")
    assert "hunter2" not in str(excinfo.value)


# --------------------------------------------------------------------------- #
# Unsupported write / metadata / transaction operations
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("put", ("p", b"x")),
        ("put_stream", ("p", None)),
        ("add_metadata", ("p", {})),
        ("delete", ("p",)),
        ("delete_metadata", ("p",)),
        ("delete_metadata_fields", ("p", [])),
        ("copy", ("a", "b")),
        ("move", ("a", "b")),
        ("format", ()),
        ("mkdir", ("d",)),
        ("rmdir", ("d",)),
        ("list", ()),
        ("list_sizes", ()),
    ],
)
def test_storage_http_write_methods_raise_not_implemented(
    storage: StorageHTTP, method: str, args: tuple[object, ...]
) -> None:
    with pytest.raises(StorageNotSupportedException):
        getattr(storage, method)(*args)


def test_storage_http_is_never_in_a_transaction(storage: StorageHTTP) -> None:
    assert storage.in_transaction() is False


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("transaction_begin", ()),
        ("transaction_commit", ()),
        ("transaction_revert", (None,)),
        ("transaction_discard", ()),
    ],
)
def test_storage_http_has_no_transaction_support(
    storage: StorageHTTP, method: str, args: tuple[object, ...]
) -> None:
    """StorageHTTP exposes transaction stubs that raise StorageNotSupportedException."""
    with pytest.raises(StorageNotSupportedException):
        getattr(storage, method)(*args)


# --------------------------------------------------------------------------- #
# SSRF guard — cross-origin paths rejected before network
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("method", ["get", "get_metadata", "get_stream"])
def test_storage_http_raises_on_cross_origin_path(storage: StorageHTTP, method: str) -> None:
    """SSRF guard raises StorageException (not raw ValueError) at the storage layer."""
    with pytest.raises(StorageException, match="cross-origin"):
        getattr(storage, method)("//evil.invalid/steal")


# --------------------------------------------------------------------------- #
# Redirects followed under a policy → VALIDATION.md#http-redirects
# --------------------------------------------------------------------------- #

_REPO = "https://repo.example/debian"


def _redirect(
    verb: str,
    url: str,
    location: str,
    status: int = 302,
    body: bytes = b"",
    headers: dict[str, str] | None = None,
) -> None:
    responses.add(
        verb, url, status=status, body=body, headers={"Location": location, **(headers or {})}
    )


def _read(storage: StorageHTTP, method: str, path: str) -> Any:
    result = getattr(storage, method)(path)
    return result.read() if method == "get_stream" else result


_CDN_BODY = b"Origin: Debian\n"


@responses.activate
@pytest.mark.parametrize(
    ("method", "verb", "expected"),
    [
        pytest.param("get", responses.GET, _CDN_BODY, id="get"),
        pytest.param("get_stream", responses.GET, _CDN_BODY, id="get_stream"),
        pytest.param("get_digests", responses.GET, calc_digests(_CDN_BODY), id="get_digests"),
        pytest.param(
            "get_metadata",
            responses.HEAD,
            {"http_status_code": 200, "Content-Type": "text/plain", "ETag": '"cdn"'},
            id="get_metadata",
        ),
        pytest.param("exists", responses.HEAD, True, id="exists"),
    ],
)
def test_storage_http_follows_an_approved_redirect(
    method: str, verb: str, expected: object, no_netrc: None
) -> None:
    """Each read returns the CDN's answer, here told apart by its body and its ETag."""
    _redirect(verb, f"{_REPO}/Release", "https://cdn.example/debian/Release")
    responses.add(
        verb, "https://cdn.example/debian/Release", body=_CDN_BODY, headers={"ETag": '"cdn"'}
    )
    storage = StorageHTTP(_REPO, redirects=CDN_POLICY)

    assert _read(storage, method, "Release") == expected
    assert [c.request.url for c in responses.calls] == [
        f"{_REPO}/Release",
        "https://cdn.example/debian/Release",
    ]


@responses.activate
def test_storage_http_upgrades_plain_http_then_follows_the_cdn(no_netrc: None) -> None:
    _redirect(responses.GET, "http://repo.example/debian/Release", f"{_REPO}/Release", 301)
    _redirect(responses.GET, f"{_REPO}/Release", "https://cdn.example/debian/Release")
    responses.add(responses.GET, "https://cdn.example/debian/Release", body=b"x")
    storage = StorageHTTP("http://repo.example/debian", redirects=CDN_POLICY)
    assert storage.get("Release") == b"x"
    assert storage.metrics.read_objects_total == 1


@responses.activate
@pytest.mark.parametrize("name", ["a+b", "a%2Bb"])
def test_storage_http_upgrades_a_plus_key_in_the_spelling_of_the_server(
    name: str, no_netrc: None
) -> None:
    _redirect(responses.GET, "http://repo.example/debian/a%2Bb", f"{_REPO}/{name}", 301)
    responses.add(responses.GET, f"{_REPO}/{name}", body=b"x")
    storage = StorageHTTP("http://repo.example/debian", redirects=RedirectPolicy())
    assert storage.get("a+b") == b"x"
    assert responses.calls[1].request.url == f"{_REPO}/{name}"


@responses.activate
def test_storage_http_without_a_policy_refuses_even_the_upgrade() -> None:
    _redirect(responses.GET, "http://repo.example/debian/Release", f"{_REPO}/Release", 301)
    upgraded = responses.add(responses.GET, f"{_REPO}/Release", body=b"x")
    with pytest.raises(StorageException, match="refused: redirects are not followed"):
        StorageHTTP("http://repo.example/debian").get("Release")
    assert upgraded.call_count == 0


@responses.activate
@pytest.mark.parametrize(("location", "reason"), HOSTILE_LOCATIONS)
def test_storage_http_never_requests_a_hostile_target(location: str, reason: str) -> None:
    _redirect(responses.GET, f"{_REPO}/Release", location)
    storage = StorageHTTP(_REPO, redirects=CDN_POLICY)
    with pytest.raises(StorageException, match=f"refused: .*{reason}"):
        storage.get("Release")
    assert [c.request.url for c in responses.calls] == [f"{_REPO}/Release"]
    assert storage.metrics.read_errors_total == 1


@responses.activate
def test_storage_http_refuses_two_location_headers() -> None:
    responses.add(
        responses.GET,
        f"{_REPO}/Release",
        status=302,
        headers=[
            ("Location", "https://cdn.example/debian/Release"),
            ("Location", "https://evil.example/debian/Release"),
        ],
    )
    storage = StorageHTTP(_REPO, redirects=CDN_POLICY)
    with pytest.raises(StorageException, match="several Location headers"):
        storage.get("Release")
    assert len(responses.calls) == 1


def _redirect_chain(hops: int) -> None:
    """Register `r0` → `r1` → … → `r<hops>`, the last answering `x`."""
    for hop in range(hops):
        _redirect(responses.GET, f"{_REPO}/r{hop}", f"/debian/r{hop + 1}")
    responses.add(responses.GET, f"{_REPO}/r{hops}", body=b"x")


@responses.activate
def test_storage_http_follows_five_redirects() -> None:
    _redirect_chain(5)
    assert StorageHTTP(_REPO, redirects=RedirectPolicy()).get("r0") == b"x"
    assert len(responses.calls) == 6


@responses.activate
def test_storage_http_refuses_a_sixth_redirect_unrequested() -> None:
    _redirect_chain(6)
    with pytest.raises(StorageException, match="refused: more than 5 redirects"):
        StorageHTTP(_REPO, redirects=RedirectPolicy()).get("r0")
    assert len(responses.calls) == 6


@responses.activate
def test_storage_http_sends_no_url_credentials_off_the_base_origin(no_netrc: None) -> None:
    _redirect(responses.GET, f"{_REPO}/f", "https://cdn.example/debian/f")
    responses.add(responses.GET, "https://cdn.example/debian/f", body=b"x")
    StorageHTTP("https://mirror:hunter2@repo.example/debian", redirects=CDN_POLICY).get("f")
    assert "Authorization" in responses.calls[0].request.headers
    assert "Authorization" not in responses.calls[1].request.headers


@responses.activate
def test_storage_http_sends_no_netrc_credentials_off_the_base_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A netrc entry for the CDN host is not sent either: `requests` would fall back to it."""
    netrc = tmp_path / "netrc"
    netrc.write_text(
        "machine repo.example login user password pass\n"
        "machine cdn.example login cdn password cdn-secret\n"
    )
    monkeypatch.setenv("NETRC", str(netrc))
    _redirect(responses.GET, f"{_REPO}/f", "https://cdn.example/debian/f")
    responses.add(responses.GET, "https://cdn.example/debian/f", body=b"x")
    StorageHTTP(_REPO, redirects=CDN_POLICY).get("f")
    assert responses.calls[0].request.headers["Authorization"] == "Basic dXNlcjpwYXNz"
    assert "Authorization" not in responses.calls[1].request.headers


@responses.activate
def test_storage_http_keeps_credentials_on_the_https_upgrade(no_netrc: None) -> None:
    _redirect(responses.GET, "http://repo.example/debian/f", f"{_REPO}/f", 301)
    responses.add(responses.GET, f"{_REPO}/f", body=b"x")
    StorageHTTP("http://mirror:hunter2@repo.example/debian", redirects=CDN_POLICY).get("f")
    expected = "Basic " + base64.b64encode(b"mirror:hunter2").decode()
    assert [c.request.headers.get("Authorization") for c in responses.calls] == [expected] * 2


@responses.activate
def test_storage_http_carries_no_cookie_across_a_redirect(no_netrc: None) -> None:
    """Hosts under one registrable domain: a session shared across hops would send the cookie."""
    _redirect(
        responses.GET,
        "https://repo.example.com/debian/f",
        "https://cdn.example.com/debian/f",
        headers={"Set-Cookie": "session=abc; Domain=example.com; Path=/"},
    )
    responses.add(responses.GET, "https://cdn.example.com/debian/f", body=b"x")
    policy = RedirectPolicy(allow=("https://cdn.example.com/debian",))
    StorageHTTP("https://repo.example.com/debian", redirects=policy).get("f")
    assert "Cookie" not in responses.calls[1].request.headers


@responses.activate
def test_storage_http_carries_no_cookie_across_a_same_host_redirect(no_netrc: None) -> None:
    _redirect(responses.GET, f"{_REPO}/f", f"{_REPO}/g", headers={"Set-Cookie": "session=abc"})
    responses.add(responses.GET, f"{_REPO}/g", body=b"x")
    StorageHTTP(_REPO, redirects=CDN_POLICY).get("f")
    assert "Cookie" not in responses.calls[1].request.headers


@responses.activate
def test_storage_http_session_keeps_no_cookie_when_shared_across_hops(
    no_netrc: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cookie rule holds in the session itself, so a pooled session keeps it too."""
    shared = storage_http._NoRedirectSession()
    monkeypatch.setattr(storage_http, "_NoRedirectSession", lambda: shared)
    _redirect(responses.GET, f"{_REPO}/f", f"{_REPO}/g", headers={"Set-Cookie": "session=abc"})
    responses.add(responses.GET, f"{_REPO}/g", body=b"x")
    StorageHTTP(_REPO, redirects=CDN_POLICY).get("f")
    assert "Cookie" not in responses.calls[1].request.headers
    assert not shared.cookies


@responses.activate
def test_storage_http_keeps_netrc_credentials_on_the_https_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    netrc = tmp_path / "netrc"
    netrc.write_text("machine repo.example login user password pass\n")
    monkeypatch.setenv("NETRC", str(netrc))
    _redirect(responses.GET, "http://repo.example/debian/f", f"{_REPO}/f", 301)
    responses.add(responses.GET, f"{_REPO}/f", body=b"x")
    StorageHTTP("http://repo.example/debian", redirects=RedirectPolicy()).get("f")
    assert [c.request.headers.get("Authorization") for c in responses.calls] == [
        "Basic dXNlcjpwYXNz"
    ] * 2


@responses.activate
def test_storage_http_sends_credentials_to_an_allowed_prefix_on_the_base_origin(
    no_netrc: None,
) -> None:
    """Credentials are scoped by origin, not by the base prefix → VALIDATION.md#http-redirects."""
    _redirect(responses.GET, f"{_REPO}/f", "https://repo.example/public/f")
    responses.add(responses.GET, "https://repo.example/public/f", body=b"x")
    policy = RedirectPolicy(allow=("https://repo.example/public",))
    StorageHTTP("https://mirror:hunter2@repo.example/debian", redirects=policy).get("f")
    assert "Authorization" in responses.calls[1].request.headers


@responses.activate
def test_storage_http_sends_every_hop_with_the_timeout_and_verification() -> None:
    _redirect(responses.GET, f"{_REPO}/f", "https://cdn.example/debian/f")
    responses.add(responses.GET, "https://cdn.example/debian/f", body=b"x")
    StorageHTTP(_REPO, redirects=CDN_POLICY).get("f")
    assert [(k["timeout"], k["verify"]) for k in _sent_kwargs()] == [(REQUEST_TIMEOUT, True)] * 2


@responses.activate
def test_storage_http_raises_a_server_error_after_a_redirect() -> None:
    _redirect(responses.GET, f"{_REPO}/f", "https://cdn.example/debian/f")
    responses.add(responses.GET, "https://cdn.example/debian/f", status=503)
    with pytest.raises(StorageException, match="503") as excinfo:
        StorageHTTP(_REPO, redirects=CDN_POLICY).get("f")
    assert not isinstance(excinfo.value, StorageNotFoundException)


@responses.activate
def test_storage_http_failure_after_a_redirect_without_a_query_chains_the_cause() -> None:
    _redirect(responses.GET, f"{_REPO}/f", "https://cdn.example/debian/f")
    responses.add(
        responses.GET, "https://cdn.example/debian/f", body=requests.ReadTimeout("timed out")
    )
    with pytest.raises(StorageException, match="failed: ReadTimeout") as excinfo:
        StorageHTTP(_REPO, redirects=CDN_POLICY).get("f")
    assert isinstance(excinfo.value.__cause__, requests.ReadTimeout)


@responses.activate
def test_storage_http_failure_after_a_redirect_never_chains_the_target_query() -> None:
    """The library's text quotes the target's query, here a bearer signature → CONFIG.md#secrets."""
    target = "https://cdn.example/debian/f?X-Amz-Signature=s3cr3t"
    _redirect(responses.GET, f"{_REPO}/f", target)
    responses.add(
        responses.GET,
        target,
        body=requests.ConnectionError(f"Max retries exceeded with url: {target}"),
    )
    with pytest.raises(StorageException, match=r"cdn\.example/debian/f\?\*\*\*") as excinfo:
        StorageHTTP(_REPO, redirects=CDN_POLICY).get("f")
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__context__ is None
    assert "s3cr3t" not in "".join(traceback.format_exception(excinfo.value))


@responses.activate
def test_storage_http_body_read_failure_after_a_redirect_never_names_the_target_query() -> None:
    """The read error stays chained (EXCEPTIONS.md#rules); its text names no query today."""
    target = "https://cdn.example/debian/f?X-Amz-Signature=s3cr3t"
    _redirect(responses.GET, f"{_REPO}/f", target)
    responses.add(
        responses.GET,
        target,
        body=io.BufferedReader(_DroppedConnection(b"head")),
        headers={"Content-Length": "100"},
    )
    with pytest.raises(StorageException, match=r"Error reading .*/debian/f\?\*\*\*") as excinfo:
        StorageHTTP(_REPO, redirects=CDN_POLICY).get("f")
    assert isinstance(excinfo.value.__cause__, requests.RequestException)
    assert "s3cr3t" not in "".join(traceback.format_exception(excinfo.value))


@responses.activate
@_READ_METHODS
def test_storage_http_streams_every_hop_and_closes_a_redirect_unread(
    method: str, verb: str
) -> None:
    """`requests` would read a redirect body to fill `Response.next`, whatever its size."""
    _redirect(verb, f"{_REPO}/f", "/debian/g")
    responses.add(verb, f"{_REPO}/g", body=b"x")
    _read(StorageHTTP(_REPO, redirects=RedirectPolicy()), method, "f")
    assert [k["stream"] for k in _sent_kwargs()] == [True, True]
    redirect = responses.calls[0].response
    assert isinstance(redirect, requests.Response)
    assert redirect.raw.tell() == 0
    assert redirect.raw.closed
    assert redirect.next is None


@responses.activate
@pytest.mark.parametrize("method", ["get_metadata", "exists"])
def test_storage_http_closes_a_streamed_head_answer(method: str) -> None:
    """A streamed `HEAD` answer holds its connection until it is closed."""
    responses.add(responses.HEAD, f"{_REPO}/f")
    getattr(StorageHTTP(_REPO), method)("f")
    answer = responses.calls[0].response
    assert isinstance(answer, requests.Response)
    assert answer.raw.closed


@responses.activate
def test_storage_http_refusal_names_the_target_and_the_reason() -> None:
    _redirect(responses.GET, f"{_REPO}/b", "https://evil.example/y")
    with pytest.raises(StorageException) as excinfo:
        StorageHTTP(_REPO, redirects=CDN_POLICY).get("b")
    assert str(excinfo.value) == (
        f"HTTP GET {_REPO}/b: redirect 302 to https://evil.example/y refused: "
        "target is outside the base URL and every allowed prefix"
    )


@responses.activate
def test_storage_http_refusal_redacts_the_target(caplog: pytest.LogCaptureFixture) -> None:
    _redirect(responses.GET, f"{_REPO}/a", "https://u:s3cr3t@evil.example/x?token=t0k3n")
    with caplog.at_level(logging.WARNING, logger="txstore"), pytest.raises(StorageException) as e:
        StorageHTTP(_REPO, redirects=CDN_POLICY).get("a")
    assert str(e.value) == (
        f"HTTP GET {_REPO}/a: redirect 302 to https://***@evil.example/x?*** refused: "
        "target carries userinfo"
    )
    assert "s3cr3t" not in caplog.text + str(e.value)
    assert "t0k3n" not in caplog.text + str(e.value)


@responses.activate
def test_storage_http_refusal_warns_once_per_target_origin_and_instance(
    caplog: pytest.LogCaptureFixture,
) -> None:
    _redirect(responses.GET, f"{_REPO}/a", "https://evil.example/x")
    _redirect(responses.GET, f"{_REPO}/b", "https://evil.example:443/y")
    _redirect(responses.GET, f"{_REPO}/c", "https://other.example/z")
    first = StorageHTTP(_REPO, redirects=CDN_POLICY)
    second = StorageHTTP(_REPO, redirects=CDN_POLICY)
    with caplog.at_level(logging.WARNING, logger="txstore"):
        for storage, key in ((first, "a"), (first, "b"), (first, "c"), (second, "a")):
            with pytest.raises(StorageException):
                storage.get(key)
    assert _warned_targets(caplog) == [
        "https://evil.example/x",
        "https://other.example/z",
        "https://evil.example/x",
    ]


@responses.activate
def test_storage_http_refusal_of_an_unresolved_target_warns_for_the_real_origin_later(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A `Location` urllib would read as a base-origin path never silences a base-origin warning."""
    _redirect(responses.GET, f"{_REPO}/a", "https:evil.example/x")
    _redirect(responses.GET, f"{_REPO}/b", "https://repo.example/other")
    storage = StorageHTTP(_REPO, redirects=CDN_POLICY)
    with caplog.at_level(logging.WARNING, logger="txstore"):
        for key in ("a", "b"):
            with pytest.raises(StorageException):
                storage.get(key)
    assert _warned_targets(caplog) == ["<unresolved>", "https://repo.example/other"]


@responses.activate
def test_storage_http_refusal_warns_once_for_every_unresolved_target(
    caplog: pytest.LogCaptureFixture,
) -> None:
    _redirect(responses.GET, f"{_REPO}/a", "https:evil.example/x")
    responses.add(responses.GET, f"{_REPO}/b", status=302)
    storage = StorageHTTP(_REPO, redirects=CDN_POLICY)
    with caplog.at_level(logging.WARNING, logger="txstore"):
        for key in ("a", "b"):
            with pytest.raises(StorageException):
                storage.get(key)
    assert _warned_targets(caplog) == ["<unresolved>"]


@responses.activate
def test_storage_http_refusal_without_a_policy_warns_too(caplog: pytest.LogCaptureFixture) -> None:
    """A caller that swallows the exception still logs the target to allow."""
    _redirect(responses.GET, f"{_REPO}/a", "https://cdn.example/debian/a")
    with caplog.at_level(logging.WARNING, logger="txstore"), pytest.raises(StorageException):
        StorageHTTP(_REPO).get("a")
    assert "redirect 302 to https://cdn.example/debian/a refused" in caplog.text


@responses.activate
def test_storage_http_refusal_caps_the_url_a_followed_hop_chose(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A followed hop makes the server's URL the current one; no line shows it whole."""
    chosen = f"{_REPO}/" + "a" * 1000
    _redirect(responses.GET, f"{_REPO}/f", chosen)
    _redirect(responses.GET, chosen, "https://evil.example/y")
    with caplog.at_level(logging.DEBUG, logger="txstore"), pytest.raises(StorageException) as e:
        StorageHTTP(_REPO, redirects=CDN_POLICY).get("f")
    assert f"HTTP GET {chosen[:256]}...: redirect 302" in str(e.value)
    assert max(len(r.getMessage()) for r in caplog.records) < 1000


@responses.activate
def test_storage_http_not_found_caps_the_url_a_followed_hop_chose() -> None:
    chosen = f"{_REPO}/" + "a" * 1000
    _redirect(responses.GET, f"{_REPO}/f", chosen)
    responses.add(responses.GET, chosen, status=404)
    with pytest.raises(StorageNotFoundException) as excinfo:
        StorageHTTP(_REPO, redirects=CDN_POLICY).get("f")
    assert str(excinfo.value) == f"HTTP object not found: {chosen[:256]}..."


@responses.activate
def test_storage_http_not_found_after_a_redirect_names_the_final_url_redacted() -> None:
    _redirect(responses.GET, f"{_REPO}/f", "https://cdn.example/debian/f?sig=s3cr3t")
    responses.add(responses.GET, "https://cdn.example/debian/f?sig=s3cr3t", status=404)
    with pytest.raises(StorageNotFoundException) as excinfo:
        StorageHTTP(_REPO, redirects=CDN_POLICY).get("f")
    assert str(excinfo.value) == "HTTP object not found: https://cdn.example/debian/f?***"


def test_storage_http_refuses_a_redirect_policy_without_tls_verification() -> None:
    with pytest.raises(ValueError, match="TLS verification"):
        StorageHTTP(_REPO, verify=False, redirects=RedirectPolicy())


def test_storage_http_defaults_to_no_redirect_policy() -> None:
    assert StorageHTTP(_REPO).redirects is None


@pytest.mark.parametrize("attribute", ["base_url", "verify", "redirects"])
def test_storage_http_settings_are_read_only(attribute: str) -> None:
    """A later assignment would bypass the checks the constructor makes → VALIDATION.md."""
    storage = StorageHTTP(_REPO, redirects=RedirectPolicy())
    with pytest.raises(AttributeError):
        setattr(storage, attribute, False)


@responses.activate
def test_storage_http_refuses_a_redirect_without_reading_its_body() -> None:
    """Without a policy too: `requests` alone would read the whole body before the refusal."""
    _redirect(responses.GET, f"{_REPO}/f", "https://evil.example/", body=b"x" * 1_000_000)
    with pytest.raises(StorageException, match="refused"):
        StorageHTTP(_REPO).get("f")
    redirect = responses.calls[0].response
    assert isinstance(redirect, requests.Response)
    assert redirect.raw.tell() == 0
    assert redirect.raw.closed


def test_storage_http_remembers_64_warned_origins() -> None:
    """The cap of the Warned origins row → VALIDATION.md#http-redirects."""
    assert storage_http._WARNED_ORIGINS_MAX == 64


@responses.activate
def test_storage_http_warns_on_every_refusal_once_the_warned_set_is_full(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("txstore.storage_http._WARNED_ORIGINS_MAX", 1)
    _redirect(responses.GET, f"{_REPO}/a", "https://a.example/")
    _redirect(responses.GET, f"{_REPO}/b", "https://b.example/")
    storage = StorageHTTP(_REPO)
    with caplog.at_level(logging.WARNING, logger="txstore"):
        for key in ("a", "b", "a", "b"):
            with pytest.raises(StorageException):
                storage.get(key)
    # `a`, remembered before the set filled, stays silent; `b` warns each time.
    assert _warned_targets(caplog) == [
        "https://a.example/",
        "https://b.example/",
        "https://b.example/",
    ]
