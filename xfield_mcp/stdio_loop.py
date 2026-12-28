import _winapi
import asyncio
import msvcrt
import sys
from asyncio.windows_utils import PipeHandle, pipe
from concurrent.futures import ThreadPoolExecutor

import anyio
import pywintypes
import win32file
import win32pipe


async def stoppable_stdin(stop):
    """Read the single MCP input pipe without waiting inside a threading worker."""
    handle = msvcrt.get_osfhandle(sys.stdin.fileno())
    kind = win32file.GetFileType(handle)
    pending = bytearray()
    start = 0
    while not stop.is_set():
        end = pending.find(b"\n", start)
        if end >= 0:
            yield pending[:end + 1].decode("utf-8", "replace")
            del pending[:end + 1]
            start = 0
            continue
        start = len(pending)
        try:
            if kind == win32file.FILE_TYPE_PIPE:
                _, available, _ = win32pipe.PeekNamedPipe(handle, 0)
            else:
                # A standalone GUI may have a console but no MCP client.
                available = 65536 if kind == win32file.FILE_TYPE_DISK else 0
            if not available:
                await anyio.sleep(0.02)
                continue
            _, chunk = win32file.ReadFile(handle, min(available, 65536))
        except pywintypes.error as exc:
            if exc.winerror not in (109, 232):  # Broken pipe / no data.
                raise
            chunk = b""
        if not chunk:
            if pending and not stop.is_set():
                yield pending.decode("utf-8", "replace")
            break
        pending.extend(chunk)


class StdioLoop(asyncio.ProactorEventLoop):
    # Windows' default wake-up pair opens TCP loopback even for a stdio server.
    def _make_self_pipe(self):
        reader, writer = pipe(overlapped=(True, False))
        self._ssock, self._csock = PipeHandle(reader), PipeHandle(writer)
        win32pipe.SetNamedPipeHandleState(writer, win32pipe.PIPE_NOWAIT, None, None)
        self._internal_fds += 1

    def _write_to_self(self):
        writer = self._csock
        if writer is not None and writer.handle is not None:
            try:
                _winapi.WriteFile(writer.handle, b"\0", overlapped=False)
            except OSError:
                pass  # A full pipe already has a pending wake-up.


def run_stdio(function):
    # Off the main thread asyncio does not register the pipe as a signal socket.
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(anyio.run, function, backend_options={"loop_factory": StdioLoop}).result()
