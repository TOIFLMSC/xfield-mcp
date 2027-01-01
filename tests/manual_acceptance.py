"""Windows Chrome + real MCP stdio against a disposable, synthetic provider."""
import argparse
import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, asynccontextmanager, closing
from dataclasses import asdict
from io import BytesIO
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

import anyio
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from PIL import Image, ImageDraw

from tests.test_contract import I2V, KREA, QWEN, TEST_POLICY
from xfield_mcp import simulation
from xfield_mcp.policy import Policy
from xfield_mcp.stdio_loop import run_stdio


HERE = Path(__file__).resolve().parents[1]
HTTP = build_opener(ProxyHandler({}))
SQUARE_REF = "square-627-with-a-long-synthetic-filename-for-narrow-preview.png"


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

    def __init__(self, browser_port, url=None):
        from urllib.request import Request
        base = f"http://127.0.0.1:{browser_port}"
        endpoint = Request(f"{base}/json/new?about:blank", method="PUT") if url else f"{base}/json/version"
        with HTTP.open(endpoint, timeout=5) as reply:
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
        if url:
            self.call("Emulation.setDeviceMetricsOverride", width=1100, height=1000, deviceScaleFactor=1, mobile=False)
            self.call("Page.navigate", url=url)

    def key(self, key):
        code = {"Enter": 13, "Escape": 27, "Tab": 9, "ArrowRight": 39, " ": 32}[key]
        key_code = "Space" if key == " " else key
        self.call("Input.dispatchKeyEvent", type="keyDown" if key in ("Enter", " ") else "rawKeyDown", key=key, code=key_code,
                  windowsVirtualKeyCode=code, **({"text": "\r" if key == "Enter" else " "} if key in ("Enter", " ") else {}))
        self.call("Input.dispatchKeyEvent", type="keyUp", key=key, code=key_code, windowsVirtualKeyCode=code)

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
            header = self.file.read(2)
            if len(header) != 2:
                raise EOFError("DevTools connection closed")
            flags, size = header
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

    def eval(self, expression, *, await_promise=False):
        result = self.call("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=await_promise)
        assert "exceptionDetails" not in result, "Browser action failed"
        return result["result"].get("value")

    def click(self, selector, text="", *, local=False):
        guard = "" if local else "!pending && "
        return self.eval(f"{guard}Array.from(document.querySelectorAll({json.dumps(selector)})).some(b => {{"
                         f"if (b.disabled || !(b.dataset.plan ?? b.textContent).includes({json.dumps(text)})) return false;"
                         "b.click(); return true;})")

    def pointer_click(self, id, *, selector=None):
        target = f"document.querySelector({json.dumps(selector)})" if selector else f"el({json.dumps(id)})"
        point = self.eval(f"(() => {{const b={target}, r=b.getBoundingClientRect();"
                          "const x=r.x+r.width/2,y=r.y+r.height/2, hit=document.elementFromPoint(x,y);"
                          "return {x,y,hit:hit?.id,reachable:b.contains(hit)};})()")
        assert point["reachable"], (id, point)
        for event in ("mousePressed", "mouseReleased"):
            self.call("Input.dispatchMouseEvent", type=event, button="left", clickCount=1, x=point["x"], y=point["y"])

    def screenshot(self, folder, name):
        if folder:
            folder.mkdir(parents=True, exist_ok=True)
            self.call("Page.bringToFront")
            (folder / f"manual-{name}.png").write_bytes(base64.b64decode(self.call("Page.captureScreenshot")["data"]))


def fixture(root, channel):
    # Same Manual launcher; disposable control files stand in for os.startfile.
    from xfield_mcp import tray
    from xfield_mcp.server import run_manual

    def controller(panel, stop, future):
        channel.with_suffix(".origin").write_text(panel.origin, encoding="ascii")
        while not future.done() and not stop.wait(0.025):
            if channel.with_suffix(".stop").exists():
                stop.set()
                return
            if channel.exists():
                channel.unlink()
                output = channel.with_suffix(".launch")
                tmp = output.with_suffix(".tmp")
                tmp.write_text(panel.open_url(), encoding="ascii")
                tmp.replace(output)

    tray.run_tray = controller
    app, transport, _ = simulation.open_session(root)
    request = transport.request

    def lose_post_reply(snapshot, **kwargs):
        if snapshot.method == "POST" and json.loads(snapshot.body)["prompt"] == "Неизвестный исход":
            transport.timeout_after_post = True
        return request(snapshot, **kwargs)

    transport.request = lose_post_reply
    download = transport.download

    def colour_corrected_download(url, **kwargs):
        if channel.name == "first":
            with Image.open(root / "inputs" / "blue.png") as source:
                corrected = source.convert("RGB").point(list(range(256)) * 2 + [round(v * 160 / 255) for v in range(256)])
                output = BytesIO()
                corrected.save(output, format="PNG")
            body = output.getvalue()
            transport.next_download = simulation.Download(200, "image/png", len(body), (body,))
        return download(url, **kwargs)

    transport.download = colour_corrected_download
    run_manual(app)


@asynccontextmanager
async def session(root, name):
    control = root / name
    args = ["-B", "-X", "utf8", "-m", "tests.manual_acceptance", "--child", str(root), name]
    params = StdioServerParameters(command=sys.executable, args=args, cwd=HERE)
    with tempfile.TemporaryFile() as stderr:
        async with stdio_client(params, errlog=stderr) as streams, ClientSession(*streams) as client:
            with anyio.fail_after(180):
                await client.initialize()
                origin = until(lambda: control.with_suffix(".origin").read_text(encoding="ascii")
                               if control.with_suffix(".origin").exists() else None)
                yield client, control, origin
        stderr.seek(0)
        assert not stderr.read(), "Unexpected child diagnostics"


def open_from_tray(control):
    output = control.with_suffix(".launch")
    control.touch()

    def read_launch():
        try:
            url = output.read_text(encoding="ascii")
            output.unlink()
            return url
        except (FileNotFoundError, PermissionError):
            return None  # Windows may briefly deny sharing of the disposable handoff file.

    return until(read_launch)


def connected(tab):
    until(lambda: tab.eval("document.querySelector('#private')?.checkVisibility() && !location.hash"))


async def call(client, name, **args):
    reply = await client.call_tool(name, args)
    assert reply.structured_content and reply.structured_content["mode"] == "simulate"
    return reply.structured_content


def assert_plan_badge(tab, plan_id, expected):
    selector = json.dumps(f'#plans button[data-plan="{plan_id}"]')
    actual = tab.eval(f"(() => {{const row=document.querySelector({selector}), badge=row?.parentElement.querySelector('.badge');"
                      "return badge?.checkVisibility() && !row.disabled ? badge.textContent : null;})()")
    assert actual == expected, (plan_id, actual, expected)
    tree = tab.call("Accessibility.getFullAXTree")["nodes"]
    names = [n.get("name", {}).get("value", "") for n in tree if not n["ignored"] and n.get("role", {}).get("value") == "button"]
    title = tab.eval(f"document.querySelector({selector}).querySelector('strong').textContent")
    assert any(title in name and expected in name for name in names), (plan_id, expected, names)


def reread_queue(tab):
    until(lambda: tab.eval("!pending && send({type:'view'})"))
    until(lambda: tab.eval("!pending && !el('read-status').textContent"))


def live_panel_contract(port, screens):
    """Exercise the new live browser contract with synthetic frames, no live backend."""
    from xfield_mcp.panel import Panel

    with Panel(None, catalog_mode="simulate") as instance, closing(ChromeTab(port, instance.open_url())) as tab:
        until(lambda: tab.eval("document.querySelector('#catalog-only')?.checkVisibility() && !pending"))
        tab.eval(f"""{{
            const deadline = Date.now() / 1000 + 1800;
            window.contract = {{frames:[], revision:'one', modelVersion:1, enabled:['image-on'], amount:'0.10',
                connection:()=>({{state:contract.revision === 'three' ? 'empty' : 'saved', key_version:contract.revision,
                    revision:`${{contract.revision}}-${{contract.modelVersion}}`}})}};
            window.syntheticSend = raw => {{
                const m = JSON.parse(raw), c = contract;
                c.frames.push(m.type === 'save_key' ? {{type:m.type, revision:m.revision}} : m);
                const plan = {{plan_id:'plan', amount:c.amount, currency:'USD', expires_at:deadline,
                    model_id:'synthetic', operation:'image.generate'}};
                const connection = c.connection();
                let reply;
                if (m.type === 'view') reply = {{type:'view', mode:'live',
                    model_action:`model-${{c.revision}}-${{c.modelVersion}}`, enabled_models:c.enabled, connection,
                    profile_error:c.unverified ? 'UNVERIFIED_PROFILE' : undefined,
                    plans:[plan], waiting:[], jobs:[], effective_slots:1,
                    policy:{{...{json.dumps(asdict(TEST_POLICY))}, enabled:c.revision === 'one', revision:`${{c.revision}}-${{c.modelVersion}}`}},
                    policy_action:'limits', budget:{{daily:1000, available:1000, active:0, fact:0, estimate:0, reserved:0, uncertain:0, currency:'USD'}}}};
                else if (m.type === 'review') reply = {{type:'review', ...plan, action:'decision-' + c.amount,
                    available:1000, ceiling:'987.65', body:{{prompt:'Синтетика'}}, references:[], count:1, blocked:null,
                    price:{{expires_at:deadline, rate:c.amount, quantity:1, unit:'request', source:'fixture'}}}};
                else if (m.type === 'catalog' || m.type === 'catalog_status') {{
                    if (m.type === 'catalog') reply = {{type:'catalog', state:'pending'}};
                    else if (c.catalogError) reply = {{type:'catalog', state:'error'}};
                    else reply = {{type:'catalog', state:'ready', api_responded:true, catalogs:[
                        {{kind:'image', state:'ok', models:[
                            {{id:'image-on', state:'match', selectable:true, enabled:true,
                                price:{{rates:{{'':'0.18'}},currency:'USD',unit:'request'}}}},
                            {{id:'image-not-mapped', state:'unmapped', selectable:false, enabled:false}}]}},
                        {{kind:'video', state:'ok', models:[{{id:'video-off', state:'match', selectable:true, enabled:false,
                            price:{{rates:{{'720p':'0.04','1080p':'0.07'}},currency:'USD',unit:'second'}},
                            schema:{{properties:{{resolution:{{enum:['720p','1080p']}},duration:{{type:'integer', minimum:5, maximum:10}}}}}}}}]}}
                    ]}};
                }}
                else if (m.type === 'save_key' || m.type === 'delete_key') {{
                    if (m.revision !== connection.revision) throw Error('Stale mutation revision');
                    c.revision = m.type === 'save_key' ? (c.revision === 'three' ? 'four' : 'two') : 'three';
                    if (c.dropKey) {{ socket.close(); return; }}
                    reply = {{type:'connection', state:m.type === 'save_key' ? 'saved' : 'deleted',
                        connection:c.connection()}};
                }} else if (m.type === 'set_model') {{
                    if (m.action !== `model-${{c.revision}}-${{c.modelVersion}}` || c.failModel) {{
                        reply = {{type:'error', state:'STALE_ACTION'}};
                    }} else {{
                        c.enabled = m.enabled ? [...c.enabled, m.model_id] : c.enabled.filter(id=>id!==m.model_id);
                        c.modelVersion++;
                        if (c.dropModel) {{ socket.close(); return; }}
                        reply = {{type:'receipt', state:'MODEL_UPDATED'}};
                    }}
                }}
                const channel = socket;
                const deliver = () => channel.onmessage({{data:JSON.stringify(reply)}});
                if (m.type === 'set_model' && c.holdModel) c.releaseModel = deliver;
                else setTimeout(deliver, 0);
            }};
            socket.send = syntheticSend;
        }}""")
        until(lambda: tab.eval("!pending && send({type:'view'})"))
        connected(tab)
        assert tab.click("#settings-open", local=True)
        nodes = tab.call("Accessibility.getFullAXTree")["nodes"]
        assert any(not n["ignored"] and n.get("name", {}).get("value") == "Дневной бюджет" and
                   "USD" in n.get("description", {}).get("value", "") for n in nodes)
        assert tab.click("#settings-close", local=True)
        until(lambda: tab.click("#plans button", "plan"))
        until(lambda: tab.eval("el('allow')?.textContent.includes('0,10') && !el('allow').disabled"))
        assert tab.eval("!el('review').textContent.includes('потолок') && !el('review').textContent.includes('987,65')")
        # Deliver a new price for the same plan while an old approval waits behind the poll.
        until(lambda: tab.eval("!pending && (()=>{contract.amount='0.24';send({type:'view'});el('allow').click();"
                               "return queued?.[0].type==='decide';})()"))
        until(lambda: tab.eval("el('estimate')?.textContent.includes('0,24') && el('allow')?.textContent.includes('0,24') && !el('allow').disabled"))
        assert tab.eval("contract.frames.filter(m=>m.type==='review').length===2 && !contract.frames.some(m=>m.type==='decide')")

        tab.pointer_click("catalog-open")
        assert tab.eval("el('catalog-dialog').open && el('catalog-open').textContent==='Подключение' && "
                        "el('catalog-check').textContent==='Проверить подключение' && !el('catalog').querySelector('input[type=file]')")
        until(lambda: tab.eval("el('catalog-status').dataset.state==='ready' && !el('catalog-updated').hidden"))
        assert tab.eval("contract.frames.filter(m=>m.type==='catalog').length===1 && "
                        "Object.keys(contract.frames.find(m=>m.type==='catalog')).join()==='type'")
        assert tab.eval("el('catalog-results').innerText.includes('Изображения') && el('catalog-results').innerText.includes('Видео') && "
                        "el('catalog-results').innerText.includes('не поддерживается') && el('catalog-results').innerText.includes('0,18')")
        tab.eval("window.modelSwitch = id=>el('catalog-results').querySelector(`[role=switch][aria-label=\"${id}\"]`)")
        nodes = tab.call("Accessibility.getFullAXTree")["nodes"]
        assert any(not n["ignored"] and n.get("role", {}).get("value") == "switch" and
                   n.get("name", {}).get("value") == "video-off" for n in nodes)
        assert tab.eval("modelSwitch('image-on').ariaChecked==='true' && modelSwitch('video-off').ariaChecked==='false' && "
                        "!modelSwitch('image-not-mapped')")
        tab.screenshot(screens, "live-connection-before-selection")
        assert tab.click(".catalog-model summary", "video-off", local=True)
        tab.eval("contract.holdModel=true; window.videoDetail = document.querySelector('.catalog-model[open]');"
                 "videoDetail.querySelector('select').value='1080p';"
                 "videoDetail.querySelector('select').dispatchEvent(new Event('change')); modelSwitch('video-off').focus()")
        tab.key(" ")
        assert tab.eval("modelSwitch('video-off').ariaChecked==='false' && modelSwitch('video-off').ariaDisabled==='true'")
        tab.key(" ")  # The in-flight control must not issue a duplicate or show an optimistic success.
        until(lambda: tab.eval("typeof contract.releaseModel==='function' && (contract.holdModel=false, contract.releaseModel(), true)"))
        until(lambda: tab.eval("modelSwitch('video-off')?.ariaChecked==='true' && !pending"), seconds=4)
        assert tab.eval("(()=>{const i=contract.frames.findIndex(m=>m.type==='set_model');return "
                        "JSON.stringify(contract.frames[i])===JSON.stringify({type:'set_model',action:'model-one-1',model_id:'video-off',enabled:true}) && "
                        "contract.frames[i+1].type==='view' && contract.frames.filter(m=>m.type==='set_model').length===1;})()")
        assert tab.eval("document.activeElement===modelSwitch('video-off') && document.activeElement.matches(':focus-visible') && "
                        "videoDetail.isConnected && videoDetail.open && videoDetail.querySelector('output').textContent.includes('0,35') && "
                        "catalogConnection.revision==='one-2' && !el('key-status').textContent.includes('Ключ изменился')")
        tab.screenshot(screens, "live-connection-models")
        tab.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
        tab.call("Emulation.setTouchEmulationEnabled", enabled=True)
        tab.call("Emulation.setEmulatedMedia", features=[{"name": "prefers-reduced-motion", "value": "reduce"}])
        assert tab.eval("el('catalog-dialog').clientWidth>=el('catalog-dialog').scrollWidth && "
                        "[...el('catalog-results').querySelectorAll('[role=switch]')].every(e=>{const r=e.getBoundingClientRect();"
                        "return r.width>=44&&r.height>=44&&r.left>=0&&r.right<=innerWidth&&getComputedStyle(e).transitionDuration==='0s';})")
        tab.eval("el('catalog-dialog').querySelector('.settings-body').scrollTop=0")
        tab.screenshot(screens, "390-live-connection-models")
        tab.eval("modelSwitch('video-off').scrollIntoView({block:'center'})")
        tab.screenshot(screens, "390-live-connection-video")

        until(lambda: tab.eval("!pending && (contract.enabled=['video-off'], contract.modelVersion++, send({type:'view'}))"))
        until(lambda: tab.eval("modelSwitch('image-on').ariaChecked==='false'"))
        tab.eval("contract.failModel=true; modelSwitch('video-off').focus()")
        tab.key("Enter")
        until(lambda: tab.eval("el('model-status').textContent.includes('Не удалось') && !pending"))
        assert tab.eval("modelSwitch('video-off').ariaChecked==='true' && document.activeElement===modelSwitch('video-off')")
        tab.eval("contract.failModel=false")
        tab.key("Escape")
        until(lambda: tab.eval("!el('catalog-dialog').open"))
        tab.pointer_click("catalog-open")
        assert tab.eval("contract.frames.filter(m=>m.type==='catalog').length===1 && videoDetail.isConnected")

        assert tab.click("#key-replace", local=True)
        tab.eval("el('key-input').value='synthetic-key'")
        assert tab.eval("contract.frames.filter(m=>m.type==='catalog').length===1 && el('catalog-check').disabled")
        until(lambda: tab.eval("!pending && (contract.modelVersion++, send({type:'view'}))"))
        until(lambda: tab.eval("catalogConnection?.revision==='one-4' && !pending"))
        assert tab.eval("el('key-input').value==='synthetic-key' && document.activeElement===el('key-input') && videoDetail.isConnected")
        until(lambda: tab.click("#key-save"))
        until(lambda: tab.eval("policy?.enabled===false && catalogConnection?.key_version==='two' && el('catalog-status').dataset.state==='ready'"))
        assert tab.eval("contract.frames.filter(m=>m.type==='catalog').length===2")
        assert tab.eval("contract.frames.find(m=>m.type==='save_key').revision==='one-4' && !sessionStorage.getItem(storageKey).includes('synthetic-key')")
        tab.eval("contract.catalogError=true")
        until(lambda: tab.click("#catalog-check"))
        until(lambda: tab.eval("el('catalog-status').dataset.state==='error'"))
        assert tab.eval("!el('catalog-results').textContent && !el('catalog-updated').hidden")
        until(lambda: tab.click("#key-delete"))
        until(lambda: tab.click("#key-confirm"))
        until(lambda: tab.eval("catalogConnection?.key_version==='three' && el('catalog-check').disabled"))
        assert tab.eval("contract.frames.find(m=>m.type==='delete_key').revision==='two-4' && el('catalog-updated').hidden")
        tab.screenshot(screens, "390-live-connection-no-key")

        tab.eval("contract.catalogError=false; el('key-input').value='synthetic-new-key';"
                 "el('key-input').dispatchEvent(new Event('input'))")
        assert tab.eval("contract.frames.filter(m=>m.type==='catalog').length===3")
        until(lambda: tab.click("#key-save"))
        until(lambda: tab.eval("el('catalog-status').dataset.state==='ready' && !pending"))
        assert tab.eval("contract.frames.filter(m=>m.type==='catalog').length===4")

        tab.eval("contract.dropModel=true; modelSwitch('video-off').focus()")
        tab.key(" ")
        until(lambda: tab.eval("el('private').hidden && !el('catalog-dialog').open"))
        assert tab.eval("!el('catalog-results').textContent && el('read-status').textContent.includes('модели')")

        def restore_live():
            connected_count = tab.eval("el('catalog-only').checkVisibility() && !pending && "
                                       "(socket.send=syntheticSend, send({type:'view'}))")
            if connected_count:
                connected(tab)
            return connected_count

        until(restore_live)
        tab.pointer_click("catalog-open")
        assert tab.eval("!el('catalog-results').textContent && contract.frames.filter(m=>m.type==='set_model').length===3 && "
                        "contract.frames.filter(m=>m.type==='catalog').length===4")
        until(lambda: tab.click("#catalog-check"))
        until(lambda: tab.eval("modelSwitch('video-off')?.ariaChecked==='false'"))
        assert tab.click("#key-replace", local=True)
        tab.eval("contract.dropKey=true; el('key-input').value='synthetic-lost-key'")
        until(lambda: tab.click("#key-save"))
        until(lambda: tab.eval("el('private').hidden && !el('catalog-dialog').open"))
        until(restore_live)
        tab.pointer_click("catalog-open")
        assert tab.eval("el('catalog-check').disabled && el('key-status').textContent.includes('Подтверждение потеряно') && "
                        "!el('catalog-results').textContent && contract.frames.filter(m=>m.type==='catalog').length===5")
        until(lambda: tab.eval("!pending && (contract.unverified=true, send({type:'view'}))"))
        until(lambda: tab.eval("el('catalog').innerText.includes('Настройки подключения недоступны') && "
                               "el('catalog').innerText.includes('Новые отправки заблокированы')"))
        assert tab.eval("!(/файл|профиль/i.test(el('catalog').innerText)) && el('private').checkVisibility() && "
                        "el('profile-pause').textContent==='Отправки заблокированы'")
        tab.screenshot(screens, "390-live-connection-unverified")


def connection_scenario(port, root, screens):
    from unittest.mock import patch
    import win32file
    from xfield_mcp.panel import Panel

    marker = "synthetic-catalog-example"
    transport = simulation.SyntheticTransport(None)
    transport.api_responded = True
    with (patch("xfield_mcp.live.state_path", return_value=root / "isolated"),
          patch("xfield_mcp.transport.HTTPTransport", return_value=transport) as provider):
        with Panel(None, catalog_mode="live") as instance, closing(ChromeTab(port, instance.open_url())) as tab:
            until(lambda: tab.eval("document.querySelector('#catalog-check')?.checkVisibility() && !location.hash"))
            assert tab.eval("el('key-input')?.type === 'password' && el('catalog-check').disabled"), "Missing key entry"
            tab.call("Emulation.setDeviceMetricsOverride", width=1440, height=900, deviceScaleFactor=1, mobile=False)
            tab.pointer_click("key-input")
            tab.call("Input.insertText", text=marker)
            tab.screenshot(screens, "key-entry")
            tab.pointer_click("key-toggle")
            assert tab.eval("el('key-input').type === 'text'")
            tab.pointer_click("key-toggle")
            tab.eval("el('key-save').focus()")
            tab.key("Enter")
            until(lambda: tab.eval("el('key-replace')?.checkVisibility() && !el('catalog-check').disabled"))
            assert tab.eval(f"!(location.href + document.documentElement.outerHTML + JSON.stringify(sessionStorage) + "
                            f"JSON.stringify(localStorage) + document.cookie).includes('{marker}') && !el('key-input')?.value")
            tab.screenshot(screens, "key-saved")
            # A sharing violation during a poll is not a second writer.
            with closing(win32file.CreateFile(str(root / "isolated.catalog.dpapi"), win32file.GENERIC_READ, 0,
                                              None, win32file.OPEN_EXISTING, 0, None)):
                until(lambda: tab.eval("el('key-state').textContent.includes('недоступно')"))
                assert tab.eval("el('catalog-check').disabled && !el('key-status').textContent"), "False key conflict"
                tab.screenshot(screens, "key-unavailable")
            until(lambda: tab.eval("el('key-replace').checkVisibility() && !el('catalog-check').disabled"))
            assert tab.eval("!el('key-status').textContent"), "Spurious key conflict after recovery"
            connection = instance.catalog_connection
            result, _ = connection.save_key(connection.status()["revision"], marker + "-other")
            assert result == "saved"
            until(lambda: tab.eval("el('key-status').textContent.includes('изменился')"))
            tab.screenshot(screens, "key-changed")
            # The server replaced the file but could not verify it. Neither a poll nor F5 confirms the write.
            save = connection.save_key
            unavailable = {"state": "unavailable", "revision": "0" * 64}

            def unverified(revision, key):
                assert save(revision, key)[0] == "saved"
                return "error", unavailable

            tab.pointer_click("key-replace")
            tab.pointer_click("key-input")
            tab.call("Input.insertText", text=marker + "-unverified")
            with patch.object(connection, "save_key", unverified), patch.object(connection, "status", return_value=unavailable):
                tab.pointer_click("key-save")
                until(lambda: tab.eval("el('key-state').textContent.includes('недоступно')"))
            until(lambda: tab.eval("el('key-replace').checkVisibility()"))
            assert tab.eval("el('catalog-check').disabled"), "Unverified write accepted on poll"
            tab.call("Page.reload")
            until(lambda: tab.eval("document.querySelector('#key-replace')?.checkVisibility()"))
            assert tab.eval("el('catalog-check').disabled && el('key-status').textContent.length > 0"), "F5 cleared warning"
            tab.screenshot(screens, "key-unverified")
            provider.assert_not_called()
            tab.call("Page.close")

        # New server, new browser origin, same user. Neither launch nor a save may query the provider.
        with Panel(None, catalog_mode="live") as instance, closing(ChromeTab(port, instance.open_url())) as tab:
            until(lambda: tab.eval("document.querySelector('#key-replace')?.checkVisibility() && !location.hash"))
            provider.assert_not_called()
            tab.eval("el('catalog-check').focus()")
            enter = dict(key="Enter", code="Enter", windowsVirtualKeyCode=13)
            tab.call("Input.dispatchKeyEvent", type="keyDown", text="\r", **enter)
            until(lambda: tab.eval("el('catalog-status').dataset.state === 'ready'"))
            tab.call("Input.dispatchKeyEvent", type="keyDown", text="\r", autoRepeat=True, **enter)
            tab.call("Input.dispatchKeyEvent", type="keyUp", **enter)
            assert tab.eval("el('catalog-status').dataset.state === 'ready'"), "Held Enter restarted the check"
            provider.assert_called_once()
            assert tab.eval("el('catalog-results').textContent.includes('не проверены')")
            tab.eval("document.querySelector('#catalog-results details.technical summary').focus()")
            tab.key("Enter")
            assert tab.eval("document.querySelector('#catalog-results details.technical[open]').innerText.includes('TLS')")
            tab.screenshot(screens, "key-checked")
            with patch.object(transport, "request", return_value=simulation.Reply(200, {"data": {}})):
                tab.pointer_click("catalog-check")
                until(lambda: tab.eval("el('catalog-status').dataset.state === 'error'"))
                assert tab.eval("el('catalog-results').textContent.includes('XField ответил') && "
                                "el('catalog-results').textContent.includes('Формат ответа')")
            tab.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
            tab.call("Emulation.setEmulatedMedia", features=[dict(name="prefers-reduced-motion", value="reduce")])
            tab.pointer_click("key-replace")
            assert tab.eval("!el('key-input').value && el('key-input').type === 'password'")
            tab.pointer_click("key-input")
            tab.call("Input.insertText", text=marker + "-replacement")
            assert tab.eval("document.documentElement.scrollWidth === document.documentElement.clientWidth")
            tab.screenshot(screens, "key-replace")
            tab.pointer_click("key-cancel")
            assert tab.eval("!el('key-input')?.value")
            # Drop only the acknowledgement. Restoring the tab must not send the value a second time.
            tab.pointer_click("key-replace")
            tab.pointer_click("key-input")
            tab.call("Input.insertText", text=marker + "-new")
            tab.eval("(() => {const send=WebSocket.prototype.send, receive=socket.onmessage; window.keyWrites=0;"
                     "WebSocket.prototype.send=function(raw){if(JSON.parse(raw).type==='save_key')keyWrites++;"
                     "send.call(this,raw);};socket.onmessage=e=>{if(JSON.parse(e.data).type==='connection')socket.close();"
                     "else receive(e);};})()")
            tab.pointer_click("key-save")
            until(lambda: tab.eval("!authorized && keyWrites===1"))
            assert tab.eval(f"!el('key-input')?.value && !JSON.stringify(sessionStorage).includes('{marker}')")
            until(lambda: tab.eval("authorized && el('key-replace')?.checkVisibility() && !pending"))
            assert tab.eval("keyWrites===1 && !el('catalog-results').textContent")
            tab.call("Page.reload")
            until(lambda: tab.eval("document.querySelector('#key-replace')?.checkVisibility() && !window.keyWrites"))
            assert tab.eval("el('catalog-check').disabled && el('key-status').textContent.length > 0"), "Lost write warning"
            tab.screenshot(screens, "key-interrupted")
            tab.pointer_click("key-replace")
            tab.pointer_click("key-cancel")
            assert tab.eval("el('catalog-check').disabled")
            tab.pointer_click("key-replace")
            tab.pointer_click("key-input")
            tab.call("Input.insertText", text=marker + "-confirmed")
            tab.pointer_click("key-save")
            until(lambda: tab.eval("!el('catalog-check').disabled && el('key-delete').checkVisibility()"))
            tab.pointer_click("key-delete")
            tab.screenshot(screens, "key-delete")
            tab.pointer_click("key-confirm")
            until(lambda: tab.eval("el('key-input')?.checkVisibility() && el('catalog-check').disabled"))
            assert tab.eval("!el('catalog-results').textContent && !el('key-input').value")
            assert provider.call_count == 2, "Unexpected request during key editing"


def catalog_scenario(port, screens):
    from unittest.mock import patch
    from xfield_mcp.panel import Panel

    with Panel(None, catalog_mode="simulate") as instance, closing(ChromeTab(port, instance.open_url())) as tab:
        until(lambda: tab.eval("document.querySelector('#catalog-check')?.checkVisibility() && !location.hash"))
        assert tab.eval("el('private').hidden && el('settings-open').hidden && !el('catalog-results').textContent")
        tab.screenshot(screens, "catalog-first")
        tab.eval("el('catalog-check').focus()")
        tab.key("Enter")
        until(lambda: tab.eval("el('catalog-results').textContent.includes('seedream-5.5-edit') && "
                               f"el('catalog-results').textContent.includes('{I2V}')"))
        assert tab.eval("!document.querySelector('input[type=password]') && !localStorage.length")
        assert tab.eval("document.querySelector('[data-kind=image]').innerText.includes('0,10 USD')"), "Missing flat rate"
        assert tab.eval("!el('catalog-results').innerText.includes('Нет в профиле') && "
                        "document.querySelectorAll('.catalog-model .catalog-calc').length === 3")
        tab.screenshot(screens, "catalog-checked")
        assert tab.click(".catalog-model summary", KREA)
        assert tab.eval("document.querySelector('.catalog-model[open]').innerText.includes('Варианты размера:')")
        tab.screenshot(screens, "catalog-size")
        assert tab.click(".catalog-model summary", KREA)
        assert tab.click(".catalog-model summary", I2V)
        tab.eval("document.querySelector('.catalog-model[open]').scrollIntoView({block:'center'})")
        tab.eval("document.querySelector('.catalog-model[open] select').focus()")
        tab.key("Tab")
        assert tab.eval("document.activeElement.matches('.catalog-model[open] input[type=range]')")
        tab.key("ArrowRight")
        tab.key("ArrowRight")
        assert tab.eval("document.querySelector('.catalog-model[open] output').textContent.includes('0,26 USD')")
        tab.eval("const size = document.querySelector('.catalog-model[open] select'); size.value='720p'; "
                 "size.dispatchEvent(new Event('change'))")
        assert tab.eval("document.querySelector('.catalog-model[open] output').textContent.includes('0,57 USD')")
        assert tab.eval("document.querySelector('.catalog-model[open] select').length === 9")
        tab.eval("const choice = document.querySelector('.catalog-model[open] select'); choice.value='1080p_square'; "
                 "choice.dispatchEvent(new Event('change'))")
        assert tab.eval("document.querySelector('.catalog-model[open] output').textContent.includes('0,96 USD')")
        assert tab.eval("document.querySelector('.catalog-model[open] .catalog-price').textContent === '0,96 USD · 1080p_square · 7 с'")
        tab.screenshot(screens, "catalog-estimate")
        tab.eval("el('catalog-check').scrollIntoView({block:'center'})")
        with patch("xfield_mcp.diagnostics.inspect_delivery", return_value=["ok", "ok"]):
            tab.pointer_click("catalog-check")
            until(lambda: tab.eval("el('catalog-status').dataset.state==='ready' && "
                                   "el('catalog-results').textContent.includes('2 из 2')"))
            tab.screenshot(screens, "catalog-delivery")
        tab.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=False)
        tab.call("Emulation.setEmulatedMedia", features=[dict(name="prefers-reduced-motion", value="reduce")])
        with patch("xfield_mcp.diagnostics.inspect_delivery", return_value=["ok", "tls"]):
            tab.pointer_click("catalog-check")
            until(lambda: tab.eval("el('catalog-status').dataset.state==='partial'"))
            assert tab.eval("document.querySelector('#catalog-results .technical[open]').innerText.includes('Сервер 2: ошибка TLS')")
            assert tab.eval("el('catalog-status').textContent.includes('Оба каталога')")
            tab.screenshot(screens, "catalog-delivery-partial")
        tab.pointer_click("catalog-check")
        until(lambda: tab.eval("el('catalog-status').dataset.state==='ready' && "
                               "el('catalog-results').textContent.includes('не проверены')"))
        assert tab.eval("document.documentElement.scrollWidth === document.documentElement.clientWidth")
        tab.screenshot(screens, "catalog-narrow")
        assert tab.click(".catalog-model summary", I2V)
        tab.eval("document.querySelector('.catalog-model[open]').scrollIntoView()")
        assert tab.eval("document.documentElement.scrollWidth === document.documentElement.clientWidth && "
                        "document.querySelector('.catalog-model[open] output').textContent.includes('0,19 USD')")
        tab.screenshot(screens, "catalog-estimate-narrow")
        assert tab.click(".catalog-model summary", I2V)
        assert tab.click(".catalog-model summary", "seedream-5.5-edit")
        assert tab.click(".catalog-model[open] .catalog-structure summary")
        assert tab.eval("document.querySelector('.catalog-model[open] pre').textContent.includes('image_urls')")
        tab.eval("document.querySelector('.catalog-model[open]').scrollIntoView()")
        tab.screenshot(screens, "catalog-schema")
        tab.eval("el('catalog-check').scrollIntoView()")
        with patch.object(simulation.SyntheticTransport, "request", return_value=simulation.Reply(403, {})):
            tab.pointer_click("catalog-check")
            until(lambda: tab.eval("document.querySelectorAll('.catalog-group[data-state=denied]').length===2"))
            assert tab.eval("!document.querySelector('.catalog-model') && el('catalog-status').dataset.state==='error'")
            tab.screenshot(screens, "catalog-denied")
        blocked = [dict(kind=kind, state="error", reason="tls", models=[]) for kind in ("image", "video")]
        with patch("xfield_mcp.diagnostics.inspect_catalog", return_value=blocked):
            tab.pointer_click("catalog-check")
            until(lambda: tab.eval("document.querySelectorAll('.catalog-group[data-state=error]').length===2"))
            assert tab.eval("el('catalog-status').textContent.includes('TLS') && "
                            "el('catalog-status').textContent.includes('ключ')"), "Missing TLS explanation"
            assert tab.eval("document.documentElement.scrollWidth === document.documentElement.clientWidth")
            tab.screenshot(screens, "catalog-tls-narrow")
            tab.call("Emulation.setDeviceMetricsOverride", width=1100, height=1000, deviceScaleFactor=1, mobile=False)
        dns = dict(kind="image", state="error", reason="dns", models=[])
        with patch("xfield_mcp.diagnostics.inspect_catalog", return_value=[dns, dict(kind="video", state="empty", models=[])]):
            tab.pointer_click("catalog-check")
            until(lambda: tab.eval("el('catalog-status').dataset.state==='partial'"))
            assert tab.eval("document.querySelector('[data-kind=image]').textContent.includes('DNS') && "
                            "!document.querySelector('[data-kind=video]').textContent.includes('DNS') && "
                            "!el('catalog-status').textContent.includes('ключ')"), "Wrong scope for a single route failure"
            tab.screenshot(screens, "catalog-dns-partial")
        original = simulation.SyntheticTransport.request

        def deny_video(transport, request, **kwargs):
            if request.path == "/models?kind=video":
                return simulation.Reply(403, {})
            return original(transport, request, **kwargs)

        with patch.object(simulation.SyntheticTransport, "request", deny_video):
            tab.pointer_click("catalog-check")
            until(lambda: tab.eval("el('catalog-status').dataset.state==='partial'"))
            assert tab.eval("document.querySelector('[data-kind=video]').dataset.state==='denied'")
            assert tab.click(".catalog-model summary", "seedream-5.5-edit")
            tab.screenshot(screens, "catalog-partial")
        def limited_offer(transport, request, **kwargs):
            reply = original(transport, request, **kwargs)
            for row in reply.data["data"]:
                if row["id"] == I2V:
                    row["pricing"]["expires_at"] = int(time.time()) + 4
                    props = row["xfield"]["input_schema"]["properties"]
                    props["resolution"]["default"] = "720p"
                    props["duration"]["default"] = 6
                if row["id"] == KREA:
                    row["pricing"] = {"starting_at": "0.09", "private": "not for display"}
                if row["id"] == "happywan-prime-pro-uncensored":
                    props = row["xfield"]["input_schema"]["properties"]
                    props["resolution"]["allOf"] = [{"enum": ["720p"]}]
                    props["duration"]["const"] = 7
                if row["id"] == "wan-3.0-prime-uncensored":
                    row["xfield"]["input_schema"]["properties"]["resolution"]["default"] = "480p_portrait"
                    rates = row["pricing"]["video_second"]
                    del rates["480p_portrait"]
                    rates["2160p"] = "0.01"
            return reply

        with patch.object(simulation.SyntheticTransport, "request", limited_offer):
            tab.pointer_click("catalog-check")
            until(lambda: tab.eval("el('catalog-status').dataset.state==='ready'"))
            assert tab.click(".catalog-model summary", KREA)
            assert tab.click(".catalog-model[open] .catalog-structure summary", "Структура тарифа")
            assert tab.eval("document.querySelector('.catalog-model[open]').innerText.includes('Тариф не подтверждён') && "
                            "!el('catalog-results').textContent.includes('not for display')")
            assert tab.eval("const k = document.querySelector('.catalog-model[open]'); "
                            "k.innerText.includes('LoRA') && k.innerText.includes('starting_at') && !k.querySelector('output')")
            tab.eval("document.querySelector('.catalog-model[open]').scrollIntoView({block:'center'})")
            tab.screenshot(screens, "catalog-unconfirmed")
            assert tab.click(".catalog-model summary", KREA)
            assert tab.click(".catalog-model summary", "happywan-prime-pro-uncensored")
            assert tab.eval("!document.querySelector('.catalog-model[open] .catalog-calc') && "
                            "document.querySelector('.catalog-model[open]').innerText.includes('Только ставки')")
            assert tab.click(".catalog-model[open] .catalog-rates summary")
            tab.eval("document.querySelector('.catalog-model[open]').scrollIntoView({block:'center'})")
            tab.screenshot(screens, "catalog-rates-only")
            assert tab.click(".catalog-model summary", "happywan-prime-pro-uncensored")
            assert tab.click(".catalog-model summary", "wan-3.0-prime-uncensored")
            assert tab.eval("const opts = document.querySelector('.catalog-model[open] select'); "
                            "opts.length===9 && !opts.querySelector('[value=\\\"2160p\\\"]') && "
                            "opts.querySelector('[value=\\\"480p_portrait\\\"]').disabled")
            assert tab.eval("opts.value === '480p_portrait' && opts.closest('details').querySelector('.catalog-price')"
                            ".textContent.includes('Нет ставки') && !opts.closest('details').innerText.includes('USD')")
            tab.eval("document.querySelector('.catalog-model[open]').scrollIntoView({block:'center'})")
            tab.screenshot(screens, "catalog-missing-rate")
            assert tab.eval("opts.value = '720p'; opts.dispatchEvent(new Event('change')); "
                            "opts.closest('details').querySelector('.catalog-price').textContent.includes('0,41 USD')")
            assert tab.click(".catalog-model summary", "wan-3.0-prime-uncensored")
            assert tab.click(".catalog-model summary", I2V)
            assert tab.eval("document.querySelector('.catalog-model[open] output').textContent.includes('0,49 USD')")
            tab.eval("document.querySelector('.catalog-model[open] select').focus()")
            until(lambda: tab.eval("!document.querySelector('.catalog-model[open] output') && "
                                   "document.activeElement.innerText.includes('Срок тарифа истёк')"))
            tab.screenshot(screens, "catalog-expired")
            tab.eval("el('catalog-check').scrollIntoView({block:'center'})")
        tab.pointer_click("catalog-check")
        until(lambda: tab.eval("el('catalog-status').dataset.state==='ready' && !!document.querySelector('.catalog-model')"))
        tab.call("Page.reload")
        until(lambda: tab.eval("document.querySelector('#catalog-check')?.checkVisibility() && !el('catalog-results').textContent"))


