"""Guarded downloads for addresses that come from feeds and server admins.

Feed URLs, entry links and image URLs come from strangers: anyone can add the
bot and give it a feed, and a feed's author picks its entry links. The bot runs
next to the database, the panel and the host's home network, so these
downloads may only reach public internet addresses, and none is read into
memory past a size limit:

- public_session(): an aiohttp session whose resolver drops private, loopback,
  link-local and reserved addresses, so no connection reaches them, redirects
  included (each connection is resolved through it), and that refuses a URL
  whose host is such an address written as an IP (aiohttp doesn't resolve
  those), or whose scheme isn't http(s): the request's URL when it starts, and
  every redirect's target before it's followed (aiohttp's request-start hook
  runs once per request, not per redirect).
- get_page(): the same rules for the blocking article-page lookup
  (core.feeds_thumbnails). It connects to the address it checked (no second
  DNS lookup), follows at most MAX_REDIRECTS redirects, each checked again,
  and takes `timeout` seconds in all, however slowly the server answers.
- read_capped(): an aiohttp response's body, refused past a limit (counted
  after decompression).

A refusal is BlockedAddress or TooLarge; refusal(exc) gives its text for the
Log, Post latest and /feeds (the same text whether anything listens at a
private address or not, so it can't be used to map a network).
"""

from __future__ import annotations

import ipaddress
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urljoin, urlsplit, urlunsplit

import aiohttp
import urllib3
import urllib3.connection
from aiohttp.abc import AbstractResolver
from aiohttp.resolver import DefaultResolver
from yarl import URL

FEED_MAX_BYTES = 10 * 1024 * 1024   # a feed, and the /feeds preview's feed
PAGE_MAX_BYTES = 2 * 1024 * 1024    # an article page: read this much, ignore the rest
MAX_REDIRECTS = 5
_CHUNK = 64 * 1024


class BlockedAddress(OSError):
    """The URL isn't http(s), or its host isn't a public internet address."""


class TooLarge(ValueError):
    """A download passed its size limit."""


def _mb(limit: int) -> str:
    return f"{limit / (1024 * 1024):g} MB"


def is_public(address: str) -> bool:
    """A public internet address: not private (Docker networks, home LANs),
    loopback, link-local, multicast or reserved."""
    try:
        ip = ipaddress.ip_address(str(address).split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def _not_public(host: str) -> BlockedAddress:
    return BlockedAddress(f"{host} isn't a public internet address; "
                          "the bot only fetches feeds and pages from the public internet")


def check_url(url: Any) -> None:
    """Raise BlockedAddress unless the URL is http(s) and its host isn't a
    non-public IP address. (Host names are checked when they are resolved.)"""
    parts = urlsplit(str(url))
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise BlockedAddress(f"only http:// and https:// URLs are fetched, not {str(url)[:100]!r}")
    try:
        ipaddress.ip_address(parts.hostname.split("%", 1)[0])
    except ValueError:
        return  # a name: PublicResolver / _public_addresses check what it resolves to
    if not is_public(parts.hostname):
        raise _not_public(parts.hostname)


class PublicResolver(AbstractResolver):
    """aiohttp resolver that keeps public addresses only (none: BlockedAddress)."""

    def __init__(self) -> None:
        self._resolver = DefaultResolver()

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET):
        infos = await self._resolver.resolve(host, port, family)
        public = [info for info in infos if is_public(info["host"])]
        if not public:
            raise _not_public(host)
        return public

    async def close(self) -> None:
        await self._resolver.close()


async def _check_request(session, context, params) -> None:
    check_url(params.url)


async def _check_redirect(session, context, params) -> None:
    """The redirect's target, before aiohttp follows it."""
    headers = params.response.headers
    location = headers.get("Location") or headers.get("URI")
    if not location:
        return
    try:
        target = params.url.join(URL(location))
    except ValueError:
        return  # aiohttp refuses it itself (InvalidUrlRedirectClientError)
    check_url(target)


def public_session(**kwargs: Any) -> aiohttp.ClientSession:
    """An aiohttp session that only reaches public internet addresses."""
    trace = aiohttp.TraceConfig()
    trace.on_request_start.append(_check_request)
    trace.on_request_redirect.append(_check_redirect)
    return aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=PublicResolver()),
                                 trace_configs=[trace], **kwargs)


async def read_capped(response: Any, limit: int) -> bytes:
    """The body of an aiohttp response, or TooLarge once it passes `limit` bytes."""
    length = response.content_length
    if length is not None and length > limit:
        raise TooLarge(f"the response is larger than the {_mb(limit)} limit")
    data = bytearray()
    async for chunk in response.content.iter_chunked(_CHUNK):
        data += chunk
        if len(data) > limit:
            raise TooLarge(f"the response is larger than the {_mb(limit)} limit")
    return bytes(data)


def refusal(exc: BaseException) -> Optional[str]:
    """The guard's reason if `exc` is (or wraps) one of its refusals, else None.
    aiohttp wraps a resolver's error in ClientConnectorDNSError (.os_error)."""
    for err in (exc, getattr(exc, "os_error", None), exc.__cause__):
        if isinstance(err, (BlockedAddress, TooLarge)):
            return str(err)
    return None


# ── Blocking page fetch (the article-page og:image lookup runs in a thread) ──

@dataclass
class Page:
    url: str
    status: int
    headers: Any      # case-insensitive (urllib3's HTTPHeaderDict)
    text: str

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise OSError(f"HTTP {self.status} for {self.url}")


