"""Windows Chrome + real MCP stdio against a disposable, synthetic provider."""
import argparse
import base64
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import asynccontextmanager, closing
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

import anyio
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from PIL import Image, ImageDraw

from tests.test_contract import TEST_POLICY, QWEN
from xfield_mcp import simulation
from xfield_mcp.stdio_loop import run_stdio


HERE = Path(__file__).resolve().parents[1]
HTTP = build_opener(ProxyHandler({}))


def loopback_only(event, args):
    if event in {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"}:
        if args[0] != "127.0.0.1":
            raise PermissionError("Test network is loopback only")
    if event in {"socket.bind", "socket.connect"} and args[1][0] != "127.0.0.1":
        raise PermissionError("Test network is loopback only")


def until(probe, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if value := probe():
            return value
        time.sleep(0.04)
    raise AssertionError("Expected test state did not appear")


class ChromeTab:
    """Small synchronous CDP client for the disposable test browser only."""

    def __init__(self, browser_port, url):
        from urllib.request import Request
        with HTTP.open(Request(f"http://127.0.0.1:{browser_port}/json/new?{url}", method="PUT"), timeout=5) as reply:
            target = json.load(reply)
        path = target["webSocketDebuggerUrl"].split("/devtools/", 1)[1]
        host = f"127.0.0.1:{browser_port}"
        self.sock = socket.create_connection(("127.0.0.1", browser_port), timeout=10)
        self.file = self.sock.makefile("rb")
        self.serial = 0
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        self.sock.sendall((f"GET /devtools/{path} HTTP/1.1\r\nHost: {host}\r\nConnection: Upgrade\r\n"
                           f"Upgrade: websocket\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: {key}\r\n\r\n").encode())
        assert self.file.readline().startswith(b"HTTP/1.1 101 ")
        while self.file.readline() != b"\r\n":
            pass
        self.call("Emulation.setDeviceMetricsOverride", width=1100, height=1000, deviceScaleFactor=1, mobile=False)

    def close(self):
        self.file.close()
        self.sock.close()

    def call(self, method, **params):
        self.serial += 1
        data = json.dumps(dict(id=self.serial, method=method, params=params)).encode()
        mask = os.urandom(4)
        size = bytes((128 + len(data),)) if len(data) < 126 else b"\xfe" + struct.pack("!H", len(data))
        self.sock.sendall(b"\x81" + size + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))
        parts = bytearray()
        while True:
            flags, size = self.file.read(2)
            if size >= 126:
                size = int.from_bytes(self.file.read(2 if size == 126 else 8), "big")
            parts.extend(self.file.read(size))
            if not flags & 128:
                continue
            result = json.loads(parts)
            parts.clear()
            if result.get("id") == self.serial:
                assert "error" not in result, method
                return result["result"]

    def eval(self, expression):
        result = self.call("Runtime.evaluate", expression=expression, returnByValue=True)
        assert "exceptionDetails" not in result, "Browser action failed"
        return result["result"].get("value")

    def click(self, selector, text=""):
        return self.eval(f"!pending && Array.from(document.querySelectorAll({json.dumps(selector)})).some(b => {{"
                         f"if (b.disabled || !b.textContent.includes({json.dumps(text)})) return false;"
                         "b.click(); return true;})")

    def screenshot(self, folder, name):
        if folder:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"manual-{name}.png").write_bytes(base64.b64decode(self.call("Page.captureScreenshot")["data"]))


def fixture(root, channel):
    # Use the same Manual launcher. A test-only file handshake stands in for the native dialog;
    # the browser cannot use it. The control file is deleted as it is consumed.
    from xfield_mcp import tray
    from xfield_mcp.server import run_manual

    def controller(panel, stop, future):
        channel.with_suffix(".origin").write_text(panel.origin, encoding="ascii")
        while not future.done() and not stop.wait(0.025):
            if channel.exists():
                code = channel.read_text(encoding="ascii")
                if len(code) != 8:
                    continue
                channel.unlink()
                panel.bind(code)

    tray.run_tray = controller
    app, transport, _ = simulation.open_session(root)
    request = transport.request

    def lose_post_reply(snapshot, **kwargs):
        if snapshot.method == "POST" and json.loads(snapshot.body)["prompt"] == "Неизвестный исход":
            transport.timeout_after_post = True
        return request(snapshot, **kwargs)

    transport.request = lose_post_reply
    run_manual(app)