async def client_scenario(root, port):
    from xfield_mcp.client import run_job

    root.mkdir()
    simulation.initialize(root, policy=TEST_POLICY)
    provider = simulation.SyntheticTransport(root / "state" / "provider.sqlite3")
    async with session(root, "agent") as (client, control, _):
        with closing(ChromeTab(port, open_from_tray(control))) as tab:
            connected(tab)
            for prompt, button, expected, posts in (
                ("Отказ", "deny", "NOT_PENDING", 0),
                ("Один результат", "allow", "FETCHED", 1),
                ("Неизвестный исход", "allow", "UNKNOWN_SUBMISSION", 2),
            ):
                request = dict(model_id=KREA, operation="image.generate", prompt=prompt, parameters={}, references=[])
                before = provider.count("POST")

                def decide():
                    until(lambda: tab.click("#plans button"))
                    until(lambda: tab.eval(f"!pending && el('review').innerText.includes({json.dumps(prompt)}) && "
                                           f"el('{button}') && !el('{button}').disabled"))
                    assert provider.count("POST") == before
                    tab.pointer_click(button)

                with anyio.fail_after(30):
                    async with anyio.create_task_group() as tasks:
                        tasks.start_soon(anyio.to_thread.run_sync, decide)
                        reply = await run_job(client, request)
                assert reply["state"] == expected, reply["state"]
                assert provider.count("POST") == posts
                if expected == "FETCHED":
                    with Image.open(root / "outputs" / reply["result"]["name"]) as image:
                        image.verify()
                until(lambda: tab.eval("!el('plans').children.length"))
            assert provider.billings() == 1 and len(list((root / "outputs").iterdir())) == 1


