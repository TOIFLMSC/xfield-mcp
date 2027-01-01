"""Per-stdio loopback owner channel; no browser command can dispatch a job."""
import base64
import hashlib
import json
import os
import re
import secrets
import socket
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import asdict, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from select import select

import av
import pywintypes

from .adapter import AUTO_MODELS, CHARACTER_SWAP, Adapter
from .common import Fault, canonical, digest
from .files import open_job_result
from .journal import TERMINAL, WAITING_STATES
from .policy import DEFAULT_CURRENCY, check_ceiling, money_units
from .previews import (IMAGE_ERRORS, ApprovedPreview, SessionPreviews, comparable, png_uri,
                       reopened_entries, result_entry, snapshot_entries, snapshot_image, snapshot_parts, title)
from .transport import parse_json

OPEN_TTL = 90
AUTH_TIMEOUT = 10
CHANNEL_TIMEOUT = 35
READ_COMPLETION_POLL = 0.25
FRAME_LIMIT = 8192
SAVE_KEY_FRAME_LIMIT = 6 * (4096 + 64) + 128  # Key and revision may both use six-byte JSON escapes.
WS_MAGIC = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
STATIC = {path: (kind, Path(__file__).with_name(file).read_bytes()) for path, kind, file in (
    ("/", "text/html; charset=utf-8", "panel.html"),
    ("/panel.js", "text/javascript; charset=utf-8", "panel.js"),
    ("/panel.css", "text/css; charset=utf-8", "panel.css"))}
FAMILY = {"/family/family.js": "text/javascript; charset=utf-8", "/family/family.css": "text/css; charset=utf-8",
          "/family/assets/inter-cyrillic-wght-normal.woff2": "font/woff2",
          "/family/assets/inter-latin-wght-normal.woff2": "font/woff2"}
POLICY_FIELDS = {"daily", "slots", "paused", "enabled"}
REVIEW_ERRORS = {"STALE_PLAN": "План устарел: эта операция уже занята или выполнена.",
                 "POLICY_CHANGED": "Настройки изменились. Подготовьте новый план.",
                 "PLAN_EXPIRED": "Срок плана истёк. Подготовьте новый план."}


def _reflects_key_fragment(encoded, key):
    # Reject recognizable chunks echoed in projected IDs/schema names. Smaller matches are often incidental.
    width = 8
    parts = {key[i:i + width] for i in range(len(key) - width + 1)}
    return bool(parts) and any(encoded[i:i + width] in parts for i in range(len(encoded) - width + 1))


