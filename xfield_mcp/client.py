"""Run one XField job through the original, initialized MCP session."""

import time
from math import isfinite

import anyio
from mcp import ClientSession, types
from mcp.shared.exceptions import MCPError, RequestTimeoutError

from .policy import Policy


_REVIEW_WAIT_MS = 15_000


async def run_job(client: ClientSession, request: dict) -> dict:
    """Return the fetch reply or the state that stopped this run; never retry an uncertain submit.

    Client-side stops have ``ok=False``, ``state``, ``stage`` and any known IDs.
    Status and fetch each get a fresh deadline from the prepared plan's wait budget.
    Cancellation by the caller propagates. It cannot undo a submit already in flight.
    """
    ids = {}

    def stopped(state, stage):
        if stage == "submit":
            state = "UNKNOWN_SUBMISSION"
        return dict(ok=False, state=state, stage=stage, **ids)

    async def call(name, args, **options):
        try:
            response = await client.call_tool(name, args, **options)
        except (TimeoutError, RequestTimeoutError):
            return stopped("CLIENT_TIMEOUT", name)
        except (MCPError, OSError, ValueError, RuntimeError, anyio.EndOfStream,
                anyio.ClosedResourceError, anyio.BrokenResourceError):
            return stopped("CLIENT_ERROR", name)

        reply = response.structured_content if isinstance(response, types.CallToolResult) else None
        if (not isinstance(reply, dict) or not isinstance(reply.get("state"), str)
                or type(reply.get("ok")) is not bool or response.is_error != (not reply["ok"])):
            return stopped("CLIENT_ERROR", name)
        return reply

    plan = await call("prepare", request)
    if not plan["ok"] or plan["state"] != "PREPARED":
        return plan
    plan_id, fingerprint = plan.get("plan_id"), plan.get("fingerprint")
    if not isinstance(plan_id, str) or not isinstance(fingerprint, str):
        return stopped("CLIENT_ERROR", "prepare")
    ids["plan_id"] = plan_id
    repriced = False

    while True:
        # The SDK's session-wide read timeout can be shorter than this server wait.
        queue = await call("list_jobs", dict(plan_id=plan_id, wait_ms=_REVIEW_WAIT_MS),
                           read_timeout_seconds=_REVIEW_WAIT_MS / 1000 + 2)
        if not queue["ok"] or queue["state"] != "JOBS":
            return queue
        if profile_error := queue.get("profile_error"):
            return stopped(profile_error, "list_jobs")
        review = queue.get("review")
        if (not isinstance(review, dict) or review.get("plan_id") != plan_id
                or not isinstance(review.get("state"), str)):
            return stopped("CLIENT_ERROR", "list_jobs")
        if review["state"] == "CONSENT_REQUIRED":
            # Pending after a wait is not approval. Let the server decide expiry.
            await anyio.sleep(0.1)
            continue
        if review["state"] != "CONFIRMED":
            return review | {"ok": False}
        if review.get("fingerprint", fingerprint if not repriced else None) != fingerprint:
            return stopped("PLAN_CHANGED", "list_jobs")
        job = await call("submit", dict(plan_id=plan_id, fingerprint=fingerprint))
        if job["state"] in {"INTERNAL", "LOCAL_IO"}:
            return stopped("UNKNOWN_SUBMISSION", "submit")
        if job["state"] != "PRICE_CHANGED":
            break
        # Only the documented unsent result allows a second submit, after a new CONFIRMED.
        replacement = job.get("fingerprint")
        if (job["ok"] or job.get("plan_id") != plan_id or not isinstance(replacement, str)
                or replacement == fingerprint or "job_id" in job or "request_id" in job):
            return stopped("UNKNOWN_SUBMISSION", "submit")
        fingerprint, repriced = replacement, True

    if not job["ok"] or job["state"] != "ACCEPTED":
        return job
    job_id = job.get("job_id")
    if job.get("plan_id") != plan_id or not isinstance(job_id, str):
        return stopped("UNKNOWN_SUBMISSION", "submit")
    ids["job_id"] = job_id
    args = dict(job_id=job_id)
    wait_seconds = plan.get("wait_seconds", Policy().wait)

    async def read_until_settled(name):
        deadline = anyio.current_time() + wait_seconds
        busy = "POLL_IN_PROGRESS" if name == "status" else "FETCH_IN_PROGRESS"
        retry_at = None
        with anyio.move_on_at(deadline):
            while anyio.current_time() < deadline:
                reply = await call(name, args)
                if reply.get("job_id") != job_id:
                    return stopped("CLIENT_ERROR", name) if reply["ok"] else reply
                state, retry_at = reply["state"], reply.get("retry_at")
                if state == "WAIT_TIMEOUT":
                    return reply | {"stage": name}
                if state in {"POLL_TOO_SOON", "RETRY_LATER"}:
                    if type(retry_at) not in (int, float) or not isfinite(retry_at):
                        return reply
                    delay = max(0.25, retry_at - time.time())
                elif state == busy or (name == "status" and reply["ok"] and state in {"ACCEPTED", "IN_QUEUE", "IN_PROGRESS"}):
                    delay = 2
                else:
                    return reply
                if delay >= deadline - anyio.current_time():
                    break
                await anyio.sleep(delay)
        timeout = stopped("WAIT_TIMEOUT", name)
        if retry_at is not None:
            timeout["retry_at"] = retry_at
        return timeout

    status = await read_until_settled("status")
    if status["ok"] and status["state"] == "COMPLETED":
        return await read_until_settled("fetch")
    return status
