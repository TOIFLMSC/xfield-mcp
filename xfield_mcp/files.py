import ctypes
import hashlib
import io
import msvcrt
import os
import re
import time
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from pathlib import Path, PureWindowsPath
from uuid import uuid4

import av
import pywintypes
import win32api
import win32file
from PIL import Image

from .common import Fault

INPUT_LIMIT = 20_000_000
IMAGE_LIMIT = 50 * 1024**2
VIDEO_LIMIT = 512 * 1024**2
PIXELS = 16_777_216
IMAGE_FORMATS = {"PNG": ("image/png", ".png"), "JPEG": ("image/jpeg", ".jpg"), "WEBP": ("image/webp", ".webp")}
RESERVED = re.compile(r"(?:CON|CONIN\$|CONOUT\$|PRN|AUX|NUL|(?:COM|LPT)[0-9¹²³])", re.I)
DIR, REPARSE = 0x10, 0x400
READ, WRITE, DELETE, ATTRS = 0x80000000, 0x40000000, 0x10000, 0x80
SHARE_READ, SHARE_WRITE = 1, 2
OPEN_EXISTING, CREATE_NEW = 3, 1
OPEN_REPARSE = 0x00200000
BACKUP_SEMANTICS = 0x02000000


def relative_parts(name):
    parts = re.split(r"[/\\]", name)
    if (not 1 <= len(parts) <= 16 or any(not 1 <= len(p) <= 180 or p.endswith((".", " "))
            or re.search(r'[<>:"|?*\x00-\x1f]', p) or RESERVED.fullmatch(p.split(".")[0].rstrip()) for p in parts)):
        raise Fault("UNSAFE_FILE", "Требуется безопасное относительное имя Windows.")
    return parts


@contextmanager
def pinned(path, *, directory=False, shared_write=False, create=False):
    """Pin the exact object without following its reparse point or sharing delete access."""
    access = ATTRS if directory or shared_write else READ
    if create:
        access |= WRITE | DELETE
    try:
        handle = win32file.CreateFile(str(path), access, SHARE_READ | (SHARE_WRITE if shared_write or directory else 0),
                                      None, CREATE_NEW if create else OPEN_EXISTING,
                                      OPEN_REPARSE | (BACKUP_SEMANTICS if directory else 0), None)
        try:
            info = win32file.GetFileInformationByHandle(handle)
            actual = win32file.GetFinalPathNameByHandle(handle, 0)
            if (info[0] & REPARSE or bool(info[0] & DIR) != directory or not actual.startswith("\\\\?\\")
                    or PureWindowsPath(actual[4:]) != PureWindowsPath(path) or (not directory and info[7] != 1)):
                raise OSError("unsafe Windows file handle")
            yield handle, info
        finally:
            handle.Close()
    except pywintypes.error:
        raise OSError("Windows file handle unavailable") from None


@contextmanager
def pinned_directory(path):
    path = Path(path)
    if not path.is_absolute() or len(path.drive) != 2 or path.drive[1] != ":" or ".." in path.parts:
        raise OSError("not a local absolute directory")
    with ExitStack() as pins:
        for parent in (*reversed(path.parents), path):
            pins.enter_context(pinned(parent, directory=True))
        yield path


def _stream(handle, mode):
    # Duplicate the handle: closing the Python stream does not release the original pin.
    process = win32api.GetCurrentProcess()
    copy = win32api.DuplicateHandle(process, handle, process, 0, False, 2)
    try:
        flags = os.O_BINARY | (os.O_RDONLY if mode == "rb" else os.O_RDWR)
        fd = msvcrt.open_osfhandle(int(copy), flags)
        copy.Detach()
    finally:
        copy.Close()
    return os.fdopen(fd, mode)


def _image(stream):
    with Image.open(stream, formats=tuple(IMAGE_FORMATS)) as image:
        if image.width * image.height > PIXELS or getattr(image, "is_animated", False):
            raise ValueError
        result = IMAGE_FORMATS[image.format]
        image.verify()
    stream.seek(0)
    with Image.open(stream, formats=tuple(IMAGE_FORMATS)) as image:
        image.load()
    return result


