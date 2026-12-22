"""Exercise the real HTTP encoder against synthetic DNS, TCP and TLS."""

import io
import socket
import ssl
from threading import BoundedSemaphore, Event, get_ident
from unittest.mock import MagicMock, Mock

import pytest

from stock_copilot.watch import transport
from stock_copilot.watch.transport import post, validate_url

URL = "https://hooks.example.org:8443/events%20v1"
PUBLIC = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 8443))


@pytest.mark.parametrize("url", [
    None, "http://hooks.example.org", "https:///missing", "https://x:y@hooks.example.org",
    URL + "?", URL + "?token=key", URL + "#", URL + "#id", URL + "\n", URL + " ",
    URL + "错误", URL + "\\", URL + "%GG", "https://bad..host", "https://-bad.host",
    "https://example.org:0", "https://example.org:65536", "https://example.org:secret",
    "https://localhost", "https://127.1", "https://0x7f000001", "https://192.168.0.10",
    "https://[::1]", "https://[::ffff:127.0.0.1]", "https://[2606:4700::1111]junk",
])
def test_rejects_invalid_config_without_lookup(url, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: pytest.fail("unexpected DNS"))
    with pytest.raises(ValueError) as error:
        validate_url(url)
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("unsafe", [
    "127.0.0.1", "169.254.169.254", "10.0.0.1", "100.64.0.1", "224.0.0.1",
    "::ffff:192.168.0.1", "fc00::1", "fe80::1", "ff02::1", "fec0::1", "64:ff9b::7f00:1",
])
def test_rejects_mixed_dns_before_connecting(unsafe, monkeypatch):
    family = socket.AF_INET6 if ":" in unsafe else socket.AF_INET
    answer = (family, socket.SOCK_STREAM, 6, "", (unsafe, 8443))
    monkeypatch.setattr(socket, "getaddrinfo", Mock(return_value=[PUBLIC, answer]))
    monkeypatch.setattr(socket, "socket", lambda *a, **kw: pytest.fail("unexpected connection"))
    with pytest.raises(ValueError):
        post(URL, b"event", {}, current=lambda: True)


@pytest.fixture
def endpoint(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://localhost:5555")
    lookup = Mock(return_value=[PUBLIC])
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    raw, tls = MagicMock(), MagicMock()
    raw.__enter__.return_value = raw
    tls.__enter__.return_value = tls
    tls.makefile.return_value = io.BytesIO(b"HTTP/1.1 307 Redirect\r\nLocation: https://other.org\r\n\r\n")
    monkeypatch.setattr(socket, "socket", Mock(return_value=raw))
    steps = []

    def handshake(context, sock, *, server_hostname):
        assert sock is raw and server_hostname == "hooks.example.org"
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        raw.connect.assert_called_once_with(PUBLIC[-1])
        assert 0 < raw.settimeout.call_args.args[0] <= 5
        steps.append("TLS")
        return tls

    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", handshake)
    return lookup, tls, steps


@pytest.mark.parametrize("active", [True, False])
def test_pinned_tls_checks_current_before_post_and_does_not_redirect(active, endpoint):
    lookup, tls, steps = endpoint
    caller = get_ident()

    def current():
        assert get_ident() == caller and not tls.sendall.called
        steps.append("check")
        return active

    status = post(URL, b"event", {"webhook-id": "evt1"}, current=current)
    assert steps == ["TLS", "check"]
    assert lookup.call_count == 1 and lookup.call_args.args[:2] == ("hooks.example.org", 8443)
    wire = b"".join(c.args[0] for c in tls.sendall.call_args_list)
    if active:
        assert status == 307 and wire.count(b"POST ") == 1
        assert wire.startswith(b"POST /events%20v1 HTTP/1.1\r\nHost: hooks.example.org:8443\r\n")
        assert b"webhook-id: evt1\r\n" in wire and wire.endswith(b"\r\n\r\nevent")
    else:
        assert status == 0 and not wire


def test_dns_errors_do_not_echo_destination(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", Mock(side_effect=socket.gaierror(URL)))
    with pytest.raises(OSError) as error:
        post(URL, b"event", {}, current=lambda: True)
    assert URL not in str(error.value)


def test_stalled_dns_is_bounded_and_cannot_connect_later(monkeypatch):
    release = Event()
    slots = BoundedSemaphore(1)

    def stall(*args, **kwargs):
        release.wait(1)
        return [PUBLIC]

    lookup = Mock(side_effect=stall)
    monkeypatch.setattr(transport, "_TIMEOUT", 0.1)
    monkeypatch.setattr(transport, "_DNS_SLOTS", slots)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "socket", lambda *a, **kw: pytest.fail("unexpected connection"))
    try:
        for _ in range(2):
            with pytest.raises(OSError):
                post(URL, b"event", {}, current=lambda: True)
        assert lookup.call_count == 1
    finally:
        release.set()
        assert slots.acquire(timeout=1)


def test_fragmented_response_headers_cannot_extend_deadline(endpoint, monkeypatch):
    _, tls, _ = endpoint
    stopped = Event()

    class SlowHeaders(io.BytesIO):
        def readline(self, *args):
            if stopped.wait(0.02):
                return b""
            return super().readline(*args)

    monkeypatch.setattr(transport, "_TIMEOUT", 0.3)
    socket.socket.shutdown.side_effect = lambda sock, how: stopped.set()
    tls.makefile.return_value = SlowHeaders(b"HTTP/1.1 200 OK\r\n" + 50 * b"X: 1\r\n" + b"\r\n")
    with pytest.raises(OSError):
        post(URL, b"event", {}, current=lambda: True)
    assert tls.sendall.called and stopped.is_set()
