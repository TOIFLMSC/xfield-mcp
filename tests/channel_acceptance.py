"""Targeted loopback Manual channel acceptance with a synthetic provider."""
import base64
import json
import socket
import struct
import sys
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr
from dataclasses import replace
from io import StringIO
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from tests.manual_acceptance import loopback_only, until
from tests.test_contract import QWEN, Rig
from xfield_mcp import panel, server, tray
from xfield_mcp.adapter import Reply


@contextmanager
def channel(server, *, raw_socket=False, authorize=True):
    with socket.create_connection(("127.0.0.1", server.server_port), timeout=3) as sock, sock.makefile("rb") as stream:
        key = base64.b64encode(bytes(16)).decode()
        sock.sendall((f"GET /channel HTTP/1.1\r\nHost: {server.host}\r\nOrigin: {server.origin}\r\n"
                      f"Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                      f"Sec-WebSocket-Key: {key}\r\n\r\n").encode())
        assert stream.readline().startswith(b"HTTP/1.1 101 ")
        assert b"\r\n" in iter(stream.readline, b"")

        def receive():
            header = stream.read(2)
            assert len(header) == 2 and header[0] == 129, header
            size = header[1]
            if size >= 126:
                size = int.from_bytes(stream.read(2 if size == 126 else 8), "big")
            return json.loads(stream.read(size))

        def send(verb, **fields):
            raw = json.dumps(dict(type=verb, **fields)).encode()
            mask = bytes(4)
            length = bytes([128 + len(raw)]) if len(raw) < 126 else b"\xfe" + struct.pack("!H", len(raw))
            sock.sendall(b"\x81" + length + mask + raw)

        if authorize:
            send("open", token=opening(server))
            assert receive().get("type") == "ready"
        result = send, receive
        yield (*result, sock) if raw_socket else result


SHORT_TIMEOUT = 0.25


def opening(server):
    url = urlsplit(server.open_url())
    assert not url.query and url.path == "/" and url.fragment.startswith("open=")
    return url.fragment.removeprefix("open=")


def catalog_result(send, receive):
    def poll():
        send("catalog_status")
        result = receive()
        return result if result["state"] != "pending" else None

    return until(poll, seconds=4)


class CatalogOnly(unittest.TestCase):
    def test_disconnected_prompt_closes_before_another_tab_can_enter_a_key(self):
        opened, destroyed, stop = Event(), Event(), Event()
        dialogs = []
        wait_visible = tray.simpledialog.Dialog.wait_visibility

        def observe(dialog):
            dialog.attributes("-alpha", 0)
            wait_visible(dialog)
            dialogs.append(dialog)
            if len(dialogs) == 1:
                dialog.bind("<Destroy>", lambda event: destroyed.set() if event.widget == dialog else None)
                opened.set()
            else:
                dialog.after(50, dialog.cancel)

        def menu(_, actions, ready):
            ready.put(0)
            try:
                with channel(instance) as (send, receive):
                    send("catalog")
                    self.assertEqual(receive()["state"], "pending")
                    self.assertTrue(opened.wait(3))
                self.assertTrue(destroyed.wait(3))
                until(lambda: not instance.catalog_busy.locked(), seconds=2)
                with channel(instance) as (send, receive):
                    send("catalog")
                    self.assertEqual(receive()["state"], "pending")
                    self.assertEqual(catalog_result(send, receive)["state"], "cancelled")
            finally:
                stop.set()

        with (patch("xfield_mcp.transport.HTTPTransport") as transport, patch.object(tray, "_menu", menu),
              patch.object(tray.os, "startfile"), patch.object(tray.simpledialog.Dialog, "wait_visibility", observe),
              panel.Panel(None, catalog_mode="live") as instance):
            tray.run_tray(instance, stop, None)
            self.assertEqual(len(dialogs), 2)
            transport.assert_not_called()

    def test_first_check_without_profile_or_stdio(self):
        def exercise(instance, stop, run):
            with channel(instance) as (send, receive):
                send("view")
                self.assertEqual(receive(), dict(type="view", mode="simulate", catalog_only=True))
                for verb, fields in [("save_policy", {"values": {}, "action": ""}), ("submit", {}),
                                     ("review", {"plan_id": "x"}), ("catalog", {"path": "/queue"})]:
                    send(verb, **fields)
                    self.assertEqual(receive()["state"], "INVALID_PANEL_REQUEST")
                send("catalog")
                self.assertEqual(receive()["state"], "pending")
                reply = catalog_result(send, receive)
                self.assertEqual(reply["state"], "ready")
                self.assertEqual([(c["kind"], c["state"]) for c in reply["catalogs"]], [("image", "ok"), ("video", "ok")])
                self.assertTrue(any(row["id"] == QWEN and row["schema"] and row["state"] == "unmapped"
                                    for row in reply["catalogs"][0]["models"]))

        with (patch.object(sys, "argv", ["run.py", "--manual", "--catalog"]),
              patch.object(tray, "run_tray", side_effect=exercise) as menu,
              patch.object(server.simulation, "initialize", side_effect=AssertionError),
              patch.object(server, "run_stdio", side_effect=AssertionError)):
            self.assertEqual(server.main(), 0)
            menu.assert_called_once()

    def test_catalog_requires_explicit_manual_and_never_accepts_a_project(self):
        for args in (["--catalog"], ["--manual", "--catalog", "--project", "demo"],
                     ["--catalog", "--manual", "--setup"], ["--manual", "--cat"],
                     ["--manual", "--catalog", "--mode", "unknown"]):
            with self.subTest(args=args), patch.object(sys, "argv", ["run.py", *args]), redirect_stderr(StringIO()):
                self.assertEqual(server.main(), 2)

    def test_native_prompt_cancellation_and_reflected_credential(self):
        # Exercise the prompt handoff with a synthetic transport, no CLI live session or profile.
        transport = server.simulation.SyntheticTransport(None)
        marker = "fixture-echo-id"
        with (patch("xfield_mcp.transport.HTTPTransport", return_value=transport) as factory,
              panel.Panel(None, catalog_mode="live") as instance, channel(instance) as (send, receive)):
            send("catalog", key=marker)
            self.assertEqual(receive()["state"], "INVALID_PANEL_REQUEST")
            for value, expected in ((None, "cancelled"), ("invalid key", "error")):
                send("catalog")
                self.assertEqual(receive()["state"], "pending")
                prompt, _ = instance.key_requests.get(timeout=2)
                prompt.set_result(value)
                self.assertEqual(catalog_result(send, receive)["state"], expected)
            factory.assert_not_called()
            transport.maps[marker] = transport.maps[QWEN]
            send("catalog")
            self.assertEqual(receive()["state"], "pending")
            prompt, _ = instance.key_requests.get(timeout=2)
            prompt.set_result(marker)
            self.assertEqual(catalog_result(send, receive), dict(type="catalog", state="error", catalogs=[]))
            send("catalog")
            self.assertEqual(receive()["state"], "pending")
            prompt, _ = instance.key_requests.get(timeout=2)
            prompt.set_result("different-fixture")
            self.assertEqual(catalog_result(send, receive)["state"], "ready")


class SessionAccess(Rig, unittest.TestCase):
    def test_profile_change_invalidates_pending_catalog_even_after_rotation_back(self):
        for change in ("key", "revision", "after-read"):
            with self.subTest(change=change):
                sent, version = [], ["A"]
                profile = SimpleNamespace(maps=self.transport.maps, allowed=set(self.transport.maps))
                connection = SimpleNamespace(check_ready=lambda: (profile, version[0]), credential=lambda: "fixture-only")

                def factory(credential, *, catalog_only):
                    def request(req, **kwargs):
                        credential()
                        sent.append(req.path)
                        if change == "key":
                            version[0] = "B"
                        elif change == "revision":
                            self.app.journal.update_connection(self.app.journal.policy().revision, lambda: None)
                        return self.transport.request(req, **kwargs)
                    return SimpleNamespace(request=request)

                with (patch.object(self.app.adapter, "connection", connection),
                      patch("xfield_mcp.transport.HTTPTransport", factory), panel.Panel(self.app) as instance,
                      channel(instance) as (send, receive)):
                    send("catalog")
                    self.assertEqual(receive()["state"], "pending")
                    if change == "after-read":
                        until(lambda: len(sent) == 2 and not instance.catalog_busy.locked())
                        version[0] = "C"
                    self.assertEqual(catalog_result(send, receive), dict(type="catalog", state="changed", catalogs=[]))
                    self.assertEqual(len(sent), 2 if change == "after-read" else 1)

    def test_catalog_is_private_nonblocking_and_does_not_replay_on_poll(self):
        plan = self.prepare()
        self.assertTrue(self.approve(plan))
        entered, release = Event(), Event()
        request, calls = self.transport.request, []

        def hold(req, **kwargs):
            calls.append((req.method, req.path))
            entered.set()
            if not release.wait(5):
                raise TimeoutError
            return request(req, **kwargs)

        with (patch.object(self.transport, "request", hold), panel.Panel(self.app) as instance,
              channel(instance) as (send, receive), channel(instance) as (other, read)):
            try:
                send("view")
                token = receive()["waiting"][0]["action"]
                self.assertFalse(calls)
                send("catalog")
                self.assertEqual(receive()["state"], "pending")
                self.assertTrue(entered.wait(2))
                other("catalog")
                self.assertEqual(read()["state"], "busy")
                send("revoke", action=token, revoke_id=1)
                self.assertEqual(receive()["state"], "REVOKED")
            finally:
                release.set()
            self.assertEqual(catalog_result(send, receive)["state"], "ready")
            other("catalog_status")
            self.assertFalse(read()["catalogs"])
            self.assertEqual(calls, [("GET", "/models?kind=image"), ("GET", "/models?kind=video")])

    def test_revoke_bypasses_final_catalog_check_on_same_channel(self):
        plan = self.prepare()
        self.assertTrue(self.approve(plan))
        checking, release = Event(), Event()
        with panel.Panel(self.app) as instance, channel(instance) as (send, receive):
            send("view")
            token = receive()["waiting"][0]["action"]
            send("catalog")
            self.assertEqual(receive()["state"], "pending")
            # Drain the single catalog worker before holding only the delivery check.
            instance.catalog_worker.submit(lambda: None).result(timeout=2)
            current = instance.catalog_current

            def hold(stamp):
                checking.set()
                self.assertTrue(release.wait(5))
                return current(stamp)

            with patch.object(instance, "catalog_current", hold):
                try:
                    send("catalog_status")
                    self.assertTrue(checking.wait(2))
                    send("revoke", action=token, revoke_id=7)
                    self.assertEqual(receive(), dict(type="receipt", state="REVOKED", revoke_id=7))
                    self.assertEqual(self.submit(plan)["state"], "CONSENT_REVOKED")
                    self.assertEqual(self.transport.count("POST"), 0)
                finally:
                    release.set()
                self.assertEqual(receive()["state"], "ready")
            send("catalog_status")
            self.assertEqual(receive()["state"], "cancelled")

    def test_source_label_and_selected_snapshot_stay_in_origin_session(self):
        source = {"id": "T-12345678-1234-1234-1234-123456789abc", "title": "Синтетика <b>"}
        for invalid in (None, source | {"url": "https://example.invalid"}, source | {"id": source["id"] + "\n"},
                        source | {"title": "\u202eскрыто"}):
            self.assertEqual(self.prepare(source_thread=invalid)["state"], "INVALID_INPUT")
        prompt = "Заголовок. Подробная инструкция только для исходной сессии"
        plan = self.prepare(prompt=prompt, source_thread=source)
        self.assertEqual(plan["state"], "PREPARED")
        plain = self.prepare(prompt=prompt)
        for key in ("operation_key", "request_sha256", "amount"):
            self.assertEqual(plan[key], plain[key])
        pid = plan["plan_id"]
        with panel.Panel(self.app) as server, channel(server) as (send, recv):
            send("view")
            self.assertEqual(next(row for row in recv()["plans"] if row["plan_id"] == pid)["source_thread"], source)
            send("review", plan_id=pid)
            review = recv()
            self.assertEqual(review["source_thread"], source)
            send("decide", action=review["action"], allow=True)
            self.assertEqual(recv()["state"], "CONFIRMED")

            def snapshot(state):
                send("view")
                view = recv()
                row = next(row for row in view["waiting"] + view["jobs"] if row["plan_id"] == pid)
                self.assertEqual((row["state"], row["amount"], row["currency"]), (state, review["amount"], review["currency"]))
                self.assertNotIn(prompt, json.dumps(view, ensure_ascii=False))
                send("preview", plan_id=pid, details=True)
                selected = recv()
                self.assertEqual(selected["details"], dict(body=review["body"], model_id=review["model_id"], count=1,
                                                          request_sha256=review["request_sha256"], source_thread=source, files=[]))
                self.assertIsNone(selected["result"])

            snapshot("CONFIRMED")
            sending, release = Event(), Event()
            original = self.transport.request

            def hold_post(request, **kwargs):
                if request.method == "POST":
                    sending.set()
                    self.assertTrue(release.wait(5))
                return original(request, **kwargs)

            with patch.object(self.transport, "request", hold_post), ThreadPoolExecutor(max_workers=1) as pool:
                dispatch = pool.submit(self.submit, plan)
                try:
                    self.assertTrue(sending.wait(3))
                    snapshot("SUBMITTING")
                finally:
                    release.set()
                job = dispatch.result(timeout=5)
            snapshot("ACCEPTED")
            for expected in ("IN_QUEUE", "IN_PROGRESS", "COMPLETED"):
                self.assertEqual(self.observe(job)["state"], expected)
                snapshot(expected)
            send("view")
            view = recv()
            self.assertEqual(view["jobs"][0]["source_thread"], source)
            self.assertNotIn(prompt, json.dumps(view, ensure_ascii=False))
            send("preview", plan_id=pid, details=True)
            self.assertEqual(recv()["details"]["body"]["prompt"], prompt)
            send("preview", plan_id=pid)
            self.assertNotIn("details", recv())
        with panel.Panel(self.app) as other, channel(other) as (send, recv):
            send("view")
            self.assertNotIn("source_thread", recv()["jobs"][0])
            send("preview", plan_id=pid, details=True)
            self.assertNotIn("details", recv())
        persisted = json.dumps(dict(self.app.journal.get(job["job_id"])), ensure_ascii=False)
        self.assertNotIn(source["id"], persisted)
        self.assertNotIn(prompt, persisted)

    def test_selected_snapshot_survives_waiting_and_terminal_errors(self):
        with panel.Panel(self.app) as server, channel(server) as (send, recv):
            for settings, error, waiting_state, terminal_state in (
                ({"slots": 1}, "NO_SLOT", "WAITING_SLOT", "CANCELLED"),
                ({"slots": 4, "daily": 10}, "BUDGET_LIMIT", "WAITING_BUDGET", "FAILED"),
            ):
                with self.subTest(waiting=waiting_state):
                    self.app.journal.save_policy(replace(self.app.journal.policy(), **settings))
                    blocker = self.prepare(prompt=f"Занимает место или бюджет: {error}")
                    plan = self.prepare(QWEN, prompt=f"Правка: {error}", parameters={"steps": 35}, references=["red.png"], ceiling="0.11")
                    self.assertTrue(self.approve(blocker))
                    pid = plan["plan_id"]
                    send("review", plan_id=pid)
                    review = recv()
                    send("decide", action=review["action"], allow=True)
                    self.assertEqual(recv()["state"], "CONFIRMED")
                    running = self.submit(blocker)
                    self.assertEqual(running["state"], "ACCEPTED")
                    self.assertEqual(self.submit(plan)["state"], error)
                    send("view")
                    waiting, = recv()["waiting"]
                    self.assertEqual((waiting["state"], waiting["amount"], waiting["currency"]), (waiting_state, "0.10", "USD"))
                    send("preview", plan_id=pid, details=True)
                    selected = recv()
                    self.assertEqual(selected["details"]["body"], review["body"])
                    self.assertNotIn("image_urls", selected["details"]["body"])
                    self.assertEqual(selected["details"]["files"], [{k: ref[k] for k in ("name", "sha256")} for ref in review["references"]])
                    self.assertEqual(selected["references"], review["references"])
                    self.call("cancel", job_id=running["job_id"])
                    self.assertEqual(self.observe(running)["state"], "CANCELLED")
                    job = self.submit(plan)
                    self.assertEqual(job["state"], "ACCEPTED")
                    if terminal_state == "CANCELLED":
                        self.call("cancel", job_id=job["job_id"])
                    else:
                        self.transport.replies[("GET", "/status")] = Reply(200, {"status": "FAILED", "request_id": job["request_id"]})
                    self.assertEqual(self.observe(job)["state"], terminal_state)
                    send("preview", plan_id=pid, details=True)
                    terminal = recv()
                    self.assertEqual((terminal["details"], terminal["references"], terminal["result"]),
                                     (selected["details"], selected["references"], None))

    def test_policy_patch_keeps_unedited_fields_and_rejects_unknown_fields(self):
        with panel.Panel(self.app) as server, channel(server) as (send, recv):
            send("view")
            view = recv()
            send("save_policy", values={"edit": 501}, action=view["policy_action"])
            self.assertEqual(recv()["state"], "POLICY_SAVED")
            send("view")
            saved = recv()
            self.assertEqual(saved["policy"], view["policy"] | {"edit": 501, "revision": view["policy"]["revision"] + 1})
            send("save_policy", values={"revision": 4}, action=saved["policy_action"])
            self.assertEqual(recv()["state"], "STALE_ACTION")

    def test_tray_launch_failure_revokes_only_the_failed_opening(self):
        stop, launches, stderr = Event(), [], StringIO()

        def menu(_, actions, ready):
            ready.put(0)  # Keep Tk real; this test does not use the desktop tray.
            for command in (1, 1, 3):
                actions.put(command)
            if not stop.wait(5):
                stop.set()
                raise AssertionError("Tk did not complete the test menu commands")

        def startfile(url):
            launches.append(url)
            if len(launches) == 1:
                raise OSError(2, "fake shell failure", url)

        with (panel.Panel(self.app) as server, patch.object(tray, "_menu", menu),
              patch.object(tray.os, "startfile", startfile), patch("tkinter.messagebox.showerror") as error,
              redirect_stderr(stderr)):
            unrelated = server.open_url()
            tray.run_tray(server, stop, Future())
            self.assertTrue(not stderr.getvalue(), "Tk wrote unsafe callback diagnostics")
            error.assert_called_once()
            message = " ".join(error.call_args.args)
            self.assertTrue("Не удалось открыть" in message and "http" not in message and "fake shell" not in message)
            self.assertEqual(len(launches), 2)
            self.assertTrue(launches[0] != launches[1])
            for url, expected in zip([*launches, unrelated], ("access_denied", "ready", "ready")):
                with channel(server, authorize=False) as (send, recv):
                    send("open", token=urlsplit(url).fragment.removeprefix("open="))
                    self.assertEqual(recv()["type"], expected)

    def test_open_url_is_one_use_and_resume_survives_idle(self):
        with patch.object(panel, "CHANNEL_TIMEOUT", SHORT_TIMEOUT), panel.Panel(self.app) as server:
            token = opening(server)
            self.assertTrue(token != opening(server))
            with channel(server, authorize=False) as (send, recv):
                send("open", token=token)
                ready = recv()
                self.assertEqual(ready.get("type"), "ready")
                resume = ready["resume"]
                self.assertTrue(resume != token)
                Event().wait(3 * SHORT_TIMEOUT)
                send("view")
                self.assertEqual(recv()["type"], "view")
            for verb, denied in (("open", token), ("open", "z" * 43), ("resume", token)):
                with channel(server, authorize=False) as (send, recv):
                    send(verb, token=denied)
                    self.assertEqual(recv(), {"type": "access_denied"})
            with channel(server, authorize=False) as (send, recv):
                send("resume", token=resume)
                self.assertEqual(recv(), {"type": "ready"})
            with panel.Panel(self.app) as other, channel(other, authorize=False) as (send, recv):
                send("resume", token=resume)
                self.assertEqual(recv(), {"type": "access_denied"})

    def test_resume_requires_a_new_review_action(self):
        plan = self.prepare(QWEN, references=["blue.png"])["plan_id"]
        with panel.Panel(self.app) as server:
            with channel(server, authorize=False) as (send, recv):
                send("open", token=opening(server))
                resume = recv()["resume"]
                send("review", plan_id=plan)
                action = recv()["action"]
            with channel(server, authorize=False) as (send, recv):
                send("resume", token=resume)
                self.assertEqual(recv(), {"type": "ready"})
                send("decide", action=action, allow=True)
                self.assertEqual(recv()["state"], "STALE_ACTION")
            self.assertEqual(self.call("list_jobs", plan_id=plan)["review"]["state"], "CONSENT_REQUIRED")

    def test_unbound_connection_and_opening_have_deadlines(self):
        with (patch.object(panel, "AUTH_TIMEOUT", SHORT_TIMEOUT), patch.object(panel, "OPEN_TTL", SHORT_TIMEOUT),
              panel.Panel(self.app) as server):
            token = opening(server)
            with channel(server, raw_socket=True, authorize=False) as (_, _, sock):
                self.assertEqual(sock.recv(1), b"")
            with channel(server, authorize=False) as (send, recv):
                send("open", token=token)
                self.assertEqual(recv(), {"type": "access_denied"})


class PriorityRevocation(Rig, unittest.TestCase):
    def test_revoke_during_review(self):
        self.exercise("review", panel.Actions, "show_review")

    def test_revoke_during_preview(self):
        self.exercise("preview", panel.Actions, "preview")

    def test_revoke_during_view_thumbnail_decode(self):
        self.exercise("view", panel, "snapshot_image")

    def test_revoke_after_idle_timeout_while_preview_is_still_reading(self):
        with patch.object(panel, "CHANNEL_TIMEOUT", SHORT_TIMEOUT):
            self.exercise("preview", panel.Actions, "preview", wait_past_idle=True)

    def test_partial_frame_closes_socket_before_waiting_for_active_reader(self):
        reading, release = Event(), Event()

        def hold(*_):
            reading.set()
            self.assertTrue(release.wait(5))
            return {"type": "preview"}

        with (patch.object(panel, "CHANNEL_TIMEOUT", SHORT_TIMEOUT), patch.object(panel.Actions, "preview", hold),
              panel.Panel(self.app) as server):
            with channel(server, raw_socket=True) as (send, _, sock):
                try:
                    send("preview", plan_id="a" * 32)
                    self.assertTrue(reading.wait(2))
                    sock.sendall(b"\x81")  # First byte only: the incomplete header must still expire.
                    self.assertEqual(sock.recv(1), b"")
                finally:
                    release.set()

    def test_panel_shutdown_closes_socket_before_active_reader_finishes(self):
        reading, release = Event(), Event()

        def hold(*_):
            reading.set()
            self.assertTrue(release.wait(5))
            return {"type": "preview"}

        with patch.object(panel.Actions, "preview", hold), ThreadPoolExecutor(max_workers=1) as pool:
            server = panel.Panel(self.app).__enter__()
            stop = None
            try:
                with channel(server, raw_socket=True) as (send, _, sock):
                    send("preview", plan_id="a" * 32)
                    self.assertTrue(reading.wait(2))
                    stop = pool.submit(server.__exit__)
                    with sock.makefile("rb", buffering=0) as wire:
                        received = b"".join(wire.read(1) for _ in range(4))
                    self.assertEqual(received, b"\x88\x02\x03\xe9")  # 1001: going away.
                    self.assertEqual(sock.recv(1), b"")
                    self.assertFalse(stop.done())
            finally:
                release.set()
                if stop is None:
                    server.__exit__()
                else:
                    stop.result(timeout=3)

    def test_priority_token_requires_binding_and_its_original_connection(self):
        plan = self.prepare(QWEN, references=["blue.png"])
        self.approve(plan)
        with panel.Panel(self.app) as server, channel(server) as (send, recv):
            send("view")
            row, = recv()["waiting"]
            with channel(server, authorize=False) as (other_send, other_recv):
                other_send("revoke", action=row["action"], revoke_id=1)
                self.assertEqual(other_recv(), {"type": "access_denied"})
            with channel(server) as (other_send, other_recv):
                other_send("revoke", action=row["action"], revoke_id=2)
                self.assertEqual((reply := other_recv())["state"], "STALE_ACTION")
                self.assertEqual(reply["revoke_id"], 2)
            self.assertEqual(self.call("list_jobs", plan_id=plan["plan_id"])["review"]["state"], "CONFIRMED")

    def exercise(self, verb, target, method, *, wait_past_idle=False):
        plan_b = self.prepare(QWEN, prompt=f"revoke during {verb}", references=["blue.png"])
        reading, release = Event(), Event()
        original = getattr(target, method)

        def hold(*args):
            if verb != "view":
                self.assertEqual(args[1], plan_a)
            reading.set()
            self.assertTrue(release.wait(10))
            return original(*args)

        baseline = self.transport.count("POST")
        with (patch.object(target, method, hold), panel.Panel(self.app) as server,
              channel(server) as (send, recv)):
            self.approve(plan_b)
            send("view")
            token, = (row["action"] for row in recv()["waiting"] if row["plan_id"] == plan_b["plan_id"])
            plan_a = self.prepare(QWEN, prompt=f"read {verb}", references=["red.png"])["plan_id"]
            try:
                send(verb, **({} if verb == "view" else {"plan_id": plan_a}))
                self.assertTrue(reading.wait(5))
                if wait_past_idle:
                    self.assertFalse(release.wait(3 * SHORT_TIMEOUT))
                send("revoke", action=token, revoke_id=1)
                try:
                    receipt = recv()
                except TimeoutError:
                    receipt = None  # Exercise submit while the old channel still cannot read the revoke.
                submitted = self.submit(plan_b)
                self.assertEqual(self.transport.count("POST") - baseline, 0, submitted)
                self.assertEqual(submitted["state"], "CONSENT_REVOKED")
                self.assertEqual(receipt, dict(type="receipt", state="REVOKED", revoke_id=1))
                send("revoke", action=token, revoke_id=2)
                self.assertEqual((retry := recv())["state"], "STALE_ACTION")
                self.assertEqual(retry["revoke_id"], 2)
            finally:
                release.set()
            reply = recv()
            self.assertEqual(reply["type"], verb)
            if verb == "view":
                self.assertNotIn(plan_b["plan_id"], [row["plan_id"] for row in reply["waiting"]])
            else:
                self.assertEqual(reply["plan_id"], plan_a)
            self.assertNotIn("revoke_id", reply)
            if wait_past_idle:
                send("view")
                self.assertEqual(recv()["type"], "view")


if __name__ == "__main__":
    sys.addaudithook(loopback_only)
    unittest.main()
