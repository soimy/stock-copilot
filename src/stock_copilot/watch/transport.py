"""One HTTPS POST to the operator's configured endpoint, without proxies or redirects."""

import re
import socket
import ssl
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import suppress
from http.client import HTTPException, HTTPSConnection
from ipaddress import IPv6Address, ip_address
from threading import BoundedSemaphore, Thread, Timer
from time import monotonic

_TIMEOUT = 5.0
_DNS_SLOTS = BoundedSemaphore(4)

_INVALID = "Webhook 必须使用有效的公网 HTTPS 地址"
_ENDPOINT = re.compile(
    r"https://(\[[a-f\d]{0,4}:[a-f\d:.]+\]|[a-z\d.-]+)(?::(\d{1,5}))?"
    r"(/(?:[a-z\d._~!$&'()*+,;=:@/-]|%[a-f\d]{2})*)?",
    re.ASCII | re.IGNORECASE,
)
_DOMAIN = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?"
)


def _require_public(host: str) -> None:
    try:
        ip = ip_address(host)
    except ValueError:
        raise ValueError(_INVALID) from None
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        raise ValueError(_INVALID)
    if isinstance(ip, IPv6Address) and (
        ip.is_site_local or ip.ipv4_mapped or ip.sixtofour or ip.teredo
    ):
        raise ValueError(_INVALID)


def validate_url(url: str) -> tuple[str, int, str]:
    """Check configuration offline. DNS answers are checked at delivery time."""
    match = _ENDPOINT.fullmatch(url) if isinstance(url, str) else None
    if not match:
        raise ValueError(_INVALID)
    authority, port, path = match.groups()
    host = authority.strip("[]").lower()
    port = int(port or 443)
    if not 0 < port <= 65535 or len(host) > 253 or host.endswith((".localhost", ".local")):
        raise ValueError(_INVALID)
    if not _DOMAIN.fullmatch(host):
        _require_public(host)
    return host, port, path or "/"


def _remaining(deadline: float) -> float:
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _resolve(host: str, port: int, deadline: float):
    # getaddrinfo has no timeout. A late resolver holds its slot and cannot send anything.
    answers = Future()

    def lookup():
        try:
            answers.set_result(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except Exception as exc:
            answers.set_exception(exc)
        finally:
            _DNS_SLOTS.release()

    if not _DNS_SLOTS.acquire(blocking=False):
        raise TimeoutError
    try:
        Thread(target=lookup, daemon=True, name="watch-dns").start()
    except RuntimeError:
        _DNS_SLOTS.release()
        raise OSError from None
    return answers.result(timeout=_remaining(deadline))


def _interrupt(tls):
    # Interrupt the underlying socket without unwrapping TLS in a concurrent write.
    with suppress(OSError):
        socket.socket.shutdown(tls, socket.SHUT_RDWR)


def post(url: str, body: bytes, headers: dict, *, current: Callable[[], bool]) -> int:
    deadline = monotonic() + _TIMEOUT
    host, port, path = validate_url(url)
    try:
        answers = _resolve(host, port, deadline)
        if not answers:
            raise ValueError(_INVALID)
        for *_, address in answers:
            _require_public(address[0])
        # Pin the checked address for TCP, retaining the original host for TLS and HTTP.
        family, kind, _, _, address = answers[0]
        context = ssl.create_default_context()
        with socket.socket(family, kind) as raw:
            raw.settimeout(_remaining(deadline))
            raw.connect(address)
            raw.settimeout(_remaining(deadline))
            with context.wrap_socket(raw, server_hostname=host) as tls:
                conn = HTTPSConnection(host, port, context=context)
                conn.sock = tls
                watchdog = Timer(_remaining(deadline), _interrupt, args=(tls,))
                watchdog.start()
                try:
                    if not current():
                        return 0
                    tls.settimeout(_remaining(deadline))
                    conn.request("POST", path, body, headers)
                    with conn.getresponse() as response:
                        _remaining(deadline)
                        return response.status
                finally:
                    watchdog.cancel()
                    watchdog.join()
    except (OSError, HTTPException):
        raise OSError("Webhook 投递失败") from None