class Panel(ThreadingHTTPServer):
    daemon_threads = False
    allow_reuse_address = False
    request_queue_size = 12

    def __init__(self, app, *, catalog_mode=None):
        self.app = app
        self.mode = app.mode if app is not None else catalog_mode
        if self.mode not in ("live", "simulate"):
            raise ValueError
        self.catalog_connection = None
        if app is None and self.mode == "live":
            from .live import CatalogConnection
            self.catalog_connection = CatalogConnection()
        self.catalog_worker = ThreadPoolExecutor(1, thread_name_prefix="xfield-catalog")
        self.catalog_busy = threading.Lock()
        self.previews = SessionPreviews()
        self.lock = threading.Lock()
        self.sockets, self.openings, self.resumptions = {}, {}, set()
        self.closing = False
        self.session = secrets.token_hex(4)
        super().__init__(("127.0.0.1", 0), Handler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = "http://" + self.host

    def server_bind(self):
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        # HTTPServer.server_bind would resolve the name for a server banner we never send.
        self.socket.bind(self.server_address)
        self.server_address = self.socket.getsockname()
        self.server_name, self.server_port = self.server_address

    def __enter__(self):
        self.worker = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.1}, name="xfield-panel")
        self.worker.start()
        return self

    def __exit__(self, *_):
        with self.lock:
            self.closing = True
            self.openings.clear()
            self.resumptions.clear()
            sockets = tuple(self.sockets.items())
        for sock, channel in sockets:
            try:
                if channel is not None:
                    channel.end_session()
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self.shutdown()
        self.server_close()
        self.worker.join()
        self.catalog_worker.shutdown()

    def catalog_current(self, stamp):
        if stamp is None:
            return True
        try:
            return stamp == (self.app.adapter.connection.check_ready()[1], self.app.journal.policy().revision)
        except Exception:
            return False

    def check_catalog(self, closed, revision=None):
        connection = self.catalog_connection
        stamp = revision if connection is not None else None
        catalog_fault = None
        try:
            from .diagnostics import inspect_catalog, inspect_delivery
            from .simulation import SyntheticTransport
            from .transport import HTTPTransport

            maps, allowed, key, hosts = {}, (), None, ()
            automatic = False
            if self.app is not None:
                source = self.app.adapter
                if source.connection:
                    generation = self.app.journal.policy().revision
                    profile, revision = source.connection.check_ready()
                    stamp = revision, generation
                    maps, allowed = profile.maps, profile.allowed
                    automatic = getattr(profile, "automatic", False)
                    hosts = profile.hosts or ()
                    key = source.connection.credential()
                else:
                    maps, allowed = source.maps, source.allowed
            if connection is not None:
                @contextmanager
                def hold_credential():
                    nonlocal catalog_fault
                    if catalog_fault is not None:
                        raise Fault(catalog_fault)
                    try:
                        with connection.hold_credential(revision) as key:
                            if closed.is_set() or self.closing:
                                raise Fault("SESSION_ENDED")
                            yield key
                    except Fault as fault:
                        if fault.code in ("CATALOG_STORAGE", "CATALOG_BUSY", "CATALOG_CHANGED"):
                            catalog_fault = fault.code
                        raise

                def credential():
                    if closed.is_set() or self.closing:
                        raise Fault("SESSION_ENDED")
                    with hold_credential() as key:
                        return key

                key = credential()  # Fail before transport creation, including for a stale or empty revision.
                transport = HTTPTransport(credential, catalog_only=True, catalog_credential_guard=hold_credential)
            elif self.mode == "live":
                if not key or not re.fullmatch(r"[!-~]{1,4096}", key):
                    return "error", {}, None

                def credential():
                    if closed.is_set() or self.closing or not self.catalog_current(stamp):
                        raise Fault("SESSION_ENDED")
                    return key

                transport = HTTPTransport(credential, catalog_only=True)
            else:
                transport = self.app.adapter.transport if self.app else SyntheticTransport(None)
            if closed.is_set() or self.closing:
                return "cancelled", {}, None
            # Inspect compatibility independently of the owner's selection, so a disabled model can be re-enabled.
            catalogs = inspect_catalog(Adapter(transport, maps, AUTO_MODELS if automatic else allowed, (), time.time,
                                               automatic=automatic, offers=self.app.adapter.offers if self.app else None))
            if automatic:
                for group in catalogs:
                    for row in group["models"]:
                        row.update(selectable=row["state"] == "match", enabled=row["id"] in allowed)
            if catalog_fault is not None:
                raise Fault(catalog_fault)  # Catalog inspection isolates per-kind faults; storage failures stop the whole check.
            if key:
                encoded = canonical(catalogs).decode("ascii")
                if key in encoded or connection is not None and _reflects_key_fragment(encoded, key):
                    return "error", {}, stamp if connection is not None else None
            delivery = inspect_delivery(transport, hosts, lambda: closed.is_set() or self.closing
                                        or not self.catalog_current(stamp))
            if delivery is None:
                return "changed", {}, None
            result = dict(catalogs=catalogs, delivery=delivery,
                          api_responded=getattr(transport, "api_responded", False) is True)
            return "ready", result, stamp
        except Fault as fault:
            if connection is not None:
                if fault.code in ("CATALOG_STORAGE", "CATALOG_BUSY"):
                    return "unavailable", {}, None
                if fault.code == "CATALOG_CHANGED":
                    return "changed", {}, None
            return "error", {}, stamp if connection is not None else None
        except Exception:
            return "error", {}, stamp if connection is not None else None  # Never relay exceptions or credentials.
        finally:
            self.catalog_busy.release()

    def process_request(self, request, address):
        with self.lock:
            if self.closing or len(self.sockets) >= self.request_queue_size:
                super().shutdown_request(request)
                return
            self.sockets[request] = None
        super().process_request(request, address)

    def shutdown_request(self, request):
        with self.lock:
            self.sockets.pop(request, None)
        super().shutdown_request(request)

    def handle_error(self, *_):
        pass  # Never log headers, frames, or application data.

    def open_url(self):
        """A fresh one-use URL for the Windows tray, never part of an HTTP request."""
        with self.lock:
            if self.closing:
                raise EOFError
            now = time.monotonic()
            self.openings = {token: expiry for token, expiry in self.openings.items() if expiry > now}
            if len(self.openings) >= 32:
                del self.openings[next(iter(self.openings))]
            token = secrets.token_urlsafe(32)
            self.openings[token] = now + OPEN_TTL
            return f"{self.origin}/#open={token}"

    def discard_open_url(self, url):
        with self.lock:
            self.openings.pop(url.removeprefix(f"{self.origin}/#open="), None)

    def authorize(self, payload):
        try:
            msg = parse_json(payload)
        except (ValueError, RecursionError):
            return None
        if (not isinstance(msg, dict) or set(msg) != {"type", "token"}
                or not isinstance(token := msg["token"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token)):
            return None
        with self.lock:
            if self.closing:
                return None
            if msg["type"] == "resume" and token in self.resumptions:
                return {"type": "ready"}
            if msg["type"] == "open" and self.openings.pop(token, 0) > time.monotonic():
                token = secrets.token_urlsafe(32)
                self.resumptions.add(token)
                return {"type": "ready", "resume": token}
            return None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    rbufsize = 0  # The frame-boundary readiness check must see bytes even after the HTTP upgrade.

    def setup(self):
        self.request.settimeout(CHANNEL_TIMEOUT)
        super().setup()

    def log_message(self, *_):
        pass

    def do_GET(self):
        self.close_connection = True
        if (self.request_version != "HTTP/1.1" or self.headers.get_all("Host") != [self.server.host]
                or self.headers.get_all("Transfer-Encoding") or self.headers.get_all("Content-Length")):
            self.empty(400)
            return
        if self.path == "/channel":
            self.channel()
            return
        if self.headers.get("Upgrade") is not None or self.path not in STATIC and self.path not in FAMILY:
            self.empty(404)
            return
        if self.path in STATIC:
            content_type, body = STATIC[self.path]
        else:
            content_type = FAMILY[self.path]
            try:
                body = (Path(__file__).parent / self.path[1:]).read_bytes()
            except OSError:
                self.empty(404)
                return
        self.send_response_only(200)
        self.send_header("Content-Type", content_type)
        origin = self.server.origin
        fonts = " ".join(origin + path for path, mime in FAMILY.items() if mime == "font/woff2")
        self.send_header("Content-Security-Policy", f"default-src 'none'; script-src {origin}/panel.js "
                         f"{origin}/family/family.js; img-src data:; style-src {origin}/panel.css {origin}/family/family.css; "
                         f"font-src {fonts}; connect-src ws://{self.server.host}/channel; "
                         "frame-ancestors 'none'; form-action 'none'; base-uri 'none'")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_error(self, code, *_):
        self.empty(code)

    def empty(self, status):
        self.close_connection = True
        self.send_response_only(status)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def channel(self):
        headers = self.headers
        keys = headers.get_all("Sec-WebSocket-Key", [])
        if (headers.get_all("Origin") != [self.server.origin] or headers.get_all("Upgrade") != ["websocket"]
                or headers.get_all("Sec-WebSocket-Version") != ["13"]
                or "upgrade" not in {part.strip().lower() for part in headers.get("Connection", "").split(",")}
                or len(keys) != 1 or not re.fullmatch(r"[A-Za-z0-9+/]{22}==", keys[0])):
            self.empty(403)
            return
        accept = base64.b64encode(hashlib.sha1(keys[0].encode("ascii") + WS_MAGIC).digest()).decode("ascii")
        self.send_response_only(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.writes = threading.Lock()
        self.channel_closed = threading.Event()
        media_ready = threading.Event()
        media_ready.set()
        actions = Actions(self.server.app, self.server.previews)
        connection = self.server.catalog_connection
        owner_live = self.server.mode == "live" and self.server.app is not None
        frame_limit = SAVE_KEY_FRAME_LIMIT if owner_live or connection is not None else FRAME_LIMIT
        catalog_fields = {"type"} if connection is None else {"type", "revision"}
        worker = None
        catalog = None

        def read_media(payload, finished):
            try:
                revision = None
                if finished is None:
                    reply = actions.request(payload)
                else:
                    state, result, stamp = finished.result()
                    if connection is not None:
                        revision = stamp
                    elif not self.server.catalog_current(stamp):
                        state, result = "changed", {}
                    reply = dict(type="catalog", state=state, catalogs=[]) | result
                self.frame(1, canonical(reply), ready=media_ready, catalog_revision=revision)
            except Exception:
                # Close the channel rather than leaving a request without a reply or logging private data.
                self.stop_channel()

        def start_read(payload, finished=None):
            nonlocal worker
            if worker is not None:
                worker.join()
            media_ready.clear()
            worker = threading.Thread(target=read_media, args=(payload, finished), name="xfield-panel-media")
            worker.start()

        try:
            opcode, payload = self.read_frame(time.monotonic() + AUTH_TIMEOUT)
            ready = self.server.authorize(payload) if opcode == 1 else None
            if ready is None:
                self.frame(1, canonical({"type": "access_denied"}))
                self.frame(8, struct.pack("!H", 1008))
                return
            with self.server.lock:
                if self.server.closing:
                    return
                self.server.sockets[self.request] = self
            self.frame(1, canonical(ready))
            while True:
                self.wait_for_frame(media_ready)
                opcode, payload = self.read_frame(limit=frame_limit)
                if opcode == 8:
                    self.frame(8, struct.pack("!H", 1000))
                    return
                if opcode == 9:
                    self.frame(10, payload)
                elif opcode == 1:
                    try:
                        msg = parse_json(payload)
                    except (ValueError, RecursionError):
                        msg = None
                    verb = msg.get("type") if isinstance(msg, dict) else None
                    if not isinstance(verb, str):
                        verb = None
                    save = verb == "save_key" and set(msg) == {"type", "revision", "key"}
                    if len(payload) > FRAME_LIMIT:
                        big_save = (save and len(payload) <= SAVE_KEY_FRAME_LIMIT
                                    and isinstance(msg["key"], str) and len(msg["key"]) <= 4096
                                    and isinstance(msg["revision"], str) and len(msg["revision"]) <= 64)
                        if not big_save:
                            raise ValueError
                    if (self.server.app is not None and verb == "revoke" and set(msg) == {"type", "action", "revoke_id"}
                            and type(msg["revoke_id"]) is int and 0 < msg["revoke_id"] <= 2**31 - 1):
                        # Only the existing revoke verb can bypass a media read, using this connection's token.
                        reply = actions.request(canonical(dict(type=verb, action=msg["action"])))
                        self.frame(1, canonical(dict(reply, revoke_id=msg["revoke_id"])))
                    elif not media_ready.is_set():
                        self.frame(8, struct.pack("!H", 1008))
                        return
                    elif owner_live and verb in {"set_model", "save_key", "delete_key"}:
                        try:
                            reply = actions.owner_request(msg)
                        finally:
                            del msg, payload
                        self.frame(1, canonical(reply))
                    elif (verb == "catalog_status" and set(msg) == {"type"}
                          or verb == "catalog" and set(msg) == catalog_fields
                          and (connection is None or isinstance(msg["revision"], str))):
                        state = "pending"
                        if verb == "catalog":
                            if self.server.catalog_busy.acquire(blocking=False):
                                catalog = self.server.catalog_worker.submit(self.server.check_catalog, self.channel_closed,
                                                                            msg.get("revision"))
                            else:
                                state = "busy"
                        elif catalog is None:
                            state = "cancelled"
                        elif catalog.done():
                            # Profile and journal reads must not hold up a revoke on this socket.
                            start_read(payload, catalog)
                            catalog = None
                            continue
                        self.frame(1, canonical(dict(type="catalog", state=state, catalogs=[])))
                    elif self.server.app is None:
                        if msg == {"type": "view"}:
                            reply = dict(type="view", mode=self.server.mode, catalog_only=True)
                            if connection is not None:
                                reply["connection"] = connection.status()
                        elif connection is not None and (save or verb == "delete_key" and set(msg) == {"type", "revision"}):
                            try:
                                if worker is not None:
                                    worker.join()  # Finish releasing this socket's preceding catalog delivery guard.
                                if not isinstance(msg["revision"], str):
                                    state, status = "invalid", connection.status()
                                elif save:
                                    state, status = connection.save_key(msg["revision"], msg["key"])
                                else:
                                    state, status = connection.delete_key(msg["revision"])
                                reply = dict(type="connection", state=state, connection=status)
                            finally:
                                del msg, payload
                        else:
                            reply = dict(type="error", state="INVALID_PANEL_REQUEST")
                            del msg, payload
                        self.frame(1, canonical(reply))
                    elif verb in ("view", "review", "preview", "inspect_job", "job_action"):
                        start_read(payload)
                    else:
                        self.frame(1, canonical(actions.request(payload)))
        except (OSError, EOFError):
            pass
        except ValueError:
            self.frame(8, struct.pack("!H", 1002))
        finally:
            self.stop_channel()  # Notify the peer before waiting for local decoding to finish.
            if worker is not None:
                worker.join()

    def end_session(self):
        # Best effort. Never wait behind a media frame or a peer that stopped reading.
        if not self.writes.acquire(blocking=False):
            return
        try:
            if not self.channel_closed.is_set() and select([], [self.request], [], 0)[1]:
                self.request.send(b"\x88\x02" + struct.pack("!H", 1001))
        except OSError:
            pass
        finally:
            self.channel_closed.set()
            self.writes.release()

    def stop_channel(self):
        self.channel_closed.set()
        try:
            self.request.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def wait_for_frame(self, media_ready):
        # An authorized tab may sleep between frames. A partial frame still has
        # its own deadline, including during a media read.
        while not media_ready.is_set():
            if select([self.request], [], [], READ_COMPLETION_POLL)[0]:
                return
        select([self.request], [], [])

    def exact(self, size, deadline):
        data = bytearray()
        while len(data) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select([self.request], [], [], remaining)[0]:
                raise TimeoutError
            chunk = self.rfile.read(size - len(data))
            if not chunk:
                raise EOFError
            data.extend(chunk)
        return data

    def read_frame(self, deadline=None, *, limit=FRAME_LIMIT):
        # Browser protocol: masked final text and control frames only, no extensions.
        if deadline is None:
            deadline = time.monotonic() + CHANNEL_TIMEOUT
        flags, size = self.exact(2, deadline)
        opcode = flags & 15
        if flags != (128 | opcode) or opcode not in {1, 8, 9, 10} or not size & 128:
            raise ValueError
        size &= 127
        if opcode >= 8 and (size > 125 or opcode == 8 and size == 1):
            raise ValueError
        if size == 126:
            size, = struct.unpack("!H", self.exact(2, deadline))
            if not 126 <= size <= limit:
                raise ValueError
        elif size == 127:
            if limit <= 65535:
                raise ValueError
            size, = struct.unpack("!Q", self.exact(8, deadline))
            if not 65535 < size <= limit:
                raise ValueError
        mask, data = self.exact(4, deadline), self.exact(size, deadline)
        return opcode, bytes(byte ^ mask[index % 4] for index, byte in enumerate(data))

    def frame(self, opcode, data, *, ready=None, catalog_revision=None):
        with self.writes, ExitStack() as guard:
            if self.channel_closed.is_set():
                return
            if catalog_revision is not None:
                try:
                    if not guard.enter_context(self.server.catalog_connection.guard_delivery(catalog_revision)):
                        data = canonical(dict(type="catalog", state="changed", catalogs=[]))
                except Fault as fault:
                    if fault.code not in ("CATALOG_STORAGE", "CATALOG_BUSY"):
                        raise
                    data = canonical(dict(type="catalog", state="unavailable", catalogs=[]))
            size = len(data)
            length = bytes([size]) if size <= 125 else (b"\x7e" + struct.pack("!H", size) if size <= 65535
                                                       else b"\x7f" + struct.pack("!Q", size))
            if ready is not None:
                ready.set()  # A peer may send its next ordinary request as soon as this frame reaches it.
            self.wfile.write(bytes([128 | opcode]) + length + data)
            if opcode == 8:
                self.channel_closed.set()


class Actions:
    def __init__(self, app, previews=None):
        self.app = app
        self.previews = previews if previews is not None else SessionPreviews()
        self.review = self.settings = None
        self.job_action = None
        self.model_action = None
        self.revokes = {}
        self.revoke_lock = threading.Lock()

    def owner_request(self, msg):
        try:
            verb = msg.get("type")
            connection, journal = self.app.adapter.connection, self.app.journal
            if verb == "set_model" and set(msg) == {"type", "action", "model_id", "enabled"}:
                action, self.model_action = self.model_action, None
                if not action or msg["action"] != action[0]:
                    raise Fault("STALE_ACTION")
                if not isinstance(msg["model_id"], str) or type(msg["enabled"]) is not bool:
                    raise ValueError
                connection.set_model(journal, action[1], msg["model_id"], msg["enabled"])
                return dict(type="receipt", state="MODEL_UPDATED")
            if (verb == "save_key" and set(msg) == {"type", "revision", "key"}
                    or verb == "delete_key" and set(msg) == {"type", "revision"}):
                key = msg.get("key")
                if key is None and verb == "save_key":
                    key = ""  # A null save argument is invalid; only delete_key can clear the key.
                state, status = connection.update_key(journal, msg["revision"], key)
                return dict(type="connection", state=state, connection=status)
        except Fault as exc:
            return dict(type="error", state=exc.code, message=exc.message)
        except (OSError, pywintypes.error):
            return dict(type="error", state="PROFILE_STORAGE")
        except ValueError:
            pass
        return dict(type="error", state="INVALID_PANEL_REQUEST")

    def request(self, payload):
        try:
            msg = parse_json(payload)
            if not isinstance(msg, dict) or not isinstance(verb := msg.get("type"), str):
                raise ValueError
            if verb == "view" and set(msg) == {"type"}:
                return self.view()
            if verb == "inspect_job" and set(msg) == {"type", "job_id"} and isinstance(msg["job_id"], str):
                self.job_action = None
                if not re.fullmatch(r"[a-f0-9]{32}", msg["job_id"]):
                    raise ValueError
                return self.inspect_job(msg["job_id"])
            if verb == "job_action":
                return self.run_job_action(msg)
            if verb == "review" and set(msg) == {"type", "plan_id"} and isinstance(msg["plan_id"], str):
                return self.show_review(msg["plan_id"])
            if verb == "preview" and set(msg) in ({"type", "plan_id"}, {"type", "plan_id", "details"}) and isinstance(msg["plan_id"], str):
                if not re.fullmatch(r"[a-f0-9]{32}", msg["plan_id"]):
                    raise ValueError
                if "details" in msg and msg["details"] is not True:
                    raise ValueError
                return self.preview(msg["plan_id"], details=True) if "details" in msg else self.preview(msg["plan_id"])
            if verb == "decide" and set(msg) == {"type", "action", "allow"} and type(msg["allow"]) is bool:
                action, self.review = self.review, None
                if not action or msg["action"] != action[0]:
                    raise Fault("STALE_ACTION")
                _, pid, approved = action
                with self.previews.decisions:
                    self.app.owner_decision(pid, approved.fingerprint, msg["allow"])
                    with self.previews.lock:
                        self.previews.thumbnails.pop(pid, None)
                        if msg["allow"]:
                            self.previews.remember(pid, approved)
                return dict(type="receipt", state="CONFIRMED" if msg["allow"] else "REJECTED")
            if verb == "revoke" and set(msg) == {"type", "action"} and isinstance(msg["action"], str):
                with self.revoke_lock:
                    pid = self.revokes.pop(msg["action"], None)
                    if not pid or not self.app.revoke_waiting(pid):
                        raise Fault("STALE_ACTION")
                with self.previews.decisions, self.previews.lock:
                    self.previews.approved.pop(pid, None)
                    self.previews.thumbnails.pop(pid, None)
                return dict(type="receipt", state="REVOKED")
            if verb == "save_policy" and set(msg) - {"shared_budget"} == {"type", "action", "values"}:
                action, self.settings = self.settings, None
                values = msg["values"]
                shared = msg.get("shared_budget", False)
                if type(shared) is not bool:
                    raise ValueError
                if not action or msg["action"] != action[0] or not isinstance(values, dict) or not values or not set(values) <= POLICY_FIELDS:
                    raise Fault("STALE_ACTION")
                current = action[1]
                proposed = replace(current, currency=current.currency or DEFAULT_CURRENCY, **values)
                if current.currency and current.currency != DEFAULT_CURRENCY:
                    proposed = replace(proposed, enabled=False)
                elif shared or not current.separate_limits:
                    daily = proposed.daily
                    proposed = replace(proposed, shared_budget=True, wait=600, create=daily, edit=daily, video=daily)
                connection = self.app.adapter.connection
                with connection.owner_guard() if connection is not None else nullcontext():
                    self.app.journal.save_policy(proposed)
                return dict(type="receipt", state="POLICY_SAVED")
        except Fault as exc:
            return dict(type="error", state=exc.code, message=exc.message)
        except (*IMAGE_ERRORS, TypeError, KeyError, RecursionError):
            pass
        return dict(type="error", state="INVALID_PANEL_REQUEST")

    def inspect_job(self, job_id):
        job = self.app.journal.get(job_id)
        commands = []
        if job["state"] == "COMPLETED":
            if job["result"]:
                commands.extend(("open", "folder"))
            commands.append("fetch")
            if job["charged_units"] is None:
                commands.append("charge")
        elif job["state"] == "UNKNOWN_SUBMISSION" and self.app.adapter.connection:
            commands.append("recover")
        elif job["request_id"] and job["state"] not in TERMINAL:
            commands.append("status")
            if not job["cancel_disposition"] and not job["read_only"]:
                commands.append("cancel")
        action = secrets.token_hex(16)
        self.job_action = action, job, commands
        return dict(type="job", job_id=job_id, request_id=job["request_id"], model_id=job["model"],
                    amount=job["amount"], currency=job["currency"], charged_units=job["charged_units"],
                    state=job["state"], action=action, commands=commands)

    def run_job_action(self, msg):
        action, self.job_action = self.job_action, None
        if not action or msg.get("action") != action[0]:
            raise Fault("STALE_ACTION")
        _, job, commands = action
        command = msg.get("command")
        expected = {"type", "action", "command"}
        if command in ("charge", "recover"):
            expected.add("value")
            if not isinstance(msg.get("value"), str):
                raise ValueError
        if command not in commands or set(msg) != expected:
            raise ValueError
        job_id = job["job_id"]
        if self.app.journal.get(job_id) != job:
            raise Fault("STALE_ACTION")
        if command == "charge":
            connection = self.app.adapter.connection
            with connection.owner_guard() if connection is not None else nullcontext():
                self.app.journal.record_charge(job_id, money_units(msg["value"]), job["currency"])
            return dict(type="receipt", state="CHARGE_SAVED")
        if command == "recover":
            self.app.recover_observation(job_id, msg["value"])
            return dict(type="receipt", state="RECOVERED")
        if command in ("open", "folder"):
            root = self.app.root / "outputs"
            try:
                meta = json.loads(job["result"])
                with open_job_result(root, job_id, job["kind"], meta):
                    os.startfile(root if command == "folder" else root / meta["name"])
            except (OSError, ValueError, Fault):
                raise Fault("INVALID_RESULT", "Не удалось открыть файл. Проверьте результат этого задания.") from None
            return dict(type="receipt", state="OPENED")
        # Only status, cancel and fetch can be offered by inspect_job. Never accept submit here.
        result = self.app.call(command, {"job_id": job_id})
        return dict(type="receipt" if result["ok"] else "error", state=result["state"], message=result.get("message"))

    def view(self):
        app = self.app
        with self.revoke_lock:
            known = {plan_id: token for token, plan_id in self.revokes.items()}
        self.prepare_thumbnail()
        queue = app.list_jobs()
        pending = app.review_plans()
        with self.previews.lock:
            plans = self.plan_rows(pending)
            for row in (*queue["waiting"], *queue["jobs"]):
                if data := self.previews.approved.get(row["plan_id"]):
                    row.update(title=data.title, operation=data.operation)
                    if data.source_thread:
                        row["source_thread"] = data.source_thread
        # Shared waiting rows carry only journal metadata. Review still uses this process's plans.
        waiting, tokens = [], {}
        with self.revoke_lock:
            for row in queue["waiting"]:
                token = known.get(row["plan_id"])
                if token is not None and token not in self.revokes:
                    continue  # This view may predate a revoke on the same channel; never reissue its token.
                token = token or secrets.token_hex(16)
                tokens[token] = row["plan_id"]
                row["action"] = token
                waiting.append(row)
            self.revokes = tokens
        connection = app.adapter.connection
        extra = {}
        if connection is not None:
            policy, extra["connection"], profile = connection.owner_status(app.journal, include_models=True)
            if profile is None:
                self.model_action = None
                extra["profile_error"] = "UNVERIFIED_PROFILE"
            elif profile.automatic:
                if not self.model_action or self.model_action[1] != policy.revision:
                    self.model_action = secrets.token_hex(16), policy.revision
                extra.update(model_action=self.model_action[0], enabled_models=sorted(profile.allowed))
        else:
            policy = app.journal.policy()
        if not self.settings or self.settings[1].revision != policy.revision:
            self.settings = secrets.token_hex(16), policy
        return dict(type="view", mode=app.mode, catalog_only=False, plans=plans, waiting=waiting, jobs=queue["jobs"],
                    budget=queue["budget"], effective_slots=queue["effective_slots"],
                    policy=asdict(policy) | dict(separate_limits=policy.separate_limits), policy_action=self.settings[0], **extra)

    def prepare_thumbnail(self):
        previews = self.previews
        if not previews.reads.acquire(blocking=False):
            return  # Polling never waits for a different tab's media read.
        try:
            plans = self.app.review_plans()
            with previews.lock:
                now = time.monotonic()
                if now < previews.next_thumbnail:
                    return
                plan = next((p for p in plans if p.references and len(p.snapshot.body) <= 6 * 1024**2
                             and previews.thumbnails.get(p.plan_id, (None,))[0] != p.fingerprint), None)
                if plan is None:
                    return
                previews.next_thumbnail = now + 1
                marker = previews.thumbnails[plan.plan_id] = (plan.fingerprint, None)
            thumbnail = None
            try:
                _, refs = snapshot_parts(plan)
                image, _, _ = snapshot_image(refs[0][1], (72, 54))
                thumbnail = png_uri(image)
            except IMAGE_ERRORS:
                pass
            ready = self.plan_state(plan.plan_id).get("state") == "CONSENT_REQUIRED"
            with previews.lock:
                if previews.thumbnails.get(plan.plan_id) is marker:
                    if ready:
                        previews.thumbnails[plan.plan_id] = (plan.fingerprint, thumbnail)
                    else:
                        del previews.thumbnails[plan.plan_id]
        finally:
            previews.reads.release()

    def plan_rows(self, plans):
        cache = self.previews.thumbnails
        active = {p.plan_id for p in plans}
        for pid in cache.keys() - active:
            del cache[pid]
        rows = []
        for p in plans:
            row = dict(plan_id=p.plan_id, model_id=p.model_id, amount=p.amount, currency=p.currency,
                       expires_at=p.expires_at, title=title(p.prompt), operation=p.operation)
            if p.previous_amount is not None:
                row.update(previous_amount=p.previous_amount, quote_id=p.fingerprint)
            if p.source_thread:
                row["source_thread"] = p.source_thread
            fingerprint, thumbnail = cache.get(p.plan_id, (None, None))
            if fingerprint == p.fingerprint and thumbnail:
                row["thumbnail"] = thumbnail
            rows.append(row)
        return rows

    def plan_state(self, plan_id):
        return self.app.list_jobs(plan_id=plan_id).get("review", {})

    def require_review(self, plan_id):
        state = self.plan_state(plan_id).get("state")
        if state != "CONSENT_REQUIRED":
            if state in REVIEW_ERRORS:
                raise Fault(state, REVIEW_ERRORS[state])
            raise Fault("STALE_ACTION", "План больше не ожидает решения.")

    def pending_plan(self, plan_id):
        return next((p for p in self.app.review_plans() if p.plan_id == plan_id), None)

    def show_review(self, plan_id):
        self.review = None
        app = self.app
        with self.previews.reads:
            self.require_review(plan_id)
            plan = self.pending_plan(plan_id)
            if plan is None or plan.stamp(app.journal.context) != plan.fingerprint:
                self.require_review(plan_id)
                raise Fault("STALE_ACTION")
            body, refs = snapshot_parts(plan)
            images = snapshot_entries(refs)
            checksum = digest(plan.snapshot.body)
        policy, budget = app.journal.policy_and_budget()
        blocked = None
        self.require_review(plan_id)
        if self.pending_plan(plan_id) is not plan:
            raise Fault("STALE_ACTION")
        if policy.revision != plan.policy_revision:
            raise Fault("POLICY_CHANGED", REVIEW_ERRORS["POLICY_CHANGED"])
        try:
            check_ceiling(plan.amount, plan.ceiling)
            policy.check(plan.operation, money_units(plan.amount), plan.currency)
            if budget["available"] < money_units(plan.amount):
                raise Fault("BUDGET_LIMIT")
        except Fault as exc:
            blocked = exc.code
        action = secrets.token_hex(16)
        self.review = action, plan.plan_id, ApprovedPreview(plan.fingerprint, checksum, title(plan.prompt), plan.operation,
                                                           tuple((ref["name"], ref["sha256"]) for ref in images),
                                                           plan.source_thread, dict(body=body, model_id=plan.model_id, count=1))
        return dict(type="review", action=action, plan_id=plan.plan_id, request_sha256=checksum,
                    model_id=plan.model_id, operation=plan.operation, body=body, references=images, count=1, amount=plan.amount,
                    previous_amount=plan.previous_amount, quote_id=plan.fingerprint if plan.previous_amount is not None else None,
                    currency=plan.currency, ceiling=plan.ceiling, price=plan.price, available=budget["available"],
                    expires_at=plan.expires_at, blocked=blocked, source_thread=plan.source_thread)

    def preview(self, plan_id, *, details=False):
        response = dict(type="preview", plan_id=plan_id, operation="", references=[], result=None, comparable=False,
                        reason="Нет доступного просмотра для этой задачи в текущей сессии.")
        with self.previews.reads:
            state = self.plan_state(plan_id)
            if state.get("state") == "CONSENT_REQUIRED":
                plan = self.pending_plan(plan_id)
                if plan and plan.stamp(self.app.journal.context) == plan.fingerprint:
                    _, refs = snapshot_parts(plan)
                    images = snapshot_entries(refs)
                    if (self.plan_state(plan_id).get("state") == "CONSENT_REQUIRED"
                            and self.pending_plan(plan_id) is plan):
                        response.update(operation=plan.operation, references=images,
                                        reason="Результат ещё не получен локально.")
                return response
            with self.previews.lock:
                approved = self.previews.approved.get(plan_id)
            if not approved:
                return response
            job_id = state.get("job_id")
            if not job_id:
                if state.get("state") not in WAITING_STATES.values():
                    return response
                with self.app.lock:
                    plan = self.app.plans.get(plan_id)
                    waiting = plan is not None
                    if waiting and (plan.fingerprint, plan.request_sha256) != (approved.fingerprint, approved.body_hash):
                        return response
                    del plan
                if not waiting:
                    # A concurrent submit can replace the waiting plan before media reading starts.
                    job_id = self.plan_state(plan_id).get("job_id")
                    if not job_id:
                        return response
            job = self.app.journal.get(job_id) if job_id else None
            if job_id and (job is None or job["plan_id"] != plan_id or not approved.matches(job)):
                return response

            video_first = approved.details["model_id"] == CHARACTER_SWAP
            references, base = reopened_entries(self.app.root / "inputs", approved.references, video_first)
            result, same_view = None, False
            reason = "Результат ещё не получен локально."
            if job is not None and job["state"] == "COMPLETED" and job["result"]:
                try:
                    result, image = result_entry(self.app.root / "outputs", job)
                except (*IMAGE_ERRORS, av.error.FFmpegError, TypeError, KeyError):
                    reason = "Локальный результат отсутствует, изменился или недоступен для просмотра."
                else:
                    reason = "Для этой задачи доступен только раздельный просмотр."
                    if approved.operation == "image.edit" and base is not None and job["kind"] == "image":
                        same_view = comparable(base, image)
                        reason = "" if same_view else "Не удалось подтвердить совпадение ракурса."

            with self.app.lock:
                current = self.plan_state(plan_id)
                current_job_id = current.get("job_id")
                latest = self.app.journal.get(current_job_id) if current_job_id else None
                if current_job_id:
                    valid = (job_id in (None, current_job_id) and latest is not None
                             and latest["plan_id"] == plan_id and approved.matches(latest))
                else:
                    plan = self.app.plans.get(plan_id)
                    valid = (job_id is None and current.get("state") in WAITING_STATES.values() and plan is not None
                             and (plan.fingerprint, plan.request_sha256) == (approved.fingerprint, approved.body_hash))
            with self.previews.lock:
                if not valid or self.previews.approved.get(plan_id) is not approved:
                    return dict(response, reason="Состояние задачи изменилось. Откройте просмотр повторно.")
            # State changes do not change the approved request. A decoded result is valid only for the same observation.
            if (job is not None and job["state"] == "COMPLETED" and job["result"]
                    and any(latest[key] != job[key] for key in ("state", "result", "kind", "request_id"))):
                result, same_view = None, False
                reason = "Локальный результат изменился и требует повторной проверки."
            if len(references) != len(approved.references):
                reason = " ".join(filter(None, ("Часть исходников отсутствует или изменилась.", reason)))
            if details and approved.details is not None:
                response["details"] = dict(approved.details, request_sha256=approved.body_hash,
                                           source_thread=approved.source_thread,
                                           files=[dict(name=name, sha256=checksum) for name, checksum in approved.references])
            return dict(response, operation=approved.operation, references=references, result=result,
                        comparable=same_view, reason=reason)
