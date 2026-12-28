"""Per-stdio loopback owner channel; no browser command can dispatch a job."""
import base64
import hashlib
import json
import re
import secrets
import socket
import struct
import threading
import time
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path

from PIL import Image

from .common import Fault, canonical, digest
from .policy import Policy, money_units
from .transport import parse_json

CODE_TTL = 90
WS_MAGIC = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
STATIC = {path: (kind, Path(__file__).with_name(file).read_bytes()) for path, kind, file in (
    ("/", "text/html; charset=utf-8", "panel.html"), ("/panel.js", "text/javascript; charset=utf-8", "panel.js"))}
POLICY_FIELDS = set(asdict(Policy())) - {"revision"}


class Panel(ThreadingHTTPServer):
    daemon_threads = False
    allow_reuse_address = False
    request_queue_size = 12

    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.sockets, self.pending = set(), {}
        self.failures = []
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
            self.pending.clear()
            for sock in self.sockets:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        self.shutdown()
        self.server_close()
        self.worker.join()

    def process_request(self, request, address):
        with self.lock:
            if self.closing or len(self.sockets) >= self.request_queue_size:
                super().shutdown_request(request)
                return
            self.sockets.add(request)
        super().process_request(request, address)

    def shutdown_request(self, request):
        with self.lock:
            self.sockets.discard(request)
        super().shutdown_request(request)

    def handle_error(self, *_):
        pass  # Never log headers, frames, code, or application data.

    def challenge(self, channel):
        with self.lock:
            if self.closing:
                raise EOFError
            while (code := f"{secrets.randbelow(10**8):08d}") in self.pending:
                pass
            channel.deadline = time.monotonic() + CODE_TTL
            self.pending[code] = channel
            return code

    def bind(self, code):
        """Called only by the local Windows UI, never by an HTTP or WS route."""
        with self.lock:
            now = time.monotonic()
            self.failures = [stamp for stamp in self.failures if now - stamp < CODE_TTL]
            if self.closing or len(self.failures) >= 5:
                return False
            channel = self.pending.pop(code, None)
            if channel is None or channel.deadline <= now:
                self.failures.append(now)
                return False
            channel.bound.set()
            return True


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        self.request.settimeout(35)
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
        if self.path not in STATIC or self.headers.get("Upgrade") is not None:
            self.empty(404)
            return
        content_type, body = STATIC[self.path]
        self.send_response_only(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; img-src data:; "
                         f"connect-src ws://{self.server.host}; frame-ancestors 'none'; form-action 'none'; base-uri 'none'")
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
        self.bound = threading.Event()
        actions = Actions(self.server.app)
        code = None
        try:
            code = self.server.challenge(self)
            self.frame(1, canonical(dict(type="challenge", code=code, ttl=CODE_TTL, session=self.server.session)))
            while True:
                opcode, payload = self.read_frame()
                if opcode == 8:
                    self.frame(8, struct.pack("!H", 1000))
                    return
                if not self.bound.is_set() and time.monotonic() >= self.deadline:
                    self.frame(8, struct.pack("!H", 1008))
                    return
                if opcode == 9:
                    self.frame(10, payload)
                elif opcode == 1:
                    result = actions.request(payload) if self.bound.is_set() else {"type": "pending"}
                    self.frame(1, canonical(result))
        except (OSError, EOFError):
            pass
        except ValueError:
            self.frame(8, struct.pack("!H", 1002))
        finally:
            with self.server.lock:
                if self.server.pending.get(code) is self:
                    del self.server.pending[code]

    def exact(self, size):
        data = self.rfile.read(size)
        if len(data) != size:
            raise EOFError
        return data

    def read_frame(self):
        # Browser protocol: masked final text and control frames only, no extensions.
        flags, size = self.exact(2)
        opcode = flags & 15
        if flags != (128 | opcode) or opcode not in {1, 8, 9, 10} or not size & 128:
            raise ValueError
        size &= 127
        if size == 127 or opcode >= 8 and (size > 125 or opcode == 8 and size == 1):
            raise ValueError
        if size == 126:
            size, = struct.unpack("!H", self.exact(2))
            if not 126 <= size <= 8192:
                raise ValueError
        mask, data = self.exact(4), self.exact(size)
        return opcode, bytes(byte ^ mask[index % 4] for index, byte in enumerate(data))

    def frame(self, opcode, data):
        size = len(data)
        length = bytes([size]) if size <= 125 else (b"\x7e" + struct.pack("!H", size) if size <= 65535
                                                   else b"\x7f" + struct.pack("!Q", size))
        self.wfile.write(bytes([128 | opcode]) + length + data)


