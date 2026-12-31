import base64
import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from threading import Condition, Event
from unittest.mock import patch

from PIL import Image

from xfield_mcp import simulation
from xfield_mcp.adapter import ORIGIN, Reply
from xfield_mcp.policy import Policy
from xfield_mcp.service import Fault


KREA = "krea2-gonzalomo-v4-snapshot"
QWEN = "test-qwen-edit"
WAN = "wan-3.0-prime-uncensored"
I2V = "wan-3.0-prime-i2v-uncensored"
TEST_POLICY = Policy(enabled=True, daily=100_000, create=1000, edit=1000, video=1000, currency="USD", slots=4)


def png(color):
    out = BytesIO()
    Image.new("RGB", (3, 2), color).save(out, "PNG")
    return out.getvalue()


class Rig:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        simulation.initialize(self.root, policy=TEST_POLICY)
        self.now = 1800000000.0
        self.app, self.transport, self.consent = simulation.open_session(self.root, now=lambda: self.now)
        self.addCleanup(self.app.close)
        (self.root / "inputs" / "red.png").write_bytes(png("red"))
        (self.root / "inputs" / "blue.png").write_bytes(png("blue"))

    def call(self, name, **arguments):
        return self.app.call(name, arguments)

    def prepare(self, model=KREA, **overrides):
        operation = {QWEN: "image.edit", WAN: "video.generate", I2V: "video.generate"}.get(model, "image.generate")
        args = dict(model_id=model, operation=operation, prompt="only synthetic", parameters={},
                    references=[], ceiling="1.00", currency="USD")
        return self.call("prepare", **(args | overrides))

    def approve(self, plan):
        return self.consent.review(plan["plan_id"], lambda review: True)

    def submit(self, plan):
        return self.call("submit", plan_id=plan["plan_id"])

    def observe(self, job):
        self.now += 2
        return self.call("status", job_id=job["job_id"])

    def complete(self, plan):
        self.approve(plan)
        job = self.submit(plan)
        for expected in ("IN_QUEUE", "IN_PROGRESS", "COMPLETED"):
            self.assertEqual(self.observe(job)["state"], expected)
        return job