async def scenario(root, port, screens):
    transport = simulation.SyntheticTransport(root / "state" / "provider.sqlite3")

    source = {"id": "T-12345678-1234-1234-1234-123456789abc", "title": "Синтетика <b>"}

    async def prepare(client, prompt, operation="image.edit", model=QWEN, refs=("blue.png", "red.png"), seed=0, label=None, extra=None):
        parameters = {"seed": seed} if seed is not None else {}
        parameters.update(extra or {})
        reply = await call(client, "prepare", operation=operation, model_id=model, prompt=prompt,
                           references=list(refs), parameters=parameters, ceiling="1", currency="USD",
                           **({"source_thread": label} if label else {}))
        assert reply["state"] == "PREPARED", reply["state"]
        return reply["plan_id"]

    async with session(root, "first") as (first, control, origin), session(root, "second") as (second, other, other_origin):
        assert origin != other_origin
        assert len((await first.list_tools()).tools) == 8
        for path, mime in (("/", "text/html"), ("/panel.js", "text/javascript"), ("/panel.css", "text/css"),
                           ("/family/family.js", "text/javascript"), ("/family/family.css", "text/css")):
            with HTTP.open(origin + path, timeout=3) as asset:
                assert asset.headers.get_content_type() == mime and asset.read()
                csp = asset.headers["Content-Security-Policy"]
                styles = next(d.split()[1:] for d in csp.split(";") if d.strip().startswith("style-src "))
                assert f"{origin}/panel.css" in styles and not any(s in styles for s in ("'unsafe-inline'", "*", "'self'"))
                assert "default-src 'none';" in csp and "frame-ancestors 'none';" in csp
        opening = open_from_tray(control)
        with closing(ChromeTab(port, opening)) as tab, \
                closing(ChromeTab(port, open_from_tray(control))) as rival, \
                closing(ChromeTab(port, open_from_tray(other))) as foreign:
            for page in (tab, rival, foreign):
                connected(page)
                assert page.eval("JSON.parse(sessionStorage.getItem('xfield.manual.tab')).resume.length===43 && !localStorage.length && !document.cookie")

            assert transport.count("GET") == 0
            tab.pointer_click("catalog-open")
            assert tab.eval("el('catalog-dialog').open") and transport.count("GET") == 0
            tab.pointer_click("catalog-check")
            until(lambda: tab.eval(f"el('catalog-results').textContent.includes('{QWEN}')"))
            assert transport.count("GET") == 2 and transport.count("POST") == 0
            tab.screenshot(screens, "catalog-dialog")
            tab.key("Escape")
            until(lambda: tab.eval("!el('catalog-dialog').open && document.activeElement === el('catalog-open')"))

            # A default profile stays disabled until the owner explicitly enables it.
            until(lambda: foreign.eval("!pending && (()=>{const wire=socket.onmessage;"
                                       "socket.onmessage=e=>{const d=JSON.parse(e.data);if(d.type!=='view')return wire(e);"
                                       "socket.onmessage=wire;window.checkSettingsView=d;};return send({type:'view'});})()"))
            until(lambda: foreign.eval("!!window.checkSettingsView"))
            foreign.eval(f"view({{...checkSettingsView,policy:{json.dumps(asdict(Policy()))},"
                         "budget:{...checkSettingsView.budget,available:123,daily:456,currency:'USD'}})")
            assert foreign.click("#settings-open", local=True)
            assert foreign.eval("[...el('budget-totals').querySelectorAll('strong')].map(n=>n.textContent)") == ["1,23\u00a0USD", "4,56\u00a0USD"]
            assert foreign.eval("Object.keys(inputs).sort().join() === 'daily,enabled,paused,slots' && !el('advanced-settings')"), "Legacy settings are still exposed"
            assert foreign.eval("!inputs.enabled.checked && inputs.enabled.checkVisibility() && el('save').disabled")
            foreign.eval("inputs.daily.value='3,50';inputs.slots.value='2';inputs.daily.dispatchEvent(new Event('input'))")
            assert foreign.eval("!inputs.enabled.checked && !el('save').disabled && !draftChanges.enabled")
            foreign.call("Page.bringToFront")
            foreign.eval("inputs.enabled.focus()")
            foreign.key(" ")
            assert foreign.eval("draftChanges.enabled && !el('save').disabled")
            foreign.screenshot(screens, "limits-enable")
            assert foreign.click("#settings-close", local=True)
            foreign.eval("socket.onmessage({data:JSON.stringify(checkSettingsView)});delete window.checkSettingsView")

            assert foreign.click("#settings-open", local=True)
            foreign.call("Page.bringToFront")
            daily_before = foreign.eval("policy.daily")
            assert foreign.eval("el('shared-budget').checkVisibility() && !el('shared-budget').checked && el('save').disabled")
            foreign.eval("el('shared-budget').click()")
            assert foreign.eval("!el('save').disabled")
            foreign.screenshot(screens, "limits-migration")
            assert foreign.eval("(()=>{const wire=socket.onmessage;window.policyFrames={};"
                                "socket.onmessage=e=>{const d=JSON.parse(e.data);"
                                "if(d.type==='view'||d.state==='POLICY_SAVED')policyFrames[d.type]=()=>wire(e);else wire(e);};"
                                "window.normalPolicyFrames=()=>socket.onmessage=wire;"
                                "inputs.daily.value='8,12';inputs.daily.dispatchEvent(new Event('input'));return true;})()")
            until(lambda: foreign.eval("!pending && send({type:'view'})"))
            assert foreign.click("#save", local=True)
            assert foreign.eval("queued?.[0].type==='save_policy' && [...Object.values(inputs),...Object.values(sliders)].every(e=>e.disabled) && "
                                "el('settings-close').disabled && el('save').disabled"), "Settings stayed editable while save waited behind a read"
            assert foreign.eval("Object.keys(queued[0].values).sort().join()==='daily,enabled,paused,slots'")
            foreign.key("Escape")
            assert foreign.eval("el('settings').open"), "Escape closed the dialog during a queued save"
            until(lambda: foreign.eval("!!policyFrames.view"))
            foreign.eval("policyFrames.view()")
            until(lambda: foreign.eval("!!policyFrames.receipt"))
            assert foreign.eval("pending==='save_policy' && inputs.paused.disabled && sliders.daily.disabled")
            foreign.eval("inputs.paused.click()")
            assert foreign.eval("!inputs.paused.checked && el('settings').open")
            foreign.screenshot(screens, "limits-saving")
            foreign.eval("normalPolicyFrames();policyFrames.receipt()")
            until(lambda: foreign.eval("policy?.daily===812 && !policy.paused && !el('settings').open"))
            assert foreign.click("#settings-open", local=True)
            assert foreign.eval("el('legacy-budget').hidden && !el('shared-budget').checked && el('save').disabled")
            foreign.eval(f"inputs.daily.value=money({daily_before});inputs.daily.dispatchEvent(new Event('input'))")
            until(lambda: foreign.click("#save"))
            until(lambda: foreign.eval(f"policy?.daily==={daily_before} && !el('settings').open"))

            plan = await prepare(first, "Два синтетических референса: синий, затем красный.", label=source)
            assert (await call(first, "submit", plan_id=plan))["state"] == "CONSENT_REQUIRED"
            with closing(ChromeTab(port, origin)) as stranger:
                until(lambda: stranger.eval("document.getElementById('connection')?.textContent.includes('Доступ к очереди закрыт')"))
                assert stranger.eval("el('private').hidden && !sessionStorage.length")
                stranger.screenshot(screens, "clean-address")
                for target in (opening, origin + "/#open=" + "z" * 43):
                    # A fresh document must validate the fragment even on the same origin.
                    stranger.call("Page.navigate", url="about:blank")
                    stranger.call("Page.navigate", url=target)
                    until(lambda: stranger.eval("document.getElementById('connection')?.textContent.includes('Доступ отклонён')"))
                    assert stranger.eval("el('private').hidden && !sessionStorage.length && !location.hash")
                stranger.screenshot(screens, "denied")
            assert not foreign.eval("document.querySelector('#plans').children.length")
            assert (await call(second, "list_jobs", plan_id=plan, wait_ms=1000))["review"]["state"] == "NOT_PENDING"
            assert (await call(first, "list_jobs", plan_id=plan, wait_ms=40))["review"]["state"] == "CONSENT_REQUIRED"
            tab.call("Page.bringToFront")
            tab.call("Emulation.setDeviceMetricsOverride", width=1440, height=900, deviceScaleFactor=1, mobile=False)
            assert tab.eval("el('queue') && getComputedStyle(el('queue')).backgroundColor === 'rgb(255, 255, 255)' && el('stage').clientWidth > 500"), "FD-02 desktop shell was not applied"
            until(lambda: tab.eval("window.FineDesign?.version==='0.3.0' && document.fonts.check('650 14px FDInter','Очередь') && "
                                   "[...document.fonts].some(f=>f.family==='FDInter' && f.status==='loaded')"))
            assert tab.eval("['mode','pause','budget','slots'].every(id=>el('profile-'+id).checkVisibility() && el('profile-'+id).textContent) && "
                            "!!el('profile-budget').querySelector('.lucide-wallet')")
            compact_slots = tab.eval("el('profile-slots').innerText.trim()")
            assert tab.eval("(()=>{const n=el('profile-slots'), id=n.getAttribute('aria-describedby'), d=el(id);"
                            "return !!d && d.parentElement===el('profile') && !d.closest('dialog') && "
                            "document.querySelectorAll('#'+id).length===1 && d.textContent.includes('занимают место');})()")
            tab.screenshot(screens, "bound")
            for page in (tab, rival):
                until(lambda: page.click("#plans button"))
                until(lambda: page.eval("[...document.querySelectorAll('#review img')].filter(i=>i.complete&&i.naturalWidth).length===2"))
            compact = tab.eval("""(() => {
                const flags = {slots:!!el('profile-slots').querySelector('svg'),
                    collapsed:[...el('review').querySelectorAll('details')].some(d=>
                        d.querySelector('summary').textContent==='Параметры генерации' && !d.open),
                    thumbnail:getComputedStyle(el('review').querySelector('.ref-list img')).objectFit==='contain'};
                const img=el('canvas').querySelector('img').getBoundingClientRect(),
                      tools=document.querySelector('.view-tools').getBoundingClientRect(),
                      stage=el('stage').getBoundingClientRect();
                flags.fit=img.width>0 && img.left>=stage.left-.1 && img.right<=stage.right+.1 && img.bottom<=tools.top;
                return flags;
            })()""")
            assert compact == dict(slots=True, collapsed=True, thumbnail=True, fit=True) and compact_slots == "0 / 4", (compact, compact_slots)
            tree = tab.call("Accessibility.getFullAXTree")["nodes"]
            assert any(n.get("name", {}).get("value") == "Занято 0 из 4 мест" and not n["ignored"] for n in tree)
            assert tab.eval("[...el('review').querySelectorAll('dt')].filter(d=>d.checkVisibility()).map(d=>d.textContent).join() === 'Модель,Количество'")
            assert tab.eval("el('generation-params').innerText==='Параметры генерации'")
            tab.eval("el('generation-heading').focus()")
            tab.key("Enter")
            assert tab.eval("el('generation-params').open && el('generation-params').innerText.includes('Не задан')")
            assert tab.eval("""(() => {
                const h=el('generation-heading'), row=el('generation-params').querySelector('dt');
                const css=getComputedStyle(h), ring=parseFloat(css.outlineWidth)+parseFloat(css.outlineOffset);
                return h.matches(':focus-visible') && css.outlineStyle!=='none' &&
                    h.getBoundingClientRect().bottom + ring <= row.getBoundingClientRect().top;
            })()"""), "Generation focus ring overlaps the first value"
            reread_queue(tab)
            assert tab.eval("el('generation-params').open && document.activeElement===el('generation-heading')")
            tab.screenshot(screens, "generation-open")
            tab.key("Enter")
            assert tab.eval("!el('generation-params').open")
            assert tab.eval("[...document.querySelectorAll('figcaption')].map(x=>x.textContent.split(' ')[0])") == ["blue.png", "red.png"]
            assert tab.eval("el('review-title').textContent") == "Редактирование изображения"
            assert tab.eval(f"(()=>{{const a=el('plans').querySelector('a'), b=el('review').querySelector('a');"
                            f"return a.textContent===b.textContent && a.textContent==={json.dumps(source['title'])}"
                            f"&& a.href==='https://ampcode.com/threads/{source['id']}' && a.target==='_blank'"
                            "&& a.rel==='noopener noreferrer' && !a.closest('button') && !a.children.length;})()")
            tab.eval("{const a=el('plans').querySelector('a');window.beforeLink=selectionVersion;"
                     "a.addEventListener('click',e=>e.preventDefault(),{once:true});a.focus();}")
            tab.key("Enter")
            assert tab.eval(f"selected==='{plan}' && selectionVersion===beforeLink && document.activeElement.matches('a.task-source')")
            assert tab.eval("(()=>{const a=el('plans').querySelector('a'), li=a.closest('li'), b=li.querySelector('button');"
                            "const title=b.querySelector('strong').getBoundingClientRect(), art=li.querySelector('.job-art').getBoundingClientRect();"
                            "return li.classList.contains('fd-selected') && !li.querySelector('.technical') && "
                            "title.left-art.right>=12 && b.getBoundingClientRect().bottom <= a.getBoundingClientRect().top && "
                            "a.getBoundingClientRect().bottom <= li.querySelector('.badge').getBoundingClientRect().top && "
                            "a.getBoundingClientRect().width < a.parentElement.getBoundingClientRect().width;})()")
            tab.pointer_click("plan title", selector="#plans .job strong")
            until(lambda: tab.eval("selectionVersion===beforeLink+1 && snapshot?.preview==='ready'"))
            for increment, selector in enumerate(("#plans .job-art", "#plans .badge"), start=2):
                tab.pointer_click("plan card area", selector=selector)
                until(lambda: tab.eval(f"selectionVersion===beforeLink+{increment} && snapshot?.preview==='ready'"))
            tab.eval("el('plans').querySelector('a').addEventListener('click',e=>{e.preventDefault();window.linkHit=true;},{once:true})")
            tab.pointer_click("thread link", selector="#plans a.task-source")
            assert tab.eval("linkHit && selectionVersion===beforeLink+3")
            assert tab.eval("[...el('review').querySelectorAll('dt')].some(e=>e.textContent==='Seed' && e.nextElementSibling.textContent==='0')")
            assert tab.eval("el('review').textContent.includes('Источник тарифа:') && el('review').textContent.includes('за запрос') && el('review').textContent.includes('действует до')")
            assert tab.eval("JSON.parse(el('request-body').textContent).seed === 0 && JSON.parse(el('request-body').textContent).prompt.includes('синий')")
            assert tab.eval("document.fonts.status === 'loaded' && getComputedStyle(el('estimate')).fontVariantNumeric.includes('tabular-nums')")
            decision_rect = tab.eval("[el('allow'),el('deny')].map(b=>{const r=b.getBoundingClientRect();"
                                     "return [r.top,r.bottom, b===document.elementFromPoint(r.x+r.width/2,r.y+r.height/2)];})")
            assert all(top >= 0 and bottom <= 900 and hit for top, bottom, hit in decision_rect), decision_rect
            tab.screenshot(screens, "review")
            tab.eval("window.beforeReload=true")
            tab.call("Page.reload")
            until(lambda: tab.eval("!window.beforeReload && document.readyState==='complete'"))
            connected(tab)
            until(lambda: tab.eval(f"snapshot?.plan_id==='{plan}' && el('allow')?.disabled===false"))
            until(lambda: tab.eval("!pending && (()=>{const wire=WebSocket.prototype.send;window.resumedReads=[];"
                                   "WebSocket.prototype.send=function(raw){const {type}=JSON.parse(raw);"
                                   "if(type!=='view' && type!=='resume')resumedReads.push(type);wire.call(this,raw);};"
                                   "window.restoreWire=()=>WebSocket.prototype.send=wire;socket.close();return true;})()"))
            until(lambda: tab.eval("!authorized"))
            connected(tab)
            until(lambda: tab.eval(f"snapshot?.plan_id==='{plan}' && el('allow')?.disabled===false"))
            reread_queue(tab)
            assert tab.eval("restoreWire(); JSON.stringify(resumedReads)==='[\"review\"]'")
            assert (await call(first, "list_jobs", plan_id=plan))["review"]["state"] == "CONSENT_REQUIRED"
            assert transport.count("POST") == 0
            tab.call("Network.enable")
            tab.call("Network.emulateNetworkConditions", offline=True, latency=0, downloadThroughput=-1, uploadThroughput=-1)
            tab.eval("(()=>{const schedule=window.setTimeout;window.retryDelays=[];"
                     "window.setTimeout=(fn, delay, ...args)=>{if(fn===connect){retryDelays.push(delay);delay=180;}"
                     "return schedule(fn,delay,...args);};window.restoreTimers=()=>window.setTimeout=schedule;socket?.close();})()")
            # The first timer comes from closing a healthy channel; the next six are failed reconnects.
            until(lambda: tab.eval("retryDelays.length>=7"))
            assert tab.eval("JSON.stringify(retryDelays.slice(0,7))==='[1200,2400,4800,9600,10000,10000,10000]'")
            tab.call("Network.emulateNetworkConditions", offline=False, latency=0, downloadThroughput=-1, uploadThroughput=-1)
            connected(tab)
            until(lambda: tab.eval(f"snapshot?.plan_id==='{plan}' && el('allow')?.disabled===false"))
            tab.eval("restoreTimers()")
            assert (await call(first, "list_jobs", plan_id=plan))["review"]["state"] == "CONSENT_REQUIRED"
            assert transport.count("POST") == 0
            assert tab.eval("(()=>{const id=document.querySelector('#review .technical summary'), top=()=>el('allow').getBoundingClientRect().top;"
                            "id.focus();const before=top();id.blur();return before===top();})()"), "Plan ID moved the decision target"
            assert tab.eval("el('compare-modes').hidden && el('result-views').hidden && el('split').hidden")
            for control_id in ("wipe-button", "pair-button", "compare-button", "split"):
                assert not tab.eval(f"el('{control_id}').checkVisibility()")
                tab.eval(f"el('canvas').focus();el('{control_id}').focus()")
                assert tab.eval("document.activeElement===el('canvas')")
                tab.key("Enter")
            tab.pointer_click("first reference", selector=".ref-list button")
            ref_pick = "document.querySelector('.ref-list button')"
            pointer_outline = tab.eval(f"getComputedStyle({ref_pick}).outline")
            assert tab.eval(f"{ref_pick}.getAttribute('aria-pressed')==='true' && !{ref_pick}.matches(':focus-visible')")
            tab.screenshot(screens, "reference-selected")
            tab.eval("el('review').querySelector('a.task-source').focus({preventScroll:true})")
            tab.key("Tab")
            assert tab.eval(f"document.activeElement==={ref_pick} && {ref_pick}.matches(':focus-visible') && "
                            f"{ref_pick}.getAttribute('aria-pressed')==='true'")
            assert tab.eval(f"getComputedStyle({ref_pick}).outline") != pointer_outline, "Selected frame hides keyboard focus"
            tab.screenshot(screens, "reference-keyboard-focus")
            tab.key("Enter")
            assert tab.eval("el('caption-first').textContent==='blue.png'")
            until(lambda: tab.eval("parseInt(el('scale-value').textContent)>100"))
            assert tab.eval("(()=>{const ids=[...document.querySelectorAll('[id]')].map(n=>n.id);"
                            "return ids.length===new Set(ids).size && el('zoom-out') instanceof HTMLButtonElement;})()")
            fit = tab.eval("[el('scale-value').textContent, frames[0].style.width, frames[0].style.height]")
            tab.pointer_click("zoom-in")
            zoomed = tab.eval("parseFloat(frames[0].style.width)")
            assert abs(zoomed - float(fit[1][:-2]) * 1.25) < 0.01, (fit, zoomed)
            until(lambda: tab.eval("!pending && (()=>{const receive=socket.onmessage;"
                                   "socket.onmessage=e=>{socket.onmessage=receive;window.releaseScaleRead=()=>receive(e);};"
                                   "window.scaleClicks=[];el('actual-size').addEventListener('click',e=>scaleClicks.push(e.isTrusted));"
                                   "return send({type:'view'});})()"))
            until(lambda: tab.eval("pending==='view' && typeof releaseScaleRead==='function'"))
            assert tab.click("#actual-size") is False, "Legacy helper must report its skipped click, not a scale defect"
            assert tab.eval("scaleClicks.length===0 && el('scale-value').textContent!=='100%'")
            tab.pointer_click("actual-size")
            assert tab.eval("pending==='view' && JSON.stringify(scaleClicks)==='[true]' && el('scale-value').textContent==='100%'")
            tab.eval("releaseScaleRead()")
            assert tab.eval("el('scale-value').textContent==='100%'")
            tab.pointer_click("fit-size")
            assert tab.eval("[el('scale-value').textContent, frames[0].style.width, frames[0].style.height]") == fit
            assert tab.eval("el('split').hidden && el('canvas').className==='single'")
            assert tab.eval("getComputedStyle(el('rotate')).transitionDuration!=='0s'")
            tab.pointer_click("rotate")
            assert tab.eval("Math.abs(frames[0].getBoundingClientRect().height / frames[0].getBoundingClientRect().width - 160/112)<.01")
            for _ in range(3):
                tab.pointer_click("zoom-in")
            tab.eval("el('canvas').focus()")
            tab.key("ArrowRight")
            assert tab.eval("parseFloat(frames[0].style.getPropertyValue('--pan-x'))>0")
            tab.pointer_click("first reference", selector=".ref-list button")
            assert tab.eval("[el('scale-value').textContent, frames[0].style.width, frames[0].style.height]") == fit
            assert tab.eval("frames[0].style.getPropertyValue('--pan-x')==='0px' && frames[0].style.getPropertyValue('--angle')==='0deg'")
            tab.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=False)
            tab.call("Emulation.setEmulatedMedia", features=[dict(name="prefers-reduced-motion", value="reduce")])
            narrow = tab.eval("({width:innerWidth, client:document.documentElement.clientWidth, "
                              "scroll:document.documentElement.scrollWidth, motion:getComputedStyle(el('pair-button')).transitionDuration})")
            assert narrow["width"] == 390 and narrow["client"] == narrow["scroll"] and narrow["motion"] == "0s", narrow
            tab.pointer_click("actual-size")
            tab.pointer_click("fit-size")
            assert tab.eval("el('compare-modes').hidden && el('scale-value').textContent!=='100%'")
            tab.screenshot(screens, "390-single")
            tab.call("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=1)
            touch_y = tab.eval("el('canvas').getBoundingClientRect().bottom - 20")
            tab.call("Input.dispatchTouchEvent", type="touchStart", touchPoints=[dict(x=150, y=touch_y)])
            tab.call("Input.dispatchTouchEvent", type="touchMove", touchPoints=[dict(x=150, y=touch_y - 78)])
            tab.call("Input.dispatchTouchEvent", type="touchMove", touchPoints=[dict(x=150, y=touch_y - 152)])
            tab.call("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
            until(lambda: tab.eval("window.scrollY > 0"))
            tab.call("Emulation.setTouchEmulationEnabled", enabled=False)
            tab.eval("window.scrollTo(0,0)")
            tab.eval("el('queue-menu').focus()")
            tab.key("Enter")
            focus = tab.eval("({open:el('queue-drawer').open, active:document.activeElement.id, visible:document.visibilityState})")
            assert focus == dict(open=True, active="queue-close", visible="visible"), focus
            tab.screenshot(screens, "390-queue")
            tab.key("Escape")
            until(lambda: tab.eval("!el('queue-drawer').open && document.activeElement===el('queue-menu')"))
            # The preceding touch fling can continue behind the queue drawer.
            tab.eval("window.scrollTo({top:0,behavior:'instant'})")
            until(lambda: tab.eval("window.scrollY===0"))
            tab.pointer_click("expand-stage")
            expanded = tab.eval("[el('stage-dialog').open,el('stage').clientWidth,document.documentElement.clientWidth]")
            assert expanded == [True, 390, 390], expanded
            tab.key("Escape")
            until(lambda: tab.eval("!el('stage-dialog').open && document.activeElement===el('expand-stage')"))
            tab.eval("window.scrollTo(0,0)")
            tab.screenshot(screens, "390-single-return")
            assert tab.click("#decision-link", local=True) and tab.eval("document.activeElement===el('decision')")
            tab.screenshot(screens, "390-decision")
            tab.call("Emulation.setDeviceMetricsOverride", width=1440, height=900, deviceScaleFactor=1, mobile=False)
            assert tab.click("#generation-heading", local=True)
            # Keep the second real tab's already-open review until its late click.
            until(lambda: rival.eval("!pending && (()=>{window.actualSend=send;send=(m,...args)=>m.type==='view'?false:actualSend(m,...args);return true;})()"))
            outcomes = []

            async def wait_review():
                outcomes.append(await call(first, "list_jobs", plan_id=plan, wait_ms=5000))

            async with anyio.create_task_group() as group:
                group.start_soon(wait_review)
                await anyio.sleep(0.15)
                assert not outcomes
                until(lambda: tab.eval("(() => { const b=el('allow');"
                                       "if(!b || b.disabled || pending)return false;b.click();b.click();return true;})()"))
            assert outcomes[0]["review"]["state"] == "CONFIRMED"
            assert transport.count("POST") == 0
            assert rival.click("#review button", "Отклонить")
            until(lambda: rival.eval("el('notice').textContent.includes('Решение уже принято')"))
            rival.eval("send=actualSend")
            assert (await call(first, "list_jobs", plan_id=plan))["review"]["state"] == "CONFIRMED"
            until(lambda: tab.eval("el('revoke') !== null"))
            until(lambda: tab.eval("!pending && !!previewKey && (!selectedDetails || !el('preview-refs').hidden)"))
            assert tab.eval("el('review').querySelector('.instruction p')?.textContent === 'Два синтетических референса: синий, затем красный.'"), \
                "Confirmed plan lost its source instruction after the selected preview loaded"
            assert tab.eval("el('inspector').querySelectorAll('.refs figure').length===2 && "
                            "!!el('review').querySelector('a.task-source') && el('estimate').textContent.includes('0,10 USD'.replace(' ','\u00a0'))")
            assert tab.eval("el('generation-params').open && el('generation-params').innerText.includes('Не задан')"), \
                "Confirmation cleared generation details expansion"
            assert tab.click("#generation-heading", local=True)
            assert tab.click("#selected-request summary", local=True)
            assert tab.eval("el('selected-request').open && el('selected-request').querySelectorAll('li').length===2 && "
                            "!JSON.parse(el('selected-request').querySelector('pre').textContent).image_urls")
            assert tab.click("#selected-request summary", local=True)
            tab.screenshot(screens, "confirmed")
            tab.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
            tab.eval("el('review').scrollIntoView({block:'start'});window.scrollBy(0,-document.querySelector('.bar').offsetHeight-8)")
            assert tab.eval("document.documentElement.scrollWidth===390 && [...el('preview-refs').querySelectorAll('button')]"
                            ".every(b=>b.getBoundingClientRect().height>=44)")
            tab.screenshot(screens, "390-confirmed")
            tab.call("Emulation.setDeviceMetricsOverride", width=1440, height=900, deviceScaleFactor=1, mobile=False)
            tab.eval("window.beforeReload=true")
            tab.call("Page.reload")
            until(lambda: tab.eval("!window.beforeReload && document.readyState==='complete'"))
            connected(tab)
            until(lambda: tab.eval(f"selected==='{plan}' && waiting.has('{plan}') && !!el('revoke')"))
            until(lambda: tab.eval("!!el('selected-request') && !el('preview-refs').hidden"))
            # Stop polling while the disposable tab is in the background. After
            # the old 35 s deadline it must still read from the same channel.
            until(lambda: tab.eval("!pending && (()=>{const original=send;window.idleSocket=socket;"
                                   "send=()=>false;window.endIdle=()=>{send=original;};return true;})()"))
            foreign.call("Page.bringToFront")
            until(lambda: tab.eval("document.hidden"))
            await anyio.sleep(36)
            tab.call("Page.bringToFront")
            assert tab.eval("!document.hidden && socket===idleSocket && socket.readyState===WebSocket.OPEN")
            tab.eval("endIdle()")
            reread_queue(tab)
            assert tab.eval(f"selected==='{plan}' && waiting.has('{plan}') && !!el('revoke')")
            assert transport.count("POST") == 0
            tab.screenshot(screens, "resumed")
            foreign.call("Page.bringToFront")
            assert not foreign.eval("el('plans').children.length || el('review').querySelector('img')")
            until(lambda: foreign.click("#waiting button", plan))
            until(lambda: foreign.eval("!pending && (()=>{const b=el('revoke');"
                                       "if(!b)return false;const wire=WebSocket.prototype.send;window.unsentRevokes=0;"
                                       "WebSocket.prototype.send=function(raw){if(JSON.parse(raw).type==='revoke')unsentRevokes++;wire.call(this,raw);};"
                                       "window.restoreUnsentWire=()=>WebSocket.prototype.send=wire;"
                                       "send({type:'view'});socket.close();b.click();return true;})()"))
            until(lambda: foreign.eval("!el('reconnect').hidden"))
            assert (await call(first, "list_jobs", plan_id=plan))["review"]["state"] == "CONFIRMED"
            unsent = foreign.eval("el('notice').textContent")
            foreign.screenshot(screens, "unsent-revoke")
            connected(foreign)
            assert foreign.eval("restoreUnsentWire();unsentRevokes===0")
            assert (await call(first, "list_jobs", plan_id=plan))["review"]["state"] == "CONFIRMED"
            until(lambda: foreign.click("#waiting button", plan))
            until(lambda: foreign.eval(f"!pending && (()=>{{const b=el('revoke');"
                                       f"if(!b)return false;const token=waiting.get('{plan}');"
                                       "const receive=socket.onmessage;const wire=socket.send;window.revokes=[];"
                                       "socket.send=(raw)=>{const msg=JSON.parse(raw);"
                                       "if(msg.type==='revoke')window.revokes.push(msg.action===token);wire.call(socket,raw);};"
                                       "socket.onmessage=e=>{if(JSON.parse(e.data).type!=='view')return receive(e);"
                                       "socket.onmessage=receive;receive({data:JSON.stringify({type:'error',state:'LOCAL_IO'})});"
                                       "window.injectedReadError=true;};"
                                       "send({type:'view'});b.click();return pending==='view' && !!priorityRevoke && window.revokes.length===1;})()"))
            until(lambda: foreign.eval("window.injectedReadError"))
            assert foreign.eval("window.revokes") == [True], "Priority revocation did not reach the wire once with its original token"
            until(lambda: foreign.eval("el('notice').textContent.includes('отозвано')"))
            until(lambda: foreign.eval("!el('private').hidden && !el('waiting').children.length"))
            foreign.screenshot(screens, "revoked")
            tab.call("Page.bringToFront")
            until(lambda: tab.eval("!el('waiting').children.length && !el('selected-request') && !el('review').querySelector('.instruction')"))
            assert (await call(first, "list_jobs", plan_id=plan))["review"]["state"] == "CONSENT_REVOKED"
            assert (await call(first, "submit", plan_id=plan))["state"] == "CONSENT_REVOKED"
            assert transport.count("POST") == 0
            assert plan in unsent and "не отправлен" in unsent and "Ответ потерян" not in unsent, unsent

            revoke_a = await prepare(first, "Отзыв за задержанным чтением.")
            revoke_b = await prepare(first, "Отзыв при занятой записи.")
            delayed = await prepare(first, "Задержанный снимок.")
            for pid in (revoke_a, revoke_b):
                until(lambda: tab.click("#plans button", pid))
                until(lambda: tab.click("#allow"))
                until(lambda: tab.eval(f"waiting.has('{pid}')"))
            until(lambda: tab.eval("!pending && (()=>{const receive=socket.onmessage;const wire=WebSocket.prototype.send;window.sentRevokes=0;"
                                   "WebSocket.prototype.send=function(raw){if(JSON.parse(raw).type==='revoke')sentRevokes++;wire.call(this,raw);};"
                                   "window.restoreRevokeWire=()=>WebSocket.prototype.send=wire;"
                                   "socket.onmessage=e=>{const kind=JSON.parse(e.data).type;"
                                   "if(kind==='review')window.releaseReview=()=>receive(e);"
                                   "else if(kind==='receipt' && sentRevokes===1){"
                                   "window.releaseReceipt=()=>receive(e);"
                                   "const msg=JSON.parse(e.data);receive({data:JSON.stringify({...msg,revoke_id:0})});"
                                   "}else if(kind==='receipt' && sentRevokes===2){window.lostRevoke=()=>receive(e);socket.close();}"
                                   "else receive(e);};"
                                   "return true;})()"))
            until(lambda: tab.click("#plans button", delayed))
            until(lambda: tab.eval("typeof releaseReview==='function' && pending==='review'"))
            assert tab.click("#waiting button", revoke_a, local=True)
            assert tab.click("#revoke", local=True)
            assert tab.eval(f"pending==='review' && priorityRevoke?.planId==='{revoke_a}' && sentRevokes===1")
            until(lambda: tab.eval("typeof releaseReceipt==='function' && pending==='review' && !!priorityRevoke"))
            assert (await call(first, "submit", plan_id=revoke_a))["state"] == "CONSENT_REVOKED"
            assert transport.count("POST") == 0
            assert tab.click("#waiting button", revoke_b, local=True)
            assert tab.eval("el('revoke').disabled && el('review').textContent.includes('Дождитесь') && sentRevokes===1")
            tab.eval("releaseReceipt()")
            assert tab.eval(f"pending==='review' && el('notice').textContent.includes('{revoke_a}') && !el('notice').textContent.includes('{revoke_b}')")
            assert tab.click("#revoke", local=True)
            until(lambda: tab.eval("!el('reconnect').hidden && sentRevokes===2"))
            assert tab.eval(f"el('notice').textContent.includes('Ответ потерян') && el('notice').textContent.includes('{revoke_b}')")
            connected(tab)
            assert tab.eval(f"(() => {{releaseReview();lostRevoke();restoreRevokeWire();return sentRevokes===2 && !snapshot && "
                            f"el('notice').textContent.includes('{revoke_b}');}})()")
            for pid in (revoke_a, revoke_b):
                assert (await call(first, "list_jobs", plan_id=pid))["review"]["state"] == "CONSENT_REVOKED"
                assert (await call(first, "submit", plan_id=pid))["state"] == "CONSENT_REVOKED"
            assert transport.count("POST") == 0
            until(lambda: tab.click("#plans button", delayed))
            until(lambda: tab.click("#deny"))
            until(lambda: tab.eval("!el('plans').children.length && !el('waiting').children.length"))

            # Real snapshots on both generation routes. One owner tab can remove a plan
            # while the other tab has keyboard focus on either the row or the modal viewer.
            generate = await prepare(first, "Синтетическая генерация без входов", "image.generate", KREA, (), seed=None)
            until(lambda: tab.click("#plans button", generate))
            until(lambda: tab.eval("el('allow') && !el('allow').disabled"))
            assert tab.eval("el('review-title').textContent") == "Создание изображения"
            assert tab.eval("[...el('review').querySelectorAll('dt')].some(e=>e.textContent==='Seed' && e.nextElementSibling.textContent==='авто')")
            assert tab.eval("el('stage-empty').textContent.includes('Без исходных') && el('viewer').hidden")
            tab.screenshot(screens, "generate")
            tab.eval("el('plans').querySelector('button').focus()")
            reread_queue(rival)  # Chrome may throttle the other tab's periodic reads.
            until(lambda: rival.click("#plans button", generate))
            until(lambda: rival.click("#deny"))
            until(lambda: tab.eval("!el('plans').children.length && document.activeElement===el('queue-title')"))
            assert tab.eval("el('queue-title').getClientRects().length > 0")

            (root / "inputs" / "clip.mp4").write_bytes(simulation._media("video")[1])
            swap = await prepare(first, "Проверка первого кадра MP4", "video.generate", "minimax-h3-character-swap",
                                 ("clip.mp4", "red.png"), extra={"duration": 30})
            until(lambda: tab.click("#plans button", swap))
            until(lambda: tab.eval("el('allow') && !el('allow').disabled"))
            assert tab.eval("el('caption-first').textContent === 'clip.mp4' && frames[0].naturalWidth === 16 && "
                            "!el('request-body').textContent.includes('base64') && el('review').querySelectorAll('.refs img').length===2")
            tab.screenshot(screens, "swap")
            until(lambda: tab.click("#deny"))
            until(lambda: tab.eval("!el('plans').children.length"))

            video = await prepare(first, "Синтетическое видео", "video.generate", I2V, (SQUARE_REF,), extra={"resolution": "720p_portrait"})
            until(lambda: tab.click("#plans button", video))
            until(lambda: tab.eval("el('allow') && !el('allow').disabled"))
            assert tab.eval("!el('generation-params').open && [...el('generation-params').querySelectorAll('dt')].some(x=>"
                            "x.textContent==='Разрешение' && x.nextElementSibling.textContent==='720p_portrait')")
            assert tab.eval("el('review-title').textContent") == "Создание видео"
            assert tab.eval("['Длительность','Разрешение','Звук'].every(label=>[...el('review').querySelectorAll('dt')].some(e=>e.textContent===label))")
            assert tab.eval(f"el('compare-modes').hidden && el('caption-first').textContent === {json.dumps(SQUARE_REF)}")
            tab.call("Emulation.setDeviceMetricsOverride", width=1440, height=900, deviceScaleFactor=1, mobile=False)
            until(lambda: tab.eval("frames[0].naturalWidth===627 && innerWidth===1440"))
            tab.pointer_click("fit-size")
            square = tab.eval("""(() => {
                const box=el('canvas').getBoundingClientRect(), img=frames[0].getBoundingClientRect(),
                      tools=document.querySelector('.view-tools').getBoundingClientRect();
                return {size:[img.width,img.height], bound:Math.min(box.width,box.height),
                    offset:Math.abs(img.x + img.width/2 - box.x - box.width/2), over:img.bottom > tools.top};
            })()""")
            assert not square["over"] and square["offset"] < .1 and all(abs(n-square["bound"]) < .1 for n in square["size"]), square
            tab.screenshot(screens, "square-627-fit")
            tab.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=False)
            until(lambda: tab.eval("""(() => {
                const cap=el('caption-first'), img=frames[0].getBoundingClientRect(), box=el('canvas').getBoundingClientRect();
                return cap.scrollWidth>cap.clientWidth && getComputedStyle(cap).textOverflow==='ellipsis' &&
                    Math.abs(img.y + img.height/2 - box.y - box.height/2)<.1 && Math.abs(img.height-box.height)<.1;
            })()"""))
            tab.eval("window.scrollTo(0,0)")
            tab.screenshot(screens, "390-long-filename")
            until(lambda: tab.click("#expand-stage"))
            assert tab.eval("el('stage-dialog').open && document.activeElement===el('expand-stage')")
            rival.eval("window.realDecode=HTMLImageElement.prototype.decode; HTMLImageElement.prototype.decode=()=>Promise.reject(new Error('synthetic decode failure')); true")
            reread_queue(rival)
            until(lambda: rival.click("#plans button", video))
            until(lambda: rival.eval("el('review').textContent.includes('Превью недоступно')"))
            assert rival.eval("el('allow').disabled && !el('deny').disabled")
            rival.screenshot(screens, "decode-error")
            tab.call("Page.bringToFront")
            until(lambda: rival.click("#deny"))
            rival.eval("HTMLImageElement.prototype.decode=realDecode")
            until(lambda: tab.eval("!el('stage-dialog').open && !el('plans').children.length && document.activeElement===el('review-title')"))
            assert tab.eval("el('review-title').getClientRects().length > 0 && !el('stage').querySelector('img[src]')")
            tab.screenshot(screens, "390-plan-removed")
            tab.call("Emulation.setDeviceMetricsOverride", width=1440, height=900, deviceScaleFactor=1, mobile=False)
            assert transport.count("POST") == 0

            completed_prompt = "Цветокоррекция: тот же кадр, ослабить синий канал. Полная инструкция сеанса."
            completed_params = {"steps": 35, "image_size": "landscape"}
            second_plan = await prepare(first, completed_prompt, refs=("blue.png",), label=source, extra=completed_params)
            duplicate = await prepare(first, completed_prompt, refs=("blue.png",), extra=completed_params)
            tab.call("Page.bringToFront")
            until(lambda: tab.eval("document.visibilityState === 'visible'"))
            until(lambda: tab.click("#plans button", second_plan[:8]))
            # A fresh consent must not go out if its preceding read failed.
            until(lambda: tab.eval("!pending && (()=>{const b=el('allow');"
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
            until(lambda: tab.eval("(() => {const b=el('allow');"
                                   "if(!b || b.disabled || pending)return false;"
                                   "const next=socket.onmessage; socket.onmessage=e=>{"
                                   "if(JSON.parse(e.data).type==='receipt')socket.close();else next(e);};"
                                   "send({type:'view'});b.click();return true;})()"))
            until(lambda: tab.eval("document.querySelector('#private').hidden && !document.querySelector('#reconnect').hidden"))
            assert tab.eval(f"el('notice').textContent.includes('Ответ потерян') && el('notice').textContent.includes('{second_plan}')")
            tab.screenshot(screens, "disconnected")
            assert transport.count("POST") == 0
            assert (await call(first, "list_jobs", plan_id=second_plan))["review"]["state"] == "CONFIRMED"
            rival.call("Page.bringToFront")
            until(lambda: rival.eval(f"!pending && items.has('{duplicate}')"))
            rival.pointer_click("duplicate plan", selector=f'#plans [data-plan="{duplicate}"]')
            until(lambda: rival.eval("el('deny') && !el('deny').disabled"))
            job = await call(first, "submit", plan_id=second_plan)
            assert job["state"] == "ACCEPTED" and transport.count("POST") == 1
            until(lambda: rival.eval(f"!items.has('{duplicate}') && !el('allow') && !el('deny')"))
            assert not rival.eval(f"document.querySelector('#plans [data-plan=\"{duplicate}\"]')")
            tab.call("Page.bringToFront")
            connected(tab)
            assert tab.eval(f"[...el('jobs').children].some(x=>x.dataset.plan==='{second_plan}'"
                            f"&&x.dataset.job==='{job['job_id']}')"), "Plan-to-job link missing after reconnect"
            tab.eval("window.beforeReload=true")
            tab.call("Page.reload")
            until(lambda: tab.eval("!window.beforeReload && document.readyState==='complete'"))
            connected(tab)
            assert tab.eval(f"selected==='{second_plan}' && el('notice').textContent.includes('Ответ потерян')"
                            f"&& el('notice').textContent.includes('{second_plan}')")
            assert transport.count("POST") == 1
            review = (await call(first, "list_jobs", plan_id=second_plan))["review"]
            assert (review["state"], review["job_id"]) == ("ACCEPTED", job["job_id"])
            remote = await call(second, "list_jobs", plan_id=second_plan)
            assert remote["review"] == review == remote["jobs"][0]
            assert not remote["waiting"] and remote["budget"]["reserved"] == 10
            until(lambda: tab.click("#jobs button", second_plan, local=True))
            until(lambda: tab.eval("el('caption-first').textContent==='blue.png'"))
            assert tab.eval("el('profile-slots').innerText.trim()==='1 / 4' && "
                            "el('profile-slots').getAttribute('aria-label')==='Занято 1 из 4 мест'")
            assert tab.eval("el('result-views').hidden && el('compare-modes').hidden")
            assert tab.eval(f"el('review').querySelector('.instruction p').textContent==={json.dumps(completed_prompt)}")
            assert not tab.eval("el('generation-params').open")
            assert tab.click("#generation-heading", local=True)
            assert tab.click("#selected-request summary", local=True)
            for expected in ("IN_QUEUE", "IN_PROGRESS", "COMPLETED"):
                assert (await call(first, "status", job_id=job["job_id"]))["state"] == expected
                reread_queue(tab)
                assert tab.eval(f"items.get(selected).state==='{expected}' && el('selected-request').open && el('generation-params').open && "
                                f"el('review').querySelector('.instruction p').textContent==={json.dumps(completed_prompt)}")
                assert tab.eval("el('result-views').hidden && !frames[1].hasAttribute('src')")
                if expected == "IN_PROGRESS":
                    tab.eval("el('selected-request').querySelector('pre').scrollIntoView({block:'nearest'})")
                    tab.screenshot(screens, "in-progress")
                if expected != "COMPLETED":
                    await anyio.sleep(2.05)
            assert tab.click("#selected-request summary", local=True)
            until(lambda: tab.eval("el('recent').children.length===1 && !el('jobs').children.length"))
            assert tab.eval("el('result-views').hidden && el('compare-modes').hidden")
            assert (await call(first, "fetch", job_id=job["job_id"]))["state"] == "FETCHED"
            await call(first, "submit", plan_id=second_plan)
            assert (transport.count("POST"), transport.billings()) == (1, 1)
            until(lambda: tab.eval("el('recent').children.length===1 && !el('jobs').children.length"))
            assert tab.eval("el('recent').querySelectorAll('[aria-label=Выполнено]').length===1 && !el('recent').textContent.includes('Выполнено')")
            until(lambda: tab.eval("!el('result-views').hidden && el('compare-modes').hidden && !el('compare-button').hidden"))
            assert tab.eval("el('review').textContent.includes('Выполнено') && el('caption-first').textContent==='blue.png'")
            tab.pointer_click("result-button")
            assert tab.eval("el('caption-first').textContent!=='blue.png' && el('compare-modes').hidden")
            tab.pointer_click("compare-button")
            assert tab.eval("!el('compare-modes').hidden && !el('split').hidden")
            tab.eval("el('split').focus()")
            tab.key("ArrowRight")
            assert tab.eval("Number(el('split').value)>50 && el('split').matches(':focus-visible')")
            assert tab.eval("[...el('canvas').querySelectorAll('.photo')].every(p=>getComputedStyle(p).clipPath.startsWith('inset('))")
            samples = tab.eval("(()=>{const r=el('canvas').querySelector('img').getBoundingClientRect();"
                               "return [[.25,.5],[.7,.5],[.96,.03]].map(([x,y])=>[Math.round(r.x+r.width*x),Math.round(r.y+r.height*y)]);})()")
            with Image.open(BytesIO(base64.b64decode(tab.call('Page.captureScreenshot')['data']))) as frame:
                pixels = [frame.getpixel(tuple(point))[:3] for point in samples]
            assert pixels == [(0, 0, 255), (0, 0, 160), (255, 255, 160)], pixels
            tab.screenshot(screens, "wipe")
            tab.pointer_click("actual-size")
            assert tab.eval("el('scale-value').textContent==='100%'")
            reread_queue(tab)
            assert tab.eval("el('scale-value').textContent==='100%' && !el('split').hidden")
            tab.pointer_click("fit-size")
            assert tab.eval("el('scale-value').textContent!=='100%'")
            tab.pointer_click("pair-button")
            assert tab.eval("el('pair-button').getAttribute('aria-pressed')==='true'")
            tab.pointer_click("actual-size")
            assert tab.eval("el('scale-value').textContent==='100%'")
            tab.pointer_click("zoom-in")
            assert tab.eval("parseInt(el('scale-value').textContent)>100")
            tab.screenshot(screens, "pair")
            tab.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=False)
            tab.pointer_click("wipe-button")
            tab.pointer_click("actual-size")
            tab.pointer_click("fit-size")
            assert tab.eval("el('wipe-button').getAttribute('aria-pressed')==='true' && el('scale-value').textContent!=='100%'")
            tab.screenshot(screens, "390-wipe")
            tab.pointer_click("pair-button")
            tab.screenshot(screens, "390-pair")
            tab.call("Emulation.setDeviceMetricsOverride", width=1440, height=900, deviceScaleFactor=1, mobile=False)
            tab.pointer_click("fit-size")
            pair_fit = tab.eval("""(() => {
                const box=frames[1].parentElement, r=box.getBoundingClientRect(), img=frames[1].getBoundingClientRect();
                const divider=parseFloat(getComputedStyle(box).borderLeftWidth);
                return {divider, left:img.left-r.left-divider, right:r.right-img.right};
            })()""")
            tab.screenshot(screens, "pair-fit")
            until(lambda: tab.eval(f"el('review').querySelector('.instruction p')?.textContent==={json.dumps(completed_prompt)}"))
            assert tab.eval(f"(()=>{{const tech=el('review').querySelector('.technical'); tech.open=true;"
                            f"const d=[...tech.querySelectorAll('dd')].find(x=>x.previousElementSibling.textContent==='Задание'), r=document.createRange();"
                            f"r.selectNodeContents(d);return d.textContent==='{job['job_id']}' && r.getClientRects().length===1;}})()")
            tab.eval("el('review').querySelector('.technical').open=false")
            assert tab.eval("Object.fromEntries([...el('generation-params').querySelectorAll('dt')]"
                            ".filter(x=>['Шаги','Разрешение'].includes(x.textContent))"
                            ".map(x=>[x.textContent,x.nextElementSibling.textContent]))") == {"Шаги": "35", "Разрешение": "landscape"}
            assert tab.click("#selected-request summary", local=True)
            raw = tab.eval("el('selected-request').open && el('selected-request').querySelector('pre').textContent")
            assert json.loads(raw) == {"prompt": completed_prompt, "seed": 0, **completed_params}, raw
            tab.eval("el('selected-request').scrollIntoView({block:'nearest'})")
            tab.screenshot(screens, "completed-request")
            assert tab.click("#selected-request summary", local=True)
            until(lambda: tab.click("#job-controls"))
            until(lambda: tab.eval("el('job-dialog').open && !!el('job-open') && !!el('job-charge')"))
            assert tab.eval("!el('job-cancel') && !el('job-recover')")
            tab.screenshot(screens, "job-controls")
            tab.pointer_click("job-charge")
            assert tab.eval("document.activeElement.id==='job-value'")
            tab.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=False)
            tab.call("Input.insertText", text="0,10")
            tab.screenshot(screens, "job-receipt-narrow")
            tab.pointer_click("job-confirm")
            until(lambda: tab.eval("el('job-feedback').textContent.includes('сохранена')"))
            tab.call("Emulation.setDeviceMetricsOverride", width=1440, height=900, deviceScaleFactor=1, mobile=False)
            tab.key("Escape")
            until(lambda: tab.eval("!el('job-dialog').open"))
            tab.pointer_click("wipe-button")
            assert tab.eval("!el('split').hidden && el('caption-first').title && el('caption-second').title")
            no_inputs = await prepare(first, "Проверка пустой сцены после шторки", "image.generate", KREA, (), seed=None)
            until(lambda: tab.click("#plans button", no_inputs))
            until(lambda: tab.eval("el('viewer').hidden && !el('stage-empty').hidden && !!el('deny')"))
            empty_captions = tab.eval("['caption-first','caption-second'].map(id=>[el(id).textContent,el(id).title])")
            tab.screenshot(screens, "no-input-after-wipe")
            assert (pair_fit["divider"] == 1 and abs(pair_fit["left"]) < .05 and abs(pair_fit["right"]) < .05
                    and empty_captions == [["", ""], ["", ""]]), (pair_fit, empty_captions)
            assert tab.click("#deny")
            until(lambda: tab.click("#recent button", second_plan, local=True))
            until(lambda: tab.eval("!!resultFrame && !el('result-views').hidden"))
            foreign.call("Page.bringToFront")
            reread_queue(foreign)
            until(lambda: foreign.click("#recent button", second_plan, local=True))
            until(lambda: foreign.eval("selectedDetails===null && !pending"))
            assert foreign.eval("!el('selected-request') && !el('review').querySelector('.instruction, a.task-source') && "
                                "el('preview-refs').hidden && el('review').textContent.includes('Снимок запроса недоступен') && "
                                "el('review-title').textContent==='Задание XField' && !el('review').querySelector('.task-source') && "
                                "el('review').textContent.split('test-qwen-edit').length===2 && !!el('estimate')")
            foreign.screenshot(screens, "unavailable-snapshot")
            tab.call("Page.bringToFront")
            tree = tab.call("Accessibility.getFullAXTree")["nodes"]
            assert len([n for n in tree if n.get("role", {}).get("value") == "image"
                        and n.get("name", {}).get("value") == "Выполнено" and not n["ignored"]]) == 1
            tab.screenshot(screens, "recent")
            served_result = tab.eval("resultFrame")
            output, = (root / "outputs").rglob("*.png")
            output.unlink()
            until(lambda: tab.eval("el('result-views').hidden && el('compare-modes').hidden && !frames[1].hasAttribute('src')"))
            until(lambda: tab.click("#recent button", second_plan, local=True))
            until(lambda: tab.eval("!el('preview-status').hidden && el('caption-first').textContent==='blue.png'"))
            assert tab.eval("el('result-views').hidden && !frames[1].hasAttribute('src')")
            # A is the real reply after unlink. Replay the previously verified B with
            # a held decode, then apply the same A frames with a different explanation.
            race = tab.eval(f"""(async()=>{{
                const result = {json.dumps(served_result)};
                const a = {{plan_id:selected, operation:'image.edit', details:selectedDetails, references, result:null, comparable:false,
                    reason:'Файл больше не доступен.'}};
                const decode = HTMLImageElement.prototype.decode;
                let release;
                HTMLImageElement.prototype.decode = function() {{
                    // The browser already decoded both images above; control only completion order.
                    if (this.src !== result.preview) return Promise.resolve();
                    return new Promise(resolve => release = resolve);
                }};
                try {{
                    const b = showPreview({{...a,result,comparable:true,reason:''}}, selectionVersion);
                    if (!release) throw Error('Result decode was not held');
                    await showPreview(a, selectionVersion);
                    const reason = el('preview-status').textContent;
                    release();
                    await b;
                    return {{reason, finalReason:el('preview-status').textContent, result:!!resultFrame,
                        hidden:el('result-views').hidden && el('compare-modes').hidden && !frames[1].hasAttribute('src')}};
                }} finally {{ HTMLImageElement.prototype.decode = decode; }}
            }})()""", await_promise=True)
            assert race == dict(reason="Файл больше не доступен.", finalReason="Файл больше не доступен.",
                                result=False, hidden=True), race

            unknown = await prepare(first, "Неизвестный исход")
            until(lambda: tab.click("#plans button", unknown))
            until(lambda: tab.click("#review button", "Разрешить"))
            until(lambda: tab.eval("el('waiting').querySelector('button') !== null"))
            lost = await call(first, "submit", plan_id=unknown)
            assert lost["state"] == "UNKNOWN_SUBMISSION" and "request_id" not in lost
            same = (await call(second, "list_jobs", plan_id=unknown))["review"]
            assert (same["state"], same["job_id"], same["plan_id"]) == ("UNKNOWN_SUBMISSION", lost["job_id"], unknown)
            assert same == (await call(first, "submit", plan_id=unknown))
            until(lambda: tab.eval(f"el('jobs').children.length===1 && [...el('jobs').children].some(x=>"
                                   f"x.dataset.plan==='{unknown}'&&x.dataset.job==='{lost['job_id']}')"))
            # Selecting a job is local even if the queue update just started a preview read.
            tab.eval(f"document.querySelector('.id-search').open=true;el('lookup-id').value='{unknown[:8]}';el('lookup-id').focus()")
            tab.key("Enter")
            assert tab.eval("el('id-search-status').textContent.includes('нет точного')")
            tab.eval(f"el('lookup-id').value='{lost['job_id']}'")
            tab.key("Enter")
            assert tab.eval(f"selected==='{unknown}' && el('review').textContent.includes('{lost['job_id']}')")
            assert tab.eval("el('review').textContent.includes('не отправляйте снова')")
            until(lambda: tab.eval("el('review').querySelector('.instruction p')?.textContent==='Неизвестный исход' && "
                                   "!!el('selected-request') && !el('preview-refs').hidden"))
            assert tab.eval("!el('generation-params').open"), "A different task inherited the previous task's expansion"
            tab.screenshot(screens, "reconciled")
            first_input = root / "inputs" / "blue.png"
            original_input = first_input.read_bytes()
            first_input.unlink()
            try:
                reread_queue(tab)
                until(lambda: tab.eval("el('preview-status').textContent.includes('Часть исходников отсутствует') && "
                                       "el('caption-first').textContent==='red.png'"))
                assert tab.eval("[...el('preview-refs').querySelectorAll('button')].map(b=>b.getAttribute('aria-label'))") == [
                    "Показать вход 2: red.png"]
                assert tab.eval("!frames[1].hasAttribute('src') && !resultFrame && el('preview-status').checkVisibility()")
                tab.screenshot(screens, "missing-first-input")
            finally:
                first_input.write_bytes(original_input)
            assert transport.count("POST") == 2

            stale = await prepare(first, "Проверка общей ревизии лимитов.")
            until(lambda: tab.click("#plans button", stale))
            until(lambda: tab.click("#review button", "Разрешить"))
            until(lambda: tab.eval("el('waiting').querySelector('button') !== null"))
            assert (await call(first, "list_jobs", plan_id=stale))["review"]["state"] == "CONFIRMED"

            queued_plan = await prepare(first, "Черновик с ожидающим решением при смене лимита.")
            delayed_plan = await prepare(first, "Черновик с запоздавшим decode при смене лимита.")
            until(lambda: tab.click("#plans button", queued_plan))
            until(lambda: tab.eval("el('allow') && !el('allow').disabled"))
            until(lambda: tab.eval("!pending && (()=>{window.actualSend=send;"
                                   "send=(m,...args)=>m.type==='view'?false:actualSend(m,...args);return true;})()"))
            rival.eval("window.realDecode=HTMLImageElement.prototype.decode;"
                       "window.finishDecode=[];HTMLImageElement.prototype.decode=function(){"
                       "const result=realDecode.call(this);return new Promise(resolve=>finishDecode.push(()=>resolve(result)));};true")
            until(lambda: rival.click("#plans button", delayed_plan))
            until(lambda: rival.eval("finishDecode.length===2 && el('allow').disabled"))

            assert foreign.click("#settings-open", local=True)
            assert foreign.eval("el('settings').open && policy.edit > 900 && el('save').disabled")
            foreign.call("Page.bringToFront")
            foreign.eval("inputs.paused.checked = !inputs.paused.checked")
            foreign.key("Escape")
            until(lambda: foreign.eval("!el('settings').open"))
            assert foreign.click("#settings-open", local=True)
            assert foreign.eval("!inputs.paused.checked"), "Cancelled settings draft leaked into reopened dialog"
            previous_daily = foreign.eval("policy.daily")
            foreign.call("Emulation.setDeviceMetricsOverride", width=1440, height=900, deviceScaleFactor=1, mobile=False)
            assert foreign.eval("document.activeElement===el('settings-close')")
            foreign.key("Tab")
            assert foreign.eval("document.activeElement===el('budget').querySelector('summary')")
            foreign.key("Enter")
            assert foreign.eval("el('budget').querySelector('details').open && el('budget-breakdown').textContent.includes('Резерв')")
            foreign.key("Enter")
            foreign.key("Tab")
            assert foreign.eval("document.activeElement===inputs.paused && !inputs.enabled.checkVisibility()")
            foreign.eval("inputs.daily.value='';inputs.daily.dispatchEvent(new Event('input'))")
            assert foreign.eval("el('save').disabled && inputs.daily.getAttribute('aria-invalid')==='true'")
            foreign.eval("inputs.daily.value='9999999999,99';inputs.daily.dispatchEvent(new Event('input'))")
            assert foreign.eval("sliders.daily.value==='999999999999' && draftChanges.daily===999999999999")
            foreign.eval("inputs.daily.value='0';inputs.daily.dispatchEvent(new Event('input'))")
            assert foreign.eval("sliders.daily.value==='0' && draftChanges.daily===0 && !draftChanges.enabled && !el('save').disabled")
            foreign.eval("inputs.daily.value='9.26';inputs.daily.dispatchEvent(new Event('input'));sliders.daily.focus()")
            foreign.key("ArrowRight")
            assert foreign.eval("inputs.daily.value==='9,27' && draftChanges.daily===927")
            reread_queue(foreign)
            assert foreign.eval("inputs.daily.value==='9,27' && policy.daily!==927")
            until(lambda: foreign.eval("!pending && (socket.close(), true)"))
            until(lambda: foreign.eval("!authorized && el('settings').open && el('save').disabled && inputs.daily.value==='9,27'"))
            connected(foreign)
            until(lambda: foreign.eval("!el('save').disabled && inputs.daily.value==='9,27'"))
            foreign.eval("document.querySelector('.settings-body').scrollTop=0")
            assert foreign.eval("el('save').getBoundingClientRect().bottom < innerHeight")
            assert foreign.eval("[inputs.daily,sliders.daily,inputs.slots,inputs.paused].every(e=>{"
                                "const r=e.getBoundingClientRect();return e.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2));})")
            foreign.screenshot(screens, "limits")
            foreign.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
            foreign.call("Emulation.setTouchEmulationEnabled", enabled=True)
            foreign.call("Emulation.setEmulatedMedia", features=[dict(name="prefers-reduced-motion", value="reduce")])
            assert foreign.eval("inputs.paused.getBoundingClientRect().height>=44 && "
                                "getComputedStyle(el('save')).transitionDuration==='0s' && "
                                "el('save').getBoundingClientRect().bottom < innerHeight")
            assert foreign.eval("(()=>{const [a,b]=el('budget-totals').querySelectorAll('strong');return "
                                "a.getBoundingClientRect().top===b.getBoundingClientRect().top && "
                                "['.settings-body','#settings','#inspector','#queue-slot'].every(s=>"
                                "getComputedStyle(document.querySelector(s)).scrollPaddingBlock==='12px');})()")
            assert foreign.eval("[...Object.keys(sliders).flatMap(n=>[inputs[n],sliders[n]])].every(e=>{"
                                "const r=e.getBoundingClientRect();return e.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2));})")
            touch = foreign.eval("(()=>{const r=inputs.paused.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2};})()")
            for expected in (True, False):
                foreign.call("Input.dispatchTouchEvent", type="touchStart", touchPoints=[touch])
                foreign.call("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
                until(lambda: foreign.eval(f"inputs.paused.checked==={json.dumps(expected)}"))
            assert foreign.eval("draftChanges.daily===927 && !draftChanges.paused")
            foreign.screenshot(screens, "390-limits")
            foreign.call("Emulation.setDeviceMetricsOverride", width=720, height=450, deviceScaleFactor=2, mobile=False)
            assert foreign.eval("(()=>{const b=el('save'),r=b.getBoundingClientRect();"
                                "return r.bottom < innerHeight && b===document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);})()")
            foreign.screenshot(screens, "200-limits")
            foreign.call("Emulation.setDeviceMetricsOverride", width=1440, height=900, deviceScaleFactor=1, mobile=False)
            foreign.call("Emulation.setTouchEmulationEnabled", enabled=False)
            tab.call("Page.bringToFront")
            until(lambda: foreign.click("#save"))
            until(lambda: foreign.eval("el('notice').textContent.includes('Лимиты сохранены')"))
            assert tab.eval("(() => {const b=el('allow');const wire=socket.send;window.staleDecides=0;"
                            "socket.send=(raw)=>{if(JSON.parse(raw).type==='decide')staleDecides++;wire.call(socket,raw);};"
                            "send=actualSend;send({type:'view'});b.click();return queued?.[0].type==='decide';})()")
            until(lambda: tab.eval("policy?.daily===927 && !pending && !queued"))
            assert tab.eval("staleDecides===0 && !el('allow') && !el('deny') && el('review').textContent.includes('больше не в очереди')")
            reread_queue(rival)
            assert rival.eval(f"policy?.daily===927 && !items.has('{delayed_plan}') && !el('allow') && !el('deny') && "
                              "el('review').textContent.includes('больше не в очереди')")
            rival.eval("finishDecode.forEach(f=>f());HTMLImageElement.prototype.decode=realDecode")
            assert (await call(first, "list_jobs", plan_id=stale, wait_ms=1500))["review"]["state"] == "POLICY_CHANGED"
            assert tab.eval("staleDecides===0 && !el('allow') && !el('deny')")
            assert rival.eval("!el('allow') && !el('deny') && el('review').textContent.includes('больше не в очереди')")
            assert not tab.eval(f"items.has('{queued_plan}')")
            assert not rival.eval(f"items.has('{delayed_plan}')")
            tab.screenshot(screens, "policy-changed")
            assert (await call(first, "list_jobs", plan_id=stale, wait_ms=1000))["review"]["state"] == "POLICY_CHANGED"
            assert (await call(first, "submit", plan_id=stale))["state"] == "POLICY_CHANGED"
            assert transport.count("POST") == 2

            assert foreign.click("#settings-open", local=True)
            foreign.eval(f"inputs.daily.value=money({previous_daily});inputs.daily.dispatchEvent(new Event('input'))")
            until(lambda: foreign.click("#save"))
            until(lambda: tab.eval(f"policy?.daily==={previous_daily}"))
            assert tab.eval("!el('allow') && staleDecides===0") and rival.eval("!el('allow') && !el('deny')")
            assert tab.click("#recent button", local=True)
            reread_queue(tab)
            assert not tab.eval(f"document.querySelector('#plans [data-plan=\"{queued_plan}\"]')")
            assert not tab.eval(f"document.querySelector('#plans [data-plan=\"{delayed_plan}\"]')")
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

            budget = (await call(first, "list_jobs"))["budget"]
            daily = budget["daily"] - budget["available"] + 10
            assert foreign.click("#settings-open", local=True)
            foreign.eval(f"inputs.daily.value=money({daily});inputs.daily.dispatchEvent(new Event('input'))")
            until(lambda: foreign.click("#save"))
            until(lambda: tab.eval(f"policy?.daily==={daily}"))
            expense = await prepare(second, "Резерв для проверки живого остатка.")
            budget_plan = await prepare(first, "Снимок, открытый до чужого резерва.")
            until(lambda: tab.click("#plans button", budget_plan))
            until(lambda: tab.eval("el('allow') && !el('allow').disabled"))
            until(lambda: rival.click("#plans button", budget_plan))
            until(lambda: rival.eval("el('allow') && !el('allow').disabled"))
            assert tab.eval("el('decision').textContent.includes('0,10') && el('allow').textContent.includes('0,10') && "
                            "el('review').querySelector('.tariff').textContent.includes('Ставка 0,')")
            until(lambda: foreign.click("#plans button", expense))
            until(lambda: foreign.click("#allow"))
            until(lambda: foreign.eval(f"waiting.has('{expense}')"))
            reserved = await call(second, "submit", plan_id=expense)
            assert reserved["state"] == "ACCEPTED"
            assert (await call(first, "list_jobs"))["budget"]["available"] == 0
            until(lambda: tab.eval("el('allow').disabled && el('decision').textContent.includes('0,00')"))
            until(lambda: rival.eval("el('allow').disabled && el('decision').textContent.includes('0,00')"))
            assert tab.eval("!el('deny').disabled && el('approval-status').textContent.includes('Недостаточно')")
            assert_plan_badge(tab, budget_plan, "Недостаточно лимита")
            tab.screenshot(screens, "budget-changed")
            assert tab.click("#recent button", local=True)
            reread_queue(tab)
            assert_plan_badge(tab, budget_plan, "Недостаточно лимита")
            until(lambda: tab.click("#plans button", budget_plan))
            until(lambda: tab.eval("el('allow')?.disabled && !el('deny')?.disabled && "
                                   "el('review').querySelector('.badge').textContent==='Недостаточно лимита'"))
            assert_plan_badge(tab, budget_plan, "Недостаточно лимита")

            declined = await prepare(first, "Отказ при исчерпанном остатке.")
            with closing(ChromeTab(port, open_from_tray(control))) as zero_tab:
                connected(zero_tab)
                until(lambda: zero_tab.click("#plans button", declined))
                until(lambda: zero_tab.eval("el('allow')?.disabled && el('approval-status').textContent.includes('Недостаточно')"))
                until(lambda: zero_tab.click("#deny"))
                until(lambda: zero_tab.eval(f"el('notice').textContent.includes('План {declined}: План отклонён.')"))

            assert (await call(second, "cancel", job_id=reserved["job_id"]))["state"] == "CANCEL_REQUESTED"
            await anyio.sleep(2.05)
            assert (await call(second, "status", job_id=reserved["job_id"]))["state"] == "CANCELLED"
            until(lambda: tab.eval("el('approval-status').textContent.includes('Выберите план снова')"))
            until(lambda: rival.eval("el('approval-status').textContent.includes('Выберите план снова')"))
            assert rival.eval("el('allow').disabled && !el('deny').disabled")
            assert tab.eval("el('allow').disabled && !el('deny').disabled")
            assert_plan_badge(tab, budget_plan, "Проверьте снова")
            tab.call("Page.bringToFront")  # A real F5 and reselect occur in the visible tab.
            tab.eval("window.beforeReload=true")
            tab.call("Page.reload")
            until(lambda: tab.eval("!window.beforeReload && document.readyState==='complete'"))
            connected(tab)
            reread_queue(tab)
            assert tab.eval("!el('allow') || el('allow').disabled")
            assert_plan_badge(tab, budget_plan, "Проверьте снова")
            tab.screenshot(screens, "budget-restored")
            until(lambda: tab.click("#plans button", budget_plan))
            until(lambda: tab.eval("el('allow') && !el('allow').disabled"))
            assert_plan_badge(tab, budget_plan, "К подтверждению")
            # Policy.validate forbids a zero daily cap when enabled. Match the
            # existing spend instead, to get zero remaining with enabled=True.
            budget = (await call(first, "list_jobs"))["budget"]
            spent = budget["daily"] - budget["available"]
            assert spent > 0
            for cap, enabled, paused, reason, badge, message in (
                (0, False, True, "PAYMENT_DISABLED", "Отправки выключены", "Новые платные отправки выключены."),
                (spent, False, False, "PAYMENT_DISABLED", "Отправки выключены", "Новые платные отправки выключены."),
                (spent, True, True, "PAUSED", "Пауза", "Включена пауза новых отправок."),
                (spent, True, False, "BUDGET_LIMIT", "Недостаточно лимита", "Недостаточно локального остатка."),
            ):
                assert foreign.click("#settings-open", local=True)
                foreign.eval(f"inputs.daily.value=money({cap});"
                             f"inputs.paused.checked={json.dumps(paused)}; inputs.daily.dispatchEvent(new Event('input'))")
                if enabled and foreign.eval("inputs.enabled.checkVisibility()"):
                    assert foreign.click("#setting-enabled", local=True)
                until(lambda: foreign.click("#save"))
                until(lambda: foreign.eval("!el('settings').open"))
                until(lambda: tab.eval(f"policy?.daily==={cap} && policy.enabled==={json.dumps(enabled)} && "
                                       f"policy.paused==={json.dumps(paused)} && available==={cap - spent}"))
                blocked_plan = await prepare(first, f"Причина запрета {enabled}/{paused}.")
                until(lambda: tab.click("#plans button", blocked_plan))
                until(lambda: tab.eval(f"snapshot?.plan_id==='{blocked_plan}'"))
                assert tab.eval("[snapshot.blocked, el('allow').disabled, el('review').querySelector('.badge').textContent]") == [reason, True, badge]
                assert message in tab.eval("el('approval-status').textContent")
            assert transport.count("POST") == 3

            # Lose the acknowledgement after another tab has begun editing the same revision.
            assert tab.click("#settings-open", local=True) and foreign.click("#settings-open", local=True)
            tab.eval("inputs.daily.value='6,34';inputs.daily.dispatchEvent(new Event('input'))")
            foreign.eval("inputs.daily.value='8,19';inputs.daily.dispatchEvent(new Event('input'))")
            foreign.eval("{const normal=socket.onmessage;socket.onmessage=e=>{"
                         "if(JSON.parse(e.data).state==='POLICY_SAVED')socket.close();else normal(e);};}")
            until(lambda: foreign.click("#save"))
            until(lambda: foreign.eval("settingsUncertain===true && el('settings').open && el('save').disabled"))
            connected(foreign)
            until(lambda: foreign.eval("policy?.daily===819 && el('save').disabled && inputs.daily.value==='8,19'"))
            reread_queue(tab)
            assert tab.eval("policy.daily===819 && inputs.daily.value==='6,34' && el('save').disabled && "
                            "el('settings-status').textContent.includes('в другом окне')")
            assert tab.click("#settings-close", local=True) and foreign.click("#settings-close", local=True)
            assert foreign.click("#settings-open", local=True)
            assert foreign.eval("inputs.daily.value==='8,19' && el('save').disabled")
            assert foreign.click("#settings-close", local=True)
            assert transport.count("POST") == 3

            for name in ("Освещение кабины", "Общий план", "Ночной свет"):
                await prepare(first, name + ". Черновик для плотной очереди.", refs=("blue.png",), label=source)
            tab.call("Page.bringToFront")
            reread_queue(tab)
            tab.screenshot(screens, "queue-dense")
            rows = tab.eval("({plans:el('plans').children.length, height:innerHeight, "
                            "bottoms:[...document.querySelectorAll('.queue-entry')].map(e=>e.getBoundingClientRect().bottom)})")
            assert rows["plans"] == 3 and len(rows["bottoms"]) == 6 and max(rows["bottoms"]) <= rows["height"], rows
            other.with_suffix(".stop").touch()
            until(lambda: foreign.eval("el('private').hidden && el('connection').textContent.startsWith('Сеанс завершён')"))
            assert foreign.eval("el('reconnect').hidden && !sessionStorage.getItem('xfield.manual.tab')")
            foreign.screenshot(screens, "ended")
            tab.call("Page.bringToFront")
            reread_queue(tab)
            assert tab.eval("authorized && !el('private').hidden")
    with ExitStack() as tabs:
        async with session(root, "restart") as (restarted, launch, _):
            eof_tab = tabs.enter_context(closing(ChromeTab(port, open_from_tray(launch))))
            connected(eof_tab)
            assert (await call(restarted, "list_jobs", plan_id=plan))["review"]["state"] == "NOT_PENDING"
            assert (await call(restarted, "list_jobs", plan_id=second_plan))["review"]["job_id"] == job["job_id"]
            assert (await call(restarted, "list_jobs", plan_id=unknown))["review"]["job_id"] == lost["job_id"]
            assert transport.count("POST") == 3
        until(lambda: eof_tab.eval("el('private').hidden && el('connection').textContent.startsWith('Сеанс завершён')"))
        assert eof_tab.eval("el('reconnect').hidden && !sessionStorage.getItem('xfield.manual.tab')")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chrome", type=Path)
    parser.add_argument("--screens", type=Path)
    parser.add_argument("--panel-contract-only", action="store_true", help="Run only the browser test with synthetic live frames")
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
        blue = Image.new("RGB", (160, 112), "white")
        ImageDraw.Draw(blue).rectangle((8, 8, 151, 103), fill="blue")
        blue.save(project / "inputs" / "blue.png")
        red = Image.new("RGBA", (132, 96), (0, 0, 0, 0))
        ImageDraw.Draw(red).rectangle((8, 8, 98, 87), fill="red")
        red.save(project / "inputs" / "red.png")
        square = Image.new("RGB", (627, 627), "#e9e5dd")
        draw = ImageDraw.Draw(square)
        draw.rectangle((1, 1, 625, 625), outline="#df5b43", width=14)
        draw.ellipse((155, 64, 472, 492), fill="#4c5563")
        draw.rectangle((291, 482, 336, 610), fill="#4c5563")
        square.save(project / "inputs" / SQUARE_REF)
        flags = ["--headless=new", "--no-first-run", "--disable-background-networking", "--disable-sync",
                 "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
                 "--disable-backgrounding-occluded-windows",
                 "--disable-component-update", "--disable-domain-reliability", "--no-default-browser-check",
                 "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                 "--remote-debugging-port=0", f"--user-data-dir={profile}", "--window-size=1100,900", "about:blank"]
        with subprocess.Popen([args.chrome, *flags], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as chrome:
            port = None
            try:
                marker = profile / "DevToolsActivePort"
                port = int(until(lambda: marker.read_text().splitlines() if marker.exists() else None)[0])
                live_panel_contract(port, args.screens)
                if args.panel_contract_only:
                    print("Manual panel contract: Chrome and synthetic live frames")
                    return
                with closing(ChromeTab(port, "about:blank")) as tab:
                    adapter = Path(__file__).resolve().parents[1] / "examples" / "amp-source-thread.ts"
                    module = "data:text/javascript;base64," + base64.b64encode(adapter.read_bytes()).decode("ascii")
                    assert tab.eval(f"(async()=>{{ const {{default:install}}=await import({json.dumps(module)});"
                                    "const id='T-12345678-1234-1234-1234-123456789abc';"
                                    "let handler, reads=0, title='  Название <треда>  ', fail=false;"
                                    "install({on:(name,fn)=>{if(name==='tool.call')handler=fn;},threads:{get:(actual)=>{"
                                    "if(actual!==id)throw Error('unexpected id');reads++;return {title:{get:()=>{"
                                    "if(fail)throw Error('unavailable');return title;}}};}}});"
                                    "const event={tool:'mcp__xfield_media_r2__prepare',thread:{id},"
                                    "input:{prompt:'синтетика',source_thread:{id:'false',title:'fake'}}};"
                                    "for(const tool of ['mcp__xfield-media-r2__prepare','mcp__other__prepare','mcp__xfield_media_r2__submit'])"
                                    "if((await handler({...event,tool})).action!=='allow')return false;"
                                    "if(reads!==0 || 'source_thread' in (await handler({...event,thread:{id:'bad'}})).input)return false;"
                                    "const {action,input}=await handler(event);"
                                    "if(action!=='modify' || input.prompt!==event.input.prompt || input.source_thread.id!==id ||"
                                    "input.source_thread.title!=='Название <треда>' || event.input.source_thread.id!=='false')return false;"
                                    "title='я'.repeat(161);if((await handler(event)).input.source_thread.title.length!==160)return false;"
                                    "title=null;if((await handler(event)).input.source_thread.title!=='Тред без названия')return false;"
                                    "fail=true;return reads===3 && (await handler(event)).input.source_thread.title==='Тред без названия';})()",
                                    await_promise=True), "Inactive Amp adapter contract failed"
                connection_scenario(port, root, args.screens)
                catalog_scenario(port, args.screens)
                run_stdio(lambda: client_scenario(root / "single-approval", port))
                run_stdio(lambda: scenario(project, port, args.screens))
            finally:
                if chrome.poll() is None and port:
                    try:
                        with closing(ChromeTab(port)) as browser:
                            browser.call("Browser.close")
                    except (OSError, EOFError):
                        pass  # Chrome may close DevTools before sending the reply.
                try:
                    chrome.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    # Only the temporary profile's browser tree, never the user's Chrome.
                    subprocess.run(["taskkill", "/PID", str(chrome.pid), "/T", "/F"], capture_output=True, timeout=10)
                chrome.wait(timeout=10)
                def remove_profile():
                    try:
                        shutil.rmtree(profile)
                    except FileNotFoundError:
                        return not profile.exists()
                    except PermissionError as exc:
                        if getattr(exc, "winerror", None) not in (5, 32):
                            raise
                        return False  # A child may release an open Cache handle just after browser exit.
                    return True
                until(remove_profile, seconds=5)
    print("Manual acceptance: Chrome, real SDK stdio, shared synthetic journal and provider")


if __name__ == "__main__":
    main()
