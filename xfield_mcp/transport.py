"""Direct, bounded HTTP/1.1; numeric peer pinned before TLS and before HTTP."""
import http.client
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from queue import Empty, Queue
from urllib.parse import urlsplit

from .adapter import ORIGIN, Download, Reply
from .common import Fault, bounded_json

API = urlsplit(ORIGIN)
JSON_LIMIT = 512 * 1024
DNS_SLOTS = threading.BoundedSemaphore(8)
V6_SPECIAL = tuple(map(ipaddress.ip_network, ("2002::/16", "2001::/32", "64:ff9b::/96", "64:ff9b:1::/48")))
API_PATH = re.compile(r"/queue/[A-Za-z0-9][A-Za-z0-9._-]{0,99}(?:/requests/[A-Za-z0-9][A-Za-z0-9._-]{0,99}(?:/status|/cancel)?)?")


def require_public(peer):
    try:
        address = ipaddress.ip_address(peer)
        if address.version == 6:
            if address.scope_id or any(address in block for block in V6_SPECIAL):
                raise ValueError
            address = address.ipv4_mapped or address
        if not address.is_global or address.is_multicast or address.is_reserved or getattr(address, "is_site_local", False):
            raise ValueError
    except ValueError:
        raise Fault("UNSAFE_ROUTE", "IP соединения XField не разрешён.") from None


def _remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _resolve(host, deadline):
    if not DNS_SLOTS.acquire(blocking=False):
        raise TimeoutError
    answers = Queue(maxsize=1)

    def resolve():
        try:
            answers.put(socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP))
        except Exception:
            answers.put(None)
        finally:
            DNS_SLOTS.release()

    threading.Thread(target=resolve, daemon=True).start()
    try:
        records = answers.get(timeout=_remaining(deadline))
    except Empty:
        raise TimeoutError from None
    if not records:
        raise OSError
    for family, _, _, _, endpoint in records:
        require_public(endpoint[0])
        if family not in (socket.AF_INET, socket.AF_INET6) or endpoint[1] != 443 or (len(endpoint) == 4 and endpoint[3]):
            raise Fault("UNSAFE_ROUTE")
    # One resolution and one connect. No fallback or connection retry on failure.
    return records[0][0], records[0][-1]