class Contract(Rig, unittest.TestCase):
    def test_discovery_and_four_media_routes(self):
        self.assertEqual(self.call("list_models", kind="image")["state"], "CATALOG")
        self.assertIn("input_schema", self.call("describe_model", model_id=QWEN))
        for model, references, field in ((KREA, [], None), (QWEN, ["blue.png", "red.png"], "image_urls"),
                                         (WAN, ["red.png", "blue.png"], "image_urls"),
                                         (I2V, ["blue.png"], "image_url")):
            with self.subTest(model=model):
                before = self.transport.count("POST")
                plan = self.prepare(model, references=references)
                self.assertEqual(plan["state"], "PREPARED", plan)
                self.assertEqual(self.transport.count("POST"), before)
                captured = []
                self.consent.review(plan["plan_id"], lambda review: captured.append(review) or True)
                job = self.submit(plan)
                self.assertEqual(job["state"], "ACCEPTED")
                snap = captured[0].snapshot
                sent = self.transport.last_post
                self.assertEqual((sent.method, sent.origin, sent.path, sent.body),
                                 ("POST", ORIGIN, f"/queue/{model}", snap.body))
                if field:
                    values = json.loads(sent.body)[field]
                    values = values if isinstance(values, list) else [values]
                    self.assertEqual([base64.b64decode(v.split(",", 1)[1]) for v in values],
                                     [(self.root / "inputs" / f).read_bytes() for f in references])
                for state in ("IN_QUEUE", "IN_PROGRESS", "COMPLETED"):
                    self.assertEqual(self.observe(job)["state"], state)
                result = self.call("fetch", job_id=job["job_id"])
                self.assertEqual(result["state"], "FETCHED", result)
                self.assertEqual(result["result"]["seed"], 842)
                self.assertEqual(self.transport.count("POST"), before + 1)
                self.assertTrue((self.root / "outputs" / result["result"]["name"]).is_file())
        self.assertEqual(len(self.call("list_jobs")["jobs"]), 4)

    def test_input_and_money_boundaries(self):
        cases = [
            (KREA, {"prompt": "x" * 4000}, "PREPARED"),
            (KREA, {"prompt": "x" * 4001}, "INVALID_INPUT"),
            (KREA, {"parameters": {"image_size": {"width": 2048, "height": 256}}}, "PREPARED"),
            (KREA, {"parameters": {"image_size": {"width": 2064, "height": 256}}}, "INVALID_INPUT"),
            (QWEN, {"references": ["red.png"] * 3}, "PREPARED"),
            (QWEN, {"references": ["red.png"] * 4}, "INVALID_INPUT"),
            (WAN, {"references": ["red.png"] * 9, "parameters": {"duration": 15}}, "PREPARED"),
            (WAN, {"references": ["red.png"] * 10}, "INVALID_INPUT"),
            (WAN, {"references": ["red.png"], "parameters": {"duration": 16}}, "INVALID_INPUT"),
            (WAN, {"references": ["red.png"], "parameters": {"duration": 7}, "ceiling": "0.26"}, "PREPARED"),
            (WAN, {"references": ["red.png"], "parameters": {"duration": 7}, "ceiling": "0.25"}, "PRICE_LIMIT"),
            (KREA, {"currency": "EUR"}, "PRICE_UNAVAILABLE"),
            (KREA, {"ceiling": "NaN"}, "INVALID_INPUT"),
            (KREA, {"parameters": {"seed": True}}, "INVALID_INPUT"),
            (KREA, {"parameters": {"webhook_url": "https://unsafe.invalid"}}, "INVALID_INPUT"),
            ("not-xfield", {}, "UNSUPPORTED_MODEL"),
        ]
        for model, args, state in cases:
            with self.subTest(model=model, args=str(args)[:100]):
                result = self.prepare(model, **args)
                self.assertEqual(result["state"], state, result)
                if args.get("ceiling") == "0.26":
                    self.assertEqual(result["amount"], "0.26")
        self.assertEqual(self.transport.count("POST"), 0)
        self.assertEqual(self.call("list_jobs")["jobs"], [])

    def test_catalog_is_data_and_requires_exact_supported_schema(self):
        self.assertEqual(self.prepare("test-krea-extra")["state"], "PREPARED")
        self.assertEqual(self.prepare("test-incompatible")["state"], "UNSUPPORTED_SCHEMA")
        self.assertEqual(self.prepare("test-unmapped")["state"], "UNSUPPORTED_MODEL")
        self.assertEqual(self.prepare("test-other-provider")["state"], "UNSUPPORTED_MODEL")
        self.now += 301
        self.transport.replies["GET", "/models?kind=image"] = Reply(503, {})
        listing = self.call("list_models", kind="image")
        self.assertEqual(listing["state"], "CATALOG")
        self.assertTrue(listing["stale"])
        self.transport.replies["GET", "/models?kind=image"] = Reply(503, {})
        self.assertEqual(self.prepare()["state"], "CATALOG_UNAVAILABLE")

    def test_prepare_checks_live_catalog_without_falling_back_to_a_warm_cache(self):
        route = "/models?kind=image"
        self.assertEqual(self.call("list_models", kind="image")["state"], "CATALOG")
        self.assertEqual(self.prepare()["state"], "PREPARED")
        self.assertEqual(self.transport.count("GET", route), 2)
        for reply, expected in ((Reply(503, {}), "CATALOG_UNAVAILABLE"),
                                (Reply(200, {"data": [dict(id=KREA, input_schema={"type": "object"})]}), "UNSUPPORTED_SCHEMA"),
                                (Reply(200, {"data": {}}), "CATALOG_UNAVAILABLE"),
                                (Reply(403, {}), "CHECK_ACCESS")):
            with self.subTest(expected=expected):
                self.transport.replies["GET", route] = reply
                before = self.transport.count("GET", route)
                self.assertEqual(self.prepare()["state"], expected)
                self.assertEqual(self.transport.count("GET", route), before + 1)
        self.assertEqual(self.transport.count("GET", "/models?kind=video"), 0)
        self.assertEqual(self.transport.count("POST"), 0)

    def test_prepare_and_reserve_each_check_once_and_repeat_submit_does_not_read_catalog(self):
        route = "/models?kind=image"
        self.call("list_models", kind="image")
        plan = self.prepare()
        self.assertEqual(plan["state"], "PREPARED")
        self.assertEqual(self.transport.count("GET", route), 2)
        self.assertEqual(self.submit(plan)["state"], "CONSENT_REQUIRED")
        self.assertTrue(self.approve(plan))
        self.assertEqual(self.transport.count("GET", route), 2)
        job = self.submit(plan)
        self.assertEqual(job["state"], "ACCEPTED")
        self.assertEqual(self.transport.count("GET", route), 3)
        self.assertEqual(self.submit(plan)["job_id"], job["job_id"])
        self.assertEqual(self.transport.count("GET", route), 3)
        self.assertEqual(self.transport.count("GET", "/models?kind=video"), 0)
        self.assertEqual(self.transport.count("POST"), 1)

    def test_consent_cannot_be_sent_by_mcp_and_expiry_and_refusal_are_closed(self):
        plan = self.prepare()
        self.assertEqual(self.call("submit", plan_id=plan["plan_id"], approved=True)["state"], "INVALID_INPUT")
        self.assertEqual(self.submit(plan)["state"], "CONSENT_REQUIRED")
        self.consent.review(plan["plan_id"], lambda review: False)
        self.assertFalse(self.approve(plan))
        self.assertEqual(self.submit(plan)["state"], "UNKNOWN_PLAN")
        other = self.prepare()
        self.approve(other)
        self.now += 301
        self.assertEqual(self.call("list_jobs", plan_id=other["plan_id"])["review"]["state"], "PLAN_EXPIRED")
        self.assertEqual(self.submit(other)["state"], "PLAN_EXPIRED")
        self.assertEqual(self.transport.count("POST"), 0)

    def test_first_owner_decision_and_explicit_revocation(self):
        plan = self.prepare()
        pid, fingerprint = plan["plan_id"], plan["fingerprint"]
        self.assertEqual(self.call("list_jobs", plan_id=pid, wait_ms=10)["review"]["state"], "CONSENT_REQUIRED")
        self.app.owner_decision(pid, fingerprint, True)
        self.assertEqual(self.call("list_jobs", plan_id=pid, wait_ms=10)["review"]["state"], "CONFIRMED")
        with self.assertRaises(Fault):
            self.app.owner_decision(pid, fingerprint, False)
        self.assertEqual(self.call("list_jobs", plan_id=pid)["review"]["state"], "CONFIRMED")
        self.assertTrue(self.app.revoke_waiting(pid))
        self.assertEqual(self.call("list_jobs", plan_id=pid)["review"]["state"], "CONSENT_REVOKED")
        self.assertEqual(self.submit(plan)["state"], "CONSENT_REVOKED")
        self.assertEqual(self.transport.count("POST"), 0)

    def test_review_wait_and_revoke_during_slow_submit_validation(self):
        plan, pending = self.prepare(), self.prepare(prompt="pending")
        self.approve(plan)
        entered, release = Event(), Event()
        original = self.app._compile

        def slow(*args, **kw):
            entered.set()
            self.assertTrue(release.wait(4))
            return original(*args, **kw)

        with patch.object(self.app, "_compile", slow), ThreadPoolExecutor(4) as pool:
            submit = pool.submit(self.submit, plan)
            self.assertTrue(entered.wait(2))
            started = time.monotonic()
            wait = pool.submit(self.call, "list_jobs", plan_id=pending["plan_id"], wait_ms=50)
            view = pool.submit(self.call, "list_jobs")
            try:
                self.assertEqual(wait.result(0.35)["review"]["state"], "CONSENT_REQUIRED")
                self.assertLess(time.monotonic() - started, 0.35)
                self.assertEqual(view.result(0.35)["waiting"][0]["plan_id"], plan["plan_id"])
                self.assertTrue(pool.submit(self.app.revoke_waiting, plan["plan_id"]).result(0.35))
            except TimeoutError:
                self.fail("reading took longer than 350 ms while submission was validating")
            finally:
                release.set()
            self.assertEqual(submit.result(2)["state"], "CONSENT_REVOKED")
        self.assertEqual(self.transport.count("POST"), 0)

    def test_review_reports_stale_and_dispatched_plans_by_exact_id(self):
        a, b = [self.prepare(parameters={"seed": 42}) for _ in range(2)]
        self.approve(a)
        job = self.submit(a)
        self.assertEqual(job["state"], "ACCEPTED")
        with self.assertRaises(Fault) as rejected:
            self.app.owner_decision(b["plan_id"], b["fingerprint"], True)
        self.assertEqual(rejected.exception.code, "STALE_PLAN")
        self.assertNotIn(b["plan_id"], {plan.plan_id for plan in self.app.review_plans()})
        self.assertEqual(self.call("list_jobs", plan_id=b["plan_id"])["review"]["state"], "STALE_PLAN")
        self.assertEqual(self.submit(b)["state"], "STALE_PLAN")
        self.assertEqual(self.call("list_jobs", plan_id=a["plan_id"])["review"]["job_id"], job["job_id"])
        self.assertEqual(self.transport.count("POST"), 1)

    def test_review_hides_only_invalid_plans_and_keeps_exact_reason(self):
        for changes, blocker in (({"paused": True}, "PAUSED"),
                                 ({"paused": False, "enabled": False}, "PAYMENT_DISABLED"),
                                 ({"enabled": True, "create": 1}, "PRICE_LIMIT"),
                                 ({"create": 1000, "daily": 1}, "BUDGET_LIMIT")):
            with self.subTest(blocker=blocker):
                plan = self.prepare()
                self.app.journal.save_policy(replace(self.app.journal.policy(), **changes))
                self.assertNotIn(plan["plan_id"], {item.plan_id for item in self.app.review_plans()})
                for approved in (False, True):
                    with self.assertRaises(Fault) as rejected:
                        self.app.owner_decision(plan["plan_id"], plan["fingerprint"], approved)
                    self.assertEqual(rejected.exception.code, "POLICY_CHANGED")
                self.assertEqual(self.call("list_jobs", plan_id=plan["plan_id"])["review"]["state"], "POLICY_CHANGED")
                current = self.prepare()
                self.assertIn(current["plan_id"], {item.plan_id for item in self.app.review_plans()})
                with self.assertRaises(Fault) as blocked:
                    self.app.owner_decision(current["plan_id"], current["fingerprint"], True)
                self.assertEqual(blocked.exception.code, blocker)
                self.app.owner_decision(current["plan_id"], current["fingerprint"], False)
        expired = self.prepare()
        self.now = expired["expires_at"]
        self.assertEqual(self.app.review_plans(), ())
        self.assertEqual(self.call("list_jobs", plan_id=expired["plan_id"])["review"]["state"], "PLAN_EXPIRED")
        self.assertEqual(self.transport.count("POST"), 0)

    def test_list_jobs_reports_one_snapshot_during_submit(self):
        plan = self.prepare()
        self.assertTrue(self.approve(plan))
        pid = plan["plan_id"]
        unlocked, release = Event(), Event()

        class ReadBoundary(Condition):
            def __exit__(self, *args):
                super().__exit__(*args)
                if not unlocked.is_set():
                    unlocked.set()
                    if not release.wait(4):
                        raise TimeoutError("Submit did not complete after list_jobs released its lock")

        # Commit the submission after the reader leaves its local condition. The
        # old reader still had to read budget and jobs at that point.
        with patch.object(self.app, "review_changed", ReadBoundary(self.app.lock)), ThreadPoolExecutor(2) as pool:
            read = pool.submit(self.call, "list_jobs", plan_id=pid)
            try:
                self.assertTrue(unlocked.wait(2))
                self.assertEqual(pool.submit(self.submit, plan).result(2)["state"], "ACCEPTED")
            finally:
                release.set()
            result = read.result(2)
        self.assertEqual(result["review"]["state"], "CONFIRMED")
        self.assertEqual(result["jobs"], [])
        self.assertEqual([row["plan_id"] for row in result["waiting"]], [pid])
        self.assertEqual(result["budget"]["reserved"], 0)

    def test_policy_change_releases_plan_count_and_preserves_reason(self):
        plans = [self.prepare(prompt=f"old {i}") for i in range(16)]
        self.assertTrue(all(p["state"] == "PREPARED" for p in plans))
        self.assertEqual(self.prepare()["state"], "TOO_MANY_PLANS")
        self.assertTrue(self.approve(plans[0]))
        self.app.journal.save_policy(replace(self.app.journal.policy(), edit=900))
        for plan in plans:
            self.assertEqual(self.submit(plan)["state"], "POLICY_CHANGED")
        fresh = self.prepare()
        self.assertEqual(fresh["state"], "PREPARED")
        for plan in plans:
            self.assertEqual(self.call("list_jobs", plan_id=plan["plan_id"])["review"]["state"], "POLICY_CHANGED")
            self.assertEqual(self.submit(plan)["state"], "POLICY_CHANGED")
        self.assertEqual(self.submit(fresh)["state"], "CONSENT_REQUIRED")
        self.assertEqual(self.transport.count("POST"), 0)

    def test_stale_and_revoked_plans_release_snapshot_bytes(self):
        winner = self.prepare(parameters={"seed": 456})
        stale = self.prepare(parameters={"seed": 456})
        revoked = self.prepare(prompt="revoked")
        self.assertTrue(self.approve(winner))
        self.assertTrue(self.approve(revoked))
        self.assertEqual(self.submit(winner)["state"], "ACCEPTED")
        other, _, _ = simulation.open_session(self.root, now=lambda: self.now)
        self.addCleanup(other.close)
        self.assertTrue(other.revoke_waiting(revoked["plan_id"]))
        # One fresh body fits; either old body plus the fresh one does not.
        with patch("xfield_mcp.service.PLAN_BYTES", 95):
            fresh = self.prepare(prompt="fresh")
            self.assertEqual(fresh["state"], "PREPARED", fresh)
            self.assertEqual(self.prepare(prompt="another")["state"], "TOO_MANY_PLANS")
        for plan, state in ((stale, "STALE_PLAN"), (revoked, "CONSENT_REVOKED")):
            pid = plan["plan_id"]
            self.assertEqual(self.call("list_jobs", plan_id=pid)["review"]["state"], state)
            self.assertEqual(self.submit(plan)["state"], state)
            with self.assertRaises(Fault) as exc:
                self.app.owner_decision(pid, plan["fingerprint"], True)
            self.assertEqual(exc.exception.code, state)
        self.assertEqual(self.transport.count("POST"), 1)

    def test_competing_wait_and_shutdown_during_prepare(self):
        pending = self.prepare()
        entered, release, waiting = Event(), Event(), Event()
        original = self.app._compile

        def slow(*args, **kw):
            entered.set()
            self.assertTrue(release.wait(4))
            return original(*args, **kw)

        wait_for_change = self.app.review_changed.wait

        def mark_wait(timeout):
            waiting.set()
            return wait_for_change(timeout)

        with (patch.object(self.app, "_compile", slow), patch.object(self.app.review_changed, "wait", mark_wait),
              ThreadPoolExecutor(4) as pool):
            prepare = pool.submit(self.prepare, prompt="prepare racing shutdown")
            self.assertTrue(entered.wait(2))
            try:
                wait = pool.submit(self.call, "list_jobs", plan_id=pending["plan_id"], wait_ms=3000)
                self.assertTrue(waiting.wait(0.5))
                second = pool.submit(self.call, "list_jobs", plan_id=pending["plan_id"], wait_ms=3000)
                self.assertEqual(second.result(0.35)["review"]["state"], "CONSENT_REQUIRED")
                self.assertFalse(wait.done())
                pool.submit(self.app.close).result(0.35)
                self.assertEqual(wait.result(0.35)["state"], "SESSION_ENDED")
            finally:
                release.set()
            self.assertEqual(prepare.result(2)["state"], "SESSION_ENDED")
        self.assertEqual(self.transport.count("POST"), 0)

    def test_submit_does_not_use_cached_catalog(self):
        for change in ("removed", "schema", "unavailable", "denied", "timeout"):
            with self.subTest(change=change):
                plan = self.prepare()
                self.assertEqual(plan["state"], "PREPARED", plan)
                self.assertTrue(self.approve(plan))
                original = self.transport.maps[KREA]
                route = "/models?kind=image"
                before = self.transport.count("GET", route)
                try:
                    if change == "removed":
                        del self.transport.maps[KREA]
                    elif change == "schema":
                        self.transport.maps[KREA] = replace(original, schema={"type": "object"})
                    elif change == "timeout":
                        with patch.object(self.transport, "request", side_effect=TimeoutError):
                            self.assertEqual(self.submit(plan)["state"], "PLAN_CHANGED")
                    else:
                        self.transport.replies["GET", route] = Reply(403 if change == "denied" else 503, {})
                    if change != "timeout":
                        self.assertEqual(self.submit(plan)["state"], "PLAN_CHANGED")
                        self.assertEqual(self.transport.count("GET", route), before + 1)
                    self.assertEqual(self.submit(plan)["state"], "UNKNOWN_PLAN")
                    self.assertEqual(self.call("list_jobs")["jobs"], [])
                    self.assertEqual(self.transport.count("POST"), 0)
                finally:
                    self.transport.maps[KREA] = original

    def test_plan_expires_at_tariff_boundary_while_waiting_for_reservation(self):
        from unittest.mock import patch

        base = self.now
        mapping = self.app.adapter.maps[KREA]
        self.app.adapter.maps[KREA] = replace(mapping, tariff_expiry=base + 60)
        for elapsed, state in ((59, "ACCEPTED"), (60, "PLAN_EXPIRED"), (61, "PLAN_EXPIRED")):
            self.now = base
            plan = self.prepare(prompt=str(elapsed))
            self.assertEqual(plan["expires_at"], base + 60)
            self.assertTrue(self.approve(plan))
            reserve = self.app.journal.reserve

            def delayed(plan, attempt):
                self.now = base + elapsed
                return reserve(plan, attempt)

            with patch.object(self.app.journal, "reserve", side_effect=delayed):
                self.assertEqual(self.submit(plan)["state"], state)
        self.assertEqual(self.transport.count("POST"), 1)

    def test_changes_after_consent_invalidate_exact_snapshot(self):
        refs = self.root / "inputs" / "red.png"
        for what in ("file", "tariff", "rate", "currency", "expiry", "map", "snapshot", "seed"):
            with self.subTest(what=what):
                refs.write_bytes(png("red"))
                plan = self.prepare(QWEN, references=["red.png"])
                self.approve(plan)
                original = self.app.plans[plan["plan_id"]]
                record = self.app.adapter.maps[QWEN]
                if what == "file":
                    refs.write_bytes(png("green"))
                elif what == "tariff":
                    self.app.adapter.maps[QWEN] = replace(record, tariff_version="different")
                elif what == "rate":
                    self.app.adapter.maps[QWEN] = replace(record, rates=(("", "0.15"),))
                elif what == "currency":
                    self.app.adapter.maps[QWEN] = replace(record, currency="EUR")
                elif what == "expiry":
                    self.app.adapter.maps[QWEN] = replace(record, tariff_expiry=self.now + 120)
                elif what == "map":
                    self.app.adapter.maps[QWEN] = replace(record, ref_field="image_url")
                elif what == "snapshot":
                    self.app.plans[plan["plan_id"]] = replace(original, snapshot=replace(original.snapshot, body=b"{}"))
                else:
                    self.app.plans[plan["plan_id"]] = replace(original, parameters={"seed": 0})
                self.assertEqual(self.submit(plan)["state"], "PLAN_CHANGED")
                self.app.adapter.maps[QWEN] = record
        self.assertEqual(self.transport.count("POST"), 0)

    def test_live_selection_fails_closed_without_inspecting_credentials(self):
        from xfield_mcp.server import select_mode

        for provider, mode, expected in (("xfield", "live", "LIVE_DISABLED"),
                                         ("different", "simulate", "UNSUPPORTED_PROVIDER")):
            with self.subTest(provider=provider, mode=mode), self.assertRaises(Fault) as exc:
                select_mode(provider, mode)
            self.assertEqual(exc.exception.code, expected)
