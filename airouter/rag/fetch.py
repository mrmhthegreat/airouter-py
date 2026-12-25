"""Adding a web page by address, guarded against requests into the operator's own network."""
from __future__ import annotations

import html
import ipaddress
import os
import re
import socket
import time
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

import requests
import urllib3
from requests.adapters import HTTPAdapter

from .base import MAX_FILE_BYTES, BadInputError, DisabledError, TooBigError, UnsupportedFileError
from .parse import TITLE_RE

FETCH_TIMEOUT = 25.0
MAX_REDIRECTS = 5
USER_AGENT = "airouter-knowledge/1.0 (+https://github.com/mrmhthegreat/airouter-py)"


class BlockedAddressError(Exception):
    def __init__(self) -> None:
        super().__init__("that address is inside a private network and is blocked (the operator can allow it)")


@dataclass
class FetchOptions:
    """Controls adding pages by address. The server fetches pages on behalf of callers, so by default it refuses
    addresses inside your own network."""

    disabled: bool = False       # refuse every address
    allow_private: bool = False  # also allow loopback, private and link-local addresses (an intranet wiki)
    timeout: float = FETCH_TIMEOUT


@dataclass
class Fetched:
    name: str     # a file name that tells the parser what the content is
    data: bytes
    source: str   # the final address, after redirects


_BLOCKED_V4 = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24",
    "192.168.0.0/16", "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4")]
_BLOCKED_V6 = [ipaddress.ip_network(n) for n in (
    "::/96",           # IPv4-compatible (deprecated), loopback, unspecified
    "64:ff9b:1::/48",  # local NAT64
    "2001::/32",       # Teredo
    "fc00::/7", "fe80::/10", "fec0::/10", "ff00::/8")]
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_6TO4 = ipaddress.ip_network("2002::/16")