def read_reference(root, name, *, video=False, expected_sha256=None):
    parts = relative_parts(name)
    try:
        if video and Path(parts[-1]).suffix.lower() != ".mp4":
            raise ValueError
        with ExitStack() as stack:
            stack.enter_context(pinned_directory(root))
            parent = root
            for part in parts[:-1]:
                parent /= part
                stack.enter_context(pinned(parent, directory=True))
            handle, info = stack.enter_context(pinned(parent / parts[-1]))
            size = (info[5] << 32) | info[6]
            if not 0 < size <= INPUT_LIMIT:
                raise ValueError
            with _stream(handle, "rb") as stream:
                data = stream.read(INPUT_LIMIT + 1)
            if len(data) != size or expected_sha256 is not None and hashlib.sha256(data).hexdigest() != expected_sha256:
                raise ValueError
            stream = io.BytesIO(data)
            if video:
                mp4_frame(stream, size)
                return "video/mp4", data
            return _image(stream)[0], data
    except (OSError, ValueError, SyntaxError, av.error.FFmpegError, Image.DecompressionBombError):
        raise Fault("UNSAFE_FILE", "Референс недоступен, небезопасен или имеет неподдержанный формат.") from None


def _mp4_header(stream, size):
    prefix = stream.read(16)
    brand_box = int.from_bytes(prefix[:4], "big")
    if (len(prefix) < 16 or prefix[4:8] != b"ftyp" or not 16 <= brand_box <= min(size, 4096)
            or brand_box % 4 or not re.fullmatch(rb"(?:isom|iso[2-9]|mp4[12]|avc1|dash|M4V )", prefix[8:12])):
        raise ValueError
    compatible = stream.read(brand_box - 16)
    if len(compatible) != brand_box - 16 or any(
            compatible[i:i + 4] == b"qt  " or compatible[i:i + 2] == b"3g" for i in range(0, len(compatible), 4)):
        raise ValueError
    stream.seek(0)


MP4_OPTIONS = {"enable_drefs": "0", "use_absolute_path": "0", "protocol_whitelist": ""}


def mp4_frame(stream, size):
    """Decode one frame from a bounded local byte stream; never follow media links."""
    _mp4_header(stream, size)
    with av.open(stream, format="mp4", options={**MP4_OPTIONS, "probesize": "1048576",
                                               "analyzeduration": "1000000"}) as container:
        video, = container.streams.video
        if not 0 < video.width * video.height <= PIXELS:
            raise ValueError
        video.thread_count = 1
        video.codec_context.options = {"max_pixels": str(PIXELS)}
        total = 0
        for count, packet in enumerate(container.demux(video)):
            total += packet.size
            if count >= 64 or total > 16 * 1024**2:
                break
            for frame in packet.decode():
                if not 0 < frame.width * frame.height <= PIXELS:
                    raise ValueError
                return frame
    raise ValueError


def _mp4(stream, size):
    _mp4_header(stream, size)
    # Force the demuxer and disable external data references. Only the pinned file object is supplied.
    with av.open(stream, format="mp4", options=MP4_OPTIONS) as container:
        if len(container.streams.video) != 1:
            raise ValueError
        video = container.streams.video[0]
        if not 0 < video.width * video.height <= PIXELS:
            raise ValueError
        video.thread_count = 1
        for frame in container.decode(video):
            if 0 < frame.width * frame.height <= PIXELS:
                return "video/mp4", ".mp4"
            break
    raise ValueError


def checked_result(root, meta):
    if not meta:
        return False
    try:
        parts = relative_parts(meta["name"])
        if len(parts) != 1:
            return False
        with pinned_directory(root), pinned(root / parts[0]) as (handle, info):
            if (info[5] << 32 | info[6]) != meta["size"]:
                return False
            with _stream(handle, "rb") as stream:
                return hashlib.file_digest(stream, "sha256").hexdigest() == meta["sha256"]
    except (OSError, Fault):
        return False


