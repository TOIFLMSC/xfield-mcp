import io
import json
import re
import sqlite3
import time
from contextlib import closing, contextmanager, nullcontext
from copy import deepcopy
from dataclasses import asdict, replace
from decimal import Decimal, DecimalException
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


def _size(maximum, presets=("square", "portrait", "landscape"), *, union="oneOf"):
    side = _integer(256, maximum, multipleOf=16)
    dims = dict(type="object", properties=dict(width=side, height=side), required=["width", "height"], additionalProperties=False)
    return {union: [dict(enum=list(presets)), dims], "default": "square"}


def _maps():
    # Bounds/defaults not supplied by the observed contract are demo choices, not provider guarantees.
    one_image = _integer(1, 1, 1)
    image_count = _integer(1, 4, 1)
    negative_prompt = dict(type="string", maxLength=4000)
    krea_qwen_presets = ("square", "portrait", "landscape", "wide", "square_hd", "portrait_4_3", "portrait_16_9",
                         "landscape_4_3", "landscape_16_9")
    edit_presets = ("square", "portrait", "landscape", "portrait_4_3", "landscape_4_3", "tall", "wide", "ultrawide")
    krea = MediaMap("image", "image.generate", _schema(dict(
        num_inference_steps=_integer(4, 20, 12), guidance_scale=dict(type="number", minimum=0, maximum=10),
        image_size=_size(2048, krea_qwen_presets, union="anyOf"), realism_strength=dict(type="number", minimum=0, maximum=2),
        num_images=one_image)))
    qwen = MediaMap("image", "image.edit", _schema(dict(
        num_inference_steps=_integer(10, 60, 20), guidance_scale=dict(type="number", minimum=0),
        lora_scale=dict(type="number", minimum=0), negative_prompt=negative_prompt,
        image_size=_size(1536, krea_qwen_presets, union="anyOf"),
        num_images=one_image), "image_urls", 3), "image_urls", 1, 3)
    edit_size = dict(type="string", enum=[*edit_presets, *(name + "_2k" for name in edit_presets)], default="square")
    edit = MediaMap("image", "image.edit", _schema(dict(image_size=edit_size, num_images=image_count), "image_urls", 9),
                    "image_urls", 1, 9, (("", "0.13"),))

    resolutions = ["draft", "standard", "native"]
    swap_resolution = dict(type="string", enum=[*resolutions, "portrait"], default="standard")
    ref2va_resolution = dict(swap_resolution, enum=[*swap_resolution["enum"], "square"])
    pink_resolution = dict(swap_resolution, enum=[*resolutions, "sample"])
    pink = _schema(dict(duration=dict(type="number", minimum=2, maximum=15, default=5), resolution=pink_resolution, negative_prompt=negative_prompt,
                        negative_audio_prompt=negative_prompt), "image_url", 1)
    pink["required"] = ["prompt"]
    point = dict(type="array", minItems=2, maxItems=2, items=False,
                 prefixItems=[dict(type="number", minimum=0, maximum=1) for _ in range(2)])
    swap = _schema(dict(
        duration=dict(type="number", minimum=4, maximum=30, default=5), resolution=swap_resolution,
        video_url=dict(type="string", pattern="^data:video/mp4;base64,"), detect_at=dict(type="number", minimum=0),
        subject=dict(type="integer", minimum=0),
        subject_point=dict(anyOf=[point, dict(type="null")], default=None),
        match_source=dict(type="boolean"), swap_strength=dict(type="number", minimum=0, maximum=1),
        turbo=dict(type="boolean"), num_inference_steps=dict(type="integer", minimum=1)), "image_urls", 3)
    swap["required"].append("video_url")
    videos = {
        "pinkcherry-1.8": MediaMap("video", "video.generate", pink, "image_url", 0, 1, (("", "0.32"),)),
        "minimax-h3-ref2va": MediaMap("video", "video.generate", _schema(dict(
            duration=dict(type="number", minimum=5, maximum=15, default=5), resolution=ref2va_resolution),
            "image_urls", 9), "image_urls", 1, 9, (("", "0.41"),)),
        "minimax-h3-character-swap": MediaMap("video", "video.generate", swap, "image_urls", 1, 3, (("", "0.62"),)),
    }
    # Synthetic, per-second demo rates; orientation variants use the same rate as their base resolution.
    rates = tuple((base + suffix, amount) for base, amount in (("480p", "0.037"), ("720p", "0.081"), ("1080p", "0.137"))
                  for suffix in ("", "_portrait", "_square"))
    for model, field, count in (("wan-3.0-prime-uncensored", "image_urls", 9), ("wan-3.0-prime-i2v-uncensored", "image_url", 1),
                                ("happywan-prime-pro-uncensored", "image_urls", 9)):
        schema = _schema(dict(duration=dict(type="number", minimum=2, maximum=15, default=5),
                              resolution=dict(type="string", enum=[key for key, _ in rates], default="480p"),
                              audio=dict(type="boolean", default=False), num_images=image_count), field, count)
        videos[model] = MediaMap("video", "video.generate", schema, field, 1, count, rates, True)

    # Keep the flat test records and their legacy schemas for independent control cases.
    test_krea = replace(krea, schema=_schema(dict(steps=_integer(4, 20, 12), image_size=_size(2048))))
    test_qwen = replace(qwen, schema=_schema(dict(steps=_integer(10, 60, 20), image_size=_size(1536)), "image_urls", 3))
    return {"krea2-gonzalomo-v4-snapshot": krea, "qwen-image-edit-2511-nsfw": qwen,
            "seedream-5.5-edit": edit, "wan-2.7-edit": edit, "test-krea-extra": test_krea, "test-qwen-edit": test_qwen,
            "test-incompatible": test_krea, "test-other-provider": test_krea, **videos}


