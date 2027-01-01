"""Bounded Manual previews; no persistence or provider calls."""
import base64
import json
import math
from dataclasses import dataclass
from io import BytesIO
from threading import Lock

import av
from PIL import Image, ImageOps

from .adapter import CHARACTER_SWAP
from .common import Fault, digest
from .files import IMAGE_FORMATS, INPUT_LIMIT, PIXELS, mp4_frame, open_job_result, read_reference

PREVIEW_SIZE = (1024, 1024)
IMAGE_ERRORS = (OSError, ValueError, SyntaxError, Image.DecompressionBombError)


@dataclass(frozen=True)
class ApprovedPreview:
    fingerprint: str
    body_hash: str
    title: str
    operation: str
    references: tuple  # Ordered (relative name, SHA-256); never data URIs or image bytes.
    source_thread: dict | None = None
    details: dict | None = None

    def matches(self, job):
        return (job["fingerprint"], job["body_hash"]) == (self.fingerprint, self.body_hash)


class SessionPreviews:
    def __init__(self):
        self.lock = Lock()
        self.reads = Lock()
        self.decisions = Lock()  # Order approval publication and post-revoke cleanup, never media reads.
        self.approved = {}
        self.thumbnails = {}
        self.next_thumbnail = 0.0

    def remember(self, plan_id, data):
        self.thumbnails.pop(plan_id, None)
        self.approved[plan_id] = data
        while len(self.approved) > 64:
            self.approved.pop(next(iter(self.approved)))


def title(prompt):
    return " ".join(prompt.partition(".")[0].split())[:96].rstrip()


def snapshot_parts(plan):
    body = json.loads(plan.snapshot.body)
    refs = body.pop("image_urls", body.pop("image_url", []))
    refs = [refs] if isinstance(refs, str) else refs
    video = body.pop("video_url", None)
    if video is not None or plan.model_id == CHARACTER_SWAP:
        if plan.model_id != CHARACTER_SWAP or not isinstance(video, str) or not video.startswith("data:video/mp4;base64,"):
            raise ValueError
        refs = [video, *refs]
    if len(refs) != len(plan.references):
        raise ValueError
    return body, list(zip(plan.references, refs))


def image_from_stream(stream, *, limit=PREVIEW_SIZE, expected_mime=None):
    with Image.open(stream, formats=tuple(IMAGE_FORMATS)) as image:
        if (not 0 < image.width * image.height <= PIXELS or getattr(image, "is_animated", False)
                or expected_mime and IMAGE_FORMATS[image.format][0] != expected_mime):
            raise ValueError
        ImageOps.exif_transpose(image, in_place=True)
        size = image.size
        image.thumbnail(limit, Image.Resampling.LANCZOS)
        return image.convert("RGBA"), size


def png_uri(image):
    out = BytesIO()
    image.save(out, "PNG", compress_level=1)
    return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode("ascii")


def entry(name, checksum, image, size):
    return dict(name=name, width=size[0], height=size[1], sha256=checksum, preview=png_uri(image))


def _snapshot_bytes(uri, allowed):
    header, data = uri.split(",", 1)
    if header not in allowed or len(data) > ((INPUT_LIMIT + 2) // 3) * 4:
        raise ValueError
    raw = base64.b64decode(data, validate=True)
    if not 0 < len(raw) <= INPUT_LIMIT:
        raise ValueError
    return raw, allowed[header]


def snapshot_image(uri, limit=PREVIEW_SIZE):
    if uri.startswith("data:video/mp4;base64,"):
        raw, _ = _snapshot_bytes(uri, {"data:video/mp4;base64": "video/mp4"})
        try:
            image, size = video_frame(BytesIO(raw), limit=limit)
        except av.error.FFmpegError:
            raise ValueError from None
    else:
        raw, mime = _snapshot_bytes(uri, {"data:" + mime + ";base64": mime for mime, _ in IMAGE_FORMATS.values()})
        image, size = image_from_stream(BytesIO(raw), limit=limit, expected_mime=mime)
    return image, size, digest(raw)


def snapshot_entries(refs):
    result = []
    for number, (name, uri) in enumerate(refs, 1):
        image, size, checksum = snapshot_image(uri)
        result.append(dict(entry(name, checksum, image, size), number=number))
    return result


def reopened_entries(root, refs, video_first):
    result, base = [], None
    for number, (name, checksum) in enumerate(refs, 1):
        try:
            mime, raw = read_reference(root, name, video=number == 1 and video_first, expected_sha256=checksum)
            if mime == "video/mp4":
                image, size = video_frame(BytesIO(raw))
            else:
                image, size = image_from_stream(BytesIO(raw), expected_mime=mime)
            result.append(dict(entry(name, checksum, image, size), number=number))
            if len(refs) == 1:
                base = image
        except (Fault, *IMAGE_ERRORS, av.error.FFmpegError):
            pass
    return result, base


def video_frame(stream, *, limit=PREVIEW_SIZE):
    size = stream.seek(0, 2)
    stream.seek(0)
    frame = mp4_frame(stream, size)
    width, height = frame.width, frame.height
    scale = min(1, limit[0] / width, limit[1] / height)
    image = frame.reformat(width=max(1, round(width * scale)), height=max(1, round(height * scale)),
                           format="rgb24").to_image()
    return image, (width, height)


def result_entry(root, job):
    meta = json.loads(job["result"])
    with open_job_result(root, job["job_id"], job["kind"], meta) as stream:
        if job["kind"] == "image":
            image, size = image_from_stream(stream, expected_mime=meta["mime"])
        else:
            image, size = video_frame(stream)
        return entry(meta["name"], meta["sha256"], image, size), image


def comparable(base, result):
    """Reject weak, spatially inconsistent or differently framed luminance structure."""
    if min(*base.size, *result.size) < 48 or abs(math.log((base.width * result.height) /
                                                         (base.height * result.width))) > 0.025:
        return False

    def luma(image):
        rgba = image.convert("RGBA").resize((50, 50), Image.Resampling.LANCZOS)
        canvas = Image.new("RGB", rgba.size, (128, 128, 128))
        canvas.paste(rgba, mask=rgba.getchannel("A"))
        return canvas.convert("L").tobytes()

    a, b = luma(base), luma(result)
    tiles, dot, energy_a, energy_b = 0, 0, 0, 0
    for top in (1, 17, 33):
        for left in (1, 17, 33):
            aa = bb = ab = 0
            for y in range(top, top + 16):
                for x in range(left, left + 16):
                    i = y * 50 + x
                    for d in (1, 50):
                        da, db = a[i + d] - a[i - d], b[i + d] - b[i - d]
                        aa, bb, ab = aa + da * da, bb + db * db, ab + da * db
            if max(aa, bb) < 512 * 3**2:
                continue
            if min(aa, bb) < 512 * 2**2 or ab < 0.67 * math.sqrt(aa * bb):
                return False
            tiles, dot, energy_a, energy_b = tiles + 1, dot + ab, energy_a + aa, energy_b + bb
    return tiles >= 3 and dot >= 0.88 * math.sqrt(energy_a * energy_b)