@contextmanager
def open_job_result(root, job_id, kind, meta):
    """Hash and consume the fetched file through the same read-only pin."""
    name, size, mime, checksum = (meta[key] for key in ("name", "size", "mime", "sha256"))
    formats = dict(IMAGE_FORMATS.values()) if kind == "image" else {"video/mp4": ".mp4"} if kind == "video" else {}
    suffix = formats.get(mime)
    limit = IMAGE_LIMIT if kind == "image" else VIDEO_LIMIT
    if (not suffix or not re.fullmatch(r"[a-f0-9]{32}", job_id)
            or not re.fullmatch(job_id + r"-[a-f0-9]{32}" + re.escape(suffix), name)
            or type(size) is not int or not 0 < size <= limit
            or not re.fullmatch(r"[a-f0-9]{64}", checksum)):
        raise ValueError
    with pinned_directory(root), pinned(root / name) as (handle, info), _stream(handle, "rb") as stream:
        if (info[5] << 32 | info[6]) != size or hashlib.file_digest(stream, "sha256").hexdigest() != checksum:
            raise ValueError
        stream.seek(0)
        yield stream


class _Rename(ctypes.Structure):
    _fields_ = [("replace", wintypes.BOOL), ("root_directory", wintypes.HANDLE),
                ("length", wintypes.DWORD), ("name", wintypes.WCHAR * 1)]


_set_info = ctypes.WinDLL("kernel32", use_last_error=True).SetFileInformationByHandle
_set_info.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
_set_info.restype = wintypes.BOOL


def _rename_no_replace(handle, path):
    name = str(path).encode("utf-16-le")
    # The zeroed buffer includes a terminating WCHAR; FileNameLength excludes it.
    size = _Rename.name.offset + len(name) + ctypes.sizeof(wintypes.WCHAR)
    buf = ctypes.create_string_buffer(max(ctypes.sizeof(_Rename), size))
    info = _Rename.from_buffer(buf)
    info.length = len(name)
    ctypes.memmove(ctypes.addressof(buf) + _Rename.name.offset, name, len(name))
    if not _set_info(int(handle), 3, buf, len(buf)):  # FileRenameInfo, ReplaceIfExists = FALSE
        raise ctypes.WinError(ctypes.get_last_error())
    actual = win32file.GetFinalPathNameByHandle(handle, 0)
    resolved = PureWindowsPath(actual[4:])
    if not actual.startswith("\\\\?\\") or resolved != path or resolved.name != path.name:
        raise OSError("Windows renamed the file to an unexpected path")


def publish_result(root, download, kind, job_id, deadline):
    mimetypes = {entry[0] for entry in IMAGE_FORMATS.values()} if kind == "image" else {"video/mp4"}
    limit = IMAGE_LIMIT if kind == "image" else VIDEO_LIMIT
    if download.mime not in mimetypes or (download.length is not None and
            (type(download.length) is not int or not 0 < download.length <= limit)):
        raise Fault("INVALID_RESULT", "Недопустимый MIME или размер результата.")
    staging = root / f".{uuid4().hex}.part"
    try:
        with pinned_directory(root), pinned(staging, create=True) as (handle, _):
            published = False
            try:
                checksum, size = hashlib.sha256(), 0
                with _stream(handle, "w+b") as stream:
                    for chunk in download.chunks:
                        if time.monotonic() >= deadline or not isinstance(chunk, bytes):
                            raise ValueError
                        size += len(chunk)
                        if size > limit:
                            raise ValueError
                        checksum.update(chunk)
                        stream.write(chunk)
                    if not size or (download.length is not None and size != download.length):
                        raise ValueError
                    stream.flush()
                    os.fsync(stream.fileno())
                    stream.seek(0)
                    mime, suffix = _image(stream) if kind == "image" else _mp4(stream, size)
                    if mime != download.mime or time.monotonic() >= deadline:
                        raise ValueError
                name = f"{job_id}-{uuid4().hex}{suffix}"
                _rename_no_replace(handle, root / name)
                published = True
                return dict(name=name, size=size, mime=mime, sha256=checksum.hexdigest())
            finally:
                if not published:
                    delete = wintypes.BOOL(True)
                    _set_info(int(handle), 4, ctypes.byref(delete), ctypes.sizeof(delete))  # FileDispositionInfo
    except (OSError, ValueError, SyntaxError, av.error.FFmpegError, Image.DecompressionBombError):
        raise Fault("INVALID_RESULT", "Поток прерван, просрочен или не прошёл проверку файла.") from None