class Actions:
    def __init__(self, app):
        self.app = app
        self.review = self.settings = None
        self.revokes = {}

    def request(self, payload):
        try:
            msg = parse_json(payload)
            if not isinstance(msg, dict) or not isinstance(verb := msg.get("type"), str):
                raise ValueError
            if verb == "view" and set(msg) == {"type"}:
                return self.view()
            if verb == "review" and set(msg) == {"type", "plan_id"} and isinstance(msg["plan_id"], str):
                return self.show_review(msg["plan_id"])
            if verb == "decide" and set(msg) == {"type", "action", "allow"} and type(msg["allow"]) is bool:
                action, self.review = self.review, None
                if not action or msg["action"] != action[0]:
                    raise Fault("STALE_ACTION")
                _, pid, stamp = action
                self.app.owner_decision(pid, stamp, msg["allow"])
                return dict(type="receipt", state="CONFIRMED" if msg["allow"] else "REJECTED")
            if verb == "revoke" and set(msg) == {"type", "action"} and isinstance(msg["action"], str):
                pid = self.revokes.pop(msg["action"], None)
                if not pid or not self.app.revoke_waiting(pid):
                    raise Fault("STALE_ACTION")
                return dict(type="receipt", state="REVOKED")
            if verb == "save_policy" and set(msg) == {"type", "action", "values"}:
                action, self.settings = self.settings, None
                values = msg["values"]
                if not action or msg["action"] != action[0] or not isinstance(values, dict) or set(values) != POLICY_FIELDS:
                    raise Fault("STALE_ACTION")
                self.app.journal.save_policy(Policy(revision=action[1], **values))
                return dict(type="receipt", state="POLICY_SAVED")
        except Fault as exc:
            return dict(type="error", state=exc.code, message=exc.message)
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            pass
        return dict(type="error", state="INVALID_PANEL_REQUEST")

    def view(self):
        app = self.app
        queue = app.list_jobs()
        plans = [dict(plan_id=p.plan_id, model_id=p.model_id, amount=p.amount, currency=p.currency, expires_at=p.expires_at)
                 for p in app.review_plans()]
        # Shared waiting rows carry only journal metadata. Review still uses this process's plans.
        waiting = queue["waiting"]
        known = {plan_id: token for token, plan_id in self.revokes.items()}
        self.revokes.clear()
        for row in waiting:
            token = known.get(row["plan_id"]) or secrets.token_hex(16)
            self.revokes[token] = row["plan_id"]
            row["action"] = token
        policy = app.journal.policy()
        if not self.settings or self.settings[1] != policy.revision:
            self.settings = secrets.token_hex(16), policy.revision
        return dict(type="view", mode=app.mode, plans=plans, waiting=waiting, jobs=queue["jobs"],
                    budget=queue["budget"], effective_slots=queue["effective_slots"], policy=asdict(policy),
                    policy_action=self.settings[0])

    def show_review(self, plan_id):
        self.review = None
        app = self.app
        plan = next((p for p in app.review_plans() if p.plan_id == plan_id), None)
        if plan is None or plan.stamp(app.journal.context) != plan.fingerprint:
            raise Fault("STALE_ACTION")
        body = json.loads(plan.snapshot.body)
        refs = body.pop("image_urls", body.pop("image_url", []))
        refs = [refs] if isinstance(refs, str) else refs
        if len(refs) != len(plan.references):
            raise ValueError
        images = []
        for name, uri in zip(plan.references, refs):
            header, data = uri.split(",", 1)
            if header not in {"data:image/png;base64", "data:image/jpeg;base64", "data:image/webp;base64"}:
                raise ValueError
            raw = base64.b64decode(data, validate=True)
            with Image.open(BytesIO(raw)) as image:
                width, height = image.size
                image.thumbnail((480, 320))
                out = BytesIO()
                image.convert("RGBA").save(out, "PNG")
            images.append(dict(name=name, width=width, height=height, sha256=digest(raw),
                               preview="data:image/png;base64," + base64.b64encode(out.getvalue()).decode("ascii")))
        policy, budget = app.journal.policy_and_budget()
        blocked = None
        try:
            if policy.revision != plan.policy_revision:
                raise Fault("POLICY_CHANGED")
            policy.check(plan.operation, money_units(plan.amount), plan.currency)
            if budget["available"] < money_units(plan.amount):
                raise Fault("BUDGET_LIMIT")
        except Fault as exc:
            blocked = exc.code
        action = secrets.token_hex(16)
        self.review = action, plan.plan_id, plan.fingerprint
        return dict(type="review", action=action, plan_id=plan.plan_id, request_sha256=digest(plan.snapshot.body),
                    model_id=plan.model_id, operation=plan.operation, body=body, references=images, count=1, amount=plan.amount,
                    currency=plan.currency, ceiling=plan.ceiling, price=plan.price, available=budget["available"],
                    expires_at=plan.expires_at, blocked=blocked)
