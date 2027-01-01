import base64
import ctypes
import json
import os
import subprocess
import unittest
from dataclasses import replace
from io import BytesIO
from unittest.mock import patch

import av
from PIL import Image

from tests.test_contract import I2V, QWEN, Rig, png
from xfield_mcp import simulation
from xfield_mcp.adapter import Download, MediaMap, Reply
from xfield_mcp.common import Fault, canonical
from xfield_mcp.files import INPUT_LIMIT
from xfield_mcp.live import read_contract


H3 = "minimax-h3-character-swap"
EDITS = ("seedream-5.5-edit", "wan-2.7-edit")


def character_swap(rig):
    schema = simulation._schema(dict(duration=simulation._integer(4, 30, 5)), "image_urls", 3)
    schema["properties"]["video_url"] = dict(type="string", pattern=r"^data:video/mp4;base64,")
    schema["required"].append("video_url")
    mapping = MediaMap("video", "video.generate", schema, "image_urls", 1, 3)
    rig.transport.maps[H3] = rig.app.adapter.maps[H3] = mapping
    rig.app.adapter.allowed |= {H3}
    clip = simulation._media("video")[1]
    (rig.root / "inputs" / "clip.mp4").write_bytes(clip)
    return clip


class Files(Rig, unittest.TestCase):
    def swap(self, **fields):
        args = dict(operation="video.generate", references=["clip.mp4", "red.png"])
        return self.prepare(H3, **(args | fields))

    def test_image_edit_live_map_and_prepare_apply_model_and_schema_bounds(self):
        from tests.test_live import contract

        schema = simulation._schema({}, "image_urls", 9)
        profile = contract()
        row = next(iter(profile["maps"].values()))
        row.update(operation="image.edit", schema=schema, ref_field="image_urls", ref_min=1, ref_max=9)
        refs = ["red.png"] * 9
        mapping = MediaMap("image", "image.edit", schema, "image_urls", 1, 9)
        for model in (*EDITS, QWEN):
            with self.subTest(model=model):
                profile.update(maps={model: row}, allowed_models=[model])
                if model == QWEN:
                    with self.assertRaisesRegex(Fault, "UNVERIFIED_PROFILE"):
                        read_contract(canonical(profile))
                else:
                    self.assertEqual(read_contract(canonical(profile)).maps[model].ref_max, 9)
                self.transport.maps[model] = self.app.adapter.maps[model] = mapping
                self.app.adapter.allowed |= {model}
                plan = self.prepare(model, operation="image.edit", references=refs)
                self.assertEqual(plan["state"], "INVALID_INPUT" if model == QWEN else "PREPARED", plan)
        narrow = simulation._schema({}, "image_urls", 4)
        self.transport.maps[EDITS[0]] = self.app.adapter.maps[EDITS[0]] = replace(mapping, schema=narrow)
        self.assertEqual(self.prepare(EDITS[0], operation="image.edit", references=refs)["state"], "INVALID_INPUT")
        self.assertEqual(self.call("describe_model", model_id=EDITS[0])["references"]["maximum"], 4)

    def test_character_swap_binds_pinned_mp4_and_image_bytes_to_consent(self):
        clip = character_swap(self)
        plan = self.swap()
        self.assertEqual(plan["state"], "PREPARED", plan)
        self.assertEqual(plan["settings"]["duration"], 5)
        self.assertNotIn("video_url", plan["settings"])
        body = json.loads(self.app.plans[plan["plan_id"]].snapshot.body)
        self.assertEqual(body["video_url"], "data:video/mp4;base64," + base64.b64encode(clip).decode("ascii"))
        self.assertEqual(len(body["image_urls"]), 1)
        description = self.call("describe_model", model_id=H3)
        self.assertEqual(description["references"], dict(field="image_urls", minimum=1, maximum=3,
            video=dict(field="video_url", position=1, required=True, extension=".mp4", mime="video/mp4",
                       maximum_bytes=INPUT_LIMIT), image_start_position=2, simulation_only=True))
        self.approve(plan)
        (self.root / "inputs" / "clip.mp4").write_bytes(clip[:-1] + bytes([clip[-1] ^ 1]))
        self.assertEqual(self.submit(plan)["state"], "PLAN_CHANGED")
        self.assertEqual(self.transport.count("POST"), 0)

    def test_character_swap_rejects_urls_wrong_roles_sizes_and_invalid_duration(self):
        clip = character_swap(self)
        inputs = self.root / "inputs"
        (inputs / "fake.mp4").write_bytes(png("red"))
        (inputs / "broken.mp4").write_bytes(clip[:48])
        (inputs / "video.png").write_bytes(clip)
        with (inputs / "large.mp4").open("wb") as stream:
            stream.truncate(INPUT_LIMIT + 1)
        for options in (
            dict(references=["clip.mp4"]), dict(references=["clip.mp4"] + ["red.png"] * 4),
            dict(references=["red.png", "clip.mp4"]), dict(references=["https://example.invalid/c.mp4", "red.png"]),
            dict(references=["fake.mp4", "red.png"]), dict(references=["broken.mp4", "red.png"]),
            dict(references=["large.mp4", "red.png"]), dict(references=["clip.mp4", "video.png"]),
            dict(parameters={"video_url": "https://example.invalid/c.mp4"}),
            dict(parameters={"image_urls": ["https://example.invalid/a.png"]}),
            *(dict(parameters={"duration": invalid}) for invalid in (3, 31, 4.5, True, "5")),
        ):
            with self.subTest(options=options):
                self.assertIn(self.swap(**options)["state"], {"INVALID_INPUT", "UNSAFE_FILE"})
        for duration in (4, 30):
            plan = self.swap(parameters={"duration": duration}, references=["clip.mp4", "red.png", "blue.png", "red.png"])
            self.assertEqual(plan["state"], "PREPARED", plan)
        self.assertEqual(self.transport.count("POST"), 0)

    def test_character_swap_is_blocked_in_live_before_checking_connection(self):
        with patch.object(self.app.adapter, "connection", object()):
            self.assertEqual(self.swap()["state"], "VIDEO_INPUT_SIMULATION_ONLY")
        self.assertEqual(self.transport.count("GET"), 0)
        self.assertEqual(self.transport.count("POST"), 0)
        character_swap(self)
        self.app.adapter.catalog("video")
        with patch.object(self.app.adapter, "connection", object()):
            model = self.app.adapter.describe(H3)
        self.assertEqual((model["available"], model["reason"], model["stale"]),
                         (False, "VIDEO_INPUT_SIMULATION_ONLY", False))

    def test_prepare_and_submit_leave_inputs_intact(self):
        inputs = self.root / "inputs"
        before = {path.name: path.read_bytes() for path in inputs.iterdir()}
        self.complete(self.prepare(QWEN, references=["red.png", "blue.png"]))
        self.assertEqual({path.name: path.read_bytes() for path in inputs.iterdir()}, before)

    def test_fetch_retry_after_and_attempt_limit_preserve_job_id(self):
        job = self.complete(self.prepare())
        rid, jid = job["request_id"], job["job_id"]
        path = f"/requests/{rid}"
        self.transport.replies["GET", path] = Reply(429, {}, retry_after=41)
        first = self.call("fetch", job_id=jid)
        self.assertEqual(first["state"], "RETRY_LATER")
        self.assertEqual(first["retry_at"], self.now + 41)
        self.assertEqual(first["request_id"], rid)
        self.assertIn("fetch", first["next_action"])
        self.now += 40
        self.assertEqual(self.call("fetch", job_id=jid)["state"], "RETRY_LATER")
        self.assertEqual(self.transport.count("GET", path), 1)
        for attempt in range(5):
            self.now += 41
            self.transport.replies["GET", path] = Reply(503, {})
            response = self.call("fetch", job_id=jid)
            self.assertEqual(response["state"], "WAIT_TIMEOUT" if attempt == 4 else "RETRY_LATER")
            self.assertEqual(response["request_id"], rid)
        self.assertEqual(self.transport.count("GET", path), 6)
        self.now += 41
        self.assertEqual(self.call("fetch", job_id=jid)["state"], "FETCHED")
        self.assertEqual(self.transport.count("POST"), 1)

    def test_expired_link_refresh_checks_the_original_fetch_deadline(self):
        for elapsed, expected in ((599, "FETCHED"), (601, "WAIT_TIMEOUT")):
            with self.subTest(elapsed=elapsed):
                job = self.complete(self.prepare(prompt=f"fetch boundary {elapsed}"))
                jid, rid = job["job_id"], job["request_id"]
                path = f"/requests/{rid}"
                start = self.now
                self.transport.replies["GET", path] = Reply(503, {})
                self.assertEqual(self.call("fetch", job_id=jid)["state"], "RETRY_LATER")
                self.now = start + 599
                download = self.transport.download

                def expires_after_get(url, **kwargs):
                    result = download(url, **kwargs)
                    self.now = start + elapsed
                    return result

                self.transport.next_download = Download(403, "", None, ())
                with patch.object(self.transport, "download", side_effect=expires_after_get):
                    reply = self.call("fetch", job_id=jid)
                self.assertEqual(reply["state"], expected)
                self.assertEqual((reply["job_id"], reply["request_id"]), (jid, rid))
                self.assertEqual(self.transport.count("GET", path), 3 if elapsed < 600 else 2)
                if elapsed >= 600:
                    self.assertEqual(self.call("fetch", job_id=jid)["state"], "FETCHED")
        self.assertEqual(self.transport.count("POST"), 2)

    def test_fetch_does_not_retry_permanent_metadata_errors(self):
        job = self.complete(self.prepare())
        path = f"/requests/{job['request_id']}"
        for code, expected in ((400, "CHECK_INPUT"), (403, "CHECK_ACCESS"), (404, "REQUEST_NOT_FOUND")):
            with self.subTest(code=code):
                before = self.transport.count("GET", path)
                self.transport.replies["GET", path] = Reply(code, {})
                result = self.call("fetch", job_id=job["job_id"])
                self.assertEqual(result["state"], expected)
                self.assertEqual(result["request_id"], job["request_id"])
                self.assertNotIn("отмену", result["message"])
                self.assertNotIn("новый план", result["next_action"])
                self.assertEqual(self.transport.count("GET", path), before + 1)

    def test_delivery_get_obeys_retry_after(self):
        job = self.complete(self.prepare())
        path = f"/requests/{job['request_id']}"
        self.transport.next_download = Download(503, "", None, (), retry_after=52)
        got = self.call("fetch", job_id=job["job_id"])
        self.assertEqual(got["state"], "RETRY_LATER")
        self.assertEqual(got["retry_at"], self.now + 52)
        self.now += 51
        self.assertEqual(self.call("fetch", job_id=job["job_id"])["state"], "RETRY_LATER")
        self.assertEqual(self.transport.count("GET", path), 1)
        self.now += 1
        self.assertEqual(self.call("fetch", job_id=job["job_id"])["state"], "FETCHED")

    def test_fetch_rejects_decodable_non_mp4_and_damaged_mp4(self):
        for kind in ("mov", "3gp", "damaged"):
            with self.subTest(kind=kind):
                job = self.complete(self.prepare(I2V, prompt=kind, references=["red.png"]))
                out = BytesIO()
                with av.open(out, "w", format="mp4" if kind == "damaged" else kind) as container:
                    stream = container.add_stream("mpeg4", rate=10)
                    stream.width, stream.height, stream.pix_fmt = 16, 16, "yuv420p"
                    container.mux(stream.encode(av.VideoFrame.from_image(Image.new("RGB", (16, 16)))))
                    container.mux(stream.encode())
                body = out.getvalue()
                if kind == "damaged":
                    body = body[:48]
                else:
                    with av.open(BytesIO(body), format="mp4") as container:
                        self.assertIsNotNone(next(container.decode(video=0)))
                self.transport.next_download = Download(200, "video/mp4", None, (body,))
                self.assertEqual(self.call("fetch", job_id=job["job_id"])["state"], "INVALID_RESULT")
                self.assertEqual(list((self.root / "outputs").iterdir()), [])

    def test_fetch_stream_limits_without_content_length(self):
        job = self.complete(self.prepare())
        body = png("red")
        with patch("xfield_mcp.files.IMAGE_LIMIT", len(body)):
            self.transport.next_download = Download(200, "image/png", None, (body, b"x"))
            self.assertEqual(self.call("fetch", job_id=job["job_id"])["state"], "INVALID_RESULT")
        with patch("xfield_mcp.files.time.monotonic", side_effect=(100, 219, 220)):
            self.transport.next_download = Download(200, "image/png", None, (body[:24], body[24:]))
            self.assertEqual(self.call("fetch", job_id=job["job_id"])["state"], "INVALID_RESULT")
        self.assertEqual(list((self.root / "outputs").iterdir()), [])

    def test_windows_names_links_and_junctions_fail_before_post(self):
        outside = self.root / "outputs" / "private.png"
        outside.write_bytes(png("white"))
        inputs = self.root / "inputs"
        os.link(outside, inputs / "hard.png")
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(inputs / "junction"), str(outside.parent)],
                       check=True, capture_output=True)
        for path in ("../outputs/private.png", str(outside), r"\\host\share\x.png", "red.png:stream",
                     "red.png.", "red.png ", "NUL.png", "COM¹.png", "JUNCTION/private.png", "hard.png",
                     "https://invalid.test/x.png", "red.png/another.png", "RED.PNG "):
            with self.subTest(path=path):
                self.assertEqual(self.prepare(QWEN, references=[path])["state"], "UNSAFE_FILE")
        self.assertEqual(self.transport.count("POST"), 0)

    def test_windows_symbolic_link_to_file_is_rejected(self):
        outside = self.root / "outputs" / "private.png"
        outside.write_bytes(png("white"))
        try:
            os.symlink(outside, self.root / "inputs" / "link.png")
        except OSError as exc:
            if exc.winerror == 1314:
                self.skipTest("Windows runner lacks SeCreateSymbolicLinkPrivilege (junction tested separately)")
            raise
        self.assertEqual(self.prepare(QWEN, references=["link.png"])["state"], "UNSAFE_FILE")
        self.assertEqual(self.transport.count("POST"), 0)

    def test_substituted_parent_and_file_block_approved_plan(self):
        inputs = self.root / "inputs"
        folder = inputs / "sub"
        folder.mkdir()
        (folder / "ref.png").write_bytes(png("red"))
        plan = self.prepare(QWEN, references=["sub/ref.png"])
        self.approve(plan)
        moved = self.root / "outputs" / "moved"
        folder.rename(moved)
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(folder), str(moved)],
                       check=True, capture_output=True)
        self.assertEqual(self.submit(plan)["state"], "PLAN_CHANGED")
        self.assertEqual(self.transport.count("POST"), 0)

    def test_reference_size_limit_and_decode(self):
        original = png("red")
        path = self.root / "inputs" / "size.png"
        path.write_bytes(original + b"\0" * (INPUT_LIMIT - len(original)))
        self.assertEqual(self.prepare(QWEN, references=["size.png"])["state"], "PREPARED")
        with path.open("ab") as stream:
            stream.write(b"X")
        self.assertEqual(self.prepare(QWEN, references=["size.png"])["state"], "UNSAFE_FILE")
        path.write_bytes(original[:24])
        self.assertEqual(self.prepare(QWEN, references=["size.png"])["state"], "UNSAFE_FILE")

    def test_fetch_refreshes_signed_link_and_repairs_without_overwriting(self):
        job = self.complete(self.prepare())
        self.transport.next_download = Download(403, "image/png", None, ())
        got = self.call("fetch", job_id=job["job_id"])
        self.assertEqual(got["state"], "FETCHED", got)
        self.assertEqual(self.transport.count("GET", suffix=f"/requests/{job['request_id']}"), 2)
        self.assertEqual(self.transport.count("POST"), 1)
        meta = got["result"]
        self.assertEqual(self.call("fetch", job_id=job["job_id"])["result"], meta)
        path = self.root / "outputs" / meta["name"]
        path.write_bytes(b"corrupt")
        repaired = self.call("fetch", job_id=job["job_id"])["result"]
        self.assertNotEqual(repaired["name"], meta["name"])
        self.assertEqual(path.read_bytes(), b"corrupt")
        self.assertEqual(repaired["sha256"], meta["sha256"])
        self.assertEqual(self.transport.download_headers, {})

    def test_fetch_publishes_exact_name_with_a_marked_rename_buffer_tail(self):
        job = self.complete(self.prepare(I2V, references=["red.png"]))
        allocate = ctypes.create_string_buffer

        def marked_buffer(size):
            backing = allocate(size + 4)
            backing[size:] = b"Q\x00\x00\x00"
            # Expose the requested size to the caller but keep the marker in allocated memory.
            return (ctypes.c_char * size).from_buffer(backing)

        with patch("xfield_mcp.files.ctypes.create_string_buffer", side_effect=marked_buffer):
            fetched = self.call("fetch", job_id=job["job_id"])
        self.assertEqual(fetched["state"], "FETCHED", fetched)
        result = fetched["result"]
        outputs = self.root / "outputs"
        self.assertTrue(result["name"].endswith(".mp4"))
        self.assertEqual([path.name for path in outputs.iterdir()], [result["name"]])
        self.assertEqual((outputs / result["name"]).stat().st_size, result["size"])

    def test_fetch_finalization_failure_releases_attempt_in_same_session(self):
        job = self.complete(self.prepare())
        args = {"job_id": job["job_id"]}
        outputs = self.root / "outputs"
        unrelated = outputs / "other.png"
        unrelated.write_bytes(png("white"))
        other, _, _ = simulation.open_session(self.root, now=lambda: self.now)
        self.addCleanup(other.close)
        metadata_path = f"/requests/{job['request_id']}"
        files_at_failure = {}

        def fail_after_publication(*_args):
            files_at_failure.update({file.name: file.read_bytes() for file in outputs.iterdir()})
            self.assertEqual(len(files_at_failure), 2)
            self.assertEqual(other.call("fetch", args)["state"], "FETCH_IN_PROGRESS")
            self.assertEqual(self.transport.count("GET", metadata_path), 1)
            raise self.app.journal.unavailable()

        with patch.object(self.app.journal, "finish_fetch", side_effect=fail_after_publication):
            self.assertEqual(self.call("fetch", **args)["state"], "JOURNAL_UNAVAILABLE")
        repaired = self.call("fetch", **args)
        self.assertEqual(repaired["state"], "FETCHED")
        self.assertEqual(repaired["request_id"], job["request_id"])
        for name, body in files_at_failure.items():
            self.assertEqual((outputs / name).read_bytes(), body)
        result_name = repaired["result"]["name"]
        self.assertNotIn(result_name, files_at_failure)
        self.assertEqual((outputs / result_name).read_bytes(), next(
            body for name, body in files_at_failure.items() if name != unrelated.name))
        self.assertEqual(self.call("fetch", **args), repaired)
        self.assertEqual(self.transport.count("GET", metadata_path), 2)
        self.assertEqual(self.transport.count("POST"), 1)

    def test_fetch_rejects_untrusted_delivery_urls_before_download(self):
        job = self.complete(self.prepare())
        for url in ("https://127.0.0.1/local", "https://delivery.invalid@evil.invalid/path",
                    "https://delivery.invalid.evil.invalid/image/sample", "https://sub.delivery.invalid/image/sample",
                    "http://delivery.invalid/image/sample", "https://delivery.invalid:444/image/sample"):
            with self.subTest(url=url), patch.object(self.transport, "download") as download:
                self.transport.result_url = url
                result = self.call("fetch", job_id=job["job_id"])
                self.assertEqual(result["state"], "UNSAFE_DELIVERY")
                download.assert_not_called()
        self.assertEqual(list((self.root / "outputs").iterdir()), [])
        self.assertEqual(self.transport.count("POST"), 1)

    def test_fetch_rejects_invalid_delivery_streams(self):
        job = self.complete(self.prepare())
        safe = Download(200, "image/png", None, [png("red")])

        def broken():
            yield png("red")[:24]
            raise OSError("sensitive internal detail")

        for reply in (replace(safe, status=302), replace(safe, mime="text/plain"),
                      replace(safe, length=50 * 1024**2 + 1), replace(safe, chunks=broken()),
                      replace(safe, chunks=[b"not png"]), replace(safe, length=1)):
            with self.subTest(status=reply.status, mime=reply.mime, length=reply.length):
                self.transport.next_download = reply
                got = self.call("fetch", job_id=job["job_id"])
                self.assertFalse(got["ok"], got)
                self.assertNotIn("sensitive", str(got))
                self.assertEqual(list((self.root / "outputs").iterdir()), [])
        self.assertEqual(self.transport.count("POST"), 1)
