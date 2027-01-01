"""Run separately: the offline acceptance runner forbids even loopback TCP."""
import base64
import json
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from PIL import Image

from tests.channel_acceptance import catalog_result, channel
from tests.test_live import MODEL as LIVE_MODEL, contract
from xfield_mcp import live, panel, simulation, transport
from xfield_mcp.adapter import ORIGIN, Adapter, Reply, Request
from xfield_mcp.common import Fault, canonical
from xfield_mcp.policy import Policy
from xfield_mcp.transport import DNSFailure, HTTPTransport, InvalidHTTPResponse, InvalidJSONResponse, StrictResponse, TLSFailure

HOST = simulation.HOST
KEY = "test-only-bearer"


def loopback_only(event, args):
    if (event in ("socket.bind", "socket.connect") and args[1][0] != "127.0.0.1"
            or event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo")):
        raise AssertionError("HTTP acceptance forbids DNS and non-loopback TCP")


class TLSRoutes(unittest.TestCase):
    # A cold Windows runner can take several seconds for the first loopback handshake.
    # These cases check authentication and wire data, not handshake latency.
    tls_timeout = 10
    endpoint = ("198.18.1.2", 443)
    request = Request("GET", ORIGIN, "/models?kind=image")

    @staticmethod
    def dns_records():
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 443))
                for ip in ("198.18.1.2", "192.168.1.2")]

    @contextmanager
    def tls_route(self, *, trusted=True, peer_change=None, records=None,
                  reply=b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}"):
        with tempfile.TemporaryDirectory() as folder:
            # An ephemeral certificate for synthetic tests only, never stored in the checkout.
            key = ec.generate_private_key(ec.SECP256R1())
            api_host = urlsplit(ORIGIN).hostname
            now = datetime.now(timezone.utc)
            name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, HOST)])
            cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                    .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
                    .not_valid_after(now + timedelta(minutes=5)).add_extension(x509.SubjectAlternativeName(
                        [x509.DNSName(HOST), x509.DNSName(api_host)]), critical=False).sign(key, hashes.SHA256()))
            pem = cert.public_bytes(serialization.Encoding.PEM)
            chain = Path(folder) / "tls.pem"
            chain.write_bytes(pem + key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                       serialization.NoEncryption()))
            server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server.load_cert_chain(chain)
            names = []
            server.sni_callback = lambda _, name, _ctx: names.append(name)

            with socket.socket() as listener, ThreadPoolExecutor(max_workers=1) as workers:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                listener.settimeout(self.tls_timeout)
                local = listener.getsockname()

                def receive():
                    raw, _ = listener.accept()
                    wire = bytearray()
                    with raw:
                        raw.settimeout(self.tls_timeout)
                        try:
                            with server.wrap_socket(raw, server_side=True) as stream:
                                while b"\r\n\r\n" not in wire:
                                    data = stream.recv(4096)
                                    if not data:
                                        break
                                    wire.extend(data)
                                if b"\r\n\r\n" in wire:
                                    stream.sendall(reply(bytes(wire)) if callable(reply) else reply)
                        except (ssl.SSLError, ConnectionResetError, ConnectionAbortedError):
                            pass  # The client closes the fixture connection on TLS/peer rejection.
                    return bytes(wire)

                connect, getpeername = socket.socket.connect, socket.socket.getpeername
                attempts = []

                def connect_local(sock, address):
                    attempts.append(address)
                    self.assertEqual(address, self.endpoint)
                    connect(sock, local)

                def getpeer(sock):
                    actual = getpeername(sock)
                    if actual != local:
                        return actual
                    if peer_change == ("tls" if isinstance(sock, ssl.SSLSocket) else "tcp"):
                        return "198.18.1.3", 443
                    return self.endpoint

                def load_trust(context):
                    if trusted:
                        context.load_verify_locations(cadata=pem.decode("ascii"))

                # DNS and the transparent route are synthetic; TLS and HTTP bytes run on real loopback sockets.
                with (patch.object(socket, "getaddrinfo", return_value=records if records is not None else self.dns_records()) as dns,
                      patch.object(socket.socket, "connect", connect_local), patch.object(socket.socket, "getpeername", getpeer),
                      patch.object(ssl.SSLContext, "load_default_certs", load_trust)):
                    incoming = workers.submit(receive)
                    yield incoming, names, attempts, dns

    def test_api_accepts_fake_ip_only_after_authenticated_tls(self):
        with self.tls_route() as (incoming, names, attempts, dns):
            def credential():
                self.assertEqual(names, [urlsplit(ORIGIN).hostname])
                return KEY

            response = HTTPTransport(credential).request(self.request, timeout=self.tls_timeout)
            self.assertEqual((response.status, response.data), (200, {}))
            wire = incoming.result(3)
            self.assertTrue(wire.startswith(b"GET /api/v1/models?kind=image HTTP/1.1\r\n"))
            self.assertIn(f"\r\nHost: {urlsplit(ORIGIN).hostname}\r\n".encode(), wire)
            self.assertIn(f"\r\nAuthorization: Bearer {KEY}\r\n".encode(), wire)
            self.assertEqual(attempts, [self.endpoint])
            dns.assert_called_once_with(urlsplit(ORIGIN).hostname, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)

    def test_signed_delivery_uses_host_without_default_https_port(self):
        target = "/image/sample%2Ffile?ticket=a%2Bb%2fc&part=2&part=1"
        request_line = f"GET {target} HTTP/1.1".encode("ascii")
        host_header = f"Host: {HOST}".encode("ascii")

        def signed_reply(wire):
            lines = wire.split(b"\r\n")
            hosts = [line for line in lines[1:] if line.lower().startswith(b"host:")]
            if lines[0] == request_line and hosts == [host_header]:
                return b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\ndata"
            return b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n"

        for port in ("", ":443"):
            with self.subTest(port=port), self.tls_route(reply=signed_reply) as (incoming, names, attempts, dns):
                client = HTTPTransport(lambda: self.fail("delivery must not read the key"))
                adapter = Adapter(client, {}, (), {HOST}, time.time)
                with closing(adapter.download(f"https://{HOST}{port}{target}", timeout=self.tls_timeout)) as response:
                    wire = incoming.result(3)
                    self.assertEqual(response.status, 200, f"Request: {wire.splitlines()[:2]!r}")
                    self.assertEqual(b"".join(response.chunks), b"data")
                self.assertNotIn(b"authorization:", wire.lower())
                self.assertFalse(client.api_responded)
                self.assertEqual((names, attempts), ([HOST], [self.endpoint]))
                dns.assert_called_once_with(HOST, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)

    def test_delivery_does_not_authorize_or_follow_redirect_over_fake_ip(self):
        redirect = b"HTTP/1.1 302 Found\r\nLocation: https://outside.invalid/file\r\nContent-Length: 0\r\n\r\n"
        with self.tls_route(reply=redirect) as (incoming, names, attempts, dns):
            client = HTTPTransport(lambda: self.fail("delivery must not read the key"))
            adapter = Adapter(client, {}, (), {HOST}, time.time)
            with closing(adapter.download(f"https://{HOST}:443/image/sample?ticket=fixture", timeout=self.tls_timeout)) as response:
                self.assertEqual(response.status, 302)
            self.assertFalse(client.api_responded)
            wire = incoming.result(3)
            self.assertTrue(wire.startswith(b"GET /image/sample?ticket=fixture HTTP/1.1\r\n"))
            self.assertNotIn(b"authorization:", wire.lower())
            self.assertEqual(names, [HOST])
            self.assertEqual(attempts, [self.endpoint])
            dns.assert_called_once()

    def test_automatic_delivery_authenticates_name_over_pinned_fake_ip(self):
        profile = SimpleNamespace(hosts=None)
        redirect = b"HTTP/1.1 302 Found\r\nLocation: https://outside.invalid/file\r\nContent-Length: 0\r\n\r\n"
        with self.tls_route(records=self.dns_records()[:1], reply=redirect) as (incoming, names, attempts, dns):
            client = HTTPTransport(lambda: self.fail("delivery must not read the key"))
            adapter = Adapter(client, {}, (), (), time.time, connection=SimpleNamespace(contract=lambda: profile))
            with closing(adapter.download(f"https://{HOST}/image/sample?ticket=fixture", timeout=self.tls_timeout)) as response:
                self.assertEqual(response.status, 302)
            wire = incoming.result(3)
            self.assertTrue(wire.startswith(b"GET /image/sample?ticket=fixture HTTP/1.1\r\n"))
            self.assertIn(f"\r\nHost: {HOST}\r\n".encode(), wire)
            self.assertNotIn(b"authorization:", wire.lower())
            self.assertEqual((names, attempts), ([HOST], [self.endpoint]))
            dns.assert_called_once_with(HOST, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)

    def test_automatic_delivery_rejects_local_dns_records_before_tcp(self):
        profile = SimpleNamespace(hosts=None)
        client = HTTPTransport(lambda: self.fail("delivery must not read the key"))
        adapter = Adapter(client, {}, (), (), time.time, connection=SimpleNamespace(contract=lambda: profile))
        v4 = ("0.0.0.0", "127.0.0.1", "169.254.1.2", "192.168.1.2", "100.64.0.1", "224.0.0.1")
        v6 = ("::1", "::ffff:127.0.0.1", "::192.168.1.2", "fc00::1", "fe80::1", "ff02::1",
              "64:ff9b::7f00:1", "2002:7f00:1::1")
        for family, address in [(socket.AF_INET, (ip, 443)) for ip in v4] + [(socket.AF_INET6, (ip, 443, 0, 0)) for ip in v6]:
            # A public-looking first answer must not mask an unsafe second answer.
            records = self.dns_records()[:1] + [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", address)]
            with (self.subTest(address=address), patch.object(socket, "getaddrinfo", return_value=records) as dns,
                  patch.object(socket.socket, "connect") as connect):
                with self.assertRaisesRegex(Fault, "UNSAFE_DELIVERY"):
                    adapter.download(f"https://{HOST}/image/sample", timeout=self.tls_timeout)
                dns.assert_called_once()
                connect.assert_not_called()

    def test_automatic_delivery_rejects_invalid_authorities_before_dns(self):
        profile = SimpleNamespace(hosts=None)
        client = HTTPTransport(lambda: self.fail("delivery must not read the key"))
        adapter = Adapter(client, {}, (), (), time.time, connection=SimpleNamespace(contract=lambda: profile))
        urls = ("https://127.0.0.1/file", "https://127.1/file", "https://2130706433/file", "https://0177.0.0.1/file",
                "https://0x7f.0x0.0x0.0x1/file", "https://[::ffff:127.0.0.1]/file", "https://localhost/file",
                "https://local-name.localhost/file", "https://x%2einvalid/file", "https://bad-.invalid/file",
                "https://relay.invalid:/file", "https://relay.invalid:444/file", "https://user@relay.invalid/file",
                "https://relay.invalid/file#", "http://relay.invalid/file", "https://relay.invalid")
        with patch.object(socket, "getaddrinfo", side_effect=AssertionError("must not resolve a rejected URL")) as dns:
            for url in urls:
                with self.subTest(url=url), self.assertRaisesRegex(Fault, "UNSAFE_DELIVERY"):
                    adapter.download(url, timeout=self.tls_timeout)
            dns.assert_not_called()

    def test_delivery_probe_authenticates_tls_without_http_or_key(self):
        with self.tls_route() as (incoming, names, attempts, dns):
            client = HTTPTransport(lambda: self.fail("probe must not read the key"), catalog_only=True)
            self.assertIsNone(client.probe_delivery(HOST, timeout=self.tls_timeout))
            self.assertEqual(incoming.result(3), b"")
            self.assertEqual((names, attempts), ([HOST], [self.endpoint]))
            dns.assert_called_once_with(HOST, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)

    def test_probe_revoked_during_dns_never_connects(self):
        revoked = threading.Event()

        def resolve(*_args, **_kwargs):
            revoked.set()
            return self.dns_records()

        client = HTTPTransport(lambda: self.fail("probe must not read the key"))
        with (patch.object(socket, "getaddrinfo", side_effect=resolve) as dns,
              patch.object(socket.socket, "connect") as connect):
            with self.assertRaisesRegex(Fault, "SESSION_ENDED"):
                client.probe_delivery(HOST, timeout=2, cancelled=revoked.is_set)
            connect.assert_not_called()
            dns.assert_called_once()

    def test_probe_revoked_during_tcp_never_sends_tls_client_hello(self):
        with self.tls_route() as (incoming, names, attempts, dns):
            client = HTTPTransport(lambda: self.fail("probe must not read the key"))
            with self.assertRaisesRegex(Fault, "SESSION_ENDED"):
                client.probe_delivery(HOST, timeout=2, cancelled=lambda: bool(attempts))
            self.assertEqual(incoming.result(3), b"")
            self.assertEqual((names, attempts), ([], [self.endpoint]))
            dns.assert_called_once()

    def test_working_profile_rechecks_delivery_host_before_signed_get(self):
        cases = ((frozenset(), "UNSAFE_DELIVERY"), (None, "UNSAFE_DELIVERY"),
                 ({HOST}, "UNVERIFIED_PROFILE"), ({HOST}, None))
        for changed_hosts, failure_code in cases:
            with self.subTest(hosts=changed_hosts, failure_code=failure_code), self.tls_route() as (incoming, names, attempts, dns):
                reads = []

                def contract():
                    reads.append(tuple(names))
                    if attempts and failure_code == "UNVERIFIED_PROFILE":
                        raise Fault(failure_code)
                    return SimpleNamespace(hosts=changed_hosts if attempts else {HOST})

                client = HTTPTransport(lambda: self.fail("delivery must not read the key"))
                adapter = Adapter(client, {}, (), (), time.time, connection=SimpleNamespace(contract=contract))
                def download():
                    return adapter.download(f"https://{HOST}/image/sample?ticket=fixture", timeout=self.tls_timeout,
                                            before_send=lambda: failure_code is not None)

                if failure_code:
                    with self.assertRaisesRegex(Fault, failure_code):
                        download()
                    self.assertEqual(reads, [(), (HOST,)])
                else:
                    self.assertIsNone(download())  # The original before_send still vetoes dispatch.
                self.assertEqual(incoming.result(3), b"")
                self.assertEqual((names, attempts), ([HOST], [self.endpoint]))
                dns.assert_called_once()

    def test_api_marks_response_before_validating_catalog_body(self):
        for payload, expected in ((b"429 Too Many Requests\r\nContent-Length: 0\r\n\r\n", 429),
                                  (b"200 OK\r\nContent-Length: 1\r\n\r\n{", InvalidJSONResponse),
                                  (b"200 OK\r\nContent-Length: 0\r\nContent-Length: 0\r\n\r\n", InvalidHTTPResponse)):
            with self.subTest(expected=expected), self.tls_route(reply=b"HTTP/1.1 " + payload) as (incoming, *_):
                client = HTTPTransport(lambda: KEY, catalog_only=True)
                if expected == 429:
                    self.assertEqual(client.request(self.request, timeout=self.tls_timeout).status, 429)
                else:
                    with self.assertRaises(expected):
                        client.request(self.request, timeout=self.tls_timeout)
                self.assertTrue(client.api_responded)
                self.assertTrue(incoming.result(3).startswith(b"GET /api/v1/models?kind=image HTTP/1.1\r\n"))

    def test_untrusted_certificate_and_peer_changes_block_api_before_http(self):
        for trusted, peer_change, error in ((False, None, TLSFailure), (True, "tcp", Fault), (True, "tls", Fault)):
            with (self.subTest(trusted=trusted, peer_change=peer_change),
                  self.tls_route(trusted=trusted, peer_change=peer_change) as route):
                incoming, names, attempts, dns = route
                client = HTTPTransport(lambda: self.fail("route must be rejected before retrieving the key"))
                with self.assertRaises(error) as failure:
                    client.request(self.request, timeout=self.tls_timeout, before_send=lambda: self.fail("must not dispatch"))
                if peer_change:
                    self.assertEqual(failure.exception.code, "UNSAFE_ROUTE")
                self.assertEqual(incoming.result(3), b"")
                self.assertEqual(names, [] if peer_change == "tcp" else [urlsplit(ORIGIN).hostname])
                self.assertEqual(attempts, [self.endpoint])
                dns.assert_called_once()

    def test_wrong_certificate_hostname_blocks_delivery_probe(self):
        with self.tls_route() as (incoming, names, attempts, dns):
            host = "other-fixture.invalid"
            client = HTTPTransport(lambda: self.fail("probe must not read the key"))
            with self.assertRaises(TLSFailure):
                client.probe_delivery(host, timeout=self.tls_timeout)
            self.assertEqual(incoming.result(3), b"")
            self.assertEqual((names, attempts), ([host], [self.endpoint]))
            dns.assert_called_once()

    def test_dns_failure_is_distinct_and_prevents_connect(self):
        client = HTTPTransport(lambda: self.fail("DNS failure must not read the key"))
        malformed = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("other.invalid", 443))]
        for result in ([], malformed, socket.gaierror("synthetic failure")):
            with (self.subTest(result=result), patch.object(socket, "getaddrinfo", side_effect=[result]) as dns,
                  patch.object(socket.socket, "connect") as connect):
                with self.assertRaises(DNSFailure):
                    client.request(self.request, timeout=2)
                dns.assert_called_once()
                connect.assert_not_called()

    def test_tcp_failure_is_not_dns_or_tls_and_does_not_fall_back(self):
        client = HTTPTransport(lambda: self.fail("TCP failure must not read the key"))
        with (patch.object(socket, "getaddrinfo", return_value=self.dns_records()) as dns,
              patch.object(socket.socket, "connect", side_effect=ConnectionRefusedError) as connect):
            with self.assertRaises(OSError) as failure:
                client.request(self.request, timeout=2)
            self.assertIs(type(failure.exception), OSError)
            self.assertFalse(client.api_responded)
            connect.assert_called_once_with(self.endpoint)
            dns.assert_called_once()


