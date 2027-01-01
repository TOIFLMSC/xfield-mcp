"""Child process for offline acceptance; never used by the project entry point."""
import os
import sys
import time
from dataclasses import replace
from pathlib import Path

from xfield_mcp.stdio_loop import run_stdio


async def child():
    from xfield_mcp import simulation
    from xfield_mcp.adapter import Reply
    from xfield_mcp.server import serve

    root, behavior = sys.argv[1:]
    now = 1800000000.0
    status_delay = {"status-delay": 3, "status-long-delay": 86_400, "status-short-wait": 300}.get(behavior)
    fetch_delay = {"fetch-retry": 3, "fetch-short-wait": 300}.get(behavior)
    short_wait = behavior in ("status-short-wait", "fetch-short-wait")
    clock = time.time if status_delay or fetch_delay else lambda: now
    app, transport, consent = simulation.open_session(Path(root), now=clock)
    if short_wait:
        app.journal.save_policy(replace(app.journal.policy(), wait=10))
    if behavior == "unknown-submit":
        transport.timeout_after_post = True
    if behavior == "damaged-profile":
        from unittest.mock import Mock
        from xfield_mcp.common import Fault
        app.adapter.connection = Mock()
        app.adapter.connection.contract.side_effect = Fault("UNVERIFIED_PROFILE")
    if behavior in ("crash", "hold", "crash-status") or status_delay:
        original = transport.request

        def dispatch(request, **kwargs):
            result = original(request, **kwargs)
            if behavior == "crash-status" and request.method == "GET" and request.path.endswith("/status"):
                release, deadline = Path(root, "state", "crash-status"), time.monotonic() + 5
                while not release.exists():
                    if time.monotonic() >= deadline:
                        raise TimeoutError
                    time.sleep(0.02)
                os._exit(48)
            if behavior != "crash-status" and request.method == "POST":
                if status_delay:
                    return replace(result, retry_after=status_delay)
                if behavior == "crash":
                    os._exit(47)
                release, deadline = Path(root, "state", "release-submit"), time.monotonic() + 5
                while not release.exists():
                    if time.monotonic() >= deadline:
                        raise TimeoutError
                    time.sleep(0.02)
            return result

        transport.request = dispatch

    def invoke(name, args):
        nonlocal now
        if behavior == "crash-waiting" and name == "list_jobs":
            os._exit(50)
        if behavior == "fail-live":
            raise RuntimeError("synthetic call failure")
        if name == "status":
            now += 2
        if name == "submit" and behavior == "late":
            consent.review(args.get("plan_id"), lambda _: True)
        result = app.call(name, args)
        if fetch_delay and result["state"] == "ACCEPTED":
            transport.replies["GET", f"/requests/{result['request_id']}"] = Reply(429, {}, retry_after=fetch_delay)
        if result["state"] == "PREPARED" and behavior not in ("late", "refuse"):
            consent.review(result["plan_id"], lambda _: True)
            if behavior == "revoke":
                app.revoke_waiting(result["plan_id"])
            if behavior == "expire":
                now = result["expires_at"]
            if behavior in ("reprice", "reprice-denied"):
                model = result["model_id"]
                transport.maps[model] = replace(transport.maps[model], rates=(("", "0.11"),))
        if behavior == "reprice-denied" and result["state"] == "PRICE_CHANGED":
            consent.review(result["plan_id"], lambda _: False)
        review = result.get("review", {})
        if behavior == "reprice" and review.get("state") == "CONSENT_REQUIRED" and "previous_amount" in review:
            # This action stands in for the owner after the client has checked the updated plan.
            consent.review(review["plan_id"], lambda _: True)
        return result

    try:
        await serve(invoke, mode="live" if behavior == "fail-live" else app.mode)
    finally:
        app.close()


def crash_poll_commit(root, phase, job_id, now, write_number, retry_after=None):
    import sqlite3
    from functools import partial
    from unittest.mock import patch

    from xfield_mcp import simulation
    from xfield_mcp.adapter import Reply

    now = float(now)
    writes = 0

    class CommitCrash(sqlite3.Connection):
        def __exit__(self, *exc):
            nonlocal writes
            writing_journal = (exc[0] is None and self.total_changes
                               and Path(self.execute("PRAGMA database_list").fetchone()[2]).name == "journal.sqlite3")
            if writing_journal:
                writes += 1
            at_boundary = writing_journal and writes == int(write_number)
            if at_boundary and phase == "before":
                os._exit(49)
            result = super().__exit__(*exc)
            if at_boundary and phase == "after":
                os._exit(49)
            return result

    app, transport, _ = simulation.open_session(Path(root), now=lambda: now)
    if retry_after is not None:
        request = transport.request
        transport.replies["GET", "/status"] = Reply(503, {}, retry_after=int(retry_after))

        def slow(*args, **kwargs):
            nonlocal now
            reply = request(*args, **kwargs)
            now += 3
            return reply

        transport.request = slow
    with patch.object(sqlite3, "connect", partial(sqlite3.connect, factory=CommitCrash)):
        app.call("status", {"job_id": job_id})
    raise AssertionError("poll did not reach the write commit boundary")


if __name__ == "__main__":
    if sys.argv[2] == "crash-poll-commit":
        crash_poll_commit(sys.argv[1], *sys.argv[3:])
    else:
        run_stdio(child)
