import io
import json
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import av
from PIL import Image

from .adapter import ORIGIN, Adapter, Download, MediaMap, Reply
from .common import Fault, canonical, digest, segment
from .files import pinned, pinned_directory
from .journal import Journal
from .policy import Policy
from .service import Service


def _integer(lo, hi, default=None, **fields):
    return dict(type="integer", minimum=lo, maximum=hi, **({"default": default} if default is not None else {}), **fields)


def _schema(extra, ref=None, count=0):
    props = dict(prompt=dict(type="string", minLength=1, maxLength=4000), seed=_integer(0, 2**32 - 1), **extra)
    if ref:
        uri = dict(type="string", pattern=r"^data:image/(png|jpeg|webp);base64,")
        props[ref] = uri if count == 1 else dict(type="array", minItems=1, maxItems=count, items=uri)
    return dict(type="object", properties=props, required=["prompt", *([ref] if ref else [])], additionalProperties=False)


def _size(maximum):
    side = _integer(256, maximum, multipleOf=16)
    dims = dict(type="object", properties=dict(width=side, height=side), required=["width", "height"], additionalProperties=False)
    return dict(oneOf=[dict(enum=["square", "portrait", "landscape"]), dims], default="square")


def _maps():
    krea = MediaMap("image", "image.generate", _schema(dict(steps=_integer(4, 20, 12), image_size=_size(2048))))
    qwen = MediaMap("image", "image.edit", _schema(dict(steps=_integer(10, 60, 20), image_size=_size(1536)), "image_urls", 3),
                    "image_urls", 1, 3)
    videos = {}
    for model, field, count in (("wan-3.0-prime-uncensored", "image_urls", 9), ("wan-3.0-prime-i2v-uncensored", "image_url", 1)):
        schema = _schema(dict(duration=_integer(2, 15, 5), resolution=dict(enum=["480p", "720p"], default="480p"),
                              orientation=dict(enum=["landscape", "portrait"], default="landscape"),
                              audio=dict(type="boolean", default=False)), field, count)
        videos[model] = MediaMap("video", "video.generate", schema, field, 1, count, (("480p", "0.037"), ("720p", "0.081")), True)
    return {"krea2-gonzalomo-v4-snapshot": krea, "test-krea-extra": krea, "test-qwen-edit": qwen,
            "test-incompatible": krea, "test-other-provider": krea, **videos}


PROVIDER_SCHEMA = """
CREATE TABLE calls(method TEXT NOT NULL, route TEXT NOT NULL);
CREATE TABLE remote(id TEXT PRIMARY KEY, model TEXT NOT NULL, body_hash TEXT NOT NULL,
                    attempt TEXT UNIQUE,
                    status TEXT NOT NULL DEFAULT 'ACCEPTED', billed INTEGER NOT NULL DEFAULT 0);
"""
HOST = "delivery.invalid"
PROFILE = ("xfield-demo", "xfield", "test-account", "simulate")


@lru_cache(maxsize=2)
def _media(kind):
    out = io.BytesIO()
    image = Image.new("RGB", (16, 16), (18, 40, 60))
    if kind == "image":
        image.save(out, "PNG")
        return "image/png", out.getvalue()
    with av.open(out, "w", format="mp4") as container:
        video = container.add_stream("mpeg4", rate=10)
        video.width, video.height, video.pix_fmt = 16, 16, "yuv420p"
        container.mux(video.encode(av.VideoFrame.from_image(image)))
        container.mux(video.encode())
    return "video/mp4", out.getvalue()


def _context(root):
    return digest(canonical([PROFILE, str(root).casefold()]))


def initialize(root, *, policy=Policy()):
    root = Path(root)
    with pinned_directory(root):
        if any(root.iterdir()):
            raise Fault("UNSAFE_ROOT", "Инициализация разрешена только в новом пустом каталоге имитации.")
        for name in ("inputs", "outputs", "state"):
            (root / name).mkdir()
        Journal.initialize(root / "state" / "journal.sqlite3", _context(root), policy)
        with closing(sqlite3.connect(root / "state" / "provider.sqlite3")) as db:
            db.executescript(PROVIDER_SCHEMA)


