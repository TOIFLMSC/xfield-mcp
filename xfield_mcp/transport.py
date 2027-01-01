"""Direct, bounded HTTP/1.1; numeric peer pinned before TLS and before HTTP."""
import http.client
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
from contextlib import contextmanager, nullcontext
from email.utils import parsedate_to_datetime
from queue import Empty, Queue
from urllib.parse import urlsplit

from .adapter import ORIGIN, Download, Reply, delivery_target
from .catalog import CatalogNumber
from .common import Fault, bounded_json

API = urlsplit(ORIGIN)
CATALOG_PATHS = ("/models?kind=image", "/models?kind=video")
JSON_LIMIT = 512 * 1024
DNS_SLOTS = threading.BoundedSemaphore(8)
API_PATH = re.compile(r"/queue/[A-Za-z0-9][A-Za-z0-9._-]{0,99}(?:/requests/[A-Za-z0-9][A-Za-z0-9._-]{0,99}(?:/status|/cancel)?)?")
FAKE_IP = ipaddress.IPv4Network("198.18.0.0/15")
V4_SPECIAL = ipaddress.IPv4Network("192.0.0.0/24")
V6_UNICAST = ipaddress.IPv6Network("2000::/3")
V6_SPECIAL = tuple(map(ipaddress.IPv6Network, ("2001::/23", "2002::/16", "3fff::/20")))


class DNSFailure(OSError):
    """The resolver did not supply a usable numeric endpoint within the deadline."""


class TLSFailure(OSError):
    """TLS setup or authenticated handshake failed before any HTTP write."""


class InvalidHTTPResponse(OSError):
    """Rejected HTTP framing; retain the transport I/O exception category."""


class InvalidJSONResponse(ValueError):
    """A response body failed the existing JSON validation."""


def _remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _external_address(ip):
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.version == 4:
        return ip in FAKE_IP or ip.is_global and not ip.is_multicast and ip not in V4_SPECIAL
    # Native global unicast only: no local, compatible, NAT64 or transition addresses.
    return ip.is_global and ip in V6_UNICAST and not any(ip in network for network in V6_SPECIAL)


def _resolve(host, deadline, *, external_only=False):
    if not DNS_SLOTS.acquire(blocking=False):
        raise DNSFailure("DNS resolver is busy")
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
    except (Empty, TimeoutError):
        raise DNSFailure("DNS deadline exceeded") from None
    if not records:
        raise DNSFailure("DNS lookup failed")
    try:
        for family, _, _, _, endpoint in records:
            ip = ipaddress.ip_address(endpoint[0])
            if not (endpoint[1] == 443 and (
                    family == socket.AF_INET and len(endpoint) == 2 and ip.version == 4
                    or family == socket.AF_INET6 and len(endpoint) == 4 and ip.version == 6
                    and not ip.scope_id and endpoint[3] == 0)):
                raise ValueError
            if external_only and not _external_address(ip):
                raise Fault("UNSAFE_DELIVERY", "Адрес выдачи не разрешён.")
    except (IndexError, TypeError, ValueError):
        raise DNSFailure("Invalid DNS endpoint") from None
    # One resolution and one connect. No fallback or connection retry on failure.
    return records[0][0], records[0][-1]


def _connect(host, deadline, *, loopback_port=None, cancelled=None, external_only=False):
    # Resolve once and connect directly to that numeric answer; authenticate the original hostname below.
    family, address = ((socket.AF_INET, ("127.0.0.1", loopback_port)) if loopback_port
                       else _resolve(host, deadline, external_only=external_only))
    raw = current = socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
    try:
        if cancelled is not None and cancelled():
            raise Fault("SESSION_ENDED")
        raw.settimeout(_remaining(deadline))
        raw.connect(address)
        peer = raw.getpeername()
        if (ipaddress.ip_address(peer[0]) != ipaddress.ip_address(address[0]) or peer[1] != address[1]
                or peer[3:] != address[3:]):
            raise Fault("UNSAFE_ROUTE")
        if not loopback_port:
            try:
                tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                tls.load_default_certs()
                current = tls.wrap_socket(raw, server_hostname=host, do_handshake_on_connect=False)
                if cancelled is not None and cancelled():
                    raise Fault("SESSION_ENDED")
                current.settimeout(_remaining(deadline))
                current.do_handshake()
            except OSError:
                raise TLSFailure("TLS authentication failed") from None
            if current.getpeername() != peer:
                raise Fault("UNSAFE_ROUTE")
        _remaining(deadline)
        return current
    except BaseException:
        current.close()
        raise


