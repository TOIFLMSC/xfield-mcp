"""Targeted loopback Manual channel acceptance with a synthetic provider."""
import base64
import json
import socket
import struct
import subprocess
import sys
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr
from dataclasses import replace
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import win32file

from tests.manual_acceptance import loopback_only, until
from tests.test_contract import QWEN, Rig
from tests.test_live import MODEL, contract
from xfield_mcp import live, panel, server, simulation, tray
from xfield_mcp.adapter import Reply
from xfield_mcp.common import Fault


@contextmanager
def channel(server, *, raw_socket=False, authorize=True):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock, sock.makefile("rb") as stream:
        sock.settimeout(3)
        sock.connect(("127.0.0.1", server.server_port))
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
            size = len(raw)
            length = (bytes([128 + size]) if size < 126 else b"\xfe" + struct.pack("!H", size)
                      if size <= 65535 else b"\xff" + struct.pack("!Q", size))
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


class CatalogStorage(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        local = Path(temp.name).resolve()
        state = local / "uncreated-profile"
        self.logical = state.with_name(state.name + ".catalog.dpapi")
        self.physical = (local / "Packages" / "com.ampcode.amp.windows_esf86pvatrydm" / "LocalCache" / "Local"
                         / self.logical.name)
        self.physical.parent.mkdir(parents=True)
        self.enterContext(patch.object(live, "state_path", return_value=state))

    def redirect_open(self, target, *, report=None):
        create = win32file.CreateFile
        final = win32file.GetFinalPathNameByHandle
        observed = set()

        def open_file(path, *args):
            if Path(path) == self.logical:
                handle = create(str(target), *args)
                if report is not None:
                    observed.add(handle)
                return handle
            return create(path, *args)

        def final_path(handle, *args):
            if handle in observed:
                return "\\\\?\\" + str(report)
            return final(handle, *args)

        self.enterContext(patch.object(win32file, "CreateFile", open_file))
        if report is not None:
            self.enterContext(patch.object(win32file, "GetFinalPathNameByHandle", final_path))

    def test_exact_amp_redirection_persists_rotates_and_deletes(self):
        connection = live.CatalogConnection()
        initial = connection.status()
        self.redirect_open(self.physical)
        create = win32file.CreateFile

        def first_redirect(path, *args):
            path = Path(path)
            if path.parent == self.logical.parent and path.name.startswith(".pending-"):
                path = self.physical.parent / path.name
            return create(str(path), *args)

        # Windows redirects the creation of the first temporary file, before the final leaf exists.
        with patch.object(win32file, "CreateFile", first_redirect):
            outcome, saved = connection.save_key(initial["revision"], "fixture-first")
        self.assertEqual((outcome, saved["state"]), ("saved", "saved"))
        with self.assertRaisesRegex(OSError, "unsafe Windows file handle"), live.pinned(self.logical):
            self.fail("The shared pin must still reject virtualized paths")
        reopened = live.CatalogConnection()
        self.assertEqual(reopened.status(), saved)
        self.assertEqual(reopened.credential(saved["revision"]), "fixture-first")
        outcome, rotated = reopened.save_key(saved["revision"], "fixture-second")
        self.assertEqual((outcome, rotated["state"]), ("saved", "saved"))
        self.assertNotEqual(rotated["revision"], saved["revision"])
        self.assertFalse(self.logical.exists())
        with self.assertRaises(Fault):
            connection.credential(saved["revision"])
        self.assertEqual(connection.credential(rotated["revision"]), "fixture-second")
        outcome, deleted = connection.delete_key(rotated["revision"])
        self.assertEqual((outcome, deleted["state"]), ("deleted", "empty"))
        self.assertNotEqual(deleted, initial)
        self.assertEqual(live.CatalogConnection().status(), deleted)

    def test_write_cannot_acknowledge_an_unobserved_revision(self):
        connection = live.CatalogConnection()
        _, saved = connection.save_key(connection.status()["revision"], "fixture-original")
        self.assertEqual(saved["state"], "saved")
        with patch.object(live, "_rename_catalog", return_value=None):
            self.assertEqual(connection.save_key(saved["revision"], "fixture-rotation"), ("error", saved))
            self.assertEqual(connection.delete_key(saved["revision"]), ("error", saved))
        self.assertEqual(connection.credential(saved["revision"]), "fixture-original")

    def test_readback_failure_after_rename_does_not_report_success(self):
        connection = live.CatalogConnection()
        _, saved = connection.save_key(connection.status()["revision"], "fixture-original")
        replace_file = live._rename_catalog
        renamed = False
        create = win32file.CreateFile

        def replace(source, target, **kwargs):
            nonlocal renamed
            replace_file(source, target, **kwargs)
            renamed = True

        def open_file(path, *args):
            if renamed and Path(path) == self.logical:
                raise PermissionError  # The write ran, but the new leaf cannot be verified.
            return create(path, *args)

        with patch.object(live, "_rename_catalog", replace), patch.object(win32file, "CreateFile", open_file):
            outcome, observed = connection.delete_key(saved["revision"])
            self.assertEqual((outcome, observed["state"]), ("error", "unavailable"))
        self.assertTrue(renamed)
        self.assertEqual(live.CatalogConnection().status()["state"], "empty")

    def test_absent_logical_leaf_does_not_open_cache_file(self):
        self.physical.write_bytes(b"synthetic unused container")
        with patch.object(win32file, "CreateFile", wraps=win32file.CreateFile) as create:
            self.assertEqual(live.CatalogConnection().status()["state"], "empty")
        self.assertNotIn(self.physical, [Path(args[0]) for args, _ in create.call_args_list])

    def test_new_temp_never_receives_bytes_in_an_unverified_directory(self):
        alternate = self.logical.parent / "unexpected"
        alternate.mkdir()
        for parent in (alternate, self.physical.parent):
            with self.subTest(allowed_name=parent == self.physical.parent):
                connection = live.CatalogConnection()
                create, open_file = win32file.CreateFile, Path.open
                info = win32file.GetFileInformationByHandle

                def redirect(path, *args):
                    path = Path(path)
                    if path.parent == self.logical.parent and path.name.startswith(".pending-"):
                        path = parent / path.name
                    return create(str(path), *args)

                def redirect_old(path, mode="r", *args, **kwargs):
                    if mode == "xb" and path.parent == self.logical.parent:
                        path = parent / path.name
                    return open_file(path, mode, *args, **kwargs)

                def unsafe_ancestor(handle):
                    result = info(handle)
                    if Path(win32file.GetFinalPathNameByHandle(handle, 0)[4:]) == self.physical.parent.parent:
                        return (result[0] | 0x400, *result[1:])
                    return result

                revision = connection.status()["revision"]
                with (patch.object(win32file, "CreateFile", redirect), patch.object(Path, "open", redirect_old),
                      patch.object(win32file, "GetFileInformationByHandle", unsafe_ancestor),
                      patch.object(live.os, "fsync", wraps=live.os.fsync) as flush):
                    self.assertEqual(connection.save_key(revision, "synthetic-fixture")[0], "error")
                    flush.assert_not_called()
                self.assertFalse(self.logical.exists())
                self.assertEqual(list(parent.iterdir()), [])

    def test_unexpected_final_path_is_not_followed(self):
        other = self.physical.parent / "a-different-file.dpapi"
        other.write_bytes(b"synthetic bytes")
        self.redirect_open(other)
        self.assertEqual(live.CatalogConnection().status()["state"], "unavailable")

    def test_expected_final_path_with_mismatched_identity_is_rejected(self):
        other = self.physical.parent / "different-object.dpapi"
        other.write_bytes(b"synthetic bytes")
        self.physical.write_bytes(other.read_bytes())
        self.redirect_open(other, report=self.physical)
        self.assertEqual(live.CatalogConnection().status()["state"], "unavailable")

    def test_cache_hardlink_is_rejected(self):
        self.physical.write_bytes(b"synthetic bytes")
        (self.physical.parent / "linked-file.dpapi").hardlink_to(self.physical)
        self.redirect_open(self.physical)
        self.assertEqual(live.CatalogConnection().status()["state"], "unavailable")

    def test_cache_reparse_ancestor_is_rejected(self):
        self.physical.write_bytes(b"synthetic bytes")
        self.redirect_open(self.physical)
        file_info = win32file.GetFileInformationByHandle

        def reparse_ancestor(handle):
            info = file_info(handle)
            if Path(win32file.GetFinalPathNameByHandle(handle, 0)[4:]) == self.physical.parent.parent:
                return (info[0] | 0x400, *info[1:])
            return info

        with patch.object(win32file, "GetFileInformationByHandle", reparse_ancestor):
            self.assertEqual(live.CatalogConnection().status()["state"], "unavailable")


class CatalogOnly(unittest.TestCase):
    @contextmanager
    def isolated_state(self):
        with TemporaryDirectory() as temp:
            state = Path(temp).resolve() / "working-profile"
            with patch.object(live, "state_path", return_value=state):
                yield state
            self.assertFalse(state.exists())

    def test_catalog_unavailability_before_read_and_before_delivery(self):
        for stage in ("before", "delivery"):
            for failure in ("file", "mutex"):
                with self.subTest(stage=stage, failure=failure), self.isolated_state():
                    synthetic = server.simulation.SyntheticTransport(None)
                    with (patch("xfield_mcp.transport.HTTPTransport", return_value=synthetic) as factory,
                          panel.Panel(None, catalog_mode="live") as instance, channel(instance) as (send, receive)):
                        connection = instance.catalog_connection
                        _, saved = connection.save_key(connection.status()["revision"], "W6q0rX9zgK2L")
                        if stage == "delivery":
                            send("catalog", revision=saved["revision"])
                            self.assertEqual(receive()["state"], "pending")
                            instance.catalog_worker.submit(lambda: None).result(timeout=3)
                        failure_patch = (patch.object(connection, "_open_leaf", side_effect=PermissionError)
                                         if failure == "file" else patch.object(live.win32event, "WaitForSingleObject",
                                                                                 return_value=live.win32event.WAIT_TIMEOUT))
                        with failure_patch as failed:
                            if stage == "before":
                                send("catalog", revision=saved["revision"])
                                self.assertEqual(receive()["state"], "pending")
                            self.assertEqual(catalog_result(send, receive), dict(type="catalog", state="unavailable", catalogs=[]))
                            failed.assert_called_once()
                        self.assertEqual(factory.call_count, int(stage == "delivery"))
                        send("catalog_status")
                        self.assertEqual(receive()["state"], "cancelled")

    def test_transient_storage_failure_during_catalog_does_not_attempt_another_get(self):
        with self.isolated_state(), panel.Panel(None, catalog_mode="live") as instance, channel(instance) as (send, receive):
            connection = instance.catalog_connection
            _, saved = connection.save_key(connection.status()["revision"], "E3m9Yp5dQz8r")
            open_leaf = connection._open_leaf
            reads, writes = [], []

            def fail_once(parents):
                reads.append(None)
                if len(reads) == 2:
                    raise PermissionError
                return open_leaf(parents)

            def factory(credential, *, catalog_only, catalog_credential_guard):
                def request(req, **kwargs):
                    credential()
                    with catalog_credential_guard():
                        writes.append(req.path)
                return SimpleNamespace(request=request)

            with (patch.object(connection, "_open_leaf", fail_once),
                  patch("xfield_mcp.transport.HTTPTransport", factory)):
                send("catalog", revision=saved["revision"])
                self.assertEqual(receive()["state"], "pending")
                self.assertEqual(catalog_result(send, receive), dict(type="catalog", state="unavailable", catalogs=[]))
            self.assertEqual(len(reads), 2)
            self.assertEqual(writes, [])

    def test_connection_persists_without_profile_and_rejects_stale_tabs(self):
        key = "fixture-standalone-credential"
        with self.isolated_state() as state, patch("xfield_mcp.transport.HTTPTransport") as transport:
            with (panel.Panel(None, catalog_mode="live") as instance, channel(instance) as (send, receive),
                  channel(instance) as (other, read)):
                send("view")
                view = receive()
                self.assertIn("connection", view)
                empty = view["connection"]
                self.assertEqual(empty["state"], "empty")
                self.assertIsInstance(empty["revision"], str)
                other("view")
                self.assertEqual(read()["connection"], empty)
                send("save_key", revision=empty["revision"], key="with space")
                self.assertEqual(receive(), dict(type="connection", state="invalid", connection=empty))
                send("save_key", revision=empty["revision"], key=key)
                saved = receive()
                self.assertEqual((saved["type"], saved["state"], saved["connection"]["state"]), ("connection", "saved", "saved"))
                self.assertNotIn(key, json.dumps(saved))
                self.assertNotEqual(saved["connection"]["revision"], empty["revision"])
                other("delete_key", revision=empty["revision"])
                self.assertEqual(read(), dict(type="connection", state="changed", connection=saved["connection"]))
            blob, = state.parent.iterdir()
            self.assertNotIn(key.encode(), blob.read_bytes())
            with panel.Panel(None, catalog_mode="live") as reopened, channel(reopened) as (send, receive):
                send("view")
                connection = live.CatalogConnection()
                self.assertEqual(receive()["connection"], connection.status())
                revision = saved["connection"]["revision"]
                self.assertEqual(connection.credential(revision), key)
                send("delete_key", revision=revision)
                deleted = receive()
                self.assertEqual((deleted["state"], deleted["connection"]["state"]), ("deleted", "empty"))
                self.assertNotEqual(deleted["connection"]["revision"], empty["revision"])
                with self.assertRaises(Fault):
                    connection.credential(revision)
                send("save_key", revision=empty["revision"], key=key)
                self.assertEqual(receive(), dict(type="connection", state="changed", connection=deleted["connection"]))
            transport.assert_not_called()

    def test_corrupt_or_unavailable_storage_is_not_an_empty_connection(self):
        with self.isolated_state() as state, patch("xfield_mcp.transport.HTTPTransport") as transport:
            blob = state.with_name(state.name + ".catalog.dpapi")
            with panel.Panel(None, catalog_mode="live") as instance, channel(instance) as (send, receive):
                send("view")
                absent = receive()["connection"]
                blob.mkdir()  # Present but not a readable regular file.
                send("view")
                inaccessible = receive()["connection"]
                self.assertEqual(inaccessible["state"], "unavailable")
                send("save_key", revision=inaccessible["revision"], key="fixture")
                self.assertEqual(receive(), dict(type="connection", state="error", connection=inaccessible))
                blob.rmdir()
                blob.write_bytes(b"not a DPAPI container")
                send("view")
                broken = receive()["connection"]
                self.assertEqual(broken["state"], "broken")
                send("catalog", revision=broken["revision"])
                self.assertEqual(receive()["state"], "pending")
                self.assertEqual(catalog_result(send, receive), dict(type="catalog", state="error", catalogs=[]))
                send("delete_key", revision=broken["revision"])
                deleted = receive()
                self.assertEqual(deleted["state"], "deleted")
                self.assertEqual(deleted["connection"]["state"], "empty")
                self.assertNotEqual(deleted["connection"], absent)
            transport.assert_not_called()

    def test_failed_replace_keeps_the_prior_credential_and_revision(self):
        with self.isolated_state() as state, patch("xfield_mcp.transport.HTTPTransport") as transport:
            with panel.Panel(None, catalog_mode="live") as instance, channel(instance) as (send, receive):
                connection = live.CatalogConnection()
                old = "npgg950FSBAGW5Zx"
                send("save_key", revision=connection.status()["revision"], key=old)
                saved = receive()["connection"]
                with patch.object(live, "_rename_catalog", side_effect=PermissionError):
                    send("save_key", revision=saved["revision"], key="n3g05fFGVjznAq32")
                    self.assertEqual(receive(), dict(type="connection", state="error", connection=saved))
                self.assertTrue(connection.credential(saved["revision"]) == old)
                self.assertEqual([p.name for p in state.parent.iterdir()], [state.name + ".catalog.dpapi"])
            transport.assert_not_called()

    def test_writer_cannot_commit_from_a_second_process_while_revision_is_held(self):
        code = """
import sys
from pathlib import Path
from xfield_mcp import live
live.state_path = lambda: Path(sys.argv[1])
result, _ = live.CatalogConnection().save_key(sys.argv[2], 'synthetic-second-process')
print(result)
"""
        with self.isolated_state() as state:
            connection = live.CatalogConnection()
            original = connection.status()
            with connection.guard_delivery(original["revision"]) as current:
                self.assertTrue(current)
                result = subprocess.run([sys.executable, "-B", "-c", code, str(state), original["revision"]],
                                        capture_output=True, text=True, timeout=10, check=True)
                self.assertEqual(result.stdout.strip(), "busy")
                self.assertEqual(connection.status(), original)
            for expected in ("saved", "changed"):
                result = subprocess.run([sys.executable, "-B", "-c", code, str(state), original["revision"]],
                                        capture_output=True, text=True, timeout=10, check=True)
                self.assertEqual(result.stdout.strip(), expected)
            self.assertEqual(connection.status()["state"], "saved")

    def test_full_length_escaped_key_uses_only_the_save_frame_exception(self):
        with (self.isolated_state(), patch("xfield_mcp.transport.HTTPTransport") as transport,
              panel.Panel(None, catalog_mode="live") as instance):
            with channel(instance, raw_socket=True) as (send, receive, sock):
                connection = live.CatalogConnection()
                revision = connection.status()["revision"]
                key = '"\\' * 2048
                send("save_key", revision=revision, key=key)
                saved = receive()
                self.assertEqual(saved["state"], "saved")
                self.assertTrue(connection.credential(saved["connection"]["revision"]) == key)
                escaped = (r"\u0022\u005c" * 2048).encode()
                escaped_revision = "".join(f"\\u{ord(char):04x}" for char in saved["connection"]["revision"]).encode()
                raw = b'{"type":"save_key","revision":"' + escaped_revision + b'","key":"' + escaped + b'"}'
                sock.sendall(b"\x81\xfe" + struct.pack("!H", len(raw)) + bytes(4) + raw)
                self.assertEqual(receive()["state"], "saved")
                send("catalog", revision="x" * 8192)
                with sock.makefile("rb") as wire:
                    self.assertEqual(wire.read(4), b"\x88\x02\x03\xea")
            transport.assert_not_called()

    def test_catalog_rejects_a_reflected_credential_as_a_model_id(self):
        key = "pf2-A7zn-KLt9445mx"
        for marker in (key, key[4:13]):
            with self.subTest(full=marker == key), self.isolated_state():
                synthetic = server.simulation.SyntheticTransport(None)
                synthetic.maps[marker] = synthetic.maps[QWEN]
                with (patch("xfield_mcp.transport.HTTPTransport", return_value=synthetic),
                      panel.Panel(None, catalog_mode="live") as instance, channel(instance) as (send, receive)):
                    send("view")
                    revision = receive()["connection"]["revision"]
                    send("save_key", revision=revision, key=key)
                    revision = receive()["connection"]["revision"]
                    send("catalog", revision=revision)
                    self.assertEqual(receive()["state"], "pending")
                    self.assertEqual(catalog_result(send, receive), dict(type="catalog", state="error", catalogs=[]))

    def test_unverified_prices_show_bounded_tariff_details_without_private_data(self):
        from xfield_mcp.catalog import CatalogNumber

        schema = dict(type="object", properties={"prompt": {"type": "string"}})
        rates = {"720p_portrait": CatalogNumber("0.08100000000000001"), "720p_square": "0.08"}
        rows = [dict(id="unknown", input_schema=schema,
                     pricing={"starting_at": "0.09", "price_per_second": rates, "account_id": 987654,
                              "private": "do not display", "https://private.invalid": 123456,
                              "token": "812345", "prompt": {"720p": "781234"}, "credits": 954321,
                              "description": "sensitive", "unit": "private"}),
                dict(id="conflict", input_schema=schema, pricing=dict(currency="USD", unit="request", amount=1),
                     tariff=dict(currency="USD", unit="request", amount=2)),
                dict(id="portrait", input_schema=schema, pricing=dict(currency="USD", unit="second", rates=rates))]
        with (panel.Panel(None, catalog_mode="simulate") as instance, channel(instance) as (send, receive),
              patch.object(server.simulation.SyntheticTransport, "request", return_value=Reply(200, {"data": rows}))):
            send("catalog")
            self.assertEqual(receive()["state"], "pending")
            result = catalog_result(send, receive)
        models = {row["id"]: row for row in result["catalogs"][0]["models"]}
        self.assertNotIn("price", models["unknown"])
        shape, = models["unknown"]["price_shape"]
        self.assertEqual(shape["fields"]["price_per_second"], "object")
        self.assertEqual(shape["numbers"]["price_per_second.720p_portrait"], "0.08100000000000001")
        self.assertEqual(shape["numbers"]["starting_at"], "0.09")
        self.assertEqual(set(shape["numbers"]), {"starting_at", "price_per_second.720p_portrait", "price_per_second.720p_square"})
        self.assertNotIn("price", models["conflict"])
        self.assertEqual(models["conflict"]["price_reason"], "conflict")
        self.assertEqual(models["portrait"]["price"]["rates"]["720p_square"], "0.08")
        for word in ("private", "sensitive", "account_id", "987654", "123456", "do not display"):
            self.assertNotIn(word, str(result))

    def test_first_check_without_profile_or_stdio(self):
        def exercise(instance, stop, run):
            with channel(instance) as (send, receive):
                send("view")
                self.assertEqual(receive(), dict(type="view", mode="simulate", catalog_only=True))
                for verb, fields in [("save_policy", {"values": {}, "action": ""}), ("submit", {}),
                                     ("review", {"plan_id": "x"}), ("catalog", {"path": "/queue"}),
                                     ("save_key", {"revision": "x", "key": "fixture"}), ("delete_key", {"revision": "x"})]:
                    send(verb, **fields)
                    self.assertEqual(receive()["state"], "INVALID_PANEL_REQUEST")
                send("catalog")
                self.assertEqual(receive()["state"], "pending")
                reply = catalog_result(send, receive)
                self.assertEqual(reply["state"], "ready")
                self.assertEqual([(c["kind"], c["state"]) for c in reply["catalogs"]], [("image", "ok"), ("video", "ok")])
                self.assertEqual([len(group["models"]) for group in reply["catalogs"]], [4, 6])
                models = {row["id"]: row for group in reply["catalogs"] for row in group["models"]}
                self.assertTrue(all(row["schema"] and row.get("price") for row in models.values()))
                self.assertEqual(models["qwen-image-edit-2511-nsfw"]["state"], "unmapped")
                self.assertIn("seedream-5.5-edit", models)
                self.assertEqual(models["seedream-5.5-edit"]["schema"]["properties"]["image_urls"]["maxItems"], 9)
                wan = models["wan-3.0-prime-uncensored"]
                self.assertEqual((wan["price"]["currency"], wan["price"]["unit"]), ("USD", "second"))
                self.assertEqual(set(wan["price"]["rates"]), {size + suffix for size in ("480p", "720p", "1080p")
                                                            for suffix in ("", "_square", "_portrait")})
                self.assertEqual(wan["price"]["rates"]["720p"], "0.081")
                self.assertTrue(all(row["state"] in ("unmapped", "simulation_only") for row in models.values()))
                self.assertIn("loras", models["pinkcherry-1.8"]["excluded"])
                self.assertEqual(models["minimax-h3-character-swap"]["state"], "simulation_only")
                self.assertIn("video_url", models["minimax-h3-character-swap"]["schema"]["required"])

        with (patch.object(sys, "argv", ["run.py", "--manual", "--catalog"]),
              patch.object(tray, "run_tray", side_effect=exercise) as menu,
              patch.object(live, "state_path", side_effect=AssertionError),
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

    def test_catalog_checks_revision_before_network_between_gets_and_before_delivery(self):
        for change, count in (("before", 0), ("before-write", 0), ("between", 1), ("delivery", 2), ("none", 2)):
            with self.subTest(change=change), self.isolated_state():
                sent = []
                entered, release = Event(), Event()
                synthetic = server.simulation.SyntheticTransport(None)
                key = "HnND3kFeUzz9AVbm"

                def factory(credential, *, catalog_only, catalog_credential_guard):
                    self.assertTrue(catalog_only)

                    def request(req, **kwargs):
                        self.assertTrue(credential() == key)
                        if change == "before-write":
                            entered.set()
                            self.assertTrue(release.wait(5))
                        with catalog_credential_guard() as current:
                            self.assertTrue(current == key)
                            sent.append((req.method, req.path))
                        if change == "between" and len(sent) == 1:
                            entered.set()
                            self.assertTrue(release.wait(5))
                        return synthetic.request(req, **kwargs)

                    return SimpleNamespace(request=request)

                with (patch("xfield_mcp.transport.HTTPTransport", factory),
                      panel.Panel(None, catalog_mode="live") as instance, channel(instance) as (send, receive),
                      panel.Panel(None, catalog_mode="live") as other, channel(other) as (write, read)):
                    send("view")
                    view = receive()
                    self.assertIn("connection", view)
                    empty = view["connection"]["revision"]
                    send("save_key", revision=empty, key=key)
                    revision = receive()["connection"]["revision"]

                    def rotate():
                        # Even re-saving the same key must invalidate prior checks.
                        write("save_key", revision=revision, key=key)
                        self.assertEqual(read()["state"], "saved")

                    for fields in ({}, {"revision": revision, "key": key}):
                        send("catalog", **fields)
                        self.assertEqual(receive()["state"], "INVALID_PANEL_REQUEST")
                    if change == "before":
                        rotate()
                    send("catalog", revision=revision)
                    immediate = receive()
                    if change != "before":
                        self.assertEqual(immediate["state"], "pending")
                    try:
                        if change in ("before-write", "between"):
                            self.assertTrue(entered.wait(3))
                            rotate()
                        elif change == "delivery":
                            instance.catalog_worker.submit(lambda: None).result(timeout=3)
                            rotate()
                    finally:
                        release.set()
                    result = catalog_result(send, receive) if immediate["state"] == "pending" else immediate
                    if change == "none":
                        self.assertEqual(result["state"], "ready")
                    else:
                        self.assertEqual(result, dict(type="catalog", state="changed", catalogs=[]))
                    self.assertEqual(sent, [("GET", f"/models?kind={kind}") for kind in ("image", "video")[:count]])


class OwnerConnection(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.project, self.state = root / "project", root / "state"
        self.project.mkdir()
        self.enterContext(patch.object(live, "state_path", return_value=self.state))
        self.enterContext(patch.object(live.HTTPTransport, "request", side_effect=AssertionError("no provider I/O")))

    def test_setup_opens_the_working_connection_without_a_file_or_stdio(self):
        def visit(web, stop, run):
            self.assertIsNone(run)
            with channel(web, authorize=False) as (send, recv):
                send("view")
                self.assertEqual(recv()["type"], "access_denied")
            with channel(web) as (send, recv):
                send("view")
                view = recv()
                self.assertNotIn("profile_action", view)
                self.assertEqual(view["connection"]["state"], "empty")
                self.assertFalse(view["policy"]["enabled"])
                self.assertEqual(view["policy"]["daily"], 0)
                send("import_profile", action=view["model_action"], content=json.dumps(contract()))
                self.assertEqual(recv()["state"], "INVALID_PANEL_REQUEST")

        with (patch.object(tray, "run_tray", side_effect=visit), patch.object(server, "run_stdio") as stdio,
              patch.object(live, "CatalogConnection") as standalone, patch.dict(sys.modules, {"tkinter": None})):
            server.setup(self.project)
        stdio.assert_not_called()
        standalone.assert_not_called()
        app = live.open_live(self.project)
        self.addCleanup(app.close)
        self.assertFalse(app.journal.policy().enabled)
        self.assertEqual(app.call("list_models", {"kind": "image"})["state"], "KEY_REQUIRED")

    def test_model_changes_revoke_consent_and_reject_stale_tabs(self):
        model = "krea2-gonzalomo-v4-snapshot"
        app = live.open_manual(self.project)
        self.addCleanup(app.close)
        second_app = live.open_live(self.project)
        self.addCleanup(second_app.close)
        key = "owner-only-synthetic-secret"
        with (app.journal.attempt_lease() as owner, panel.Panel(app) as web, panel.Panel(second_app) as second, channel(web) as (send, recv),
              channel(second) as (other, receive)):
            send("view")
            first = recv()
            self.assertEqual(first["connection"]["state"], "empty")
            self.assertNotIn(str(self.project), json.dumps(first))
            other("view")
            stale = receive()
            empty = stale["connection"]["revision"]
            send("save_key", revision=empty, key=key)
            saved = recv()
            self.assertEqual((saved["type"], saved["state"], saved["connection"]["state"]), ("connection", "saved", "saved"))
            self.assertNotIn(key, json.dumps(saved))
            other("delete_key", revision=empty)
            self.assertEqual(receive()["state"], "changed")
            other("set_model", action=stale["model_action"], model_id=model, enabled=False)
            self.assertEqual(receive()["type"], "error")
            send("view")
            view = recv()
            send("save_policy", action=view["policy_action"], values={"enabled": True, "daily": 100, "slots": 2})
            self.assertEqual(recv()["state"], "POLICY_SAVED")
            with app.journal.transaction() as db:
                db.execute("INSERT INTO waiting(plan_id,owner,model,amount,currency,expires_at,revision,op_key,generation) "
                           "VALUES(?,?,?,?,?,?,?,?,?)", ("a" * 32, owner, "model", "0.10", "USD", 2**32,
                                                        view["policy"]["revision"] + 1, "op", 0))
            send("view")
            view = recv()
            self.assertEqual(view["type"], "view", view)
            self.assertEqual(len(view["waiting"]), 1)
            self.assertTrue(view["policy"]["enabled"])
            self.assertIn(model, view["enabled_models"])
            action = view["model_action"]
            other("view")
            second_action = receive()["model_action"]
            send("set_model", action=action, model_id=model, enabled=False)
            self.assertEqual(recv(), dict(type="receipt", state="MODEL_UPDATED"))
            other("set_model", action=second_action, model_id=model, enabled=True)
            self.assertEqual(receive()["type"], "error")
            send("view")
            view = recv()
            self.assertNotIn(model, view["enabled_models"])
            self.assertTrue(view["policy"]["enabled"])
            self.assertEqual(view["effective_slots"], 2)
            self.assertEqual(view["waiting"], [])
            self.assertNotEqual(view["connection"]["revision"], saved["connection"]["revision"])
            self.assertEqual(view["connection"]["key_version"], saved["connection"]["key_version"])
            send("delete_key", revision=view["connection"]["revision"])
            deleted = recv()
            self.assertEqual((deleted["state"], deleted["connection"]["state"]), ("deleted", "empty"))
            self.assertNotEqual(deleted["connection"]["key_version"], saved["connection"]["key_version"])
            self.assertNotEqual(deleted["connection"]["revision"], empty)
        self.assertEqual(app.call("list_models", {"kind": "image"})["state"], "KEY_REQUIRED")
        self.assertFalse(self.state.with_name("state.catalog.dpapi").exists())

    def test_missing_or_invalid_contract_keeps_recovery_open_but_blocks_submit(self):
        profile = contract()
        raw = json.dumps(profile)
        live.provision_bytes(self.state, self.project, raw.encode())
        app = live.open_live(self.project)
        self.addCleanup(app.close)
        app.adapter.connection.save_key("fixture-profile-recovery")
        target = self.state / "contract.json"
        binding, journal = (self.state / "binding.json").read_bytes(), app.journal.identity
        row = dict(id=MODEL, input_schema=profile["maps"][MODEL]["schema"], pricing=dict(
            currency="USD", unit="request", rates={"": "0.10"}, expires_at=profile["access_until"]))

        with panel.Panel(app) as web, channel(web) as (send, recv):
            for damage in (None, b"invalid contract fixture"):
                with self.subTest(damage=damage):
                    target.write_bytes(raw.encode())
                    app.journal.save_policy(replace(app.journal.policy(), enabled=True, daily=100, create=100,
                                                    currency="USD", slots=2))
                    with patch.object(live.HTTPTransport, "request", return_value=Reply(200, {"data": [row]})):
                        plan = app.call("prepare", dict(model_id=MODEL, operation="image.generate", prompt="Fixture",
                                                        references=[], parameters={}, ceiling="1.00", currency="USD"))
                    self.assertEqual(plan["state"], "PREPARED", plan)
                    pid = plan["plan_id"]
                    app.owner_decision(pid, plan["fingerprint"], True)
                    if damage is None:
                        target.unlink()
                    else:
                        target.write_bytes(damage)
                    send("view")
                    view = recv()
                    self.assertEqual(view["type"], "view", view)
                    self.assertEqual(view["profile_error"], "UNVERIFIED_PROFILE")
                    self.assertEqual(view["effective_slots"], 0)
                    self.assertEqual([item["plan_id"] for item in view["waiting"]], [pid])
                    queue = app.call("list_jobs", {})
                    self.assertEqual((queue["state"], queue["profile_error"], queue["effective_slots"]),
                                     ("JOBS", "UNVERIFIED_PROFILE", 0))
                    self.assertEqual(app.call("submit", {"plan_id": pid})["state"], "PLAN_CHANGED")
                    self.assertNotIn("model_action", view)
                    send("import_profile", action="stale", content=raw)
                    self.assertEqual(recv()["state"], "INVALID_PANEL_REQUEST")
                    self.assertEqual(app.call("list_jobs", {})["effective_slots"], 0)
                    self.assertEqual((self.state / "binding.json").read_bytes(), binding)
                    self.assertEqual(app.journal.identity, journal)

    def test_broken_connection_requires_current_revision_for_repair(self):
        live.provision_bytes(self.state, self.project, json.dumps(contract()).encode())
        app = live.open_live(self.project)
        self.addCleanup(app.close)
        target = self.state / "key.dpapi"
        with panel.Panel(app) as web, channel(web) as (send, recv):
            for verb, outcome, state in (("save_key", "saved", "saved"), ("delete_key", "deleted", "empty")):
                with self.subTest(verb=verb):
                    damaged = b"first damaged fixture"
                    target.write_bytes(damaged)
                    send("view")
                    broken = recv()["connection"]
                    self.assertEqual(broken["state"], "broken")
                    self.assertEqual(app.call("list_models", {"kind": "image"})["state"], "KEY_REQUIRED")
                    target.write_bytes(b"second damaged fixture")
                    fields = {"key": "fixture-replacement"} if verb == "save_key" else {}
                    send(verb, revision=broken["revision"], **fields)
                    changed = recv()
                    self.assertEqual((changed["type"], changed["state"], changed["connection"]["state"]),
                                     ("connection", "changed", "broken"))
                    send(verb, revision=changed["connection"]["revision"], **fields)
                    result = recv()
                    self.assertEqual((result["type"], result["state"], result["connection"]["state"]),
                                     ("connection", outcome, state))

    def test_unavailable_live_key_storage_refuses_both_mutations(self):
        live.provision_bytes(self.state, self.project, json.dumps(contract()).encode())
        app = live.open_live(self.project)
        self.addCleanup(app.close)
        target = self.state / "key.dpapi"
        target.mkdir()  # The exact key path cannot be opened as an ordinary pinned file.
        revision = app.journal.policy().revision
        with panel.Panel(app) as web, channel(web) as (send, recv):
            send("view")
            status = recv()["connection"]
            self.assertEqual(status["state"], "unavailable")
            for verb, fields in (("save_key", {"key": "fixture-replacement"}), ("delete_key", {})):
                send(verb, revision=status["revision"], **fields)
                self.assertEqual(recv(), dict(type="connection", state="error", connection=status))
        self.assertTrue(target.is_dir())
        self.assertEqual(app.journal.policy().revision, revision)

    def test_large_frames_are_rejected_even_on_first_launch(self):
        app = live.open_manual(self.project)
        self.addCleanup(app.close)
        # Only send the bytes needed to reject the length. Unread trailing
        # bytes can cause a TCP reset on Windows before the close frame arrives.
        with panel.Panel(app) as web:
            for header in (b"\x81\xfe" + struct.pack("!H", panel.SAVE_KEY_FRAME_LIMIT + 1), b"\x81\xff"):
                with self.subTest(header=header), channel(web, raw_socket=True) as (_, _, sock):
                    sock.sendall(header)
                    with sock.makefile("rb") as stream:
                        self.assertEqual(stream.read(4), b"\x88\x02\x03\xea")

    def test_disabled_model_remains_selectable_but_unknown_and_preview_models_do_not(self):
        app = live.open_manual(self.project)
        self.addCleanup(app.close)
        app.adapter.connection.save_key("synthetic-owner-credential")
        transport = simulation.SyntheticTransport(None)
        model = "krea2-gonzalomo-v4-snapshot"
        transport.maps["future-model"] = transport.maps[model]
        with (patch("xfield_mcp.transport.HTTPTransport", return_value=transport),
              panel.Panel(app) as web, channel(web) as (send, recv)):
            send("view")
            send_action = recv()["model_action"]
            send("set_model", action=send_action, model_id=model, enabled=False)
            self.assertEqual(recv()["state"], "MODEL_UPDATED")
            send("catalog")
            self.assertEqual(recv()["state"], "pending")
            result = catalog_result(send, recv)
            rows = {m["id"]: m for group in result["catalogs"] for m in group["models"]}
            self.assertEqual(sum(m["selectable"] for m in rows.values()), 9)
            self.assertTrue(rows[model]["selectable"])
            self.assertFalse(rows[model]["enabled"])
            self.assertTrue(rows["qwen-image-edit-2511-nsfw"]["enabled"])
            for name in ("future-model", "minimax-h3-character-swap"):
                self.assertFalse(rows[name]["selectable"])
                self.assertTrue(rows[name]["reason"])
                send("view")
                send("set_model", action=recv()["model_action"], model_id=name, enabled=True)
                self.assertEqual(recv()["type"], "error")

    def test_bad_live_verb_does_not_close_the_channel(self):
        live.provision_bytes(self.state, self.project, json.dumps(contract()).encode())
        app = live.open_live(self.project)
        self.addCleanup(app.close)
        with panel.Panel(app) as web, channel(web) as (send, recv):
            send(["view"])
            self.assertEqual(recv()["state"], "INVALID_PANEL_REQUEST")
            send("view")
            self.assertEqual(recv()["type"], "view")


class SessionAccess(Rig, unittest.TestCase):
    def test_changed_quote_is_visible_before_renewing_consent(self):
        plan = self.prepare(QWEN, references=["blue.png"], ceiling="0.10")
        with panel.Panel(self.app) as instance, channel(instance) as (send, receive):
            self.approve(plan)
            self.transport.maps[QWEN] = replace(self.transport.maps[QWEN], rates=(("", "0.11"),))
            self.assertEqual(self.submit(plan)["state"], "PRICE_CHANGED")
            send("view")
            row, = receive()["plans"]
            send("review", plan_id=plan["plan_id"])
            review = receive()
            for entry in (row, review):
                self.assertEqual((entry["previous_amount"], entry["amount"]), ("0.10", "0.11"))
            self.assertEqual(review["blocked"], "PRICE_LIMIT")
            self.assertEqual(self.transport.count("POST"), 0)

    def test_job_controls_lookup_receipt_and_verified_output(self):
        job = self.complete(self.prepare())
        with panel.Panel(self.app) as instance, channel(instance) as (send, receive):
            def inspect():
                send("inspect_job", job_id=job["job_id"])
                response = receive()
                self.assertEqual(response["type"], "job")
                self.assertEqual(response["request_id"], job["request_id"])
                return response

            details = inspect()
            self.assertIn("fetch", details["commands"])
            self.assertNotIn("open", details["commands"])
            send("job_action", action=details["action"], command="submit")
            self.assertEqual(receive()["type"], "error")
            send("job_action", action=inspect()["action"], command="fetch")
            self.assertEqual(receive()["state"], "FETCHED")
            token = inspect()["action"]
            send("job_action", action=token, command="charge", value="0,17")
            self.assertEqual(receive()["state"], "CHARGE_SAVED")
            send("job_action", action=token, command="charge", value="0,18")
            self.assertEqual(receive()["state"], "STALE_ACTION")
            current = inspect()
            self.assertEqual(current["charged_units"], 17)
            self.assertNotIn("charge", current["commands"])
            self.assertIn("open", current["commands"])
            with patch("os.startfile") as launch:
                send("job_action", action=current["action"], command="open")
                self.assertEqual(receive()["state"], "OPENED")
                self.assertEqual(launch.call_args.args[0].parent, self.root / "outputs")
                launch.call_args.args[0].write_bytes(b"not an image")
                send("job_action", action=inspect()["action"], command="open")
                self.assertEqual(receive()["type"], "error")
                self.assertEqual(launch.call_count, 1)
            self.assertEqual(self.transport.count("POST"), 1)

    def test_job_controls_are_bound_to_current_tab_and_job(self):
        plan = self.prepare()
        self.approve(plan)
        job = self.submit(plan)
        with panel.Panel(self.app) as instance, channel(instance) as (send, receive), channel(instance) as (other, read):
            send("inspect_job", job_id=job["job_id"])
            details = receive()
            self.assertIn("cancel", details["commands"])
            other("job_action", action=details["action"], command="cancel")
            self.assertEqual(read()["state"], "STALE_ACTION")
            self.now += 2
            self.assertEqual(self.observe(job)["state"], "IN_QUEUE")
            send("job_action", action=details["action"], command="cancel")
            self.assertEqual(receive()["state"], "STALE_ACTION")
            send("inspect_job", job_id=job["job_id"])
            send("job_action", action=receive()["action"], command="cancel")
            self.assertEqual(receive()["state"], "CANCEL_REQUESTED")
            send("inspect_job", job_id=job["job_id"])
            self.assertNotIn("cancel", receive()["commands"])

    def test_http_reply_is_not_a_catalog_success_or_a_connection_failure(self):
        profile = SimpleNamespace(maps={}, allowed=set(), hosts=frozenset())
        connection = SimpleNamespace(check_ready=lambda: (profile, "A"), credential=lambda: "fixture-only")
        for response in (Reply(200, {"data": {}}), Reply(429, None)):
            client = SimpleNamespace(request=lambda *args, **kwargs: response, api_responded=True)
            with (self.subTest(status=response.status), patch.object(self.app.adapter, "connection", connection),
                  patch("xfield_mcp.transport.HTTPTransport", return_value=client), panel.Panel(self.app) as instance,
                  channel(instance) as (send, receive)):
                send("catalog")
                self.assertEqual(receive()["state"], "pending")
                result = catalog_result(send, receive)
                self.assertEqual([c["state"] for c in result["catalogs"]], ["error", "error"])
                self.assertIs(result.get("api_responded"), True)

    def test_direct_results_do_not_need_a_delivery_probe_to_read_catalogs(self):
        profile = SimpleNamespace(maps=self.transport.maps, allowed=set(self.transport.maps), hosts=None)
        connection = SimpleNamespace(check_ready=lambda: (profile, "A"), credential=lambda: "fixture-only")
        client = SimpleNamespace(request=self.transport.request)
        with (patch.object(self.app.adapter, "connection", connection),
              patch("xfield_mcp.transport.HTTPTransport", return_value=client), panel.Panel(self.app) as instance,
              channel(instance) as (send, receive)):
            send("catalog")
            self.assertEqual(receive()["state"], "pending")
            result = catalog_result(send, receive)
            self.assertEqual(result["state"], "ready")
            self.assertEqual([group["state"] for group in result["catalogs"]], ["ok", "ok"])
            self.assertEqual(result["delivery"], [])

    def test_only_profile_hosts_are_probed_and_results_are_private(self):
        profile = SimpleNamespace(maps=self.transport.maps, allowed=set(self.transport.maps),
                                  hosts=frozenset({"a.invalid", "b.invalid"}))
        connection = SimpleNamespace(check_ready=lambda: (profile, "A"), credential=lambda: "fixture-only")
        probes = []

        def probe(host, *, timeout, cancelled):
            probes.append(host)
            if host == "b.invalid":
                raise TimeoutError("private route")

        transport = SimpleNamespace(request=self.transport.request, probe_delivery=probe)
        with (patch.object(self.app.adapter, "connection", connection),
              patch("xfield_mcp.transport.HTTPTransport", return_value=transport), panel.Panel(self.app) as instance,
              channel(instance) as (send, receive), channel(instance) as (other, read)):
            send("catalog", host="c.invalid")
            self.assertNotEqual(receive().get("state"), "pending")
            self.assertFalse(probes)
            send("catalog")
            self.assertEqual(receive()["state"], "pending")
            result = catalog_result(send, receive)
            self.assertEqual(result["state"], "ready")
            self.assertEqual(probes, ["a.invalid", "b.invalid"])
            self.assertEqual(result["delivery"], ["ok", "network"])
            for private in (".invalid", "private route", "fixture-only"):
                self.assertNotIn(private, str(result))
            other("catalog_status")
            self.assertNotIn("delivery", read())

    def test_profile_interruption_never_reports_partial_probe_as_complete(self):
        profile = SimpleNamespace(maps=self.transport.maps, allowed=set(self.transport.maps),
                                  hosts=frozenset({"a.invalid", "b.invalid"}))
        probes = []
        interrupted = Event()

        def ready():
            if interrupted.is_set():
                interrupted.clear()
                raise Fault("SESSION_ENDED")
            return profile, "A"

        def probe(host, *, timeout, cancelled):
            probes.append(host)
            interrupted.set()

        connection = SimpleNamespace(check_ready=ready, credential=lambda: "fixture-only")
        transport = SimpleNamespace(request=self.transport.request, probe_delivery=probe)
        with (patch.object(self.app.adapter, "connection", connection),
              patch("xfield_mcp.transport.HTTPTransport", return_value=transport), panel.Panel(self.app) as instance,
              channel(instance) as (send, receive)):
            send("catalog")
            self.assertEqual(receive()["state"], "pending")
            result = catalog_result(send, receive)
            self.assertEqual(probes, ["a.invalid"])
            self.assertEqual(result["state"], "changed")
            self.assertFalse(result["catalogs"])
            self.assertNotIn("delivery", result)

    def test_profile_change_invalidates_pending_catalog_even_after_rotation_back(self):
        for change in ("key", "revision", "after-read"):
            with self.subTest(change=change):
                sent, version = [], ["A"]
                profile = SimpleNamespace(maps=self.transport.maps, allowed=set(self.transport.maps), hosts=frozenset())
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

    def test_pausing_or_reenabling_an_old_profile_preserves_operation_caps(self):
        journal = self.app.journal
        journal.save_policy(replace(journal.policy(), daily=500, create=100, edit=0, video=0))
        journal.update_connection(journal.policy().revision, lambda: None)
        with panel.Panel(self.app) as web, channel(web) as (send, recv):
            for patch_values in ({"enabled": True}, {"paused": True}, {"daily": 0, "enabled": False}):
                send("view")
                send("save_policy", action=recv()["policy_action"], values=patch_values)
                self.assertEqual(recv()["state"], "POLICY_SAVED")
                saved = journal.policy()
                self.assertEqual((saved.create, saved.edit, saved.video), (100, 0, 0))

    def test_equal_amounts_are_not_consent_to_a_shared_budget(self):
        journal = self.app.journal
        journal.save_policy(replace(journal.policy(), daily=500, create=100, edit=100, video=100))
        with panel.Panel(self.app) as web, channel(web) as (send, recv):
            for daily in (100, 500):
                send("view")
                send("save_policy", action=recv()["policy_action"], values={"daily": daily})
                self.assertEqual(recv()["state"], "POLICY_SAVED")
                saved = journal.policy()
                self.assertEqual((saved.daily, saved.create, saved.edit, saved.video), (daily, 100, 100, 100))
            send("view")
            send("save_policy", action=recv()["policy_action"], values={"daily": 100}, shared_budget=True)
            self.assertEqual(recv()["state"], "POLICY_SAVED")
            journal.update_connection(journal.policy().revision, lambda: None)
            send("view")
            send("save_policy", action=recv()["policy_action"], values={"daily": 500})
            self.assertEqual(recv()["state"], "POLICY_SAVED")
            self.assertEqual(journal.policy().video, 500)

    def test_prior_currency_can_be_paused_and_disabled_without_converting_history(self):
        journal = self.app.journal
        self.complete(self.prepare())
        with journal.transaction() as db:
            db.execute("UPDATE settings SET currency='EUR'")
            db.execute("UPDATE jobs SET currency='EUR'")
        with panel.Panel(self.app) as web, channel(web) as (send, recv):
            for values in ({"paused": True}, {"daily": 0, "enabled": False}):
                send("view")
                send("save_policy", action=recv()["policy_action"], values=values)
                self.assertEqual(recv()["state"], "POLICY_SAVED")
                self.assertEqual(journal.policy().currency, "EUR")
                self.assertFalse(journal.policy().enabled)

    def test_receipt_cannot_change_reservations_during_a_live_write(self):
        job = self.complete(self.prepare())
        with panel.Panel(self.app) as web, channel(web) as (send, recv):
            send("inspect_job", job_id=job["job_id"])
            token = recv()["action"]
            connection = SimpleNamespace(owner_guard=lambda: live._profile_lock(self.root))
            with patch.object(self.app.adapter, "connection", connection), live._profile_lock(self.root):
                send("job_action", action=token, command="charge", value="0.70")
                self.assertEqual(recv()["state"], "PROFILE_BUSY")
            self.assertIsNone(self.app.journal.get(job["job_id"])["charged_units"])

    def test_policy_patch_derives_legacy_fields_and_rejects_old_tab_and_fields(self):
        self.app.journal.save_policy(replace(self.app.journal.policy(), wait=30, video=70))
        with panel.Panel(self.app) as server, channel(server) as (send, recv), channel(server) as (old, old_recv):
            old("view")
            stale = old_recv()
            send("view")
            view = recv()
            send("save_policy", values={"daily": 501}, action=view["policy_action"], shared_budget=True)
            self.assertEqual(recv()["state"], "POLICY_SAVED")
            old("save_policy", values={"daily": 502}, action=stale["policy_action"])
            self.assertEqual(old_recv()["state"], "POLICY_CONFLICT")
            send("view")
            saved = recv()
            self.assertEqual(saved["policy"], view["policy"] | dict(daily=501, create=501, edit=501, video=501,
                                                                    shared_budget=True, separate_limits=False,
                                                                    wait=600, currency="USD", revision=view["policy"]["revision"] + 1))
            send("save_policy", values={"edit": 4}, action=saved["policy_action"])
            self.assertEqual(recv()["state"], "STALE_ACTION")

    def test_tray_launch_failure_revokes_only_the_failed_opening(self):
        stop, launches, stderr = Event(), [], StringIO()

        def menu(_, actions, ready):
            ready.put(0)  # No interactive desktop is required to drive the tray loop.
            for command in (1, 1, 3):
                actions.put(command)
            if not stop.wait(5):
                stop.set()
                raise AssertionError("Tray did not complete the test menu commands")

        def startfile(url):
            launches.append(url)
            if len(launches) == 1:
                raise OSError(2, "fake shell failure", url)

        with (panel.Panel(self.app) as server, patch.object(tray, "_menu", menu),
              patch.object(tray.os, "startfile", startfile), patch.dict(sys.modules, {"tkinter": None}),
              redirect_stderr(stderr)):
            unrelated = server.open_url()
            tray.run_tray(server, stop, Future())
            self.assertEqual(stderr.getvalue(), "")
            self.assertEqual(len(launches), 2)
            self.assertTrue(launches[0] != launches[1])
            for url, expected in zip([*launches, unrelated], ("access_denied", "ready", "ready")):
                with channel(server, authorize=False) as (send, recv):
                    send("open", token=urlsplit(url).fragment.removeprefix("open="))
                    self.assertEqual(recv()["type"], expected)

    def test_tray_releases_native_loop_when_stdio_ends(self):
        ended, stop, run = Event(), Event(), Future()

        def menu(_, actions, ready):
            ready.put(42)
            run.set_result(None)
            self.assertTrue(ended.wait(2))

        def post(hwnd, command, *_):
            self.assertEqual(hwnd, 42)
            if command == tray.win32con.WM_CLOSE:
                ended.set()

        with (patch.object(tray, "_menu", menu), patch.object(tray.win32gui, "IsWindow", return_value=True),
              patch.object(tray.win32gui, "PostMessage", side_effect=post), patch.dict(sys.modules, {"tkinter": None})):
            tray.run_tray(SimpleNamespace(session="fixture"), stop, run)
        self.assertTrue(stop.is_set())
        self.assertTrue(ended.is_set())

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