def _public_addresses(host: str, port: int) -> list[str]:
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        pass
    else:
        if not is_public(host):
            raise _not_public(host)
        return [host]
    addresses: list[str] = []
    for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        address = str(info[4][0]).split("%", 1)[0]
        if is_public(address) and address not in addresses:
            addresses.append(address)
    if not addresses:
        raise _not_public(host)
    return addresses


def _decode(body: bytes, content_type: str) -> str:
    charset = "utf-8"
    for part in content_type.split(";")[1:]:
        key, _, value = part.strip().partition("=")
        if key.lower() == "charset" and value:
            charset = value.strip("\"' ")
    try:
        return body.decode(charset, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def get_page(url: str, headers: Optional[dict] = None, timeout: float = 10.0,
             max_bytes: int = PAGE_MAX_BYTES) -> Page:
    """GET a page from the public internet: at most `max_bytes` of its body
    (the rest is ignored), `timeout` seconds in all, redirects checked again.
    At the deadline the connection is cut (_Cutoff), mid-handshake or mid-header
    too, so a server that sends a byte at a time can't hold the thread: a body
    cut short is returned as far as it came, anything earlier raises TimeoutError.
    Raises BlockedAddress, or OSError / urllib3 errors when it can't be fetched."""
    deadline = time.monotonic() + timeout
    for _ in range(MAX_REDIRECTS + 1):
        check_url(url)
        parts = urlsplit(url)
        host, https = parts.hostname, parts.scheme == "https"
        port = parts.port or (443 if https else 80)
        addresses = _public_addresses(host, port)
        name = f"[{host}]" if ":" in host else host
        send = {**(headers or {}),
                "Host": name if parts.port in (None, 443 if https else 80) else f"{name}:{port}"}
        path = urlunsplit(("", "", parts.path or "/", parts.query, ""))
        sock = _connect(addresses, port, host, deadline)
        cutoff = _Cutoff(sock, deadline)
        conn = None
        try:
            try:
                if https:
                    # TLS checks the certificate against the host name (SNI too).
                    sock = _tls_context().wrap_socket(sock, server_hostname=host,
                                                      do_handshake_on_connect=False)
                    cutoff.watch(sock)
                    sock.do_handshake()
                conn = urllib3.connection.HTTPConnection(host, port, timeout=_left(deadline))
                conn.sock = sock
                conn.request("GET", path, headers=send, preload_content=False)
                response = conn.getresponse()
            except Exception as exc:
                if cutoff.fired:
                    raise TimeoutError(f"{host} didn't answer within {timeout:g} s") from exc
                raise
            location = response.headers.get("location")
            if response.status in (301, 302, 303, 307, 308) and location:
                url = urljoin(url, location)
                continue
            body = bytearray()
            try:
                for chunk in response.stream(_CHUNK, decode_content=True):
                    body += chunk
                    if len(body) >= max_bytes:
                        break
            except Exception:
                if not cutoff.fired:
                    raise
            return Page(url=url, status=response.status, headers=response.headers,
                        text=_decode(bytes(body[:max_bytes]), response.headers.get("content-type", "")))
        finally:
            cutoff.stop()
            (conn or sock).close()
    raise OSError(f"more than {MAX_REDIRECTS} redirects")


def _left(deadline: float) -> float:
    return max(0.5, deadline - time.monotonic())


def _connect(addresses: list[str], port: int, host: str, deadline: float) -> socket.socket:
    """A TCP connection to the first of up to 3 checked addresses that accepts."""
    last: Optional[Exception] = None
    for address in addresses[:3]:
        try:
            sock = socket.create_connection((address, port), timeout=min(5.0, _left(deadline)))
        except OSError as exc:
            last = exc
            continue
        sock.settimeout(_left(deadline))  # each read; _Cutoff limits the total
        return sock
    raise last if last else OSError(f"couldn't connect to {host}")


_tls: Optional[ssl.SSLContext] = None


def _tls_context() -> ssl.SSLContext:
    """Certificates and host names checked, the system's trusted CAs."""
    global _tls
    if _tls is None:
        _tls = ssl.create_default_context()
    return _tls


class _Cutoff:
    """Shuts a connection down at the deadline, from a timer thread: a read
    blocked on it (TLS handshake, headers, body) then ends with an error, and
    `fired` says why. watch() follows the socket when TLS wraps it; stop() before
    closing, after which the timer touches nothing."""

    def __init__(self, sock: socket.socket, deadline: float):
        self.fired = False
        self._sock: Optional[socket.socket] = sock
        self._lock = threading.Lock()
        self._timer = threading.Timer(max(0.0, deadline - time.monotonic()), self._fire)
        self._timer.daemon = True
        self._timer.start()

    def _fire(self) -> None:
        with self._lock:
            self.fired = True
            self._cut()

    def _cut(self) -> None:
        if self._sock is not None:
            try:
                # socket.socket's own shutdown, not SSLSocket's (which also
                # drops its TLS state while another thread may be reading).
                socket.socket.shutdown(self._sock, socket.SHUT_RDWR)
            except OSError:
                pass

    def watch(self, sock: socket.socket) -> None:
        with self._lock:
            self._sock = sock
            if self.fired:
                self._cut()

    def stop(self) -> None:
        self._timer.cancel()
        with self._lock:
            self._sock = None
