import concurrent.futures
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from test_contract import KREA, QWEN, Rig
from xfield_mcp import simulation
from xfield_mcp.adapter import Reply


class Queue(Rig, unittest.TestCase):
    def second_session(self):
        app, transport, consent = simulation.open_session(self.root, now=lambda: self.now)
        self.addCleanup(app.close)
        return app, transport, consent

    def test_open_session_never_initializes_wrong_root(self):
        from xfield_mcp.common import Fault

        wrong = self.root / "outputs"
        with self.assertRaises(Fault) as exc:
            simulation.open_session(wrong, now=lambda: self.now)
        self.assertEqual(exc.exception.code, "UNSAFE_ROOT")
        self.assertEqual(list(wrong.iterdir()), [])
        self.assertEqual(self.transport.count("POST"), 0)

    def test_rollback_of_journal_bytes_on_same_file_blocks_old_plan(self):
        from xfield_mcp.common import Fault

        a, b = self.prepare(), self.prepare()
        self.approve(b)
        path = self.root / "state" / "journal.sqlite3"
        old = path.read_bytes()
        self.complete(a)
        with path.open("r+b") as stream:
            stream.write(old)
            stream.truncate()
        self.assertEqual(self.submit(b)["state"], "JOURNAL_UNAVAILABLE")
        with self.assertRaises(Fault) as exc:
            self.second_session()
        self.assertEqual(exc.exception.code, "JOURNAL_UNAVAILABLE")
        self.assertEqual(self.transport.count("POST"), 1)

    def test_restart_refuses_replaced_witness_even_with_matching_bytes(self):
        from xfield_mcp.common import Fault

        job = self.complete(self.prepare())
        path = self.root / "state" / "journal-witness.sqlite3"
        backup = path.with_suffix(".saved")
        path.rename(backup)
        shutil.copyfile(backup, path)
        self.assertEqual(self.call("status", job_id=job["job_id"])["state"], "JOURNAL_UNAVAILABLE")
        with self.assertRaises(Fault) as exc:
            self.second_session()
        self.assertEqual(exc.exception.code, "JOURNAL_UNAVAILABLE")
        self.assertEqual(self.transport.count("POST"), 1)

    def _crash_poll_commit(self, job_id, phase="before", write=2, *, retry_after=None):
        options = [str(retry_after)] if retry_after is not None else []
        result = subprocess.run(
            [sys.executable, "-B", "-S", "-m", "tests.offline_acceptance", "-m", "tests.stdio_fixture",
             str(self.root), "crash-poll-commit", phase, job_id, str(self.now), str(write), *options],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=12)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (49, b"", b""))

    def test_poll_commit_boundary_crash_keeps_both_jobs_recoverable(self):
        for write, phase in ((1, "before"), (1, "after"), (2, "before"), (2, "after")):
            with self.subTest(write=write, phase=phase):
                jobs = []
                posts = self.transport.count("POST")
                for label in ("first", "other"):
                    plan = self.prepare(prompt=f"{write} {phase} {label}")
                    self.assertTrue(self.approve(plan))
                    jobs.append(self.submit(plan))
                if write == 2:
                    for state in ("IN_QUEUE", "IN_PROGRESS"):
                        self.assertEqual(self.observe(jobs[0])["state"], state)
                    self.now += 2
                gets = self.transport.count("GET", "/status")
                self._crash_poll_commit(jobs[0]["job_id"], phase, write)
                self.assertEqual(self.transport.count("GET", "/status"), gets + int(write == 2))
                other, _, _ = self.second_session()
                for job in reversed(jobs):
                    args = {"job_id": job["job_id"]}
                    replay = other.call("submit", {"plan_id": job["plan_id"]})
                    self.assertEqual((replay["job_id"], replay["request_id"]), (job["job_id"], job["request_id"]))
                    if write == 2 and job is jobs[0]:
                        self.assertEqual(replay["state"], "COMPLETED" if phase == "after" else "IN_PROGRESS")
                        reads = self.transport.count("GET", "/status")
                        if phase == "before":
                            self.assertEqual(other.call("status", args)["state"], "POLL_TOO_SOON")
                            self.now += 2
                        self.assertEqual(other.call("status", args)["state"], "COMPLETED")
                        self.assertEqual(self.transport.count("GET", "/status"), reads + int(phase == "before"))
                        self.assertEqual(other.call("fetch", args)["state"], "FETCHED")
                        continue
                    if phase == "after" and job is jobs[0]:
                        self.assertEqual(other.call("status", args)["state"], "POLL_TOO_SOON")
                    for state in ("IN_QUEUE", "IN_PROGRESS", "COMPLETED"):
                        self.now += 2
                        self.assertEqual(other.call("status", args)["state"], state)
                self.assertEqual(self.transport.count("POST"), posts + 2)

    def test_orphaned_poll_cooldown_starts_when_owner_is_observed_dead(self):
        other, _, _ = self.second_session()
        plan = self.prepare()
        self.assertTrue(self.approve(plan))
        job = self.submit(plan)
        args = {"job_id": job["job_id"]}
        base = self.now
        active = other.journal._active

        with ExitStack() as owner:
            self.now = base + 9
            attempt = owner.enter_context(self.app.journal.attempt_lease())
            _, blocked, _ = self.app.journal.reserve_poll(job["job_id"], attempt)
            self.assertIsNone(blocked)

            def observe_dead(token):
                self.assertEqual(token, attempt)
                # A already passed its dispatch guard; it sends without committing the result.
                self.now = base + 11
                reply = self.app.adapter.job(job["model_id"], job["request_id"], "status")
                self.assertEqual(reply.data["status"], "IN_QUEUE")
                owner.close()
                self.now = base + 11.125
                return active(token)

            self.now = base + 10
            with patch.object(other.journal, "_active", side_effect=observe_dead):
                self.assertEqual(other.call("status", args)["state"], "POLL_TOO_SOON")

        self.now = base + 12
        early = other.call("status", args)
        self.assertEqual(self.transport.count("GET", "/status"), 1, early)
        self.assertEqual((early["state"], early["retry_at"]), ("POLL_TOO_SOON", base + 13.125))
        self.now = base + 13.125
        resumed = other.call("status", args)
        self.assertEqual((resumed["state"], resumed["job_id"], resumed["request_id"]),
                         ("IN_PROGRESS", job["job_id"], job["request_id"]))
        self.assertEqual(self.transport.count("GET", "/status"), 2)
        self.assertEqual(self.transport.count("POST"), 1)

    def test_crashed_poll_on_last_retry_closes_cycle_without_a_seventh_get(self):
        jobs = []
        for label in ("exhausts", "independent"):
            plan = self.prepare(prompt=label)
            self.assertTrue(self.approve(plan))
            jobs.append(self.submit(plan))
        job, independent = jobs
        args = {"job_id": job["job_id"]}
        route = f"/{job['request_id']}/status"
        base = self.now
        request = self.transport.request

        def slow(*pos, **kw):
            reply = request(*pos, **kw)
            self.now += 3
            return reply

        with patch.object(self.transport, "request", side_effect=slow):
            for elapsed in (0, 43, 86, 129, 172):
                self.now = base + elapsed
                self.transport.replies["GET", route] = Reply(503, {}, retry_after=40)
                failure = self.call("status", **args)
                self.assertEqual((failure["state"], failure["retry_at"]), ("RETRY_LATER", base + elapsed + 43))
        self.now = base + 215
        self._crash_poll_commit(job["job_id"], retry_after=40)
        self.assertEqual(self.transport.count("GET", route), 6)

        other, transport, _ = self.second_session()
        self.now = base + 219
        with patch("xfield_mcp.journal.random.uniform", side_effect=lambda _low, high: high):
            timed_out = other.call("status", args)
            self.assertEqual(other.call("status", {"job_id": independent["job_id"]})["state"], "IN_QUEUE")
            self.now = base + 221
            early = other.call("status", args)
            self.assertEqual(self.transport.count("GET", route), 6, (timed_out, early))
            self.assertEqual((timed_out["state"], timed_out["retry_at"]), ("WAIT_TIMEOUT", base + 249))
            self.assertEqual((timed_out["job_id"], timed_out["request_id"]), (job["job_id"], job["request_id"]))
            self.assertEqual((early["state"], early["retry_at"]), ("POLL_TOO_SOON", base + 249))
            replay = other.call("submit", {"plan_id": job["plan_id"]})
            self.assertEqual((replay["state"], replay["updated_at"]), (job["state"], job["updated_at"]))

            self.now = base + 249
            transport.replies["GET", route] = Reply(503, {})
            fresh = other.call("status", args)
        self.assertEqual((fresh["state"], fresh["retry_at"]), ("RETRY_LATER", base + 253))
        self.assertEqual((fresh["job_id"], fresh["request_id"]), (job["job_id"], job["request_id"]))
        self.assertEqual(self.transport.count("GET", route), 7)
        self.assertEqual(self.transport.count("POST"), 2)

    def test_crashed_poll_before_last_retry_keeps_budget_and_backoff_ordinal(self):
        plan = self.prepare()
        self.assertTrue(self.approve(plan))
        job = self.submit(plan)
        args = {"job_id": job["job_id"]}
        other, transport, _ = self.second_session()
        base = self.now

        with patch("xfield_mcp.journal.random.uniform", side_effect=lambda _low, high: high):
            for elapsed in (0, 6):
                self.now = base + elapsed
                self._crash_poll_commit(job["job_id"], retry_after=40)
                self.now += 4
                for _ in range(2):
                    recovery = other.call("status", args)
                    self.assertEqual((recovery["state"], recovery["retry_at"]), ("POLL_TOO_SOON", self.now + 2))
            self.now = base + 12
            transport.replies["GET", "/status"] = Reply(503, {})
            third = other.call("status", args)
            self.assertEqual((third["state"], third["retry_at"]), ("RETRY_LATER", base + 28))
            self.now = base + 28
            self._crash_poll_commit(job["job_id"], retry_after=40)
            self.now = base + 32
            for _ in range(2):
                recovery = other.call("status", args)
                self.assertEqual((recovery["state"], recovery["retry_at"]), ("RETRY_LATER", base + 62))
            self.assertEqual(self.transport.count("GET", "/status"), 4)
            for elapsed, expected in ((62, "RETRY_LATER"), (92, "WAIT_TIMEOUT")):
                self.now = base + elapsed
                transport.replies["GET", "/status"] = Reply(503, {})
                self.assertEqual(other.call("status", args)["state"], expected)
        self.assertEqual(self.transport.count("GET", "/status"), 6)
        self.assertEqual(self.transport.count("POST"), 1)

    def test_crashed_poll_from_closed_cycle_does_not_charge_new_cycle(self):
        plan = self.prepare()
        self.assertTrue(self.approve(plan))
        job = self.submit(plan)
        args = {"job_id": job["job_id"]}
        self._crash_poll_commit(job["job_id"], retry_after=40)
        other, transport, _ = self.second_session()

        self.now += 600
        self.assertEqual(other.call("status", args)["state"], "WAIT_TIMEOUT")
        recovery = other.call("status", args)
        self.assertEqual((recovery["state"], recovery["retry_at"]), ("POLL_TOO_SOON", self.now + 2))
        self.assertEqual(self.transport.count("GET", "/status"), 1)
        self.now += 2
        transport.replies["GET", "/status"] = Reply(503, {})
        with patch("xfield_mcp.journal.random.uniform", side_effect=lambda _low, high: high):
            fresh = other.call("status", args)
        self.assertEqual((fresh["state"], fresh["retry_at"]), ("RETRY_LATER", self.now + 4))
        self.assertEqual(self.transport.count("GET", "/status"), 2)
        self.assertEqual(self.transport.count("POST"), 1)

    def test_cancel_restart_and_pruned_history_keep_generation(self):
        a, b = self.prepare(), self.prepare()
        self.approve(a)
        self.approve(b)
        job = self.submit(a)
        self.call("cancel", job_id=job["job_id"])
        self.assertEqual(self.observe(job)["state"], "CANCELLED")
        app, _, _ = self.second_session()
        self.assertEqual(app.call("status", {"job_id": job["job_id"]})["state"], "CANCELLED")
        with self.app.journal.transaction() as db:
            db.execute("DELETE FROM jobs WHERE job_id=?", (job["job_id"],))
        self.assertEqual(self.submit(b)["state"], "STALE_PLAN")
        self.assertEqual(self.transport.count("POST"), 1)

    def test_ended_dispatch_becomes_unknown_without_closing_server(self):
        for step in ("transport", "journal"):
            with self.subTest(step=step):
                plan = self.prepare(prompt=step)
                self.approve(plan)
                original = self.transport.request
                known_ids = []

                def dispatch(request, **kwargs):
                    result = original(request, **kwargs)
                    if request.method == "POST":
                        known_ids.append(result.data["request_id"])
                        if step == "transport":
                            raise sqlite3.OperationalError("synthetic interruption")
                    return result

                with patch.object(self.transport, "request", side_effect=dispatch), patch.object(
                    self.app.journal, "submitted", side_effect=(sqlite3.OperationalError if step == "journal"
                                                               else self.app.journal.submitted)
                ):
                    job = self.submit(plan)
                self.assertEqual(job["state"], "UNKNOWN_SUBMISSION")
                self.assertEqual(self.submit(plan)["state"], "UNKNOWN_SUBMISSION")
                self.assertEqual(self.call("status", job_id=job["job_id"])["state"], "UNKNOWN_SUBMISSION")
                self.assertEqual(self.prepare(prompt=step)["state"], "OPERATION_BUSY")
                self.assertTrue(self.consent.recover(job["job_id"], known_ids[0]))
                self.assertEqual(self.observe(job)["request_id"], known_ids[0])
        self.assertEqual(self.transport.count("POST"), 2)

    def test_operation_key_is_stable_across_roots_and_property_order(self):
        first = self.prepare(parameters={"image_size": {"height": 512, "width": 256}, "num_inference_steps": 8})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            simulation.initialize(root)
            other, _, _ = simulation.open_session(root, now=lambda: self.now)
            try:
                args = dict(model_id=KREA, operation="image.generate", prompt="only synthetic", references=[],
                            currency="USD", ceiling="1", parameters={"num_inference_steps": 8, "image_size": {"width": 256, "height": 512}})
                equivalent = other.call("prepare", args)
                self.assertEqual(first["operation_key"], equivalent["operation_key"])
                args["parameters"]["seed"] = 0
                self.assertNotEqual(first["operation_key"], other.call("prepare", args)["operation_key"])
            finally:
                other.close()

    def test_recovery_requires_exact_attempt_not_identical_body(self):
        plan = self.prepare()
        self.approve(plan)
        self.transport.timeout_after_post = True
        job = self.submit(plan)
        from xfield_mcp.adapter import Request, ORIGIN

        sent = self.transport.last_post
        foreign = self.transport.request(Request("POST", ORIGIN, sent.path, sent.body), timeout=30)
        self.assertFalse(self.consent.recover(job["job_id"], foreign.data["request_id"]))
        self.assertTrue(self.consent.recover(job["job_id"], self.transport.last_unknown_id))
        self.assertEqual(self.call("cancel", job_id=job["job_id"])["state"], "RECOVERY_READ_ONLY")
        self.assertEqual(self.transport.count("PUT"), 0)

    def test_stale_plan_never_submits_after_winner_completes(self):
        for early in (False, True):
            with self.subTest(early=early):
                before = self.transport.count("POST")
                a = self.prepare(prompt=str(early))
                b = self.prepare(prompt=str(early))
                if early:
                    self.approve(b)
                first = self.complete(a)
                if not early:
                    self.approve(b)
                self.assertEqual(self.submit(b)["state"], "STALE_PLAN")
                self.assertEqual(self.submit(a)["job_id"], first["job_id"])
                self.assertEqual(self.transport.count("POST"), before + 1)
                c = self.prepare(prompt=str(early))
                self.complete(c)
                self.assertEqual(self.transport.count("POST"), before + 2)

    def test_tariff_expiring_after_reservation_refuses_post_and_frees_slot(self):
        other, _, consent = self.second_session()
        args = dict(model_id=KREA, operation="image.generate", prompt="only synthetic", parameters={},
                    references=[], ceiling="1.00", currency="USD")
        old = other.call("prepare", args)
        self.assertTrue(consent.review(old["plan_id"], lambda _: True))
        for slot in range(3):
            active = self.prepare(prompt=f"unrelated {slot}")
            self.assertTrue(self.approve(active))
            self.assertEqual(self.submit(active)["state"], "ACCEPTED")
        route = "GET", "/models?kind=image"
        reply = self.transport._catalog(route[1])
        next(row for row in reply.data["data"] if row["id"] == KREA)["pricing"]["expires_at"] = int(self.now + 60)
        self.transport.replies[route] = reply
        plan = self.prepare()
        self.assertEqual(plan["operation_key"], old["operation_key"])
        self.assertTrue(self.approve(plan))
        reserve = self.app.journal.reserve

        def expires_after_commit(plan, attempt):
            reserved = reserve(plan, attempt)
            self.now = plan.expires_at
            return reserved

        self.transport.replies[route] = reply
        with patch.object(self.app.journal, "reserve", side_effect=expires_after_commit):
            expired = self.submit(plan)
        self.assertEqual(expired["state"], "PLAN_EXPIRED")
        self.assertFalse(expired["ok"])
        self.assertNotIn("request_id", expired)
        self.assertEqual(self.submit(plan), expired)
        self.assertEqual(other.call("status", {"job_id": expired["job_id"]}), expired)
        self.assertEqual(other.call("submit", {"plan_id": old["plan_id"]})["state"], "STALE_PLAN")
        self.assertEqual(self.transport.count("POST"), 3)
        fresh = other.call("prepare", args)
        self.assertTrue(consent.review(fresh["plan_id"], lambda _: True))
        self.assertEqual(other.call("submit", {"plan_id": fresh["plan_id"]})["state"], "ACCEPTED")
        self.assertEqual(self.transport.count("POST"), 4)

    def test_operation_key_normalization_does_not_reuse_approval(self):
        from dataclasses import replace

        first = self.prepare(QWEN, references=["red.png", "blue.png"])
        (self.root / "inputs" / "also-red.png").write_bytes((self.root / "inputs" / "red.png").read_bytes())
        self.now += 7
        old = self.app.adapter.maps[QWEN]
        self.app.adapter.maps[QWEN] = replace(old, tariff_version="next-tariff")
        again = self.prepare(QWEN, references=["also-red.png", "blue.png"], parameters={"steps": 20}, ceiling="2")
        self.assertEqual(first["operation_key"], again["operation_key"])
        json_integer = self.prepare(QWEN, references=["red.png", "blue.png"], parameters={"steps": 20.0})
        self.assertEqual(first["operation_key"], json_integer["operation_key"])
        self.assertNotEqual(first["fingerprint"], again["fingerprint"])
        for overrides in (dict(parameters={"seed": 0}), dict(prompt="other"), dict(references=["blue.png", "red.png"])):
            result = self.prepare(QWEN, **(dict(references=["red.png", "blue.png"]) | overrides))
            self.assertNotEqual(first["operation_key"], result["operation_key"])

    def test_only_four_slots_and_lost_reply_retains_slot(self):
        unknown = self.prepare(prompt="lost")
        self.approve(unknown)
        self.transport.timeout_after_post = True
        job = self.submit(unknown)
        self.assertEqual(job["state"], "UNKNOWN_SUBMISSION")
        self.assertNotIn("request_id", job)
        self.assertEqual(self.submit(unknown)["state"], "UNKNOWN_SUBMISSION")
        app, transport, consent = self.second_session()
        args = dict(model_id=KREA, operation="image.generate", prompt="lost", parameters={}, references=[],
                    ceiling="2", currency="USD")
        self.assertEqual(app.call("prepare", args)["state"], "OPERATION_BUSY")
        self.assertEqual(app.call("status", {"job_id": job["job_id"]})["state"], "UNKNOWN_SUBMISSION")
        self.assertEqual(app.call("cancel", {"job_id": job["job_id"]})["state"], "UNKNOWN_SUBMISSION")
        self.assertFalse(consent.recover(job["job_id"], "not-found"))
        self.assertEqual(transport.count("POST"), 1)
        jobs = []
        for number in range(3):
            plan = self.prepare(prompt=f"slot {number}")
            self.approve(plan)
            jobs.append(self.submit(plan))
        waiting = self.prepare(prompt="fifth slot")
        self.approve(waiting)
        self.assertEqual(self.submit(waiting)["state"], "NO_SLOT")
        self.assertEqual(self.transport.count("POST"), 4)
        for _ in range(3):
            self.observe(jobs[0])
        self.assertEqual(self.transport.count("POST"), 4)
        self.assertEqual(self.submit(waiting)["state"], "ACCEPTED")
        self.assertTrue(consent.recover(job["job_id"], self.transport.last_unknown_id))
        self.assertEqual(app.call("status", {"job_id": job["job_id"]})["state"], "IN_QUEUE")

    def test_journal_missing_or_replaced_fails_before_post(self):
        plan = self.prepare()
        self.approve(plan)
        path = self.root / "state" / "journal.sqlite3"
        path.rename(path.with_suffix(".saved"))
        path.touch()
        self.assertEqual(self.submit(plan)["state"], "JOURNAL_UNAVAILABLE")
        self.assertEqual(self.transport.count("POST"), 0)

    def test_restart_refuses_copied_journal_with_correct_context(self):
        job = self.complete(self.prepare())
        self.app.close()
        path = self.root / "state" / "journal.sqlite3"
        backup = path.with_suffix(".backup")
        path.rename(backup)
        shutil.copyfile(backup, path)
        from xfield_mcp.common import Fault

        with self.assertRaises(Fault) as exc:
            simulation.open_session(self.root, now=lambda: self.now)
        self.assertEqual(exc.exception.code, "JOURNAL_UNAVAILABLE")
        path.unlink()
        backup.rename(path)
        app, _, _ = self.second_session()
        self.assertEqual(app.call("status", {"job_id": job["job_id"]})["state"], "COMPLETED")

    def test_retry_after_cannot_extend_current_polling_cycle(self):
        plan = self.prepare()
        self.approve(plan)
        job = self.submit(plan)
        self.transport.replies["GET", "/status"] = Reply(429, {}, retry_after=700)
        first = self.observe(job)
        self.assertEqual(first["state"], "RETRY_LATER")
        before = self.transport.count("GET", suffix="/status")
        self.now += 601
        self.assertEqual(self.call("status", job_id=job["job_id"])["state"], "WAIT_TIMEOUT")
        self.assertEqual(self.transport.count("GET", suffix="/status"), before)
        self.now += 99
        self.assertEqual(self.call("status", job_id=job["job_id"])["state"], "IN_QUEUE")

    def test_successful_202_does_not_restart_polling_cycle(self):
        plan = self.prepare()
        self.approve(plan)
        job = self.submit(plan)
        base = self.now
        for elapsed in (0, 290, 580):
            self.now = base + elapsed
            self.transport.replies["GET", "/status"] = Reply(202, dict(model_id=KREA, request_id=job["request_id"], status="IN_PROGRESS"))
            self.assertEqual(self.call("status", job_id=job["job_id"])["state"], "IN_PROGRESS")
        self.now = base + 601
        self.assertEqual(self.call("status", job_id=job["job_id"])["state"], "WAIT_TIMEOUT")
        self.assertEqual(self.transport.count("GET", suffix="/status"), 3)
        self.assertEqual(self.call("status", job_id=job["job_id"])["request_id"], job["request_id"])

    def test_slow_status_completes_and_is_fetchable_without_overlapping_get(self):
        self._check_slow_status(("IN_QUEUE", "IN_PROGRESS", "COMPLETED"))

    def test_slow_status_errors_exhaust_budget_without_overlapping_get(self):
        self._check_slow_status(("RETRY_LATER",) * 5 + ("WAIT_TIMEOUT",), failing=True)

    def _check_slow_status(self, expected, *, failing=False):
        other, transport, _ = self.second_session()
        plan = self.prepare()
        self.assertTrue(self.approve(plan))
        job = self.submit(plan)
        args = {"job_id": job["job_id"]}
        original = self.transport.request
        blocked, states, counts = [], [], []
        for _ in expected:
            start = self.now
            if failing:
                self.transport.replies["GET", "/status"] = Reply(503, {}, retry_after=40)
                transport.replies["GET", "/status"] = Reply(503, {}, retry_after=40)

            def slow(*pos, **kw):
                reply = original(*pos, **kw)
                self.now = start + 2
                blocked.append(other.call("status", args)["state"])
                self.now = start + 3
                return reply

            with patch.object(self.transport, "request", side_effect=slow):
                result = self.call("status", **args)
            states.append(result["state"])
            counts.append(self.transport.count("GET", "/status"))
            if failing:
                self.assertEqual(result.get("retry_at"), start + 43, result)
                self.now = start + 42
                early = other.call("status", args)
                self.assertEqual(early["retry_at"], start + 43)
                self.assertEqual(self.transport.count("GET", "/status"), counts[-1])
                self.now = start + 43
            else:
                self.now += 1

        self.assertEqual(states, list(expected))
        self.assertEqual(blocked, ["POLL_IN_PROGRESS"] * len(expected))
        self.assertEqual(counts, list(range(1, len(expected) + 1)))
        if not failing:
            self.assertEqual(other.call("fetch", args)["state"], "FETCHED")
            self.assertEqual(other.call("status", args)["state"], "COMPLETED")
            self.assertEqual(self.transport.count("GET", "/status"), len(expected))
        self.assertEqual(self.transport.count("POST"), 1)

    def test_status_input_rejection_refers_to_existing_job_and_not_submission(self):
        plan = self.prepare()
        self.assertTrue(self.approve(plan))
        job = self.submit(plan)
        for code in (400, 415, 422):
            with self.subTest(code=code):
                self.transport.replies["GET", "/status"] = Reply(code, {})
                reply = self.observe(job)
                self.assertEqual((reply["job_id"], reply["request_id"]), (job["job_id"], job["request_id"]))
                self.assertEqual(self.prepare()["state"], "OPERATION_BUSY")
                self.assertEqual(self.transport.count("POST"), 1)
                self.assertNotIn("новый план", reply["next_action"].lower())
                self.assertIn("по тому же job_id", reply["next_action"])
                self.assertEqual(reply["state"], "STATUS_INPUT_REJECTED")
        self.assertEqual(self.observe(job)["state"], "IN_QUEUE")

    def test_poll_boundary_preserves_diagnostics_backoff_and_terminal(self):
        other, _, _ = self.second_session()
        cases = [(True, code, 0, state) for code, state in (
            (400, "STATUS_INPUT_REJECTED"), (415, "STATUS_INPUT_REJECTED"), (422, "STATUS_INPUT_REJECTED"),
            (401, "CHECK_ACCESS"), (402, "CHECK_BALANCE"), (404, "REQUEST_NOT_FOUND"), (204, "UNEXPECTED_STATUS"))]
        cases += [(True, 503, header, "WAIT_TIMEOUT") for header in (0, 1, 40)]
        cases += [(closed, code, 0, "COMPLETED" if code == 200 else "WAIT_TIMEOUT")
                  for closed in (False, True) for code in (202, 200)]
        cases += [(False, 503, 40, "WAIT_TIMEOUT")]
        previous = None
        for closed, code, header, expected in cases:
            with self.subTest(closed=closed, reply=code, retry_after=header):
                if previous:
                    # Retire the preceding job even when that subtest failed before reaching completion.
                    self.now += 60
                    self.call("cancel", **previous)
                    self.call("status", **previous)
                plan = self.prepare(prompt=f"late response {closed} {code} {header}")
                self.assertTrue(self.approve(plan))
                job = self.submit(plan)
                self.assertEqual(job["state"], "ACCEPTED", job)
                previous = args = {"job_id": job["job_id"]}
                base = self.now
                posts = self.transport.count("POST")
                self.assertEqual(self.call("status", **args)["state"], "IN_QUEUE")
                if code == 200:
                    self.assertEqual(self.observe(job)["state"], "IN_PROGRESS")
                else:
                    self.transport.replies["GET", "/status"] = Reply(
                        code, dict(model_id=KREA, request_id=job["request_id"], status="IN_PROGRESS"), retry_after=header)
                self.now = base + 599
                request = self.transport.request

                def reply_after_timeout(*pos, **kw):
                    reply = request(*pos, **kw)
                    if closed:
                        self.now = base + 600
                        timed_out = other.call("status", args)
                        self.assertEqual(timed_out["state"], "WAIT_TIMEOUT")
                        self.assertEqual(timed_out["request_id"], job["request_id"])
                        self.now = base + 601
                        before = self.transport.count("GET", "/status")
                        self.assertEqual(other.call("status", args)["state"], "POLL_IN_PROGRESS")
                        self.assertEqual(self.transport.count("GET", "/status"), before)
                    self.now = base + 602
                    return reply

                before = self.transport.count("GET", "/status")
                with patch.object(self.transport, "request", side_effect=reply_after_timeout):
                    late = self.call("status", **args)
                self.assertEqual((late["job_id"], late["request_id"]), (job["job_id"], job["request_id"]))
                recent = other.call("list_jobs", {})["jobs"]
                saved = next(row for row in recent if row["job_id"] == job["job_id"])
                self.assertEqual(saved["state"], "COMPLETED" if code == 200 else "IN_QUEUE")
                if code == 503:
                    self.now += 39 if header == 40 else 1.5
                    early = other.call("status", args)
                    self.assertEqual(self.transport.count("GET", "/status"), before + 1, early)
                    self.assertEqual(early["state"], "POLL_TOO_SOON")
                    self.assertEqual(early["retry_at"], late.get("retry_at"))
                    if header == 40:
                        self.assertEqual(early["retry_at"], base + 642)
                    else:
                        self.assertGreaterEqual(early["retry_at"], base + 604)
                    self.now = early["retry_at"]
                self.assertEqual(late["state"], expected)
                if expected == "STATUS_INPUT_REJECTED":
                    self.assertIn("по тому же job_id", late["next_action"])
                self.assertEqual(other.call("status", args)["state"], "COMPLETED" if code == 200 else "IN_PROGRESS")
                if code == 200:
                    self.assertEqual(other.call("fetch", args)["state"], "FETCHED")
                    self.assertEqual(self.transport.count("GET", "/status"), before + 1)
                    self.assertEqual(self.transport.count("POST"), posts)
                else:
                    self.now += 2
                    self.assertEqual(self.call("status", **args)["state"], "COMPLETED")

    def test_poll_does_not_dispatch_an_expired_reservation(self):
        other, _, _ = self.second_session()
        cases = [(599, False, False), (600, False, False), (602, False, False), (602, True, False), (602, True, True)]
        for elapsed, closed, inside_adapter in cases:
            with self.subTest(elapsed=elapsed, closed=closed, inside_adapter=inside_adapter):
                plan = self.prepare(prompt=f"dispatch expiry {elapsed} {closed} {inside_adapter}")
                self.assertTrue(self.approve(plan))
                job = self.submit(plan)
                args = {"job_id": job["job_id"]}
                base = self.now
                before = self.transport.count("GET", "/status")
                self.assertEqual(self.call("status", **args)["state"], "IN_QUEUE")
                self.now = base + 599
                target, method = ((self.app.adapter, "_request") if inside_adapter else (self.app.journal, "reserve_poll"))
                original = getattr(target, method)

                def delayed(*pos, **kw):
                    if not inside_adapter:
                        reservation = original(*pos, **kw)
                    if closed:
                        self.now = base + 600
                        self.assertEqual(other.call("status", args)["state"], "WAIT_TIMEOUT")
                    self.now = base + elapsed
                    return original(*pos, **kw) if inside_adapter else reservation

                with patch.object(target, method, side_effect=delayed):
                    reply = self.call("status", **args)
                self.assertEqual((reply["job_id"], reply["request_id"]), (job["job_id"], job["request_id"]))
                gets = self.transport.count("GET", "/status")
                if elapsed < 600:
                    self.assertEqual((reply["state"], gets), ("IN_PROGRESS", before + 2))
                    self.now += 2
                    self.assertEqual(other.call("status", args)["state"], "WAIT_TIMEOUT")
                else:
                    # Check and retire the job before assertions so baseline failures do not fill the queue.
                    resumed = other.call("status", args)
                    self.now += 2
                    finished = other.call("status", args)
                    self.assertEqual((reply["state"], gets), ("WAIT_TIMEOUT", before + 1))
                    self.assertEqual((resumed["state"], finished["state"]), ("IN_PROGRESS", "COMPLETED"))
                    continue
                self.assertEqual(other.call("status", args)["state"], "COMPLETED")

    def test_poll_cadence_uses_transport_start_after_delay_inside_adapter(self):
        other, _, _ = self.second_session()
        plan = self.prepare()
        self.assertTrue(self.approve(plan))
        job = self.submit(plan)
        args = {"job_id": job["job_id"]}
        request = self.app.adapter._request

        def delayed(*pos, **kw):
            self.now += 3
            return request(*pos, **kw)

        with patch.object(self.app.adapter, "_request", side_effect=delayed):
            self.assertEqual(self.call("status", **args)["state"], "IN_QUEUE")
        started = self.now
        self.now = started + 0.01
        early = other.call("status", args)
        self.assertEqual(self.transport.count("GET", "/status"), 1, early)
        self.assertEqual((early["state"], early["retry_at"]), ("POLL_TOO_SOON", started + 2))
        self.now = started + 2
        self.assertEqual(other.call("status", args)["state"], "IN_PROGRESS")
        self.assertEqual(self.transport.count("GET", "/status"), 2)

    def test_late_retry_uses_reserved_failure_number_in_both_close_orders(self):
        other, _, _ = self.second_session()
        for closed in (False, True):
            for code, header in ((503, 0), (429, 40), (503, 40)):
                with self.subTest(closed=closed, code=code, retry_after=header), patch(
                    "xfield_mcp.journal.random.uniform", side_effect=lambda _low, high: high,
                ):
                    plan = self.prepare(prompt=f"retry ordinal {closed} {code} {header}")
                    self.assertTrue(self.approve(plan))
                    job = self.submit(plan)
                    args = {"job_id": job["job_id"]}
                    base = self.now
                    request = self.transport.request
                    self.transport.replies["GET", "/status"] = Reply(503, {})
                    first = self.call("status", **args)
                    self.assertEqual((first["state"], first["retry_at"]), ("RETRY_LATER", base + 4))
                    self.now = base + 599
                    self.transport.replies["GET", "/status"] = Reply(code, {}, retry_after=header)

                    def late_reply(*pos, **kw):
                        reply = request(*pos, **kw)
                        if closed:
                            self.now = base + 600
                            self.assertEqual(other.call("status", args)["state"], "WAIT_TIMEOUT")
                        self.now = base + 602
                        return reply

                    with patch.object(self.transport, "request", side_effect=late_reply):
                        late = self.call("status", **args)
                    before = self.transport.count("GET", "/status")
                    deadline = base + 602 + max(8, header)
                    self.now = deadline - 1
                    early = other.call("status", args)
                    after_early = self.transport.count("GET", "/status")
                    self.now = deadline
                    self.transport.replies["GET", "/status"] = Reply(503, {})
                    fresh = self.call("status", **args)
                    self.now += 60
                    self.call("cancel", **args)
                    self.call("status", **args)
                    self.assertEqual((late["state"], late["retry_at"]), ("WAIT_TIMEOUT", deadline))
                    self.assertEqual((early["state"], early["retry_at"], after_early), ("POLL_TOO_SOON", deadline, before))
                    self.assertEqual((fresh["state"], fresh["retry_at"]), ("RETRY_LATER", deadline + 4))

    def test_response_codes_and_retry_budget_do_not_retry_writes(self):
        cases = {400: "CHECK_INPUT", 401: "CHECK_ACCESS", 402: "CHECK_BALANCE", 403: "CHECK_ACCESS",
                 404: "UNKNOWN_SUBMISSION", 415: "CHECK_INPUT", 422: "CHECK_INPUT"}
        for code, state in cases.items():
            with self.subTest(code=code):
                plan = self.prepare(prompt=f"POST status {code}")
                self.approve(plan)
                self.transport.replies["POST", f"/queue/{KREA}"] = Reply(code, {})
                expected = self.transport.count("POST") + 1
                self.assertEqual(self.submit(plan)["state"], state)
                self.assertEqual(self.submit(plan)["state"], state)
                self.assertEqual(self.transport.count("POST"), expected)
        plan = self.prepare(prompt="read retry")
        self.approve(plan)
        job = self.submit(plan)
        self.transport.replies["GET", "/status"] = Reply(429, {}, retry_after=43)
        self.assertEqual(self.observe(job)["state"], "RETRY_LATER")
        before = self.transport.count("GET", suffix="/status")
        self.now += 42
        self.assertEqual(self.call("status", job_id=job["job_id"])["state"], "RETRY_LATER")
        self.assertEqual(self.transport.count("GET", suffix="/status"), before)
        for _ in range(4):
            self.transport.replies["GET", "/status"] = Reply(503, {})
            self.now += 60
            self.assertEqual(self.call("status", job_id=job["job_id"])["state"], "RETRY_LATER")
        self.transport.replies["GET", "/status"] = Reply(503, {})
        self.now += 60
        self.assertEqual(self.call("status", job_id=job["job_id"])["state"], "WAIT_TIMEOUT")
        self.assertEqual(self.transport.count("GET", suffix="/status"), before + 5)
        self.transport.replies["GET", "/status"] = Reply(404, {})
        self.now += 30
        self.assertEqual(self.call("status", job_id=job["job_id"])["state"], "REQUEST_NOT_FOUND")
        self.assertEqual(self.observe(job)["state"], "IN_QUEUE")

    def test_cancel_is_one_write_and_observes_actual_outcome(self):
        for lost, complete in ((False, False), (True, False), (False, True)):
            with self.subTest(lost=lost, complete=complete):
                plan = self.prepare(prompt=f"cancel {lost} {complete}")
                self.approve(plan)
                job = self.submit(plan)
                self.transport.complete_before_cancel = complete
                self.transport.timeout_after_cancel = lost
                requested = self.call("cancel", job_id=job["job_id"])
                self.assertEqual(requested["state"], "CANCEL_REQUESTED")
                self.assertEqual(requested["cancel_disposition"], "unknown" if lost else "accepted")
                before = self.transport.count("PUT")
                self.call("cancel", job_id=job["job_id"])
                self.assertEqual(self.transport.count("PUT"), before)
                terminal = "COMPLETED" if complete else "CANCELLED"
                self.assertEqual(self.observe(job)["state"], terminal)
                self.assertEqual(self.call("cancel", job_id=job["job_id"])["state"], terminal)
        self.assertEqual(self.transport.billings(), 1)

    def test_cancel_denial_and_unexpected_reply_are_not_terminal(self):
        for code, disposition in ((403, "denied"), (404, "denied"), (429, "unknown"), (503, "unknown")):
            with self.subTest(code=code):
                plan = self.prepare(prompt=str(code))
                self.approve(plan)
                job = self.submit(plan)
                self.transport.replies["PUT", "/cancel"] = Reply(code, {})
                before = self.transport.count("PUT")
                for _ in range(2):
                    reply = self.call("cancel", job_id=job["job_id"])
                    self.assertEqual(reply.get("cancel_disposition"), disposition, reply)
                    self.assertEqual(reply["state"], "CANCEL_DENIED" if disposition == "denied" else "CANCEL_REQUESTED")
                self.assertEqual(self.observe(job)["state"], "IN_QUEUE")
                self.assertEqual(self.transport.count("PUT"), before + 1)

    def test_two_threads_replaying_same_plan_return_one_job(self):
        plan = self.prepare()
        self.approve(plan)
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            one, two = list(pool.map(self.submit, [plan, plan]))
        self.assertEqual(one["job_id"], two["job_id"])
        self.assertEqual(self.transport.count("POST"), 1)

    def test_journal_and_responses_omit_sensitive_payload(self):
        text = "DISTINCTIVE-PAYLOAD-MARKER"
        plan = self.prepare(QWEN, prompt=text, references=["red.png"])
        job = self.complete(plan)
        result = self.call("fetch", job_id=job["job_id"])
        self.assertNotIn(text, repr(plan) + repr(job) + repr(result))
        journal = (self.root / "state" / "journal.sqlite3").read_bytes()
        for forbidden in (text, "red.png", str(self.root), "data:image", "Bearer", "https://"):
            self.assertNotIn(forbidden.encode(), journal)
