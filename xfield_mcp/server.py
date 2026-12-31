import argparse
import json
import logging
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import anyio
from anyio.abc import ObjectReceiveStream
from mcp import types
from mcp.server import Server
from mcp.server.runner import _replay_from_opening_request, _serve_modern_stream
from mcp.server.stdio import stdio_server
from mcp.shared.message import SessionMessage
from pydantic import ValidationError

from . import simulation
from .common import Fault
from .service import TOOLS
from .stdio_loop import run_stdio, stoppable_stdin


def select_mode(provider, mode, project=None):
    if provider != "xfield":
        raise Fault("UNSUPPORTED_PROVIDER", "Допускается только XField, без запасного маршрута.")
    if mode == "simulate" and project is None:
        return
    if mode == "live" and project is not None and project.is_absolute():
        return
    raise Fault("LIVE_DISABLED", "Рабочий режим требует явно привязанного корня.")


async def serve(invoke, stop=None, *, mode="simulate", on_input_end=None):
    # SDK diagnostics can contain incoming frames or arguments. This process never logs them.
    logging.disable(logging.CRITICAL)

    async def list_tools(_ctx, _params):
        return types.ListToolsResult(tools=[types.Tool(name=name, description=desc, inputSchema=schema)
                                            for name, (desc, schema) in TOOLS.items()])

    async def call_tool(_ctx, params):
        try:
            reply = await anyio.to_thread.run_sync(invoke, params.name, params.arguments or {})
        except Exception:
            reply = Fault("INTERNAL", "Локальная операция прервана.", "Проверьте состояние, прежде чем продолжить.").result(mode=mode)
        return types.CallToolResult(isError=not reply["ok"], structuredContent=reply,
                                    content=[types.TextContent(type="text", text=json.dumps(reply, ensure_ascii=True))])

    server = Server("xfield-media-r2", version="2.0.0", on_list_tools=list_tools, on_call_tool=call_tool)
    options = server.create_initialization_options()

    async def lines():
        try:
            async for line in stoppable_stdin(stop):
                yield line
        finally:
            if on_input_end is not None:
                on_input_end()

    stdin = lines() if stop is not None else None
    async with stdio_server(stdin=stdin) as (read, write):
        class StartupRequests(ObjectReceiveStream[SessionMessage | Exception]):
            selecting_era = True
            probed = False

            @property
            def last_context(self):
                return read.last_context

            async def aclose(self):
                await read.aclose()

            async def receive(self):
                while True:
                    item = await read.receive()
                    if not (self.selecting_era and isinstance(item, SessionMessage)
                            and isinstance(item.message, types.JSONRPCRequest)):
                        return item
                    request = item.message
                    if self.probed and request.method == "initialize":
                        try:
                            types.InitializeRequestParams.model_validate(request.params or {}, by_name=False)
                        except ValidationError:
                            # Match the SDK's sanitized reply without committing the era.
                            error = types.ErrorData(code=types.INVALID_PARAMS, message="Invalid request parameters", data="")
                            await write.send(SessionMessage(types.JSONRPCError(jsonrpc="2.0", id=request.id, error=error)))
                            continue
                    meta = (request.params or {}).get("_meta")
                    if self.probed or not (request.method == "server/discover" and isinstance(meta, dict)
                                           and meta.get(types.PROTOCOL_VERSION_META_KEY) == "2026-07-28"):
                        self.selecting_era = False
                        return item

                    # SDK 2.4.1 locks the era on the first request. Run only the opening
                    # discovery in isolation so the client may still fall back to initialize.
                    probe_in, probe_read = anyio.create_memory_object_stream(1)
                    probe_write, probe_out = anyio.create_memory_object_stream()
                    with probe_in, probe_read, probe_write, probe_out:
                        probe_in.send_nowait(item)
                        async with anyio.create_task_group() as tasks:
                            tasks.start_soon(server.run, probe_read, probe_write, options)
                            reply = await probe_out.receive()
                            # EOF cancels SDK handlers, so close only after their response.
                            probe_in.close()
                    await write.send(reply)
                    self.probed = True

        startup = StartupRequests()
        async with write, _replay_from_opening_request(startup) as (opening, replayed):
            if startup.probed and (opening is None or opening.method != "initialize"):
                # A malformed modern request must not select legacy. Use the SDK's
                # modern loop without changing the frame or replaying the probe.
                async with server.lifespan(server) as state:
                    await _serve_modern_stream(server, replayed, write, lifespan_state=state, raise_exceptions=False)
            else:
                await server.run(replayed, write, options)


