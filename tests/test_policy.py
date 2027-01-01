import unittest
from dataclasses import replace
from datetime import datetime
from unittest.mock import patch

from test_contract import KREA, QWEN, WAN, Rig
from xfield_mcp import simulation
from xfield_mcp.common import Fault


class PolicyChecks(Rig, unittest.TestCase):
    def test_v5_legacy_caps_survive_reopen_until_owner_saves_daily_policy(self):
        journal = self.app.journal
        legacy = journal.save_policy(replace(journal.policy(), daily=25, create=10, edit=0, video=0, wait=45))
        job = self.complete(self.prepare())
        other, transport, consent = simulation.open_session(self.root, now=lambda: self.now)
        self.addCleanup(other.close)
        self.assertEqual(other.journal.policy(), legacy)
        args = dict(model_id=QWEN, operation="image.edit", prompt="synthetic", parameters={}, references=["red.png"])
        legacy_plan = other.call("prepare", args)
        with self.assertRaisesRegex(Fault, "PRICE_LIMIT"):
            consent.review(legacy_plan["plan_id"], lambda _: True)
        saved = other.journal.save_policy(replace(legacy, create=25, edit=25, video=25, wait=600))
        self.assertEqual(saved.revision, legacy.revision + 1)
        self.assertEqual(other.journal.get(job["job_id"])["state"], "COMPLETED")
        self.assertEqual(other.journal.budget()["available"], 15)
        self.assertFalse(consent.review(legacy_plan["plan_id"], lambda _: True))
        plan = other.call("prepare", args)
        self.assertTrue(consent.review(plan["plan_id"], lambda _: True))
        self.assertEqual(other.call("submit", dict(plan_id=plan["plan_id"]))["state"], "ACCEPTED")
        self.assertEqual(transport.count("POST"), 2)

    def test_daily_only_policy_reports_insufficient_budget_not_an_operation_cap(self):
        journal = self.app.journal
        journal.save_policy(replace(journal.policy(), daily=9, create=9, edit=9, video=9))
        plan = self.prepare()
        self.assertEqual((plan["state"], plan["amount"]), ("PREPARED", "0.10"))
        with self.assertRaisesRegex(Fault, "BUDGET_LIMIT"):
            self.approve(plan)
        self.assertEqual(self.transport.count("POST"), 0)

    def test_waiting_is_shared_but_only_origin_can_submit_and_either_owner_can_revoke(self):
        other, _, _ = simulation.open_session(self.root, now=lambda: self.now)
        self.addCleanup(other.close)
        other.journal.save_policy(replace(other.journal.policy(), slots=1))
        running = self.prepare(prompt="occupies slot")
        self.assertTrue(self.approve(running))
        running = self.submit(running)
        waiting = self.prepare(prompt="must not enter the journal")
        self.assertTrue(self.approve(waiting))
        self.assertEqual(self.submit(waiting)["state"], "NO_SLOT")
        pid = waiting["plan_id"]
        args = {"plan_id": pid}
        for app in (self.app, other):
            rows = app.call("list_jobs", {}).get("waiting", [])
            self.assertEqual([(row["plan_id"], row["state"], row["reason"], row["expires_at"]) for row in rows],
                             [(pid, "WAITING_SLOT", "NO_SLOT", waiting["expires_at"])])
            self.assertNotIn("must not enter", str(rows))
        self.assertEqual(other.call("submit", args)["state"], "UNKNOWN_PLAN")
        self.call("cancel", job_id=running["job_id"])
        self.assertEqual(self.observe(running)["state"], "CANCELLED")
        self.assertEqual(self.transport.count("POST"), 1)
        other.revoke_waiting(pid)
        self.assertEqual(self.call("list_jobs")["waiting"], [])
        self.assertEqual(self.submit(waiting)["state"], "CONSENT_REVOKED")
        self.assertFalse(self.approve(waiting))
        self.assertEqual(self.transport.count("POST"), 1)

    def test_waiting_invalidates_at_expiry_and_on_policy_revision(self):
        other, _, _ = simulation.open_session(self.root, now=lambda: self.now)
        self.addCleanup(other.close)
        for state in ("PLAN_EXPIRED", "POLICY_CHANGED"):
            with self.subTest(state=state):
                plan = self.prepare(prompt=state)
                self.assertTrue(self.approve(plan))
                waiting, = other.call("list_jobs", {})["waiting"]
                self.assertEqual((waiting["plan_id"], waiting["state"]), (plan["plan_id"], "CONFIRMED"))
                if state == "PLAN_EXPIRED":
                    self.now = plan["expires_at"]
                else:
                    policy = other.journal.policy()
                    other.journal.save_policy(replace(policy, daily=policy.daily + 1))
                self.assertEqual(other.call("list_jobs", {})["waiting"], [])
                self.assertEqual(self.submit(plan)["state"], state)
                self.assertEqual(self.transport.count("POST"), 0)

    def test_each_account_slot_limit_blocks_the_next_submit(self):
        for limit in range(1, 5):
            with self.subTest(limit=limit):
                journal = self.app.journal
                journal.save_policy(replace(journal.policy(), slots=limit))
                accepted, before = [], self.transport.count("POST")
                for i in range(limit + 1):
                    plan = self.prepare(prompt=f"limit {limit}, job {i}")
                    self.assertTrue(self.approve(plan))
                    result = self.submit(plan)
                    self.assertEqual(result["state"], "ACCEPTED" if i < limit else "NO_SLOT")
                    if i < limit:
                        accepted.append(result)
                self.assertEqual(self.transport.count("POST") - before, limit)
                for job in accepted:
                    self.call("cancel", job_id=job["job_id"])
                    self.assertEqual(self.observe(job)["state"], "CANCELLED")

    def test_revision_conflict_and_reverted_pause_invalidate_consent(self):
        other, _, _ = simulation.open_session(self.root, now=lambda: self.now)
        self.addCleanup(other.close)
        before = self.app.journal.policy()
        plan = self.prepare()
        self.assertTrue(self.approve(plan))
        paused = other.journal.save_policy(replace(before, paused=True))
        with self.assertRaises(Fault) as conflict:
            self.app.journal.save_policy(replace(before, slots=1))
        self.assertEqual(conflict.exception.code, "POLICY_CONFLICT")
        other.journal.save_policy(replace(paused, paused=False))
        self.assertEqual(self.submit(plan)["state"], "POLICY_CHANGED")
        self.assertEqual(self.transport.count("POST"), 0)

    def test_policy_change_after_reservation_prevents_post(self):
        plan = self.prepare()
        self.assertTrue(self.approve(plan))
        reserve = self.app.journal.reserve

        def pause_after_reservation(*args):
            result = reserve(*args)
            self.app.journal.save_policy(replace(self.app.journal.policy(), paused=True))
            return result

        with patch.object(self.app.journal, "reserve", side_effect=pause_after_reservation):
            self.assertEqual(self.submit(plan)["state"], "POLICY_CHANGED")
        self.assertEqual(self.transport.count("POST"), 0)
        self.assertEqual(self.app.journal.budget()["reserved"], 0)

    def test_open_balances_cross_midnight_and_estimate_is_replaced_by_fact(self):
        self.now = datetime(2030, 1, 1, 23, 59, 44).timestamp()
        journal = self.app.journal
        journal.save_policy(replace(journal.policy(), daily=30))
        plan = self.prepare(WAN, references=["red.png"], parameters={"duration": 7})
        self.assertTrue(self.approve(plan))
        job = self.submit(plan)
        self.assertEqual((journal.budget()["available"], journal.budget()["reserved"]), (4, 26))
        self.now = datetime(2030, 1, 2, 0, 0, 10).timestamp()
        other, _, _ = simulation.open_session(self.root, now=lambda: self.now)
        self.addCleanup(other.close)
        self.assertEqual(other.journal.budget()["reserved"], 26)
        for _ in range(3):
            result = self.observe(job)
        self.assertEqual(result["state"], "COMPLETED")
        self.assertEqual((journal.budget()["estimate"], journal.budget()["reserved"]), (26, 0))
        for _ in range(2):
            journal.record_charge(job["job_id"], 31, "USD")
        self.assertEqual((journal.budget()["fact"], journal.budget()["estimate"], journal.budget()["available"]), (31, 0, -1))
        self.now = datetime(2030, 1, 3, 0, 0, 10).timestamp()
        self.assertEqual(journal.budget()["available"], 30)

    def test_limits_account_and_model_are_independent(self):
        journal = self.app.journal
        policy = journal.policy()
        for slots in (1, 2, 3, 4):
            policy = journal.save_policy(replace(policy, slots=slots))
            self.assertEqual(journal.budget()["slots"], slots)
        self.app.adapter.account_slots = 3
        self.app.adapter.maps[KREA] = replace(self.app.adapter.maps[KREA], slots=1)
        first = self.prepare(prompt="first image")
        self.approve(first)
        active = self.submit(first)
        second = self.prepare(prompt="second image")
        self.approve(second)
        self.assertEqual(self.submit(second)["state"], "NO_SLOT")
        for i in range(2):
            plan = self.prepare(WAN, prompt=str(i), references=["red.png"])
            self.approve(plan)
            self.assertEqual(self.submit(plan)["state"], "ACCEPTED")
        extra = self.prepare(WAN, prompt="fourth", references=["red.png"])
        self.approve(extra)
        self.assertEqual(self.submit(extra)["state"], "NO_SLOT")
        self.call("cancel", job_id=active["job_id"])
        self.assertEqual(journal.budget()["active"], 3)
        self.assertEqual(self.observe(active)["state"], "CANCELLED")
        self.assertEqual(journal.budget()["active"], 2)
        self.assertEqual(self.transport.count("POST"), 3)
