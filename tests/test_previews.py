import hashlib
import unittest
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import replace
from io import BytesIO
from threading import Event
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw, ImageEnhance

from tests.test_contract import I2V, QWEN, Rig
from tests.test_files import H3, character_swap
from xfield_mcp import panel, previews, simulation
from xfield_mcp.adapter import Download
from xfield_mcp.common import canonical
from xfield_mcp.panel import Actions


def picture(variant=False):
    image = Image.new("RGB", (256, 192), (100, 115, 70))
    draw = ImageDraw.Draw(image)
    draw.rectangle((12, 16, 108, 105), fill=(230, 70, 80))
    draw.ellipse((103, 45, 222, 178), fill=(140, 180, 230))
    draw.polygon([(20, 160), (76, 111), (106, 179)], fill=(240, 220, 150))
    return image.transpose(Image.Transpose.FLIP_LEFT_RIGHT) if variant else image


def png(image):
    out = BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


class Previews(Rig, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.actions = Actions(self.app)
        self.input = self.root / "inputs" / "base.png"
        self.original = png(picture())
        self.input.write_bytes(self.original)

    def request(self, verb, actions=None, **fields):
        return (actions or self.actions).request(canonical(dict(type=verb, **fields)))

    def plan(self, **fields):
        return self.prepare(QWEN, **(dict(references=["base.png"], prompt="Поднять  контраст. Не менять композицию.") | fields))

    def confirm(self, pid):
        review = self.request("review", plan_id=pid)
        action = review["action"]
        self.assertEqual(self.request("decide", action=action, allow=True)["state"], "CONFIRMED")
        self.assertEqual(self.request("decide", action=action, allow=True)["state"], "STALE_ACTION")
        return review

    def test_manual_never_shows_clip_bytes_in_review_or_approved_details(self):
        clip = character_swap(self)
        plan = self.prepare(H3, operation="video.generate", references=["clip.mp4", "red.png"])
        self.assertEqual(plan["state"], "PREPARED", plan)
        pid = plan["plan_id"]
        review = self.confirm(pid)
        video, _ = review["references"]
        self.assertEqual((video["number"], video["name"], video["sha256"]),
                         (1, "clip.mp4", hashlib.sha256(clip).hexdigest()))
        self.assertTrue(video["preview"].startswith("data:image/png;base64,"))
        approved = self.request("preview", plan_id=pid, details=True)
        self.assertEqual(approved["references"], review["references"])
        for body in (review["body"], approved["details"]["body"]):
            self.assertNotIn("video_url", body)
            self.assertNotIn("data:", str(body))
        refs = tuple((ref["name"], ref["sha256"]) for ref in review["references"])
        reopened, _ = previews.reopened_entries(self.root / "inputs", refs, video_first=True)
        self.assertEqual(reopened, review["references"])
        (self.root / "inputs" / "clip.mp4").write_bytes(clip[:-1] + bytes([clip[-1] ^ 1]))
        with patch("xfield_mcp.files.mp4_frame") as decode:
            reopened, _ = previews.reopened_entries(self.root / "inputs", refs, video_first=True)
            self.assertEqual([ref["number"] for ref in reopened], [2])
            decode.assert_not_called()

    def test_legacy_review_writes_no_clip_to_text_widget(self):
        from xfield_mcp.gui import Review

        character_swap(self)
        reply = self.prepare(H3, operation="video.generate", references=["clip.mp4", "red.png"])
        plan = replace(self.app.plans[reply["plan_id"]], references=("red.png",))
        view = Mock()
        with self.assertRaises(ValueError):
            Review._render(None, view, plan)
        view.insert.assert_not_called()

    def test_review_titles_and_waiting_only_reopen_original_bytes(self):
        pid = self.plan()["plan_id"]
        plan, = self.request("view")["plans"]
        self.assertEqual((plan["title"], plan["operation"]), ("Поднять контраст", "image.edit"))
        self.assertTrue(plan["thumbnail"].startswith("data:image/png;base64,"))
        self.input.write_bytes(png(picture(True)))
        pending = self.request("preview", plan_id=pid)
        review = self.confirm(pid)
        self.assertEqual(pending["references"], review["references"])
        self.assertNotIn(pid, self.actions.previews.thumbnails)
        self.assertEqual(review["references"][0]["sha256"], hashlib.sha256(self.original).hexdigest())
        waiting, = self.request("view")["waiting"]
        self.assertEqual((waiting["title"], waiting["operation"]), (plan["title"], plan["operation"]))
        self.assertFalse(self.request("preview", plan_id=pid)["references"])
        self.input.write_bytes(self.original)
        preview = self.request("preview", plan_id=pid)
        self.assertEqual(preview["references"], review["references"])
        self.assertIsNone(preview["result"])
        self.assertFalse(preview["comparable"])
        self.assertEqual(self.transport.count("POST"), 0)

    def test_preview_keeps_verified_snapshot_while_waiting_becomes_job_and_job_advances(self):
        plan = self.plan()
        pid = plan["plan_id"]
        review = self.confirm(pid)
        job = None
        original = panel.reopened_entries

        def read_then_advance(*args):
            nonlocal job
            images = original(*args)
            if job is None:
                job = self.submit(plan)
                self.assertEqual(job["state"], "ACCEPTED")
            else:
                self.assertEqual(self.observe(job)["state"], "IN_PROGRESS")
            return images

        with patch.object(panel, "reopened_entries", read_then_advance):
            for expected in ("ACCEPTED", "IN_PROGRESS"):
                with self.subTest(expected=expected):
                    if expected == "IN_PROGRESS":
                        self.assertEqual(self.observe(job)["state"], "IN_QUEUE")
                    preview = self.request("preview", plan_id=pid, details=True)
                    self.assertEqual(preview.get("details", {}).get("body"), review["body"])
                    self.assertEqual(preview["references"], review["references"])
                    self.assertIsNone(preview["result"])

    def test_preview_follows_waiting_plan_reserved_after_first_state_read(self):
        plan = self.plan()
        pid = plan["plan_id"]
        review = self.confirm(pid)
        original = self.actions.plan_state

        def state_then_submit(plan_id):
            state = original(plan_id)
            if state["state"] == "CONFIRMED":
                self.assertEqual(self.submit(plan)["state"], "ACCEPTED")
            return state

        with patch.object(self.actions, "plan_state", state_then_submit):
            preview = self.request("preview", plan_id=pid, details=True)
        self.assertEqual(preview.get("details", {}).get("body"), review["body"])
        self.assertEqual(preview["references"], review["references"])
        self.assertIsNone(preview["result"])

    def test_fetched_preview_reports_missing_first_input_without_renumbering_second(self):
        plan = self.plan(references=["base.png", "red.png"])
        pid = plan["plan_id"]
        self.confirm(pid)
        job = self.submit(plan)
        for _ in range(3):
            self.observe(job)
        output = self.call("fetch", job_id=job["job_id"])["result"]
        self.input.unlink()

        preview = self.request("preview", plan_id=pid, details=True)
        self.assertEqual(preview["result"]["sha256"], output["sha256"])
        self.assertIn("Часть исходников отсутствует или изменилась", preview["reason"])
        self.assertEqual([(ref.get("number"), ref["name"]) for ref in preview["references"]], [(2, "red.png")])
        self.assertEqual([ref["name"] for ref in preview["details"]["files"]], ["base.png", "red.png"])
        self.assertFalse(preview["comparable"])

    def test_result_requires_fetch_and_current_job_binding_and_current_bytes(self):
        plan = self.plan()
        pid = plan["plan_id"]
        self.confirm(pid)
        job = self.submit(plan)
        self.assertNotIn(pid, self.app.plans)
        self.assertEqual(len(self.request("preview", plan_id=pid)["references"]), 1)
        for _ in range(3):
            status = self.observe(job)
        self.assertEqual(status["state"], "COMPLETED")
        self.assertIsNone(self.request("preview", plan_id=pid)["result"])
        output = self.call("fetch", job_id=job["job_id"])["result"]
        preview = self.request("preview", plan_id=pid)
        self.assertEqual(preview["result"]["sha256"], output["sha256"])
        self.assertTrue(preview["result"]["preview"].startswith("data:image/png;base64,"))
        other = self.plan(prompt="Другая задача")
        self.assertIsNone(self.request("preview", plan_id=other["plan_id"])["result"])
        path = self.root / "outputs" / output["name"]
        original = path.read_bytes()
        path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
        self.assertIsNone(self.request("preview", plan_id=pid)["result"])
        path.unlink()
        self.assertIsNone(self.request("preview", plan_id=pid)["result"])
        path.write_bytes(original)
        peer, _, _ = simulation.open_session(self.root, now=lambda: self.now)
        self.addCleanup(peer.close)
        fresh = Actions(peer)
        listing, = self.request("view", actions=fresh)["jobs"]
        self.assertFalse({"title", "operation", "thumbnail"} & listing.keys())
        denied = self.request("preview", actions=fresh, plan_id=pid)
        self.assertEqual((denied["references"], denied["result"], denied["operation"]), ([], None, ""))
        self.assertTrue(denied["reason"])

        decode = panel.result_entry

        def decode_then_invalidate(*args):
            decoded = decode(*args)
            with self.app.journal.transaction() as db:
                db.execute("UPDATE jobs SET result=NULL WHERE job_id=?", (job["job_id"],))
            return decoded

        with patch.object(panel, "result_entry", decode_then_invalidate):
            stale = self.request("preview", plan_id=pid, details=True)
        self.assertEqual(stale["details"]["request_sha256"], plan["request_sha256"])
        self.assertEqual(stale["references"], preview["references"])
        self.assertIsNone(stale["result"])
        self.assertFalse(stale["comparable"])

    def test_comparison_of_fetched_color_correction_survives_rebinding_not_replacement(self):
        plan = self.plan()
        pid = plan["plan_id"]
        self.confirm(pid)
        job = self.submit(plan)
        for _ in range(3):
            self.observe(job)
        raw = png(ImageEnhance.Color(picture()).enhance(0.65))
        self.transport.next_download = Download(200, "image/png", len(raw), (raw,))
        output = self.call("fetch", job_id=job["job_id"])["result"]
        rebound = Actions(self.app, self.actions.previews)
        preview = self.request("preview", actions=rebound, plan_id=pid)
        self.assertTrue(preview["comparable"], preview["reason"])
        self.assertEqual(preview["reason"], "")
        self.assertEqual(preview["result"]["sha256"], output["sha256"])
        self.input.write_bytes(png(picture(True)))
        separate = self.request("preview", plan_id=pid)
        self.assertIsNotNone(separate["result"])
        self.assertFalse(separate["comparable"])
        self.assertFalse(separate["references"])

    def test_video_fetch_returns_only_still_and_no_comparison(self):
        plan = self.prepare(I2V, references=["base.png"])
        self.confirm(plan["plan_id"])
        job = self.submit(plan)
        for _ in range(3):
            self.observe(job)
        output = self.call("fetch", job_id=job["job_id"])["result"]
        preview = self.request("preview", plan_id=plan["plan_id"])
        self.assertEqual(preview["result"]["sha256"], output["sha256"])
        self.assertTrue(preview["result"]["preview"].startswith("data:image/png;base64,"))
        self.assertFalse(preview["comparable"])

    def test_review_returns_expiry_policy_and_duplicate_reasons_without_action(self):
        first, duplicate, expired, outdated = (self.plan(prompt=prompt) for prompt in ("один", "один", "два", "три"))
        self.confirm(first["plan_id"])
        self.submit(first)
        self.assertEqual(self.request("review", plan_id=duplicate["plan_id"])["state"], "STALE_PLAN")
        self.now = expired["expires_at"]
        self.assertEqual(self.request("review", plan_id=expired["plan_id"])["state"], "PLAN_EXPIRED")
        self.now -= 1
        self.app.journal.save_policy(replace(self.app.journal.policy(), slots=2))
        error = self.request("review", plan_id=outdated["plan_id"])
        self.assertEqual((error["type"], error["state"]), ("error", "POLICY_CHANGED"))
        self.assertNotIn("action", error)

    def test_comparison_requires_spatial_agreement_not_size(self):
        from xfield_mcp.previews import comparable

        image = picture()
        corrected = ImageEnhance.Brightness(ImageEnhance.Color(image).enhance(0.65)).enhance(1.08)
        self.assertTrue(comparable(image, corrected))
        self.assertFalse(comparable(image, picture(True)))
        self.assertFalse(comparable(Image.new("RGB", image.size), Image.new("RGB", image.size)))

    def test_slow_result_read_does_not_delay_other_tabs_revoke(self):
        plan_a = self.plan(prompt="Задача A")
        self.confirm(plan_a["plan_id"])
        job_a = self.submit(plan_a)
        for _ in range(3):
            self.observe(job_a)
        self.assertEqual(self.call("fetch", job_id=job_a["job_id"])["state"], "FETCHED")
        plan_b = self.plan(prompt="Задача B")
        self.confirm(plan_b["plan_id"])
        second = Actions(self.app, self.actions.previews)
        waiting, = self.request("view", actions=second)["waiting"]
        baseline = self.transport.count("POST")
        reading, release, revoking = Event(), Event(), Event()
        original = panel.result_entry

        def slow_read(*args):
            reading.set()
            self.assertTrue(release.wait(10), "test never released result read")
            return original(*args)

        def revoke():
            revoking.set()
            return self.request("revoke", actions=second, action=waiting["action"])

        with patch.object(panel, "result_entry", slow_read), ThreadPoolExecutor(max_workers=2) as pool:
            preview = pool.submit(self.request, "preview", plan_id=plan_a["plan_id"])
            try:
                self.assertTrue(reading.wait(5))
                revocation = pool.submit(revoke)
                self.assertTrue(revoking.wait(5))
                wait([revocation], timeout=1)
                submitted = self.submit(plan_b)
                self.assertEqual(self.transport.count("POST") - baseline, 0, submitted)
                self.assertEqual(submitted["state"], "CONSENT_REVOKED")
                self.assertEqual(revocation.result(timeout=1)["state"], "REVOKED")
                self.assertFalse(preview.done())
            finally:
                release.set()
            self.assertIsNotNone(preview.result(timeout=5)["result"])

    def test_revoked_while_decoding_waiting_inputs_discards_frames(self):
        plan_id = self.plan()["plan_id"]
        self.confirm(plan_id)
        second = Actions(self.app, self.actions.previews)
        waiting, = self.request("view", actions=second)["waiting"]
        reading, release = Event(), Event()
        original = panel.reopened_entries

        def slow_read(*args):
            images = original(*args)
            reading.set()
            self.assertTrue(release.wait(10))
            return images

        with patch.object(panel, "reopened_entries", slow_read), ThreadPoolExecutor(max_workers=2) as pool:
            preview = pool.submit(self.request, "preview", plan_id=plan_id, details=True)
            try:
                self.assertTrue(reading.wait(5))
                revoked = pool.submit(self.request, "revoke", actions=second, action=waiting["action"])
                self.assertEqual(revoked.result(timeout=2)["state"], "REVOKED")
            finally:
                release.set()
            result = preview.result(timeout=5)
            self.assertEqual(result["references"], [])
            self.assertNotIn("details", result)

    def test_confirmation_during_thumbnail_decode_discards_thumbnail(self):
        plan_id = self.plan()["plan_id"]
        second = Actions(self.app, self.actions.previews)
        review = self.request("review", actions=second, plan_id=plan_id)
        reading, release = Event(), Event()
        original = panel.snapshot_image

        def slow_read(*args):
            reading.set()
            self.assertTrue(release.wait(10))
            return original(*args)

        with patch.object(panel, "snapshot_image", slow_read), ThreadPoolExecutor(max_workers=2) as pool:
            view = pool.submit(self.request, "view")
            try:
                self.assertTrue(reading.wait(5))
                decision = pool.submit(self.request, "decide", actions=second, action=review["action"], allow=True)
                self.assertEqual(decision.result(timeout=2)["state"], "CONFIRMED")
            finally:
                release.set()
            self.assertEqual(view.result(timeout=5)["plans"], [])
            self.assertNotIn(plan_id, self.actions.previews.thumbnails)