class LocalTransport(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        simulation.initialize(self.root, policy=Policy(enabled=True, daily=3000, create=100, edit=100, video=200,
                                                        currency="USD", slots=4))
        self.now = 1800000000
        self.app, remote, self.consent = simulation.open_session(self.root, now=lambda: self.now)
        self.addCleanup(self.app.close)
        for name, color in (("blue.png", "blue"), ("red.png", "red")):
            Image.new("RGB", (30, 20), color).save(self.root / "inputs" / name)
        self.calls = []
        self.truncate = None
        self.invalid_json = None
        self.wire = {}
        self.delays = {}
        self.delivery_denied = False
        self.remote = remote
        tester = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                tester.calls.append((self.command, self.path, self.headers.get("Authorization"), body))
                if self.path in tester.wire:
                    mime, framing, value, payload = tester.wire[self.path]
                    self.send_response(200)
                    self.send_header("Content-Type", mime)
                    self.send_header(framing, value)
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                retry_after = 0
                if self.path.startswith("/api/v1/"):
                    if self.headers.get("Authorization") not in (f"Bearer {KEY}", f"Bearer {KEY}-rotated"):
                        self.send_error(403 if self.headers.get("Authorization") == "Bearer forbidden-fixture" else 401)
                        return
                    request = Request(self.command, ORIGIN, self.path.removeprefix("/api/v1"), body)
                    try:
                        reply = remote.request(request, timeout=15)
                    except TimeoutError:
                        self.close_connection = True
                        return
                    data = reply.data
                    retry_after = reply.retry_after
                    if self.path.endswith("/status") and "status" in data:
                        data = {"status": data["status"]}
                    payload = b"{" if self.path == tester.invalid_json else json.dumps(data).encode()
                    status, mime = reply.status, "application/json"
                else:
                    if tester.delivery_denied or self.headers.get("Authorization") or self.headers.get("Cookie"):
                        self.send_error(403)
                        return
                    mime, payload = simulation._media(urlsplit(self.path).path.split("/")[1])
                    status = 200
                self.send_response(status)
                self.send_header("Content-Type", mime)
                retry_after = tester.delays.get((self.command, self.path), retry_after)
                if retry_after:
                    self.send_header("Retry-After", str(retry_after))
                self.send_header("Content-Length", str(len(payload) + (12 if self.path == tester.truncate else 0)))
                self.end_headers()
                self.wfile.write(payload)

            do_POST = do_PUT = do_GET

        with patch.object(socket, "getfqdn", return_value="localhost"):
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.transport = HTTPTransport(lambda: KEY, loopback_port=server.server_port)
        self.app.adapter = Adapter(self.transport, remote.maps, remote.maps, {HOST}, lambda: self.now)

    def call(self, name, **args):
        return self.app.call(name, args)

    def prepare(self, model, prompt, references=()):
        mapping = self.remote.maps[model]
        return self.call("prepare", operation=mapping.operation, model_id=model, prompt=prompt, parameters={},
                         references=list(references), ceiling="1", currency="USD")

    def test_catalog_transport_excludes_queue_and_file_routes(self):
        from xfield_mcp.diagnostics import inspect_catalog

        reader = HTTPTransport(lambda: KEY, loopback_port=self.transport.loopback_port, catalog_only=True)
        for method, path in (("POST", "/queue/test-qwen-edit"), ("PUT", "/queue/model/requests/id/cancel"),
                             ("GET", "/queue/model/requests/id/status"), ("GET", "/models?kind=video&extra=1")):
            with self.assertRaisesRegex(Fault, "UNSAFE_ROUTE"):
                reader.request(Request(method, ORIGIN, path), timeout=2)
        with self.assertRaisesRegex(Fault, "UNSAFE_ROUTE"):
            reader.download("https://delivery.invalid/image/sample", timeout=2)
        self.assertFalse(self.calls)
        result = inspect_catalog(Adapter(reader, {}, (), (), time.time))
        self.assertEqual([row["state"] for row in result], ["ok", "ok"])
        self.assertEqual(self.calls, [("GET", f"/api/v1/models?kind={kind}", f"Bearer {KEY}", b"")
                                      for kind in ("image", "video")])

    def test_catalog_key_mutation_is_excluded_only_until_request_is_written(self):
        writing, allow_write = threading.Event(), threading.Event()
        received, awaiting_response, allow_response = threading.Event(), threading.Event(), threading.Event()
        send_request = transport._DeadlineConnection.request
        get_response = transport._DeadlineConnection.getresponse
        respond = self.remote.request

        def pause_before_write(connection, method, target, **kwargs):
            writing.set()  # HTTP transport has finished its old before_send callback here.
            if not allow_write.wait(5):
                raise TimeoutError
            return send_request(connection, method, target, **kwargs)

        def wait_for_response(connection):
            awaiting_response.set()  # The client has returned from the write and entered the read phase.
            return get_response(connection)

        def pause_before_response(request, **kwargs):
            received.set()  # The loopback server has parsed the GET; no response bytes sent yet.
            if not allow_response.wait(5):
                raise TimeoutError
            return respond(request, **kwargs)

        def loopback_transport(credential, **kwargs):
            return HTTPTransport(credential, loopback_port=self.transport.loopback_port, **kwargs)

        with (patch.object(live, "state_path", return_value=self.root.resolve() / "uncreated-profile"),
              patch.object(transport, "HTTPTransport", loopback_transport),
              patch.object(transport._DeadlineConnection, "request", pause_before_write),
              patch.object(transport._DeadlineConnection, "getresponse", wait_for_response),
              patch.object(self.remote, "request", pause_before_response),
              panel.Panel(None, catalog_mode="live") as instance,
              channel(instance) as (send, receive), channel(instance) as (other, read)):
            send("view")
            send("save_key", revision=receive()["connection"]["revision"], key=KEY)
            saved = receive()
            self.assertEqual(saved["state"], "saved")
            revision = saved["connection"]["revision"]
            send("catalog", revision=revision)
            self.assertEqual(receive()["state"], "pending")
            try:
                self.assertTrue(writing.wait(3))
                other("delete_key", revision=revision)
                during_write = read()["state"]
                self.assertFalse(self.calls)
                allow_write.set()
                self.assertTrue(received.wait(3))
                self.assertTrue(awaiting_response.wait(3))
                other("delete_key", revision=revision)
                during_response = read()["state"]
            finally:
                allow_write.set()
                allow_response.set()
            self.assertEqual(catalog_result(send, receive), dict(type="catalog", state="changed", catalogs=[]))
        self.assertEqual([(method, path) for method, path, _, _ in self.calls], [("GET", "/api/v1/models?kind=image")])
        self.assertEqual((during_write, during_response), ("busy", "deleted"))

    def test_catalog_key_can_change_during_connect_without_sending_old_get(self):
        connecting, allow_connect = threading.Event(), threading.Event()
        endpoint = "127.0.0.1", self.transport.loopback_port
        connect = socket.socket.connect

        def pause_connect(sock, address):
            if address == endpoint:
                connecting.set()
                if not allow_connect.wait(5):
                    raise TimeoutError
            return connect(sock, address)

        def loopback_transport(credential, **kwargs):
            return HTTPTransport(credential, loopback_port=endpoint[1], **kwargs)

        with (patch.object(live, "state_path", return_value=self.root.resolve() / "uncreated-profile"),
              patch.object(transport, "HTTPTransport", loopback_transport), patch.object(socket.socket, "connect", pause_connect),
              panel.Panel(None, catalog_mode="live") as instance,
              channel(instance) as (send, receive), channel(instance) as (other, read)):
            send("view")
            send("save_key", revision=receive()["connection"]["revision"], key=KEY)
            saved = receive()
            self.assertEqual(saved["state"], "saved")
            revision = saved["connection"]["revision"]
            send("catalog", revision=revision)
            self.assertEqual(receive()["state"], "pending")
            try:
                self.assertTrue(connecting.wait(3))
                other("delete_key", revision=revision)
                self.assertEqual(read()["state"], "deleted")
            finally:
                allow_connect.set()
            self.assertEqual(catalog_result(send, receive), dict(type="catalog", state="changed", catalogs=[]))
        self.assertFalse(self.calls)

    def test_four_routes_one_post_each_id_and_binary_delivery(self):
        routes = [("krea2-gonzalomo-v4-snapshot", []), ("test-qwen-edit", ["blue.png", "red.png"]),
                  ("wan-3.0-prime-uncensored", ["red.png", "blue.png"]), ("wan-3.0-prime-i2v-uncensored", ["red.png"])]
        for model, refs in routes:
            with self.subTest(model=model):
                posts = self.remote.count("POST")
                plan = self.prepare(model, model, refs)
                self.assertEqual(plan["state"], "PREPARED", plan)
                self.assertEqual(self.remote.count("POST"), posts)
                view = []
                self.consent.review(plan["plan_id"], lambda value: view.append(value.snapshot.body) or True)
                job = self.call("submit", plan_id=plan["plan_id"])
                self.assertEqual(job["state"], "ACCEPTED", job)
                self.assertEqual(self.calls[-1], ("POST", f"/api/v1/queue/{model}", f"Bearer {KEY}", view[0]))
                field = self.remote.maps[model].ref_field
                if field:
                    values = json.loads(view[0])[field]
                    values = values if isinstance(values, list) else [values]
                    self.assertEqual([base64.b64decode(v.split(",", 1)[1]) for v in values],
                                     [(self.root / "inputs" / name).read_bytes() for name in refs])
                for state in ("IN_QUEUE", "IN_PROGRESS", "COMPLETED"):
                    self.now += 2
                    self.assertEqual(self.call("status", job_id=job["job_id"])["state"], state)
                fetched = self.call("fetch", job_id=job["job_id"])
                self.assertEqual(fetched["state"], "FETCHED", fetched)
                self.assertEqual(fetched["result"]["seed"], 842)
                self.assertIsNone(self.calls[-1][2])
                self.assertEqual(self.remote.count("POST"), posts + 1)
        self.assertEqual(self.remote.billings(), 4)

    def test_lost_post_and_cancel_use_network_without_retrying_write(self):
        model = "krea2-gonzalomo-v4-snapshot"
        plan = self.prepare(model, "lost")
        self.assertTrue(self.consent.review(plan["plan_id"], lambda _: True))
        # The server closes the HTTP connection after advancing its remote state.
        self.remote.timeout_after_post = True
        unknown = self.call("submit", plan_id=plan["plan_id"])
        self.assertEqual(unknown["state"], "UNKNOWN_SUBMISSION", unknown)
        self.assertEqual(self.call("submit", plan_id=plan["plan_id"]), unknown)
        other = self.prepare(model, "cancel")
        self.assertTrue(self.consent.review(other["plan_id"], lambda _: True))
        job = self.call("submit", plan_id=other["plan_id"])
        self.assertEqual(self.call("cancel", job_id=job["job_id"])["state"], "CANCEL_REQUESTED")
        self.assertEqual(self.call("status", job_id=job["job_id"])["state"], "CANCELLED")
        self.assertEqual((self.remote.count("POST"), self.remote.count("PUT"), self.remote.billings()), (2, 1, 0))

    def test_equivalent_default_and_array_numbers_cannot_send_twice(self):
        model = "krea2-gonzalomo-v4-snapshot"
        mapping = self.remote.maps[model]
        props = dict(mapping.schema["properties"], steps={"type": "integer", "default": 12.0},
                     weights={"type": "array", "items": {"type": "integer"}})
        mapping = replace(mapping, schema=dict(mapping.schema, properties=props))
        self.remote.maps[model] = self.app.adapter.maps[model] = mapping
        for options in (({}, {"steps": 12}), ({"weights": [1.0]}, {"weights": [1]})):
            with self.subTest(options=options):
                previous = self.remote.count("POST")
                args = dict(operation="image.generate", model_id=model, prompt=str(options), references=[],
                            ceiling="0.26", currency="USD")
                plans = [self.call("prepare", **args, parameters=value) for value in options]
                for item in plans:
                    self.assertEqual(item["state"], "PREPARED", item)
                    self.assertTrue(self.consent.review(item["plan_id"], lambda _: True))
                results = [self.call("submit", plan_id=item["plan_id"])["state"] for item in plans]
                self.assertEqual((results, self.remote.count("POST") - previous), (["ACCEPTED", "STALE_PLAN"], 1))

    def test_successful_status_honors_retry_after(self):
        plan = self.prepare("krea2-gonzalomo-v4-snapshot", "successful throttle")
        self.consent.review(plan["plan_id"], lambda _: True)
        job = self.call("submit", plan_id=plan["plan_id"])
        path = "/requests/" + job["request_id"] + "/status"
        self.remote.replies["GET", path] = Reply(202, {"status": "IN_PROGRESS"}, 40)
        self.assertEqual(self.call("status", job_id=job["job_id"])["state"], "IN_PROGRESS")
        self.now += 2
        self.assertEqual(self.call("status", job_id=job["job_id"])["state"], "POLL_TOO_SOON")
        self.assertEqual(sum(route.endswith(path) for _, route, _, _ in self.calls), 1)
        self.now += 38
        self.assertEqual(self.call("status", job_id=job["job_id"])["state"], "IN_PROGRESS")
        self.assertEqual(sum(route.endswith(path) for _, route, _, _ in self.calls), 2)

    def test_fetch_classifies_invalid_json_and_incomplete_chunks(self):
        model = "krea2-gonzalomo-v4-snapshot"
        plan = self.prepare(model, "framed result")
        self.consent.review(plan["plan_id"], lambda _: True)
        job = self.call("submit", plan_id=plan["plan_id"])
        path = f"/api/v1/queue/{model}/requests/{job['request_id']}"
        self.remote.replies["GET", f"/requests/{job['request_id']}/status"] = Reply(200, {"status": "COMPLETED"})
        self.assertEqual(self.call("status", job_id=job["job_id"])["state"], "COMPLETED")
        self.wire[path] = ("application/json", "Content-Length", "1", b"{")

        def check(state):
            result = self.call("fetch", job_id=job["job_id"])
            self.assertEqual((result["state"], result.get("job_id"), result.get("request_id")),
                             (state, job["job_id"], job["request_id"]), result)
            self.assertTrue(result["next_action"])
            self.assertEqual(list((self.root / "outputs").iterdir()), [])

        with self.subTest(response="invalid metadata JSON"):
            check("INVALID_RESULT")
        media_path = "/image/result.png"
        metadata = dict(request_id=job["request_id"], model=model, images=[dict(url=f"https://{HOST}{media_path}")])
        raw = json.dumps(metadata).encode()
        self.wire[path] = ("application/json", "Content-Length", str(len(raw)), raw)
        mime, png = simulation._media("image")
        chunk = f"{len(png):x}\r\n".encode() + png + b"\r\n0\r\n"
        for wire in (b"6\r\nabc", chunk):
            with self.subTest(response=wire[:8]):
                self.wire[media_path] = (mime, "Transfer-Encoding", "chunked", wire)
                check("INVALID_RESULT")
        self.wire[media_path] = (mime, "Transfer-Encoding", "chunked", chunk + b"\r\n")
        result = self.call("fetch", job_id=job["job_id"])
        self.assertEqual(result["state"], "FETCHED", result)
        self.assertEqual((self.root / "outputs" / result["result"]["name"]).read_bytes(), png)
        self.assertEqual(self.remote.count("POST"), 1)

    def test_cancel_missing_key_then_two_sessions_race_at_put(self):
        model = "krea2-gonzalomo-v4-snapshot"
        plan = self.prepare(model, "cancel after access recovery")
        self.consent.review(plan["plan_id"], lambda _: True)
        jid = self.call("submit", plan_id=plan["plan_id"])["job_id"]
        with patch.object(self.transport, "credential", return_value=None):
            missing = self.call("cancel", job_id=jid)
        puts = lambda: sum(method == "PUT" for method, *_ in self.calls)
        self.assertEqual((missing["ok"], missing["state"], puts()), (False, "KEY_REQUIRED", 0))
        self.assertIsNone(self.app.journal.get(jid)["cancel_disposition"])

        second, _, _ = simulation.open_session(self.root, now=lambda: self.now)
        self.addCleanup(second.close)
        second.adapter = self.app.adapter
        self.remote.timeout_after_cancel = True
        barrier = threading.Barrier(2, timeout=5)
        original = self.transport.credential

        def credential():
            barrier.wait()
            return original()

        results = []
        with patch.object(self.transport, "credential", side_effect=credential):
            callers = [threading.Thread(target=lambda app=app: results.append(app.call("cancel", {"job_id": jid})))
                       for app in (self.app, second)]
            for caller in callers:
                caller.start()
            for caller in callers:
                caller.join(8)
                self.assertFalse(caller.is_alive())
        self.assertEqual([result["state"] for result in results], ["CANCEL_REQUESTED"] * 2, results)
        self.assertEqual(puts(), 1)
        second.close()
        restarted, _, _ = simulation.open_session(self.root, now=lambda: self.now)
        self.addCleanup(restarted.close)
        restarted.adapter = self.app.adapter
        self.assertEqual(restarted.call("cancel", {"job_id": jid})["cancel_disposition"], "unknown")
        self.assertEqual(restarted.call("status", {"job_id": jid})["state"], "CANCELLED")
        self.assertEqual(puts(), 1)

    def test_completed_before_cancel_claim_never_sends_put(self):
        model = "krea2-gonzalomo-v4-snapshot"
        plan = self.prepare(model, "completed before cancellation claim")
        self.consent.review(plan["plan_id"], lambda _: True)
        job = self.call("submit", plan_id=plan["plan_id"])
        jid, rid = job["job_id"], job["request_id"]
        other, remote, _ = simulation.open_session(self.root, now=lambda: self.now)
        self.addCleanup(other.close)
        remote.replies["GET", f"/requests/{rid}/status"] = Reply(200, {"status": "COMPLETED"})
        original = self.transport.credential

        def credential():
            self.assertEqual(other.call("status", {"job_id": jid})["state"], "COMPLETED")
            return original()

        with patch.object(self.transport, "credential", side_effect=credential):
            result = self.call("cancel", job_id=jid)
        self.assertEqual(result["state"], "COMPLETED")
        self.assertNotIn("cancel_disposition", result)
        self.assertEqual(self.remote.count("PUT"), 0)

    def test_cancel_preparation_timeout_does_not_consume_put(self):
        plan = self.prepare("krea2-gonzalomo-v4-snapshot", "deadline before PUT")
        self.consent.review(plan["plan_id"], lambda _: True)
        jid = self.call("submit", plan_id=plan["plan_id"])["job_id"]
        expired = False
        remaining = transport._remaining

        def credential():
            nonlocal expired
            expired = True
            return KEY

        def deadline_check(deadline):
            if expired:
                raise TimeoutError
            return remaining(deadline)

        with patch.object(self.transport, "credential", side_effect=credential), \
                patch.object(transport, "_remaining", side_effect=deadline_check):
            first = self.call("cancel", job_id=jid)
        self.assertEqual(self.remote.count("PUT"), 0)
        self.assertEqual(first["state"], "NOT_SENT")
        second, _, _ = simulation.open_session(self.root, now=lambda: self.now)
        self.addCleanup(second.close)
        second.adapter = self.app.adapter
        self.assertEqual(second.call("cancel", {"job_id": jid})["state"], "CANCEL_REQUESTED")
        self.assertEqual(self.call("cancel", job_id=jid)["state"], "CANCEL_REQUESTED")
        self.assertEqual(self.remote.count("PUT"), 1)

    def test_new_tariff_before_first_write_stops_reserved_post(self):
        model = "krea2-gonzalomo-v4-snapshot"
        plan = self.prepare(model, "original price")
        self.assertTrue(self.consent.review(plan["plan_id"], lambda _: True))
        ready, resume = threading.Event(), threading.Event()
        send = transport._DeadlineConnection.send

        def pause_headers(connection, data):
            if data.startswith(b"POST "):
                ready.set()
                self.assertTrue(resume.wait(10))
            return send(connection, data)

        with patch.object(transport._DeadlineConnection, "send", pause_headers), ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.call, "submit", plan_id=plan["plan_id"])
            try:
                self.assertTrue(ready.wait(5))
                self.remote.maps[model] = replace(self.remote.maps[model], rates=(("", "0.11"),))
                self.assertEqual(self.prepare(model, "new price")["amount"], "0.11")
            finally:
                resume.set()
            result = pending.result(timeout=5)
        self.assertFalse(any(method == "POST" for method, *_ in self.calls))
        self.assertEqual((result["state"], result["plan_id"], result["amount"]), ("PRICE_CHANGED", plan["plan_id"], "0.11"))
        budget = self.app.journal.budget()
        self.assertEqual((budget["active"], budget["reserved"], budget["uncertain"]), (0, 0, 0))
        self.assertTrue(self.consent.review(plan["plan_id"], lambda _: True))
        self.assertEqual(self.call("submit", plan_id=plan["plan_id"])["state"], "PLAN_CHANGED")
        self.assertFalse(any(method == "POST" for method, *_ in self.calls))
        job = self.call("submit", plan_id=plan["plan_id"], fingerprint=result["fingerprint"])
        self.assertEqual((job["state"], job["amount"], self.remote.count("POST")), ("ACCEPTED", "0.11", 1))

    def test_post_deadline_in_before_send_is_not_dispatched(self):
        plan = self.prepare("krea2-gonzalomo-v4-snapshot", "expired paid dispatch")
        self.consent.review(plan["plan_id"], lambda _: True)
        before_post = self.app.journal.before_post
        original_timer = threading.Timer
        armed = []

        def timer(*args):
            instance = original_timer(*args)
            armed.append(instance)
            return instance

        def expire_during_check(*args):
            before_post(*args)
            armed[-1].function()

        with (patch.object(transport.threading, "Timer", side_effect=timer),
              patch.object(self.app.journal, "before_post", side_effect=expire_during_check)):
            stopped = self.call("submit", plan_id=plan["plan_id"])
        self.assertEqual(stopped["state"], "NOT_SENT")
        self.assertEqual(self.call("submit", plan_id=plan["plan_id"])["state"], "NOT_SENT")
        self.assertEqual(self.remote.count("POST"), 0)
        budget = self.app.journal.budget()
        self.assertEqual((budget["active"], budget["reserved"], budget["uncertain"]), (0, 0, 0))

        # A read is not privileged either, even if the hook itself approved it.
        start = len(self.calls)
        def expired_read():
            armed[-1].function()
            return True

        with patch.object(transport.threading, "Timer", side_effect=timer), self.assertRaises(OSError):
            self.transport.request(Request("GET", ORIGIN, "/models?kind=image"), timeout=15, before_send=expired_read)
        self.assertEqual(self.calls[start:], [])

    def test_cancel_timer_firing_in_claim_does_not_close_socket_before_put(self):
        plan = self.prepare("krea2-gonzalomo-v4-snapshot", "timer during cancel claim")
        self.consent.review(plan["plan_id"], lambda _: True)
        jid = self.call("submit", plan_id=plan["plan_id"])["job_id"]
        armed, delivered = [], threading.Event()
        self.remote.timeout_after_cancel = True
        original_timer = threading.Timer
        request_cancel = self.app.journal.request_cancel
        provider_request = self.remote.request

        def timer(*args):
            instance = original_timer(*args)
            armed.append(instance)
            return instance

        def claim(job_id, *, claim):
            result = request_cancel(job_id, claim=claim)
            if claim:
                self.assertTrue(result[1])
                self.assertTrue(armed[-1].is_alive())
                armed[-1].function()  # Fire after SQLite commits, while still inside before_send.
            return result

        def provider(request, **kwargs):
            try:
                return provider_request(request, **kwargs)
            finally:
                if request.method == "PUT":
                    delivered.set()

        with (patch.object(transport.threading, "Timer", side_effect=timer),
              patch.object(self.app.journal, "request_cancel", side_effect=claim),
              patch.object(self.remote, "request", side_effect=provider)):
            first = self.call("cancel", job_id=jid)
            self.assertTrue(delivered.wait(3), "Timer prevented the claimed PUT from reaching loopback")
        self.assertEqual((first["state"], first["cancel_disposition"]), ("CANCEL_REQUESTED", "unknown"))
        self.assertEqual(self.call("cancel", job_id=jid)["cancel_disposition"], "unknown")
        self.assertEqual(self.remote.count("PUT"), 1)
        self.assertEqual(self.call("status", job_id=jid)["state"], "CANCELLED")

    def test_metadata_retry_after_defers_refresh_after_cdn_denial(self):
        model = "krea2-gonzalomo-v4-snapshot"
        plan = self.prepare(model, "expired delivery URL with metadata cooldown")
        self.consent.review(plan["plan_id"], lambda _: True)
        job = self.call("submit", plan_id=plan["plan_id"])
        jid, rid = job["job_id"], job["request_id"]
        for state in ("IN_QUEUE", "IN_PROGRESS", "COMPLETED"):
            self.now += 2
            self.assertEqual(self.call("status", job_id=jid)["state"], state)
        metadata = f"/api/v1/queue/{model}/requests/{rid}"
        delivery = f"/image/{rid}?ticket=synthetic"
        deadline = self.now + 90
        self.delays["GET", metadata] = 90
        self.delivery_denied = True
        self.calls.clear()
        first = self.call("fetch", job_id=jid)
        self.assertEqual([call[1] for call in self.calls], [metadata, delivery])
        self.assertEqual((first["state"], first["retry_at"]), ("RETRY_LATER", deadline))
        child = """
from tests import offline_acceptance
import json, sys
from pathlib import Path
from xfield_mcp import simulation
with_session, _, _ = simulation.open_session(Path(sys.argv[1]), now=lambda: float(sys.argv[2]))
try:
    reply = with_session.call('fetch', {'job_id': sys.argv[3]})
    print(json.dumps([reply['state'], reply.get('retry_at')]))
finally:
    with_session.close()
"""
        result = subprocess.run([sys.executable, "-B", "-S", "-X", "utf8", "-c", child,
                                 str(self.root), str(deadline - 1), jid], cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), ["RETRY_LATER", deadline])
        self.now = deadline
        self.delivery_denied = False
        self.delays.clear()
        self.assertEqual(self.call("fetch", job_id=jid)["state"], "FETCHED")
        self.assertEqual([call[1] for call in self.calls], [metadata, delivery, metadata, delivery])

    def test_successful_fetch_keeps_cooldown_after_local_file_is_removed(self):
        model = "krea2-gonzalomo-v4-snapshot"
        plan = self.prepare(model, "successful fetch has provider cooldown")
        self.consent.review(plan["plan_id"], lambda _: True)
        job = self.call("submit", plan_id=plan["plan_id"])
        jid, rid = job["job_id"], job["request_id"]
        for state in ("IN_QUEUE", "IN_PROGRESS", "COMPLETED"):
            self.now += 2
            self.assertEqual(self.call("status", job_id=jid)["state"], state)
        path = f"/api/v1/queue/{model}/requests/{rid}"
        self.delays["GET", path] = 90
        deadline = self.now + 90
        fetched = self.call("fetch", job_id=jid)
        self.assertEqual(fetched["state"], "FETCHED")
        child = """
import json, sys
from pathlib import Path
from tests.http_acceptance import KEY, loopback_only
from xfield_mcp import simulation
from xfield_mcp.transport import HTTPTransport
sys.addaudithook(loopback_only)
root, stamp, jid, port = sys.argv[1:]
app, _, _ = simulation.open_session(Path(root), now=lambda: float(stamp))
app.adapter.transport = HTTPTransport(lambda: KEY, loopback_port=int(port))
try:
    local = app.call('fetch', {'job_id': jid})
    assert local['state'] == 'FETCHED', local
    (Path(root) / 'outputs' / local['result']['name']).unlink()
    early = app.call('fetch', {'job_id': jid})
    print(json.dumps([early['state'], early.get('retry_at')]))
finally:
    app.close()
"""
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", child,
                                 str(self.root), str(self.now + 4), jid, str(self.transport.loopback_port)],
                                cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), ["RETRY_LATER", deadline])
        self.assertEqual(sum(call[1] == path for call in self.calls), 1)
        self.now = deadline
        self.delays.clear()
        self.assertEqual(self.call("fetch", job_id=jid)["state"], "FETCHED")
        self.assertEqual(sum(call[1] == path for call in self.calls), 2)

    def test_fetch_retry_after_survives_truncated_response_and_restart(self):
        model = "krea2-gonzalomo-v4-snapshot"
        plan = self.prepare(model, "provider cooldown on truncated body")
        self.consent.review(plan["plan_id"], lambda _: True)
        job = self.call("submit", plan_id=plan["plan_id"])
        jid, rid = job["job_id"], job["request_id"]
        for state in ("IN_QUEUE", "IN_PROGRESS", "COMPLETED"):
            self.now += 2
            self.assertEqual(self.call("status", job_id=jid)["state"], state)
        path = f"/api/v1/queue/{model}/requests/{rid}"
        self.truncate = path
        self.delays["GET", path] = 90
        deadline = self.now + 90
        response = self.call("fetch", job_id=jid)
        self.assertEqual((response["state"], response["retry_at"]), ("RETRY_LATER", deadline))
        self.now += 4
        child = """
from tests import offline_acceptance
import json, sys
from pathlib import Path
from xfield_mcp import simulation
root, stamp, jid = sys.argv[1:]
app, _, _ = simulation.open_session(Path(root), now=lambda: float(stamp))
try:
    reply = app.call('fetch', {'job_id': jid})
    print(json.dumps([reply['state'], reply.get('retry_at')]))
finally:
    app.close()
"""
        for _ in range(2):
            result = subprocess.run([sys.executable, "-B", "-S", "-X", "utf8", "-c", child,
                                     str(self.root), str(self.now), jid], cwd=Path(__file__).resolve().parents[1],
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), ["RETRY_LATER", deadline])
        self.assertEqual(sum(call[1] == path for call in self.calls), 1)
        self.now = deadline
        self.truncate = None
        self.delays.clear()
        self.assertEqual(self.call("fetch", job_id=jid)["state"], "FETCHED")
        self.assertEqual(sum(call[1] == path for call in self.calls), 2)

    def test_truncated_json_cannot_confirm_submission_or_release_reservation(self):
        model = "krea2-gonzalomo-v4-snapshot"
        plan = self.prepare(model, "status framing")
        self.assertTrue(self.consent.review(plan["plan_id"], lambda _: True))
        job = self.call("submit", plan_id=plan["plan_id"])
        path = "/requests/" + job["request_id"] + "/status"
        self.truncate = "/api/v1/queue/" + model + path
        self.remote.replies["GET", path] = Reply(200, {"status": "CANCELLED"}, retry_after=40)
        start = self.now
        first = self.call("status", job_id=job["job_id"])
        self.assertEqual((first["state"], first["request_id"]), ("RETRY_LATER", job["request_id"]))
        budget = self.app.journal.budget()
        self.assertEqual((budget["active"], budget["reserved"]), (1, 10))
        self.truncate = None
        self.remote.replies["GET", path] = Reply(200, {"status": "CANCELLED"})
        self.now = start + 39
        waiting = self.call("status", job_id=job["job_id"])
        self.assertEqual((waiting["state"], waiting.get("retry_at"), self.remote.count("GET", path)),
                         ("RETRY_LATER", start + 40, 1))
        self.now = start + 40
        self.assertEqual(self.call("status", job_id=job["job_id"])["state"], "CANCELLED")
        self.assertEqual(self.remote.count("GET", path), 2)
        self.assertEqual(self.app.journal.budget()["reserved"], 0)
        plan = self.prepare(model, "POST framing")
        self.consent.review(plan["plan_id"], lambda _: True)
        self.truncate = "/api/v1/queue/" + model
        result = self.call("submit", plan_id=plan["plan_id"])
        self.assertEqual(result["state"], "UNKNOWN_SUBMISSION")
        self.assertEqual(self.call("submit", plan_id=plan["plan_id"]), result)
        self.assertEqual(self.app.journal.budget()["uncertain"], 10)
        self.assertEqual(self.remote.count("POST"), 2)

    def test_delivery_rechecks_cycle_after_connect_before_the_file_get(self):
        model = "krea2-gonzalomo-v4-snapshot"
        plan = self.prepare(model, "delivery deadline")
        self.consent.review(plan["plan_id"], lambda _: True)
        job = self.call("submit", plan_id=plan["plan_id"])
        for _ in range(3):
            self.now += 2
            self.call("status", job_id=job["job_id"])
        original = socket.socket.connect
        start = self.now

        def connect(sock, endpoint):
            original(sock, endpoint)
            if self.calls[-1][1].endswith("/requests/" + job["request_id"]):
                self.now = start + 601

        with patch.object(socket.socket, "connect", connect):
            reply = self.call("fetch", job_id=job["job_id"])
        self.assertEqual((reply["state"], reply["request_id"]), ("WAIT_TIMEOUT", job["request_id"]))
        self.assertFalse(any(path.startswith("/image/") for _, path, _, _ in self.calls))
        self.assertEqual(self.call("fetch", job_id=job["job_id"])["state"], "FETCHED")
        self.assertEqual(self.remote.count("POST"), 1)

    def open_profile(self, profile):
        self.now = time.time()
        project, state = self.root / "project", self.root / "profile"
        project.mkdir()
        source = self.root / "verified-fixture.json"
        source.write_bytes(canonical(profile))
        self.remote.maps.update(live.read_contract(source.read_bytes()).maps)
        live.provision(state, project, source)
        app = live.open_live(project, state=state, now=lambda: self.now)
        self.addCleanup(app.close)
        self.app = app
        app.adapter.transport.loopback_port = self.transport.loopback_port  # Python test seam only.
        return app

    def test_automatic_delivery_needs_consent_but_not_a_configured_host(self):
        profile = contract()
        del profile["delivery_hosts"]
        app = self.open_profile(profile)
        app.adapter.connection.save_key(KEY)
        app.journal.save_policy(replace(app.journal.policy(), enabled=True, daily=100, create=10, currency="USD", slots=2))
        plan = self.prepare(LIVE_MODEL, "automatic result")
        self.assertEqual(plan["state"], "PREPARED")
        self.assertEqual(self.call("submit", plan_id=plan["plan_id"])["state"], "CONSENT_REQUIRED")
        self.assertEqual(self.remote.count("POST"), 0)
        app.owner_decision(plan["plan_id"], plan["fingerprint"], True)
        job = self.call("submit", plan_id=plan["plan_id"])
        self.assertEqual(job["state"], "ACCEPTED")
        for expected in ("IN_QUEUE", "IN_PROGRESS", "COMPLETED"):
            self.now += 2
            self.assertEqual(self.call("status", job_id=job["job_id"])["state"], expected)
        path = f"/image/{job['request_id']}?ticket=fixture%2Fencoded"
        self.remote.result_url = "https://unlisted-delivery.invalid" + path
        result = self.call("fetch", job_id=job["job_id"])
        self.assertEqual(result["state"], "FETCHED", result)
        self.assertEqual(self.calls[-1], ("GET", path, None, b""))
        self.assertEqual(self.remote.count("POST"), 1)

    def test_fetch_does_not_adopt_a_wider_profile_after_metadata(self):
        app, _ = self.open_shared_profile()
        plan = self.prepare(LIVE_MODEL, "switch policy during metadata")
        app.owner_decision(plan["plan_id"], plan["fingerprint"], True)
        job = self.call("submit", plan_id=plan["plan_id"])
        for _ in range(3):
            self.now += 2
            self.call("status", job_id=job["job_id"])
        rid = job["request_id"]
        self.remote.result_url = f"https://unlisted-delivery.invalid/image/{rid}?ticket=synthetic"
        path = f"/queue/{LIVE_MODEL}/requests/{rid}"
        wider = contract()
        wider["delivery_hosts"].append("unlisted-delivery.invalid")
        source = self.root / "new-fixture.json"
        source.write_bytes(canonical(wider))
        original = self.remote.request

        def change_during_read(request, **kwargs):
            response = original(request, **kwargs)
            if request.path == path:
                app.adapter.connection.import_contract(source)
            return response

        with patch.object(self.remote, "request", side_effect=change_during_read):
            result = self.call("fetch", job_id=job["job_id"])
        self.assertEqual(result["state"], "UNSAFE_DELIVERY", result)
        self.assertFalse(any(route.startswith("/image/") for _, route, _, _ in self.calls))
        self.assertEqual(self.call("fetch", job_id=job["job_id"])["state"], "FETCHED")
        self.assertEqual(self.remote.count("POST"), 1)

    def test_closed_nested_compositions_preserve_body_and_reject_foreign_fields_and_addresses(self):
        profile = contract()
        props = profile["maps"][LIVE_MODEL]["schema"]["properties"]
        closed = dict(type="object", additionalProperties=False,
                      properties={"steps": {"type": "integer"}, "label": {"type": "string"}}, required=["steps"])
        props.update(options={"oneOf": [closed, {"const": "auto"}]},
                     entries={"type": "array", "items": {"allOf": [closed, dict(closed, required=["steps", "label"])]}},
                     frames={"type": "integer", "default": 12.0})
        app = self.open_profile(profile)
        app.adapter.connection.save_key(KEY)
        app.journal.save_policy(replace(app.journal.policy(), enabled=True, daily=100, create=10, currency="USD", slots=2))
        args = dict(operation="image.generate", model_id=LIVE_MODEL, prompt="closed schema", references=[],
                    currency="USD", ceiling="0.10")
        for settings in (dict(options={"steps": 12, "num_images": 2}),
                         dict(entries=[{"steps": 12, "label": "x", "webhook_url": None}]),
                         dict(options={"steps": 12, "label": "https://other.invalid"}),
                         dict(entries=[{"steps": 12, "label": " //other.invalid/x"}]),
                         dict(options={"steps": 12, "label": " ipfs:synthetic-address"}),
                         dict(entries=[{"steps": 12, "label": "https:/other.invalid"}])):
            with self.subTest(parameters=settings):
                self.assertEqual(self.call("prepare", **args, parameters=settings)["state"], "INVALID_INPUT")
        values = dict(options={"steps": 12}, entries=[{"steps": 8, "label": "synthetic"}])
        plans = [self.call("prepare", **args, parameters=settings) for settings in (values, dict(values, frames=12))]
        self.assertEqual([p["state"] for p in plans], ["PREPARED", "PREPARED"])
        self.assertEqual(plans[0]["operation_key"], plans[1]["operation_key"])
        for plan in plans:
            app.owner_decision(plan["plan_id"], plan["fingerprint"], True)
        self.assertEqual([self.call("submit", plan_id=p["plan_id"])["state"] for p in plans], ["ACCEPTED", "STALE_PLAN"])
        posts = [body for method, _, _, body in self.calls if method == "POST"]
        self.assertEqual(posts, [canonical(dict(values, frames=12, prompt=args["prompt"]))])

    def test_write_retry_after_is_shared_and_preserves_a_longer_pause(self):
        app = self.open_profile(contract())
        app.adapter.connection.save_key(KEY)
        app.journal.save_policy(replace(app.journal.policy(), enabled=True, daily=100, create=10, currency="USD", slots=2))
        other = live.open_live(app.root, state=app.adapter.connection.state, now=lambda: self.now)
        self.addCleanup(other.close)
        other.adapter.transport.loopback_port = self.transport.loopback_port
        route = f"/api/v1/queue/{LIVE_MODEL}"
        self.now = int(self.now)
        for method in ("NONE", "POST", "PUT", "LONGER"):
            with self.subTest(method=method):
                start = self.now
                if method == "POST":
                    self.delays["POST", route] = 40
                plan = self.prepare(LIVE_MODEL, method)
                app.owner_decision(plan["plan_id"], plan["fingerprint"], True)
                job = self.call("submit", plan_id=plan["plan_id"])
                self.assertEqual(job["state"], "ACCEPTED")
                self.delays.pop(("POST", route), None)
                rid = job["request_id"]
                status_path = f"{route}/requests/{rid}/status"
                cancel_path = f"{route}/requests/{rid}/cancel"
                ids = {"job_id": job["job_id"]}
                if method == "NONE":
                    self.assertEqual(self.call("cancel", **ids)["state"], "CANCEL_REQUESTED")
                    self.assertEqual(other.call("status", ids)["state"], "CANCELLED")
                    continue
                if method != "POST":
                    if method == "LONGER":
                        self.delays["GET", status_path] = 60
                    self.assertEqual(other.call("status", ids)["state"], "IN_QUEUE")  # POST without header.
                    self.delays["PUT", cancel_path] = 40
                    self.assertEqual(self.call("cancel", **ids)["state"], "CANCEL_REQUESTED")
                before = sum(path == status_path for _, path, _, _ in self.calls)
                delay = 60 if method == "LONGER" else 40
                for t in (start, start + delay - 1):
                    self.now = t
                    ans = other.call("status", ids)
                    self.assertEqual((ans["state"], ans.get("retry_at"), ans["request_id"]),
                                     ("POLL_TOO_SOON", start + delay, rid))
                self.assertEqual(sum(path == status_path for _, path, _, _ in self.calls), before)
                self.now = start + delay
                self.assertEqual(other.call("status", ids)["state"], "IN_QUEUE" if method == "POST" else "CANCELLED")
                self.assertEqual(sum(path == status_path for _, path, _, _ in self.calls), before + 1)
                if method == "POST":
                    self.assertEqual(self.call("cancel", **ids)["state"], "CANCEL_REQUESTED")  # PUT without header.
                    self.now += 2
                    self.assertEqual(other.call("status", ids)["state"], "CANCELLED")
        self.assertEqual((self.remote.count("POST"), self.remote.count("PUT")), (4, 4))

    def test_unsuccessful_cancel_preserves_retry_after_without_repeating_writes(self):
        app = self.open_profile(contract())
        app.adapter.connection.save_key(KEY)
        app.journal.save_policy(replace(app.journal.policy(), enabled=True, daily=200, create=10, currency="USD", slots=2))
        other = live.open_live(app.root, state=app.adapter.connection.state, now=lambda: self.now)
        self.addCleanup(other.close)
        other.adapter.transport.loopback_port = self.transport.loopback_port
        self.now = int(self.now)

        cases = [(408, 40, 0, False), (429, 40, 0, False), (503, 40, 0, False), (403, 40, 0, False),
                 (503, 0, 0, False), (403, 0, 0, False), (503, 40, 60, False),
                 (503, 40, 0, True), (429, 40, 0, True), (202, 40, 0, True), (202, 0, 0, True)]
        for code, cancel_delay, submit_delay, truncated in cases:
            with self.subTest(code=code, cancel_delay=cancel_delay, submit_delay=submit_delay, truncated=truncated):
                start = self.now
                route = f"/api/v1/queue/{LIVE_MODEL}"
                self.delays["POST", route] = submit_delay
                plan = self.prepare(LIVE_MODEL, f"cancel {code}/{cancel_delay}/{submit_delay}/{truncated}")
                app.owner_decision(plan["plan_id"], plan["fingerprint"], True)
                job = self.call("submit", plan_id=plan["plan_id"])
                self.assertEqual(job["state"], "ACCEPTED")
                ids, rid = {"job_id": job["job_id"]}, job["request_id"]
                path = f"/requests/{rid}"
                self.truncate = route + path + "/cancel" if truncated else None
                self.remote.replies["PUT", path + "/cancel"] = Reply(code, {}, retry_after=cancel_delay)
                response = self.call("cancel", **ids)
                self.assertEqual(other.call("cancel", ids), response)
                disposition = "denied" if not truncated and code == 403 else "unknown"
                self.assertEqual((response["state"], response["cancel_disposition"], response.get("cancel_http_status")),
                                 ("CANCEL_DENIED" if disposition == "denied" else "CANCEL_REQUESTED",
                                  disposition, None if truncated else code))
                listing = other.call("list_jobs", {})
                self.assertEqual(listing["jobs"][0]["state"], "ACCEPTED")
                self.assertEqual((listing["budget"]["active"], listing["budget"]["reserved"]), (1, 10))

                delay = max(cancel_delay, submit_delay)
                observed = []
                for elapsed in (0, delay - 1, delay) if delay else (0,):
                    self.now = start + elapsed
                    status = other.call("status", ids)
                    self.assertEqual((status["job_id"], status["request_id"]), (job["job_id"], rid))
                    observed.append((status["state"], status.get("retry_at"), self.remote.count("GET", path + "/status")))
                # Release the synthetic slot before checking the next independent response.
                self.remote.replies["GET", path + "/status"] = Reply(200, {"status": "COMPLETED"})
                self.now += 2
                self.assertEqual(other.call("status", ids)["state"], "COMPLETED")

                expected = [("POLL_TOO_SOON", start + delay, 0)] * 2 if delay else []
                self.assertEqual(observed, [*expected, ("IN_QUEUE", None, 1)])
        self.assertEqual((self.remote.count("POST"), self.remote.count("PUT")), (len(cases), len(cases)))

    def test_cancel_retry_after_blocks_a_reserved_get_before_dispatch(self):
        app = self.open_profile(contract())
        app.adapter.connection.save_key(KEY)
        app.journal.save_policy(replace(app.journal.policy(), enabled=True, daily=100, create=10, currency="USD", slots=2, wait=10))
        other = live.open_live(app.root, state=app.adapter.connection.state, now=lambda: self.now)
        self.addCleanup(other.close)
        other.adapter.transport.loopback_port = self.transport.loopback_port
        plan = self.prepare(LIVE_MODEL, "reserved GET")
        app.owner_decision(plan["plan_id"], plan["fingerprint"], True)
        job = self.call("submit", plan_id=plan["plan_id"])
        ids = {"job_id": job["job_id"]}
        self.delays["PUT", f"/api/v1/queue/{LIVE_MODEL}/requests/{job['request_id']}/cancel"] = 40
        original = socket.socket.connect
        cancelled = []

        def connect(sock, endpoint):
            original(sock, endpoint)
            if not cancelled:
                cancelled.append(None)
                cancelled[0] = self.call("cancel", **ids)["state"]

        start = self.now = int(self.now)
        with patch.object(socket.socket, "connect", connect):
            answer = other.call("status", ids)
        self.assertEqual(cancelled, ["CANCEL_REQUESTED"])
        self.assertEqual((answer["state"], answer.get("retry_at")), ("POLL_TOO_SOON", start + 40))
        self.assertEqual(self.remote.count("GET", "/status"), 0)
        self.now = start + 40
        self.assertEqual(other.call("status", ids)["state"], "CANCELLED")
        self.assertEqual((self.remote.count("POST"), self.remote.count("PUT"), self.remote.count("GET", "/status")), (1, 1, 1))

    def test_cancel_headers_defer_new_and_reserved_polls_before_reading_body(self):
        app, other = self.open_shared_profile()
        cases = [(False, False, 40, False), (True, False, 40, False),
                 (False, True, 40, False), (True, True, 40, True), (False, False, 0, False)]
        original_connect, original_read = socket.socket.connect, StrictResponse.read

        class Interrupted(BaseException):
            pass

        for truncated, reserved, delay, interrupted in cases:
            with self.subTest(truncated=truncated, reserved=reserved, delay=delay, interrupted=interrupted):
                start = self.now
                plan = self.prepare(LIVE_MODEL, f"header barrier {truncated}/{reserved}/{delay}")
                app.owner_decision(plan["plan_id"], plan["fingerprint"], True)
                job = self.call("submit", plan_id=plan["plan_id"])
                ids = {"job_id": job["job_id"]}
                path = f"/requests/{job['request_id']}"
                cancel_path = f"/api/v1/queue/{LIVE_MODEL}{path}/cancel"
                self.truncate = cancel_path if truncated else None
                self.remote.replies["PUT", path + "/cancel"] = Reply(202, {}, retry_after=delay)
                at_read, at_connect = threading.Event(), threading.Event()
                finish_read, finish_connect = threading.Event(), threading.Event()
                put_worker, get_worker = [], []

                def read(response, *args):
                    if threading.get_ident() in put_worker:
                        at_read.set()
                        self.assertTrue(finish_read.wait(8))
                        if interrupted:
                            raise Interrupted
                    return original_read(response, *args)

                def connect(sock, address):
                    original_connect(sock, address)
                    if threading.get_ident() in get_worker:
                        at_connect.set()
                        self.assertTrue(finish_connect.wait(8))

                def cancel():
                    put_worker.append(threading.get_ident())
                    return self.call("cancel", **ids)

                def poll():
                    get_worker.append(threading.get_ident())
                    return other.call("status", ids)

                with (patch.object(socket.socket, "connect", connect), patch.object(StrictResponse, "read", read),
                      ThreadPoolExecutor(max_workers=2) as workers):
                    try:
                        if reserved:
                            pending = workers.submit(poll)
                            self.assertTrue(at_connect.wait(5))
                        cancelling = workers.submit(cancel)
                        self.assertTrue(at_read.wait(5))
                        finish_connect.set()
                        answer = pending.result(5) if reserved else other.call("status", ids)
                        observed = (answer["state"], answer.get("retry_at"), self.remote.count("GET", path + "/status"))
                    finally:
                        finish_connect.set()
                        finish_read.set()
                    if interrupted:
                        with self.assertRaises(Interrupted):
                            cancelling.result(5)
                    else:
                        cancelling.result(5)

                after = other.call("cancel", ids)
                self.assertEqual(after["cancel_disposition"], "unknown" if truncated else "accepted")
                self.assertEqual(self.remote.count("PUT", path + "/cancel"), 1)
                self.remote.replies["GET", path + "/status"] = Reply(200, {"status": "COMPLETED"})
                self.now = start + max(2, delay)
                self.assertEqual(other.call("status", ids)["state"], "COMPLETED")
                self.assertEqual(observed, ("POLL_TOO_SOON", start + delay, 0) if delay else ("IN_QUEUE", None, 1))
        self.assertEqual((self.remote.count("POST"), self.remote.count("PUT")), (len(cases), len(cases)))

    def open_shared_profile(self):
        app = self.open_profile(contract())
        app.adapter.connection.save_key(KEY)
        app.journal.save_policy(replace(app.journal.policy(), enabled=True, daily=100, create=10, currency="USD", slots=2))
        other = live.open_live(app.root, state=app.adapter.connection.state, now=lambda: self.now)
        self.addCleanup(other.close)
        other.adapter.transport.loopback_port = self.transport.loopback_port
        self.now = int(self.now)
        return app, other

    def test_invalid_outcomes_keep_classification_and_defer_poll(self):
        app, other = self.open_shared_profile()
        cases = [("cancel", 202, True, "CANCEL_REQUESTED"), ("status", 200, True, "UNEXPECTED_STATUS"),
                 ("status", 403, False, "CHECK_ACCESS"), ("status", 200, False, "UNEXPECTED_STATUS")]
        for operation, code, invalid_json, classification in cases:
            with self.subTest(operation=operation, code=code, invalid_json=invalid_json):
                start = self.now
                plan = self.prepare(LIVE_MODEL, f"untrusted response {operation}/{code}/{invalid_json}")
                app.owner_decision(plan["plan_id"], plan["fingerprint"], True)
                job = self.call("submit", plan_id=plan["plan_id"])
                ids = {"job_id": job["job_id"]}
                path = f"/requests/{job['request_id']}"
                self.invalid_json = f"/api/v1/queue/{LIVE_MODEL}{path}/{operation}" if invalid_json else None
                method = "PUT" if operation == "cancel" else "GET"
                self.remote.replies[method, f"{path}/{operation}"] = Reply(code, {"status": "UNRECOGNIZED"}, retry_after=40)
                result = self.call(operation, **ids)
                self.invalid_json = None
                self.assertEqual(result["state"], classification)
                if operation == "cancel":
                    self.assertEqual((result["cancel_disposition"], result.get("cancel_http_status")), ("unknown", None))
                    self.assertEqual(other.call("cancel", ids), result)
                budget = other.call("list_jobs", {})["budget"]
                self.assertEqual((budget["active"], budget["reserved"]), (1, 10))

                before = int(operation == "status")
                observations = []
                for elapsed in (3, 39):
                    self.now = start + elapsed
                    result = other.call("status", ids)
                    observations.append((result["state"], result.get("retry_at"), self.remote.count("GET", path + "/status")))
                self.now = start + 40
                self.remote.replies["GET", path + "/status"] = Reply(200, {"status": "COMPLETED"})
                boundary = other.call("status", ids)
                if boundary["state"] != "COMPLETED":
                    # Keep the next subtest independent if a premature GET on +39 needs settling.
                    self.now += 2
                    self.assertEqual(other.call("status", ids)["state"], "COMPLETED")
                self.assertEqual(observations, [("POLL_TOO_SOON", start + 40, before)] * 2)
                self.assertEqual(boundary["state"], "COMPLETED")
                self.assertEqual(self.remote.count("GET", path + "/status"), before + 1)
        self.assertEqual((self.remote.count("POST"), self.remote.count("PUT")), (len(cases), 1))

    def test_imported_maps_preserve_exact_body_rates_reference_order_and_delivery(self):
        create, edit = "krea2-gonzalomo-v4-snapshot", "test-qwen-edit"
        wan, i2v = "wan-3.0-prime-uncensored", "wan-3.0-prime-i2v-uncensored"
        profile = contract()
        map_template = profile["maps"][LIVE_MODEL]
        profile.update(allowed_models=[create, edit, wan, i2v], maps={})
        uri = dict(type="string", pattern="^data:image/png;base64,")
        side = dict(type="integer", minimum=256, maximum=1536, multipleOf=16)
        size = dict(type="object", properties=dict(width=side, height=side),
                    required=["width", "height"], additionalProperties=False)
        steps = dict(type="integer", minimum=10, maximum=60, default=20)
        video = dict(duration=dict(type="integer", minimum=2, maximum=15),
                     resolution=dict(enum=["480p-portrait", "720p-landscape"]), audio=dict(type="boolean", default=False))
        routes = [(create, "image.generate", None, 0, {}, {}, [], "0.10"),
                  (edit, "image.edit", "image_urls", 3, dict(num_inference_steps=steps, image_size=size),
                   dict(num_inference_steps=37, image_size=dict(width=960, height=512)), ["blue.png", "red.png"], "0.10"),
                  (wan, "video.generate", "image_urls", 9, video,
                   dict(duration=7, resolution="480p-portrait"), ["red.png", "blue.png"], "0.26"),
                  (i2v, "video.generate", "image_url", 1, video,
                   dict(duration=3, resolution="720p-landscape"), ["blue.png"], "0.25")]
        for model, op, field, count, params, _, _, _ in routes:
            props = dict(prompt=dict(type="string"), **params)
            if field:
                props[field] = uri if count == 1 else dict(type="array", items=uri, minItems=1, maxItems=count)
            required = ["prompt", *([field] if field else [])]
            tariff = map_template["tariff"]
            if op == "video.generate":
                required += ["duration", "resolution"]
                tariff = dict(tariff, unit="second", rates={"480p-portrait": "0.037", "720p-landscape": "0.081"})
            profile["maps"][model] = dict(map_template, operation=op, ref_field=field, ref_min=int(bool(field)),
                                          ref_max=count, max_pixels=491_520 if model == edit else 0, tariff=tariff,
                                          schema=dict(type="object", additionalProperties=False, properties=props, required=required))

        app = self.open_profile(profile)
        app.adapter.connection.save_key(KEY)
        app.journal.save_policy(Policy(enabled=True, daily=300, create=100, edit=100, video=100, currency="USD",
                                       slots=3, revision=app.journal.policy().revision))
        for name in ("blue.png", "red.png"):
            (app.root / "inputs" / name).write_bytes((self.root / "inputs" / name).read_bytes())

        for model, op, field, _, _, params, refs, amount in routes:
            with self.subTest(model=model):
                before = self.remote.count("POST")
                args = dict(model_id=model, operation=op, prompt="imported map", references=refs, ceiling=amount, currency="USD")
                if model == edit:
                    too_large = dict(params, image_size=dict(width=960, height=528))
                    self.assertEqual(self.call("prepare", **args, parameters=too_large)["state"], "INVALID_INPUT")
                    self.assertEqual(self.call("prepare", **args, parameters=dict(params, steps=37))["state"], "INVALID_INPUT")
                elif op == "video.generate":
                    self.assertEqual(self.call("prepare", **args, parameters=dict(params, orientation="portrait"))["state"], "INVALID_INPUT")
                plan = self.call("prepare", **args, parameters=params)
                self.assertEqual((plan["state"], plan.get("amount")), ("PREPARED", amount), plan)
                app.owner_decision(plan["plan_id"], plan["fingerprint"], True)
                self.assertEqual(self.remote.count("POST"), before)
                job = self.call("submit", plan_id=plan["plan_id"])
                self.assertEqual((job["state"], job["mode"]), ("ACCEPTED", "live"), job)
                data = dict(params, prompt=args["prompt"])
                if op == "video.generate":
                    data["audio"] = False
                if field:
                    refs_data = ["data:image/png;base64," + base64.b64encode((app.root / "inputs" / ref).read_bytes()).decode()
                                 for ref in refs]
                    data[field] = refs_data[0] if field == "image_url" else refs_data
                self.assertEqual(self.calls[-1], ("POST", f"/api/v1/queue/{model}", f"Bearer {KEY}", canonical(data)))
                for status in ("IN_QUEUE", "IN_PROGRESS", "COMPLETED"):
                    self.now += 2
                    observed = self.call("status", job_id=job["job_id"])
                    self.assertEqual((observed["state"], observed["request_id"]), (status, job["request_id"]))
                result = self.call("fetch", job_id=job["job_id"])
                self.assertEqual((result["state"], result["request_id"]), ("FETCHED", job["request_id"]), result)
                kind = op.split(".")[0]
                self.assertEqual(self.calls[-1], ("GET", f"/{kind}/{job['request_id']}?ticket=synthetic", None, b""))
                self.assertEqual((app.root / "outputs" / result["result"]["name"]).read_bytes(), simulation._media(kind)[1])
                self.assertEqual(self.remote.count("POST"), before + 1)
        self.assertEqual(self.remote.billings(), 4)

    def test_bound_working_profile_uses_the_same_transport_and_guards(self):
        app = self.open_profile(contract())
        missing = self.call("list_models", kind="image")
        self.assertEqual((missing["state"], missing["account_access_verified"]), ("KEY_REQUIRED", False))
        self.assertFalse(self.calls)
        for key in ("wrong-fixture", "forbidden-fixture"):
            app.adapter.connection.save_key(key)
            denied = self.call("list_models", kind="image")
            self.assertEqual((denied["state"], denied["account_access_verified"]), ("CHECK_ACCESS", False))
            self.assertFalse(self.call("list_jobs")["account_access_verified"])
        app.adapter.connection.save_key(KEY)
        self.remote.replies[("GET", "/models?kind=image")] = Reply(503, {})
        unavailable = self.call("list_models", kind="image")
        self.assertEqual((unavailable["state"], unavailable["account_access_verified"]), ("CATALOG_UNAVAILABLE", False))
        catalog = self.call("list_models", kind="image")
        self.assertEqual((catalog["state"], catalog["account_access_verified"]), ("CATALOG", False))
        self.assertFalse(self.call("list_jobs")["account_access_verified"])
        app.adapter.connection.save_key(KEY + "-rotated")
        self.assertFalse(self.call("list_jobs")["account_access_verified"])
        self.assertEqual(self.call("list_models", kind="image")["state"], "CATALOG")
        self.assertEqual(self.calls[-1][2], "Bearer " + KEY + "-rotated")
        self.assertEqual(self.remote.count("POST"), 0)
        args = dict(operation="image.generate", model_id=LIVE_MODEL, prompt="fixture", parameters={},
                    references=[], ceiling="0.10", currency="USD")
        self.assertEqual(self.call("prepare", **args)["state"], "PAYMENT_DISABLED")
        app.journal.save_policy(replace(app.journal.policy(), enabled=True, currency="USD", slots=2, daily=50, create=10))
        plan = self.call("prepare", **args)
        self.assertEqual((plan["state"], plan["mode"], plan["amount"]), ("PREPARED", "live", "0.10"), plan)
        self.assertEqual(self.call("submit", plan_id=plan["plan_id"])["state"], "CONSENT_REQUIRED")
        app.owner_decision(plan["plan_id"], plan["fingerprint"], True)
        self.assertEqual(self.remote.count("POST"), 0)
        job = self.call("submit", plan_id=plan["plan_id"])
        self.assertEqual(job["state"], "ACCEPTED", job)
        known = self.call("list_jobs")["jobs"][0]
        self.assertEqual((known["state"], known["mode"], known["account_access_verified"]), ("ACCEPTED", "live", False))
        for _ in range(3):
            self.now += 2
            outcome = self.call("status", job_id=job["job_id"])
        self.assertEqual(outcome["state"], "COMPLETED")
        result = self.call("fetch", job_id=job["job_id"])
        self.assertEqual(result["state"], "FETCHED", result)
        self.assertIsNone(self.calls[-1][2])
        self.assertEqual(self.remote.count("POST"), 1)

    def test_recovery_preserves_observed_state_and_prevents_concurrent_get(self):
        app, other = self.open_shared_profile()
        for observed in ("IN_PROGRESS", "COMPLETED"):
            with self.subTest(observed=observed):
                plan = self.prepare(LIVE_MODEL, observed)
                app.owner_decision(plan["plan_id"], plan["fingerprint"], True)
                self.remote.timeout_after_post = True
                unknown = self.call("submit", plan_id=plan["plan_id"])
                jid, rid = unknown["job_id"], self.remote.last_unknown_id
                self.assertEqual(unknown["state"], "UNKNOWN_SUBMISSION")
                found = next(row for row in self.call("list_jobs")["jobs"] if row["job_id"] == jid)
                self.assertEqual((found["mode"], found["account_access_verified"]), ("live", False))
                prefix = f"/api/v1/queue/{LIVE_MODEL}/requests/{rid}/status"
                suffix = f"/requests/{rid}/status"
                start = self.now
                delay = 40 if observed == "IN_PROGRESS" else 0
                self.truncate = prefix
                self.remote.replies["GET", suffix] = Reply(200, {"status": "COMPLETED"}, retry_after=delay)
                with self.assertRaises(Fault) as failure:
                    app.recover_observation(jid, rid)
                self.assertEqual(failure.exception.code, "RECOVERY_UNVERIFIED")

                self.truncate = None
                self.remote.replies["GET", suffix] = Reply(202 if observed == "IN_PROGRESS" else 200,
                                                          {"status": observed})
                for elapsed in (2, 39) if delay else (1,):
                    self.now = start + elapsed
                    with self.assertRaises(Fault) as waiting:
                        other.recover_observation(jid, rid)
                    self.assertEqual(waiting.exception.code, "RECOVERY_UNVERIFIED")
                    self.assertEqual(self.remote.count("GET", suffix), 1)
                    self.assertEqual(other.call("status", {"job_id": jid})["state"], "UNKNOWN_SUBMISSION")
                    budget = other.call("list_jobs", {})["budget"]
                    self.assertEqual((budget["uncertain"], budget["active"]), (10, 1 if delay else 2))

                self.now = start + (delay or 2)
                execute = self.remote.request
                race = []

                def concurrent(request, **kwargs):
                    if request.path.endswith(suffix) and not race:
                        race.append(True)
                        try:
                            other.recover_observation(jid, rid)
                        except Fault as exc:
                            race.append(exc.code)
                    return execute(request, **kwargs)

                with patch.object(self.remote, "request", side_effect=concurrent):
                    app.recover_observation(jid, rid)
                self.assertEqual(race, [True, "RECOVERY_IN_PROGRESS"])
                self.assertEqual(app.journal.get(jid)["state"], observed)
                self.assertEqual(self.call("status", job_id=jid)["state"],
                                 "POLL_TOO_SOON" if observed == "IN_PROGRESS" else "COMPLETED")
                self.assertEqual(sum(route == prefix for _, route, _, _ in self.calls), 2)
                budget = app.journal.budget()
                self.assertEqual((budget["uncertain"], budget["reserved"], budget["estimate"]),
                                 (0, 10, 0) if observed == "IN_PROGRESS" else (0, 10, 10))
                if observed == "IN_PROGRESS":
                    self.now += 2
                    self.remote.replies["GET", suffix] = Reply(202, {"status": "IN_QUEUE"})
                    followup = self.call("status", job_id=jid)
                    self.assertEqual((followup["state"], followup["request_id"]), ("IN_PROGRESS", rid))
                    self.assertEqual(sum(route == prefix for _, route, _, _ in self.calls), 3)
        self.assertEqual(self.remote.count("POST"), 2)


if __name__ == "__main__":
    sys.addaudithook(loopback_only)
    unittest.main(verbosity=2)