def blocked_ip(address: str) -> bool:
    """Whether an address must not be fetched: loopback, private ranges, link-local (including the
    169.254.169.254 cloud metadata service), carrier-grade NAT, multicast and reserved addresses, and IPv6 forms
    that wrap an IPv4 address (NAT64, 6to4, Teredo, IPv4-compatible)."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return blocked_ip(str(ip.ipv4_mapped))
        # An address that carries an IPv4 address must be judged by that one, or a name could point at the
        # metadata service through a translation prefix.
        if ip in _NAT64:
            return blocked_ip(str(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)))
        if ip in _6TO4:
            return blocked_ip(str(ipaddress.IPv4Address((int(ip) >> 80) & 0xFFFFFFFF)))
        return any(ip in n for n in _BLOCKED_V6)
    return any(ip in n for n in _BLOCKED_V4)


def _connect(host: str, port: int, timeout, allow_private: bool) -> socket.socket:
    """Resolve ``host`` and connect. The check is made on the address that is really being connected to, so a name
    that points inside the network (or changes its answer between lookups) cannot get past it."""
    err: OSError = OSError("no address found")
    for family, kind, proto, _, addr in socket.getaddrinfo(host.strip("[]"), port, type=socket.SOCK_STREAM):
        if not allow_private and blocked_ip(str(addr[0])):
            raise BlockedAddressError()
        s = socket.socket(family, kind, proto)
        try:
            s.settimeout(timeout if isinstance(timeout, (int, float)) else 10.0)
            s.connect(addr)
            return s
        except OSError as e:
            s.close()
            err = e
    raise err


class _GuardedAdapter(HTTPAdapter):
    def __init__(self, allow_private: bool) -> None:
        self._allow_private = allow_private
        super().__init__(max_retries=0)

    def init_poolmanager(self, *args, **kwargs) -> None:
        super().init_poolmanager(*args, **kwargs)
        allow = self._allow_private

        class Plain(urllib3.connection.HTTPConnection):
            def _new_conn(self):
                return _new_conn(self, allow)

        class Tls(urllib3.connection.HTTPSConnection):
            def _new_conn(self):
                return _new_conn(self, allow)

        class PlainPool(urllib3.HTTPConnectionPool):
            ConnectionCls = Plain

        class TlsPool(urllib3.HTTPSConnectionPool):
            ConnectionCls = Tls

        self.poolmanager.pool_classes_by_scheme = {"http": PlainPool, "https": TlsPool}


def _new_conn(conn, allow_private: bool) -> socket.socket:
    try:
        return _connect(conn.host, conn.port, conn.timeout, allow_private)
    except socket.timeout as e:
        raise urllib3.exceptions.ConnectTimeoutError(conn, f"connection to {conn.host} timed out") from e
    except OSError as e:
        raise urllib3.exceptions.NewConnectionError(conn, f"could not connect: {e}") from e


_EXT = {
    "text/html": ".html", "application/xhtml+xml": ".html", "": ".html", "text/plain": ".txt", "text/markdown": ".md",
    "text/x-markdown": ".md", "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
}


def fetch(o: FetchOptions, url: str) -> Fetched:
    """Download one page. Only http and https are allowed; the answer must be a page or document type and no larger
    than the file limit."""
    if o.disabled:
        raise DisabledError("this feature is switched off on this server: adding pages by address is off")
    url = (url or "").strip()
    try:
        u = urlsplit(url)
        host = u.hostname
        _ = u.port
    except ValueError:
        u, host = None, None
    if u is None or u.scheme not in ("http", "https") or not host:
        raise BadInputError("url must be a full http:// or https:// address")
    if "@" in u.netloc:
        raise BadInputError("addresses with a user name or password are not allowed")
    timeout = o.timeout or FETCH_TIMEOUT
    deadline = time.monotonic() + timeout
    s = requests.Session()
    s.trust_env = False  # never through a proxy taken from the environment: that would skip the check
    s.max_redirects = MAX_REDIRECTS
    s.mount("http://", _GuardedAdapter(o.allow_private))
    s.mount("https://", _GuardedAdapter(o.allow_private))
    try:
        with s, s.get(url, stream=True, timeout=(10, min(20.0, timeout)), headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,text/plain,text/markdown,application/pdf;q=0.9,*/*;q=0.1",
        }) as resp:
            if resp.status_code // 100 != 2:
                raise BadInputError(f"{u.netloc} answered with status {resp.status_code}")
            buf = bytearray()
            for piece in resp.iter_content(64 << 10):
                buf += piece
                if len(buf) > MAX_FILE_BYTES:
                    raise TooBigError(f"the page is larger than {MAX_FILE_BYTES >> 20} MB")
                if time.monotonic() > deadline:
                    raise BadInputError(f"{u.netloc} took too long to answer")
            data, final, ctype = bytes(buf), resp.url, resp.headers.get("Content-Type", "")
    except BlockedAddressError as e:
        raise BadInputError(str(e)) from None
    except requests.TooManyRedirects:
        raise BadInputError(f"could not fetch {u.netloc}: too many redirects") from None
    except (requests.exceptions.InvalidSchema, requests.exceptions.InvalidURL):
        raise BadInputError(f"could not fetch {u.netloc}: redirected to an address that is not http or https") from None
    except requests.Timeout:
        raise BadInputError(f"{u.netloc} took too long to answer") from None
    except (requests.RequestException, UnicodeError) as e:
        raise BadInputError(f"could not fetch {u.netloc}: {_short(e)}") from None
    ct = ctype.split(";", 1)[0].strip().lower()
    f = urlsplit(final)
    ext = _EXT.get(ct)
    if ext is None:
        raise UnsupportedFileError(f"unsupported file type: {f.netloc} is {ct}, which cannot be read "
                                   "(pages, text, Markdown, PDF and Word files can)")
    head = data[:1024].lower()
    if ct == "" and not any(t in head for t in (b"<html", b"<!doctype html", b"<body", b"<p>")):  # no type given
        ext = ".pdf" if data.startswith(b"%PDF-") else ".txt"
    name = ""
    if ext == ".html":
        m = TITLE_RE.search(data[:64 << 10].decode("utf-8", "replace"))
        if m:
            name = " ".join(html.unescape(m.group(1)).split())
    if not name:
        name = os.path.splitext(unquote(f.path.rstrip("/").rsplit("/", 1)[-1]))[0] or f.netloc
    name = re.sub(r"[/\\]", "-", name.replace("\0", ""))[:90]
    return Fetched(name + ext, data, final)


def _short(e: Exception) -> str:
    """The cause without the internals of the HTTP library."""
    text = str(e)
    m = re.search(r"could not connect: (.*?)(?:'\)|\"\)|$)", text)
    if m:
        return m.group(1)
    if isinstance(e, requests.exceptions.SSLError):
        return "the secure connection failed (certificate problem)"
    return "the connection failed" if isinstance(e, requests.ConnectionError) else text[:200]