class SyntheticTransport:
    """No HTTP client, DNS, or key. Stores only synthetic counters and opaque metadata."""
    def __init__(self, path):
        self.path, self.maps = path, _maps()
        self.last_post = self.next_download = self.last_unknown_id = self.result_url = None
        self.replies = {}
        self.timeout_after_post = self.timeout_after_cancel = self.complete_before_cancel = False
        self.peer = "93.184.216.34"
        self.download_headers = None

    @contextmanager
    def _db(self):
        with pinned_directory(self.path.parent), pinned(self.path, shared_write=True):
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=4)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                yield db

    def request(self, request, *, timeout, attempt=None, before_send=None, on_retry_after=None):
        assert request.origin == ORIGIN and timeout <= 30
        if before_send is not None and not before_send():
            return None
        result = self._execute(request, attempt)
        if request.method == "POST" and self.timeout_after_post:
            self.timeout_after_post = False
            self.last_unknown_id = result.data.get("request_id")
            raise TimeoutError
        if request.method == "PUT" and self.timeout_after_cancel:
            self.timeout_after_cancel = False
            raise TimeoutError
        if on_retry_after is not None and result.retry_after:
            on_retry_after(result.retry_after)
        return result

    def _catalog(self, path):
        if path not in ("/models?kind=image", "/models?kind=video"):
            raise Fault("UNSAFE_ROUTE")
        kind = path.split("=")[1]
        models = [dict(id=model, kind=kind, available=True, provider="xfield", input_schema=mapping.schema)
                  for model, mapping in self.maps.items() if mapping.kind == kind]
        if kind == "image":
            for entry in models:
                if entry["id"] == "test-other-provider":
                    entry["provider"] = "different"
                elif entry["id"] == "test-incompatible":
                    entry["input_schema"] = {"$ref": "https://invalid.test/schema"}
            models.append(dict(id="test-unmapped", kind=kind, available=True, provider="xfield"))
        return Reply(200, {"data": models})

    def _execute(self, request, attempt):
        if self.path is None:  # Manual before setup: no journal, provider database or queue.
            if request.method != "GET" or request.body:
                raise Fault("UNSAFE_ROUTE")
            return self._catalog(request.path)
        with self._db() as db:
            db.execute("INSERT INTO calls VALUES (?,?)", (request.method, request.path))
            if request.method == "POST":
                self.last_post = request
            for method, suffix in self.replies:
                if request.method == method and request.path.endswith(suffix):
                    return self.replies.pop((method, suffix))
            if request.method == "GET" and request.path in ("/models?kind=image", "/models?kind=video"):
                return self._catalog(request.path)
            parts = request.path.strip("/").split("/")
            if len(parts) < 2 or parts[0] != "queue" or parts[1] not in self.maps:
                return Reply(404, {})
            model = parts[1]
            if request.method == "POST" and len(parts) == 2:
                rid = uuid4().hex
                db.execute("INSERT INTO remote(id,model,body_hash,attempt) VALUES (?,?,?,?)",
                           (rid, model, digest(request.body), attempt))
                return Reply(202, dict(request_id=rid, model_id=model))
            if len(parts) < 4 or parts[2] != "requests":
                return Reply(404, {})
            rid = parts[3]
            row = db.execute("SELECT status FROM remote WHERE id=? AND model=?", (rid, model)).fetchone()
            if row is None:
                return Reply(404, {})
            status = row[0]
            data = dict(request_id=rid, model=model)
            if request.method == "GET" and parts[4:] == ["status"]:
                status = {"ACCEPTED": "IN_QUEUE", "IN_QUEUE": "IN_PROGRESS", "IN_PROGRESS": "COMPLETED"}.get(status, status)
                db.execute("UPDATE remote SET status=?,billed=? WHERE id=?", (status, int(status == "COMPLETED"), rid))
                return Reply(202 if status in ("IN_QUEUE", "IN_PROGRESS") else 200, data | dict(status=status))
            if request.method == "PUT" and parts[4:] == ["cancel"]:
                status = "COMPLETED" if self.complete_before_cancel or status == "COMPLETED" else "CANCELLED"
                db.execute("UPDATE remote SET status=?,billed=? WHERE id=?", (status, int(status == "COMPLETED"), rid))
                return Reply(202, data)
            if request.method == "GET" and len(parts) == 4 and status == "COMPLETED":
                kind = self.maps[model].kind
                item = {"url": self.result_url or f"https://{HOST}/{kind}/{rid}?ticket=synthetic", "name": "../../ignored"}
                return Reply(200, data | dict(status=status, seed=842) | ({"images": [item]} if kind == "image" else {"video": item}))
            return Reply(404, {})

    def download(self, url, *, check_peer, timeout, before_send=None, on_retry_after=None):
        assert timeout <= 120
        self.download_headers = {}
        check_peer(self.peer)
        if before_send is not None and not before_send():
            return None
        if self.next_download is not None:
            result, self.next_download = self.next_download, None
            if on_retry_after is not None and result.retry_after:
                on_retry_after(result.retry_after)
            return result
        kind = urlsplit(url).path.split("/")[1]
        mime, body = _media(kind)
        return Download(200, mime, len(body), (body,))

    def count(self, method, suffix=""):
        with self._db() as db:
            return sum(path.endswith(suffix) for (path,) in db.execute("SELECT route FROM calls WHERE method=?", (method,)))

    def billings(self):
        with self._db() as db:
            return db.execute("SELECT COALESCE(SUM(billed),0) FROM remote").fetchone()[0]

    def verify(self, job, request_id):
        if not segment(request_id):
            return False
        with self._db() as db:
            return db.execute("SELECT 1 FROM remote WHERE id=? AND model=? AND body_hash=? AND attempt=?",
                              (request_id, job["model"], job["body_hash"], job["job_id"])).fetchone() is not None