def _pairs(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate JSON key")
    return result


def _constant(_):
    raise ValueError("non-finite JSON")


def parse_json(body, *, catalog=False):
    if len(body) > JSON_LIMIT:
        raise ValueError
    data = json.loads(body.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_constant,
                      parse_float=CatalogNumber if catalog else float)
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
        raise InvalidHTTPResponse("ambiguous HTTP framing")
    if lengths:
        return int(lengths[0])
    if encodings:
        return None
    if response.status in (204, 304):
        return 0
    raise InvalidHTTPResponse("unframed HTTP body")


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
    # _connect handles TLS; the HTTP writer still needs the HTTPS default for Host.
    default_port = http.client.HTTPS_PORT

    def __init__(self, host, before_first_write, post_guard):
        super().__init__(host, self.default_port)
        self.before_first_write = before_first_write
        self.post_guard = post_guard

    def send(self, data):
        if self.before_first_write is None:
            return super().send(data)
        # Guard only the headers, never the media upload or the wait for the reply.
        with self.post_guard() if self.post_guard is not None else nullcontext():
            self.before_first_write()
            self.before_first_write = None
            return super().send(data)


class HTTPTransport:
    def __init__(self, credential, *, loopback_port=None, catalog_only=False, catalog_credential_guard=None):
        if catalog_credential_guard is not None and not catalog_only:
            raise ValueError("credential guard requires a catalog-only transport")
        self.credential = credential
        self.catalog_only = catalog_only
        self.catalog_credential_guard = catalog_credential_guard
        self.api_responded = False
        # Only Python test code supplies this, never the launcher or a profile.
        self.loopback_port = loopback_port

    def probe_delivery(self, host, *, timeout, cancelled=None):
        """Authenticate TLS on 443 for a hostname already validated against profile.hosts."""
        with _connect(host, time.monotonic() + timeout, cancelled=cancelled):
            pass  # No HTTP exchange, even on a catalog-only instance or with the HTTP test seam.

    @contextmanager
    def _exchange(self, host, method, target, *, headers, body=None, timeout, before_send=None,
                  on_retry_after=None, prepare_send=None, send_guard=None, post_guard=None, api_request=False,
                  external_only=False):
        deadline = time.monotonic() + timeout
        current = None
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
        connection = _DeadlineConnection(host, before_first_write, post_guard)
        connection.auto_open = 0
        connection.response_class = StrictResponse
        try:
            current = _connect(host, deadline, loopback_port=self.loopback_port, external_only=external_only)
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
                # HTTPConnection.request only writes. Never keep the guard during getresponse() or body reads.
                with send_guard() if send_guard is not None else nullcontext():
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
            if api_request:
                self.api_responded = True
            with response:
                # Publish the delay before any body I/O, even if the exchange later fails.
                if on_retry_after is not None and (delay := _retry_after(response.getheader("Retry-After"))):
                    on_retry_after(delay)
                _remaining(deadline)
                yield response
        except (DNSFailure, TLSFailure):
            raise
        except http.client.RemoteDisconnected:
            raise OSError("HTTP exchange incomplete") from None
        except (InvalidHTTPResponse, http.client.BadStatusLine, http.client.LineTooLong, http.client.UnknownProtocol):
            raise InvalidHTTPResponse("HTTP exchange incomplete") from None
        except (OSError, http.client.HTTPException):
            raise OSError("HTTP exchange incomplete") from None
        finally:
            timer.cancel()
            connection.close()
            if current is not None:
                current.close()

    def request(self, request, *, timeout, attempt=None, before_send=None, on_retry_after=None, post_guard=None):
        path, method = request.path, request.method
        queue_path = not self.catalog_only and API_PATH.fullmatch(path)
        allowed = ((method == "GET" and (path in CATALOG_PATHS
                                          or queue_path and "/requests/" in path and not path.endswith("/cancel")))
                   or (method == "POST" and queue_path and "/requests/" not in path)
                   or (method == "PUT" and queue_path and path.endswith("/cancel")))
        if request.origin != ORIGIN or not allowed or method != "POST" and request.body:
            raise Fault("UNSAFE_ROUTE")
        headers = {"Accept": "application/json", "Connection": "close", "Accept-Encoding": "identity"}
        # Resolve and authenticate TLS before retrieving the key and building Authorization.
        def authorize(key):
            if not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,4096}", key):
                raise Fault("KEY_REQUIRED", "Нет выделенного ключа XField.")
            headers["Authorization"] = "Bearer " + key

        credential_guard = self.catalog_credential_guard
        if credential_guard is not None:
            self.credential()  # Fail on a stale revision before DNS without holding the guard over network setup.

        @contextmanager
        def authorize_write():
            with credential_guard() as key:
                authorize(key)
                yield

        if method == "POST":
            headers["Content-Type"] = "application/json"
        with self._exchange(API.hostname, method, API.path + path, headers=headers, body=request.body or None,
                            timeout=timeout, before_send=before_send, post_guard=post_guard, api_request=True,
                            prepare_send=(lambda: authorize(self.credential())) if credential_guard is None else None,
                            send_guard=authorize_write if credential_guard is not None else None,
                            on_retry_after=on_retry_after) as response:
            if response is None:
                return None
            after = _retry_after(response.getheader("Retry-After"))
            length = _content_length(response)
            if length is not None and length > JSON_LIMIT:
                raise InvalidHTTPResponse("HTTP body limit exceeded")
            body = response.read(JSON_LIMIT + 1)
            if len(body) > JSON_LIMIT:
                raise InvalidHTTPResponse("incomplete or oversized HTTP body")
            if length is not None and len(body) != length:
                raise OSError("incomplete or oversized HTTP body")
            if not 200 <= response.status < 300:
                return Reply(response.status, None, after)
            try:
                data = parse_json(body, catalog=path in CATALOG_PATHS) if body else None
            except (ValueError, UnicodeError, RecursionError):
                raise InvalidJSONResponse("invalid XField response") from None
            return Reply(response.status, data, after)

    def download(self, url, *, timeout, before_send=None, on_retry_after=None, external_only=False):
        if self.catalog_only:
            raise Fault("UNSAFE_ROUTE")
        target = delivery_target(url, external_only=external_only)
        path = target.path + ("?" + target.query if target.query else "")
        manager = self._exchange(target.hostname, "GET", path, headers={"Connection": "close", "Accept-Encoding": "identity"},
                                 timeout=timeout, before_send=before_send, on_retry_after=on_retry_after,
                                 external_only=external_only)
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