def run_session(app, gui):
    try:
        if not gui:
            run_stdio(lambda: serve(app.call, mode=app.mode))
            return
        import tkinter as tk

        from .gui import OwnerWindow

        root = tk.Tk()
        owner = OwnerWindow(root, app)
        stop = Event()
        with ThreadPoolExecutor(1, thread_name_prefix="xfield-stdio") as pool:
            run = pool.submit(run_stdio, lambda: serve(app.call, stop, mode=app.mode))

            def check():
                if run.done():
                    root.quit()
                else:
                    root.after(100, check)

            def close():
                root.withdraw()
                stop.set()

            root.protocol("WM_DELETE_WINDOW", close)
            root.after(100, check)
            try:
                root.mainloop()
            finally:
                stop.set()
                owner.pool.shutdown(cancel_futures=True)
                root.destroy()
            run.result()
    finally:
        app.close()


def run_manual(app):
    from .panel import Panel
    from .tray import run_tray

    stop = Event()
    try:
        with ThreadPoolExecutor(1, thread_name_prefix="xfield-stdio") as pool:
            with Panel(app) as panel:
                run = pool.submit(run_stdio, lambda: serve(app.call, stop, mode=app.mode, on_input_end=app.stop_review_wait))
                try:
                    run_tray(panel, stop, run)
                finally:
                    app.stop_review_wait()
                    stop.set()
            run.result()
    finally:
        app.close()


def setup(project):
    import tkinter as tk
    from tkinter import filedialog, messagebox

    from .live import provision, state_path

    root = tk.Tk()
    root.withdraw()
    try:
        path = filedialog.askopenfilename(parent=root, title="Подтверждённый пакет XField для этого аккаунта", filetypes=[("JSON", "*.json")])
        if path and messagebox.askyesno("Привязка проекта", f"Привязать рабочий профиль к каталогу?\n{project}\n\nСеть и отправка останутся выключены.",
                                        default="no", parent=root):
            provision(state_path(), project, Path(path))
    finally:
        root.destroy()


def main():
    parser = argparse.ArgumentParser(prog="xfield-media-r2", exit_on_error=False, add_help=False, allow_abbrev=False)
    parser.add_argument("--mode", default="simulate")
    parser.add_argument("--provider", default="xfield")
    parser.add_argument("--project", type=Path)
    parser.add_argument("--gui", action="store_true")
    parser.add_argument("--manual", action="store_true")
    parser.add_argument("--catalog", action="store_true")
    parser.add_argument("--setup", action="store_true")
    try:
        args, extra = parser.parse_known_args()
        if extra or args.manual and (args.gui or args.setup):
            raise Fault("INVALID_INPUT", "Неизвестные аргументы запуска.")
        if args.catalog:
            if (not args.manual or args.provider != "xfield" or args.project is not None
                    or args.mode not in ("simulate", "live")):
                raise Fault("INVALID_INPUT")
            from .panel import Panel
            from .tray import run_tray

            with Panel(None, catalog_mode=args.mode) as panel:
                run_tray(panel, Event(), None)
            return 0
        select_mode(args.provider, args.mode, args.project)
        if args.mode == "live" and Path.cwd() != args.project:
            raise Fault("UNSAFE_ROOT", "Рабочий каталог запуска должен совпадать с привязанным корнем.")
        if args.setup:
            if args.mode != "live":
                raise Fault("INVALID_INPUT")
            setup(args.project)
        elif args.mode == "live":
            from .live import open_live

            app = open_live(args.project)
            if args.manual:
                run_manual(app)
            else:
                run_session(app, True)
        else:
            with tempfile.TemporaryDirectory(prefix="xfield-r2-") as folder:
                root = Path(folder)
                simulation.initialize(root)
                app, _, _ = simulation.open_session(root)
                if args.manual:
                    run_manual(app)
                else:
                    run_session(app, args.gui)
        return 0
    except Fault as exc:
        print(f"xfield-media-r2: {exc.code}", file=sys.stderr)
    except Exception:
        print("xfield-media-r2: STARTUP_FAILED", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