class SimulationConsent:
    """In-process test double. There is no MCP tool or production configuration for this channel."""
    def __init__(self, app, transport):
        self.app, self.transport = app, transport

    def review(self, plan_id, decide):
        with self.app.lock:
            plan = self.app.plans.get(plan_id)
            if not plan or self.app.now() >= plan.expires_at or plan.stamp(self.app.journal.context) != plan.fingerprint:
                return False
            # Only the test harness receives this view, including the JSON/data URIs from the actual snapshot.
            import copy
            if decide(copy.deepcopy(plan)) is not True:
                self.app.owner_decision(plan_id, plan.fingerprint, False)
                return False
            try:
                return self.app._remember_consent(plan)
            except Fault as exc:
                if exc.code in {"PLAN_EXPIRED", "POLICY_CHANGED", "STALE_PLAN"}:
                    return False
                raise

    def recover(self, job_id, request_id):
        return self.app.journal.recover(job_id, request_id,
                                        lambda job, rid, _: ("ACCEPTED" if self.transport.verify(job, rid) else None, 0))


def open_session(root, *, now=time.time):
    root = Path(root)
    try:
        with pinned_directory(root / "inputs"), pinned_directory(root / "outputs"), pinned_directory(root / "state"):
            transport = SyntheticTransport(root / "state" / "provider.sqlite3")
            with transport._db():
                pass
            journal = Journal(root / "state" / "journal.sqlite3", _context(root), now)
    except (OSError, sqlite3.Error):
        raise Fault("UNSAFE_ROOT", "Не найден безопасный локальный корень имитации.") from None
    maps = _maps()
    app = Service(Adapter(transport, maps, maps, {HOST}, now), journal, root, now, PROFILE)
    return app, transport, SimulationConsent(app, transport)