def _provider_schema(model, local_schema):
    schema = deepcopy(local_schema)
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return schema
    if model in ("krea2-gonzalomo-v4-snapshot", "qwen-image-edit-2511-nsfw"):
        size = properties.get("image_size")
        branches = size.get("anyOf") if isinstance(size, dict) else None
        if isinstance(branches, list):
            for branch in branches:
                if isinstance(branch, dict) and branch.get("type") == "object" and branch.get("additionalProperties") is False:
                    # The catalog publishes this branch open; its active local map is closed.
                    branch.pop("additionalProperties")
    properties["webhook_url"] = dict(type="string", format="uri")
    if model in ("krea2-gonzalomo-v4-snapshot", "pinkcherry-1.8"):
        lora = dict(type="object", properties=dict(path=dict(type="string", minLength=1),
                                                  scale=dict(type="number", minimum=0, maximum=2)),
                    required=["path"], additionalProperties=False)
        properties.update(character=dict(type="string"), characters=dict(type="array", items=dict(type="string")),
                          loras=dict(type="array", maxItems=3, items=lora))
    return schema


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
        self.download_headers = None

    @contextmanager
    def _db(self):
        with pinned_directory(self.path.parent), pinned(self.path, shared_write=True):
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=4)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                yield db

    def request(self, request, *, timeout, attempt=None, before_send=None, on_retry_after=None, post_guard=None):
        assert request.origin == ORIGIN and timeout <= 30
        if before_send is not None and not before_send():
            return None
        with post_guard() if post_guard is not None else nullcontext():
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
        models = []
        for model, mapping in self.maps.items():
            if mapping.kind != kind or self.path is None and model.startswith("test-"):
                continue
            entry = dict(id=model, kind=kind, available=True, provider="xfield")
            rates = dict(mapping.rates)
            if model.startswith("test-"):
                pricing = dict(currency=mapping.currency, unit="second" if mapping.per_second else "request", rates=rates)
                entry.update(input_schema=mapping.schema, pricing=pricing)
            else:
                pricing = dict(prompt="0", completion="0", image="0", image_output="0", video_output="0", request=rates.get(""))
                if mapping.per_second:
                    pricing["video_second"] = rates
                    try:
                        pricing["request"] = format(5 * Decimal(rates.get("720p", "0")), "f")
                    except (DecimalException, TypeError, ValueError):
                        pricing["request"] = "0"  # The malformed rate remains visible in the synthetic table.
                entry.update(xfield=dict(input_schema=_provider_schema(model, mapping.schema)), pricing=pricing)
            models.append(entry)
        if kind == "image" and self.path is not None:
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

    def download(self, url, *, timeout, before_send=None, on_retry_after=None):
        assert timeout <= 120
        self.download_headers = {}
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