def _pairs(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate JSON key")
    return result


def _constant(_):
    raise ValueError("non-finite JSON")


def parse_json(body):
    if len(body) > JSON_LIMIT:
        raise ValueError
    data = json.loads(body.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_constant)
    bounded_json(data, chars=JSON_LIMIT, nodes=32768, depth=16)
    return data


def _retry_after(value):
    if not value or len(value) > 80:
        return 0
    if value.isascii() and value.isdecimal():
        return int(value)
    try:
        return max(0, parsedate_to_datetime(value).timestamp() - time.time())
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


def _content_length(response):
    lengths = response.headers.get_all("Content-Length", [])
    encodings = response.headers.get_all("Transfer-Encoding", [])
    if (len(lengths) > 1 or len(encodings) > 1 or lengths and encodings
            or encodings and encodings[0].lower() != "chunked"
            or lengths and not re.fullmatch(r"[0-9]{1,15}", lengths[0])):
        raise OSError("ambiguous HTTP framing")
    if lengths:
        return int(lengths[0])
    if encodings:
        return None
    if response.status in (204, 304):
        return 0
    raise OSError("unframed HTTP body")


class StrictResponse(http.client.HTTPResponse):
    def _read_and_discard_trailer(self):
        # A final zero chunk alone is not a complete message; require the final CRLF.
        for _ in range(100):
            line = self.fp.readline(8193)
            if line == b"\r\n":
                return
            if not line.endswith(b"\r\n") or len(line) > 8192:
                break
        raise http.client.IncompleteRead(b"")


class _DispatchTimeout(TimeoutError):
    """Transport deadline expired before the first socket write."""


class _DeadlineConnection(http.client.HTTPConnection):
    def __init__(self, host, before_first_write):
        super().__init__(host, 443)
        self.before_first_write = before_first_write

    def send(self, data):
        if self.before_first_write is not None:
            self.before_first_write()
            self.before_first_write = None
        return super().send(data)


class HTTPTransport:
    def __init__(self, credential, *, loopback_port=None, catalog_only=False):
        self.credential = credential
        self.catalog_only = catalog_only
        # Only Python test code supplies this, never the launcher or a profile.
        self.loopback_port = loopback_port

    @contextmanager
    def _exchange(self, host, method, target, *, headers, body=None, timeout, before_send=None, check_peer=None,
                  on_retry_after=None, prepare_send=None):
        deadline = time.monotonic() + timeout
        endpoint = (socket.AF_INET, ("127.0.0.1", self.loopback_port)) if self.loopback_port else _resolve(host, deadline)
        family, address = endpoint
        raw = socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        current = raw
        timeout_gate = threading.Lock()
        expired, interruptible = False, False

        def expire():
            nonlocal expired
            with timeout_gate:
                expired = True
                if interruptible:
                    try:
                        current.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

        def before_first_write():
            nonlocal interruptible
            # A successful PUT hook has irreversibly claimed cancellation. Its first
            # write keeps the socket timeout but cannot be suppressed by this watchdog.
            if method == "PUT" and before_send is not None:
                return
            with timeout_gate:
                if expired or time.monotonic() >= deadline:
                    raise _DispatchTimeout
                interruptible = True

        timer = threading.Timer(timeout, expire)
        timer.daemon = True
        connection = _DeadlineConnection(host, before_first_write)
        connection.auto_open = 0
        connection.response_class = StrictResponse
        try:
            raw.settimeout(_remaining(deadline))
            raw.connect(address)
            peer = raw.getpeername()
            if (ipaddress.ip_address(peer[0]) != ipaddress.ip_address(address[0]) or peer[1] != address[1]):
                raise Fault("UNSAFE_ROUTE")
            if not self.loopback_port:
                require_public(peer[0])
                if check_peer:
                    check_peer(peer[0])
                tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                tls.load_default_certs()
                current = tls.wrap_socket(raw, server_hostname=host, do_handshake_on_connect=False)
                current.settimeout(_remaining(deadline))
                current.do_handshake()
                if current.getpeername() != peer:
                    raise Fault("UNSAFE_ROUTE")
            connection.sock = current
            if prepare_send is not None:
                prepare_send()
            current.settimeout(_remaining(deadline))
            timer.interval = _remaining(deadline)
            timer.start()
            if before_send is not None and not before_send():
                yield None
                return
            try:
                connection.request(method, target, body=body, headers=headers)
            except _DispatchTimeout:
                if method != "POST":
                    raise
                # None means no write was attempted, even if the service hook approved it.
                yield None
                return
            with timeout_gate:
                if expired:
                    raise TimeoutError
                interruptible = True
            response = connection.getresponse()
            with response:
                # Publish the delay before any body I/O, even if the exchange later fails.
                if on_retry_after is not None and (delay := _retry_after(response.getheader("Retry-After"))):
                    on_retry_after(delay)
                _remaining(deadline)
                yield response
        except (OSError, http.client.HTTPException):
            raise OSError("HTTP exchange incomplete") from None
        finally:
            timer.cancel()
            connection.close()
            current.close()
            raw.close()

    def request(self, request, *, timeout, attempt=None, before_send=None, on_retry_after=None):
        path, method = request.path, request.method
        queue_path = not self.catalog_only and API_PATH.fullmatch(path)
        allowed = ((method == "GET" and (path in ("/models?kind=image", "/models?kind=video")
                                          or queue_path and "/requests/" in path and not path.endswith("/cancel")))
                   or (method == "POST" and queue_path and "/requests/" not in path)
                   or (method == "PUT" and queue_path and path.endswith("/cancel")))
        if request.origin != ORIGIN or not allowed or method != "POST" and request.body:
            raise Fault("UNSAFE_ROUTE")
        headers = {"Accept": "application/json", "Connection": "close", "Accept-Encoding": "identity"}
        # Resolve and authenticate TLS before retrieving the key and building Authorization.
        def authorize():
            key = self.credential()
            if not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,4096}", key):
                raise Fault("KEY_REQUIRED", "Нет выделенного ключа XField.")
            headers["Authorization"] = "Bearer " + key

        if method == "POST":
            headers["Content-Type"] = "application/json"
        with self._exchange(API.hostname, method, API.path + path, headers=headers, body=request.body or None,
                            timeout=timeout, prepare_send=authorize, before_send=before_send,
                            on_retry_after=on_retry_after) as response:
            if response is None:
                return None
            after = _retry_after(response.getheader("Retry-After"))
            length = _content_length(response)
            if length is not None and length > JSON_LIMIT:
                raise OSError("HTTP body limit exceeded")
            body = response.read(JSON_LIMIT + 1)
            if len(body) > JSON_LIMIT or length is not None and len(body) != length:
                raise OSError("incomplete or oversized HTTP body")
            if not 200 <= response.status < 300:
                return Reply(response.status, None, after)
            try:
                data = parse_json(body) if body else None
            except (ValueError, UnicodeError, RecursionError):
                raise ValueError("invalid XField response") from None
            return Reply(response.status, data, after)

    def download(self, url, *, check_peer, timeout, before_send=None, on_retry_after=None):
        if self.catalog_only:
            raise Fault("UNSAFE_ROUTE")
        target = urlsplit(url)
        path = target.path + ("?" + target.query if target.query else "")
        manager = self._exchange(target.hostname, "GET", path, headers={"Connection": "close", "Accept-Encoding": "identity"},
                                 timeout=timeout, before_send=before_send, check_peer=check_peer,
                                 on_retry_after=on_retry_after)
        response = manager.__enter__()
        try:
            if response is None:
                manager.__exit__(None, None, None)
                return None
            length = _content_length(response) if response.status == 200 else None

            def chunks():
                try:
                    yield from iter(lambda: response.read1(64 * 1024), b"")
                except (OSError, http.client.HTTPException):
                    raise Fault("INVALID_RESULT", "HTTP-поток результата оборвался.",
                                "Повторите fetch по тому же job_id, не отправляйте новый запрос генерации.") from None

            return Download(response.status, response.getheader("Content-Type", "").partition(";")[0].strip().lower(),
                            length, chunks(),
                            _retry_after(response.getheader("Retry-After")), lambda: manager.__exit__(None, None, None))
        except BaseException:
            manager.__exit__(None, None, None)
            raise