@asynccontextmanager
async def session(root, name):
    control = root / name
    args = ["-B", "-X", "utf8", "-m", "tests.manual_acceptance", "--child", str(root), name]
    params = StdioServerParameters(command=sys.executable, args=args, cwd=HERE)
    with tempfile.TemporaryFile() as stderr:
        async with stdio_client(params, errlog=stderr) as streams, ClientSession(*streams) as client:
            with anyio.fail_after(45):
                await client.initialize()
                origin = until(lambda: control.with_suffix(".origin").read_text(encoding="ascii")
                               if control.with_suffix(".origin").exists() else None)
                yield client, control, origin
        stderr.seek(0)
        assert not stderr.read(), "Unexpected child diagnostics"


def challenge(tab):
    return until(lambda: tab.eval("document.querySelector('#connection')?.textContent.match(/Код (\\d{8})/)?.[1]"))


def bind(tab, control, code=None):
    control.write_text(code or challenge(tab), encoding="ascii")
    until(lambda: tab.eval("!document.querySelector('#private').hidden"))


async def call(client, name, **args):
    reply = await client.call_tool(name, args)
    assert reply.structured_content and reply.structured_content["mode"] == "simulate"
    return reply.structured_content


async def scenario(root, port, screens):
    transport = simulation.SyntheticTransport(root / "state" / "provider.sqlite3")

    async def prepare(client, prompt):
        reply = await call(client, "prepare", operation="image.edit", model_id=QWEN, prompt=prompt,
                           references=["blue.png", "red.png"], parameters={"seed": 0}, ceiling="1", currency="USD")
        assert reply["state"] == "PREPARED", reply["state"]
        return reply["plan_id"]

    async with session(root, "first") as (first, control, origin), session(root, "second") as (second, other, other_origin):
        assert origin != other_origin
        assert len((await first.list_tools()).tools) == 8
        plan = await prepare(first, "Два синтетических референса: синий, затем красный.")
        assert (await call(first, "submit", plan_id=plan))["state"] == "CONSENT_REQUIRED"
        with closing(ChromeTab(port, origin)) as tab, \
                closing(ChromeTab(port, origin)) as rival, closing(ChromeTab(port, other_origin)) as foreign:
            code, rival_code = challenge(tab), challenge(rival)
            assert code != rival_code and tab.eval("document.querySelector('#private').hidden")
            bind(tab, control, code)
            assert rival.eval("document.querySelector('#private').hidden")
            bind(rival, control, rival_code)
            bind(foreign, other)
            assert not foreign.eval("document.querySelector('#plans').children.length")
            assert (await call(second, "list_jobs", plan_id=plan, wait_ms=1000))["review"]["state"] == "NOT_PENDING"
            assert (await call(first, "list_jobs", plan_id=plan, wait_ms=40))["review"]["state"] == "CONSENT_REQUIRED"
            tab.screenshot(screens, "bound")
            for page in (tab, rival):
                until(lambda: page.click("#plans button"))
                until(lambda: page.eval("[...document.querySelectorAll('#review img')].filter(i=>i.complete&&i.naturalWidth).length===2"))
            assert tab.eval("[...document.querySelectorAll('figcaption')].map(x=>x.textContent.split(' ')[0])") == ["blue.png", "red.png"]
            assert tab.eval("el('review').textContent.includes('Источник тарифа:') && el('review').textContent.includes('за запрос') && el('review').textContent.includes('действует до')")
            tab.screenshot(screens, "review")
            # Keep the second real tab's already-open review until its late click.
            until(lambda: rival.eval("!pending && (()=>{window.actualSend=send;send=(m,...args)=>m.type==='view'?false:actualSend(m,...args);return true;})()"))
            outcomes = []

            async def wait_review():
                outcomes.append(await call(first, "list_jobs", plan_id=plan, wait_ms=5000))

            async with anyio.create_task_group() as group:
                group.start_soon(wait_review)
                await anyio.sleep(0.15)
                assert not outcomes
                until(lambda: tab.eval("(() => { const b=[...document.querySelectorAll('#review button')].find(e=>e.textContent==='Разрешить');"
                                       "if(!b || b.disabled || pending)return false;b.click();b.click();return true;})()"))
            assert outcomes[0]["review"]["state"] == "CONFIRMED"
            assert transport.count("POST") == 0
            assert rival.click("#review button", "Отклонить")
            until(lambda: rival.eval("el('notice').textContent.includes('Решение уже принято')"))
            rival.eval("send=actualSend")
            assert (await call(first, "list_jobs", plan_id=plan))["review"]["state"] == "CONFIRMED"
            until(lambda: tab.eval("document.querySelector('#waiting button') !== null"))
            tab.screenshot(screens, "confirmed")
            tab.call("Page.reload")
            fresh = challenge(tab)
            assert fresh != code and tab.eval("document.querySelector('#private').hidden")
            bind(tab, control, fresh)
            assert not foreign.eval("el('plans').children.length || el('review').children.length")
            until(lambda: foreign.eval("!pending && (()=>{const b=el('waiting').querySelector('button');"
                                       "if(!b)return false;send({type:'view'});b.click();"
                                       "if(queued?.[0].type!=='revoke')throw Error('not queued');socket.close();return true;})()"))
            until(lambda: foreign.eval("!el('reconnect').hidden"))
            assert (await call(first, "list_jobs", plan_id=plan))["review"]["state"] == "CONFIRMED"
            unsent = foreign.eval("el('notice').textContent")
            foreign.screenshot(screens, "unsent-revoke")
            assert foreign.click("#reconnect")
            bind(foreign, other)
            assert (await call(first, "list_jobs", plan_id=plan))["review"]["state"] == "CONFIRMED"
            until(lambda: foreign.eval(f"!pending && (()=>{{const b=el('waiting').querySelector('button');"
                                       f"if(!b)return false;const token=waiting.get('{plan}');"
                                       "const receive=socket.onmessage;const wire=socket.send;window.revokes=[];"
                                       "socket.send=(raw)=>{const msg=JSON.parse(raw);"
                                       "if(msg.type==='revoke')window.revokes.push(msg.action===token);wire.call(socket,raw);};"
                                       "socket.onmessage=e=>{if(JSON.parse(e.data).type!=='view')return receive(e);"
                                       "socket.onmessage=receive;receive({data:JSON.stringify({type:'error',state:'LOCAL_IO'})});"
                                       "window.injectedReadError=true;};"
                                       "send({type:'view'});b.click();return queued?.[0].type==='revoke';})()"))
            until(lambda: foreign.eval("window.injectedReadError"))
            assert foreign.eval("window.revokes") == [True], "Queued revocation did not reach the wire once with its original token"
            until(lambda: foreign.eval("el('notice').textContent.includes('отозвано')"))
            until(lambda: foreign.eval("!el('private').hidden && !el('waiting').children.length"))
            foreign.screenshot(screens, "revoked")
            assert (await call(first, "list_jobs", plan_id=plan))["review"]["state"] == "CONSENT_REVOKED"
            assert (await call(first, "submit", plan_id=plan))["state"] == "CONSENT_REVOKED"
            assert transport.count("POST") == 0
            assert plan in unsent and "не отправлен" in unsent and "Ответ потерян" not in unsent, unsent

            second_plan = await prepare(first, "Синтетический результат для выдачи.")
            tab.call("Page.bringToFront")
            until(lambda: tab.eval("document.visibilityState === 'visible'"))
            until(lambda: tab.click("#plans button", second_plan[:8]))
            # A fresh consent must not go out if its preceding read failed.
            until(lambda: tab.eval("!pending && (()=>{const b=el('review').querySelector('button');"
                                   "if(!b||b.disabled)return false;const receive=socket.onmessage;"
                                   "socket.onmessage=e=>{if(JSON.parse(e.data).type!=='view')return receive(e);"
                                   "socket.onmessage=receive;receive({data:JSON.stringify({type:'error',state:'LOCAL_IO'})});};"
                                   "send({type:'view'});b.click();return queued?.[0].type==='decide';})()"))
            until(lambda: tab.eval("el('notice').textContent.includes('Решение не отправлено')"))
            tab.screenshot(screens, "unsent-consent")
            assert (await call(first, "list_jobs", plan_id=second_plan))["review"]["state"] == "CONSENT_REQUIRED"
            until(lambda: tab.eval("!el('private').hidden") and tab.click("#plans button", second_plan[:8]))
            # Drop the decision receipt before the page sees it. A click made while a
            # background read is pending must still reach the server exactly once.
            until(lambda: tab.eval("(() => {const b=el('review').querySelector('button');"
                                   "if(!b || b.disabled || pending)return false;"
                                   "const next=socket.onmessage; socket.onmessage=e=>{"
                                   "if(JSON.parse(e.data).type==='receipt')socket.close();else next(e);};"
                                   "send({type:'view'});b.click();return true;})()"))
            until(lambda: tab.eval("document.querySelector('#private').hidden && !document.querySelector('#reconnect').hidden"))
            assert tab.eval(f"el('notice').textContent.includes('Ответ потерян') && el('notice').textContent.includes('{second_plan}')")
            tab.screenshot(screens, "disconnected")
            assert transport.count("POST") == 0
            assert (await call(first, "list_jobs", plan_id=second_plan))["review"]["state"] == "CONFIRMED"
            job = await call(first, "submit", plan_id=second_plan)
            assert job["state"] == "ACCEPTED" and transport.count("POST") == 1
            assert tab.click("#reconnect")
            bind(tab, control)
            assert tab.eval(f"[...el('jobs').children].some(x=>x.textContent.includes('{second_plan}')"
                            f"&&x.textContent.includes('{job['job_id']}'))"), "Plan-to-job link missing after reconnect"
            review = (await call(first, "list_jobs", plan_id=second_plan))["review"]
            assert (review["state"], review["job_id"]) == ("ACCEPTED", job["job_id"])
            remote = await call(second, "list_jobs", plan_id=second_plan)
            assert remote["review"] == review == remote["jobs"][0]
            assert not remote["waiting"] and remote["budget"]["reserved"] == 10
            for expected in ("IN_QUEUE", "IN_PROGRESS", "COMPLETED"):
                assert (await call(first, "status", job_id=job["job_id"]))["state"] == expected
                if expected != "COMPLETED":
                    await anyio.sleep(2.05)
            assert (await call(first, "fetch", job_id=job["job_id"]))["state"] == "FETCHED"
            await call(first, "submit", plan_id=second_plan)
            assert (transport.count("POST"), transport.billings()) == (1, 1)

            unknown = await prepare(first, "Неизвестный исход")
            until(lambda: tab.click("#plans button", unknown))
            until(lambda: tab.click("#review button", "Разрешить"))
            until(lambda: tab.eval("el('waiting').querySelector('button') !== null"))
            lost = await call(first, "submit", plan_id=unknown)
            assert lost["state"] == "UNKNOWN_SUBMISSION" and "request_id" not in lost
            same = (await call(second, "list_jobs", plan_id=unknown))["review"]
            assert (same["state"], same["job_id"], same["plan_id"]) == ("UNKNOWN_SUBMISSION", lost["job_id"], unknown)
            assert same == (await call(first, "submit", plan_id=unknown))
            until(lambda: tab.eval(f"el('jobs').children.length===2 && [...el('jobs').children].some(x=>"
                                   f"x.textContent.includes('{unknown}')&&x.textContent.includes('{lost['job_id']}')"
                                   "&&x.textContent.includes('не отправляйте снова'))"))
            tab.screenshot(screens, "reconciled")
            assert transport.count("POST") == 2

            stale = await prepare(first, "Проверка общей ревизии лимитов.")
            until(lambda: tab.click("#plans button", stale))
            until(lambda: tab.click("#review button", "Разрешить"))
            until(lambda: tab.eval("el('waiting').querySelector('button') !== null"))
            assert (await call(first, "list_jobs", plan_id=stale))["review"]["state"] == "CONFIRMED"
            until(lambda: foreign.click("#settings summary"))
            assert foreign.eval("el('settings').open && inputs.edit.valueAsNumber > 9")
            foreign.eval("inputs.edit.value = '9'")
            assert foreign.eval("el('save').getBoundingClientRect().bottom < innerHeight")
            foreign.screenshot(screens, "limits")
            until(lambda: foreign.click("#save"))
            until(lambda: foreign.eval("el('notice').textContent.includes('Лимиты сохранены')"))
            assert (await call(first, "list_jobs", plan_id=stale, wait_ms=1000))["review"]["state"] == "POLICY_CHANGED"
            assert (await call(first, "submit", plan_id=stale))["state"] == "POLICY_CHANGED"
            assert transport.count("POST") == 2

            # Replace one read reply in the browser. Measure synchronous sends inside
            # the handler so a legitimate interval refresh cannot fail the test.
            until(lambda: tab.eval("!pending && (()=>{const receive=socket.onmessage;"
                                   "socket.onmessage=e=>{if(JSON.parse(e.data).type!=='view')return receive(e);"
                                   "socket.onmessage=receive;const wire=socket.send;let sends=0;"
                                   "socket.send=(...args)=>{sends++;wire.apply(socket,args);};"
                                   "try{receive({data:JSON.stringify({type:'error',state:'LOCAL_IO'})});}"
                                   "finally{socket.send=wire;}"
                                   "window.failedRead={sends,hidden:el('private').hidden,"
                                   "status:el('read-status')?.textContent,notice:el('notice').textContent};};"
                                   "return send({type:'view'});})()"))
            read = until(lambda: tab.eval("window.failedRead"))
            assert read["sends"] == 0 and read["hidden"], read
            assert "Не удалось прочитать очередь: LOCAL_IO" in read["status"] and "Ответ потерян" not in read["notice"], read
            tab.screenshot(screens, "read-error")
            until(lambda: tab.eval("!el('private').hidden && !el('read-status').textContent"))
    async with session(root, "restart") as (restarted, _, _):
        assert (await call(restarted, "list_jobs", plan_id=plan))["review"]["state"] == "NOT_PENDING"
        assert (await call(restarted, "list_jobs", plan_id=second_plan))["review"]["job_id"] == job["job_id"]
        assert (await call(restarted, "list_jobs", plan_id=unknown))["review"]["job_id"] == lost["job_id"]
        assert transport.count("POST") == 2


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", type=Path)
    parser.add_argument("--screens", type=Path)
    parser.add_argument("--child", nargs=2)
    args = parser.parse_args()
    sys.addaudithook(loopback_only)
    if args.child:
        root, name = Path(args.child[0]), args.child[1]
        fixture(root, root / name)
        return
    if not args.chrome or not args.chrome.is_file():
        parser.error("--chrome must point to the installed Chrome executable")
    with tempfile.TemporaryDirectory(prefix="xf-manual-") as folder:
        root = Path(folder)
        profile, project = root / "chrome", root / "project"
        project.mkdir()
        simulation.initialize(project, policy=TEST_POLICY)
        for name in ("blue", "red"):
            image = Image.new("RGB", (160, 112), "white")
            ImageDraw.Draw(image).rectangle((8, 8, 151, 103), fill=name)
            image.save(project / "inputs" / (name + ".png"))
        flags = ["--headless=new", "--no-first-run", "--disable-background-networking", "--disable-sync",
                 "--disable-component-update", "--disable-domain-reliability", "--no-default-browser-check",
                 "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                 "--remote-debugging-port=0", f"--user-data-dir={profile}", "--window-size=1100,900", "about:blank"]
        with subprocess.Popen([args.chrome, *flags], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as chrome:
            try:
                marker = profile / "DevToolsActivePort"
                port = int(until(lambda: marker.read_text().splitlines() if marker.exists() else None)[0])
                run_stdio(lambda: scenario(project, port, args.screens))
            finally:
                # Terminate only the temporary profile's browser tree, not the user's Chrome.
                if chrome.poll() is None:
                    subprocess.run(["taskkill", "/PID", str(chrome.pid), "/T", "/F"], capture_output=True, timeout=10)
                chrome.wait(timeout=10)
    print("Manual acceptance: Chrome, real SDK stdio, shared synthetic journal and provider")


if __name__ == "__main__":
    main()
