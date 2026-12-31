import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import anyio
from anyio.streams.buffered import BufferedByteReceiveStream
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from test_contract import I2V, KREA, QWEN, TEST_POLICY, WAN, png
from xfield_mcp import simulation
from xfield_mcp.stdio_loop import run_stdio

PACKAGE = Path(__file__).resolve().parents[1]
OFFLINE = ["-B", "-S", "-m", "tests.offline_acceptance"]


class StdioNegotiation(unittest.TestCase):
    modern = {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                        "io.modelcontextprotocol/clientCapabilities": {}}}
    legacy = {"protocolVersion": "2025-11-25", "clientInfo": {"name": "test", "version": "1"},
              "capabilities": {}}

    @asynccontextmanager
    async def wire(self):
        with tempfile.TemporaryFile(mode="w+b") as stderr:
            with anyio.fail_after(8):
                async with await anyio.open_process([sys.executable, *OFFLINE, "run.py", "--mode", "simulate"],
                                                    cwd=PACKAGE, stderr=stderr) as process:
                    stdout = BufferedByteReceiveStream(process.stdout)
                    next_id = 0

                    async def batch(*calls, notification=False):
                        nonlocal next_id
                        lines, ids = [], []
                        for method, params in calls:
                            frame = {"jsonrpc": "2.0", "method": method}
                            if params is not None:
                                frame["params"] = params
                            if not notification:
                                next_id += 1
                                frame["id"] = next_id
                                ids.append(next_id)
                            lines.append(json.dumps(frame) + "\n")
                        await process.stdin.send("".join(lines).encode("utf-8"))
                        replies = []
                        for request_id in ids:
                            reply = json.loads(await stdout.receive_until(b"\n", 1 << 20))
                            self.assertEqual(reply["id"], request_id)
                            replies.append(reply)
                        return replies

                    async def exchange(method, params=None, *, notification=False):
                        replies = await batch((method, params), notification=notification)
                        return replies[0] if replies else None

                    yield exchange, batch
                    await process.stdin.aclose()
                    with self.assertRaises(anyio.EndOfStream):
                        await stdout.receive()
                    self.assertEqual(await process.wait(), 0)
            stderr.seek(0)
            self.assertEqual(stderr.read(), b"")

    def assert_tools(self, reply):
        self.assertNotIn("error", reply)
        self.assertCountEqual([tool["name"] for tool in reply["result"]["tools"]],
                              ["list_models", "describe_model", "prepare", "submit", "status", "list_jobs", "fetch", "cancel"])

    def test_opening_discover_allows_legacy_initialize_and_tool_list(self):
        async def scenario():
            for overlap in (False, True):
                with self.subTest(overlap=overlap):
                    async with self.wire() as (exchange, batch):
                        if overlap:
                            discover, init = await batch(("server/discover", self.modern), ("initialize", self.legacy))
                        else:
                            discover = await exchange("server/discover", self.modern)
                            init = await exchange("initialize", self.legacy)
                        self.assertNotIn("error", discover)
                        self.assertIn("2026-07-28", discover["result"]["supportedVersions"])
                        self.assertNotIn("error", init)
                        self.assertEqual(init["result"]["protocolVersion"], "2025-11-25")
                        await exchange("notifications/initialized", notification=True)
                        self.assert_tools(await exchange("tools/list"))

        run_stdio(scenario)

    def test_missing_modern_envelope_after_discover_does_not_select_legacy(self):
        async def scenario():
            for notify in (False, True):
                async with self.wire() as (exchange, _):
                    self.assertNotIn("error", await exchange("server/discover", self.modern))
                    if notify:
                        await exchange("notifications/initialized", notification=True)
                    missing = await exchange("tools/list")
                    corrected = await exchange("tools/list", self.modern)
                    late_init = await exchange("initialize", self.legacy)
                    with self.subTest(notify=notify, request="missing envelope"):
                        self.assertEqual(missing.get("error", {}).get("code"), -32602)
                    with self.subTest(notify=notify, request="corrected envelope"):
                        self.assert_tools(corrected)
                    with self.subTest(notify=notify, request="late initialize"):
                        self.assertEqual(late_init.get("error", {}).get("code"), -32022)

        run_stdio(scenario)

    def test_invalid_initialize_after_discover_leaves_negotiation_open(self):
        async def scenario():
            for retry in (True, False):
                with self.subTest(retry=retry):
                    async with self.wire() as (exchange, _):
                        self.assertNotIn("error", await exchange("server/discover", self.modern))
                        invalid = await exchange("initialize", {})
                        self.assertEqual(invalid["error"], {"code": -32602, "message": "Invalid request parameters", "data": ""})
                        if retry:
                            init = await exchange("initialize", self.legacy)
                            self.assertNotIn("error", init)
                            self.assertEqual(init["result"]["protocolVersion"], "2025-11-25")
                            await exchange("notifications/initialized", notification=True)
                            self.assert_tools(await exchange("tools/list"))
                        else:
                            await exchange("notifications/initialized", notification=True)
                            bare = await exchange("tools/list")
                            modern = await exchange("tools/list", self.modern)
                            with self.subTest(request="missing envelope"):
                                self.assertEqual(bare.get("error", {}).get("code"), -32602)
                            with self.subTest(request="modern envelope"):
                                self.assert_tools(modern)

        run_stdio(scenario)

    def test_modern_tool_list_selects_era_with_or_without_opening_discover(self):
        async def scenario():
            for discover in (False, True):
                with self.subTest(discover=discover):
                    async with self.wire() as (exchange, _):
                        if discover:
                            probe = await exchange("server/discover", self.modern)
                            self.assertNotIn("error", probe)
                        self.assert_tools(await exchange("tools/list", self.modern))
                        late_init = await exchange("initialize", self.legacy)
                        self.assertEqual(late_init["error"]["code"], -32022)

        run_stdio(scenario)

    def test_opening_discover_keeps_sdk_validation_and_eof(self):
        async def scenario():
            async with self.wire():
                pass  # EOF before any request.
            async with self.wire() as (exchange, _):
                invalid = {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}}
                reply = await exchange("server/discover", invalid)
                self.assertEqual(reply["error"]["code"], -32602)
            async with self.wire() as (exchange, _):
                self.assertNotIn("error", await exchange("server/discover", self.modern))

        run_stdio(scenario)


class Stdio(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        simulation.initialize(self.root, policy=TEST_POLICY)
        self.transport = simulation.SyntheticTransport(self.root / "state" / "provider.sqlite3")
        (self.root / "inputs" / "red.png").write_bytes(png("red"))
        (self.root / "inputs" / "blue.png").write_bytes(png("blue"))

    @asynccontextmanager
    async def client(self, behavior="approve", *, installed=False):
        entry = ["run.py"] if installed else ["-m", "tests.stdio_fixture", str(self.root), behavior]
        args = [*OFFLINE, *entry]
        params = StdioServerParameters(command=sys.executable, args=args, cwd=PACKAGE)
        with tempfile.TemporaryFile(mode="w+b") as stderr:
            async with stdio_client(params, errlog=stderr) as streams:
                async with ClientSession(*streams, read_timeout_seconds=8) as client:
                    init = await client.initialize()
                    self.assertEqual(init.server_info.name, "xfield-media-r2")
                    yield client
            stderr.seek(0)
            self.assertEqual(stderr.read(), b"")

    async def call(self, client, name, **args):
        response = await client.call_tool(name, args)
        reply = response.structured_content
        self.assertIsNotNone(reply, response)
        self.assertEqual(json.loads(response.content[0].text), reply)
        self.assertEqual(reply.get("mode"), "simulate")
        self.assertIs(reply.get("account_access_verified"), False)
        return reply

    async def prepare(self, client, model=KREA, **args):
        operation = {QWEN: "image.edit", WAN: "video.generate", I2V: "video.generate"}.get(model, "image.generate")
        return await self.call(client, "prepare", **(dict(model_id=model, operation=operation, prompt="synthetic",
                               parameters={}, references=[], ceiling="1", currency="USD") | args))

    async def complete(self, client, job):
        for state in ("IN_QUEUE", "IN_PROGRESS", "COMPLETED"):
            response = await self.call(client, "status", job_id=job["job_id"])
            self.assertEqual(response["state"], state, response)

    def test_real_launcher_denies_live_and_other_provider_before_stdio(self):
        for args, code in ((["--mode", "live"], "LIVE_DISABLED"),
                           (["--provider", "different"], "UNSUPPORTED_PROVIDER")):
            result = subprocess.run([sys.executable, *OFFLINE, "run.py", *args], cwd=PACKAGE,
                                    capture_output=True, text=True, timeout=8)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (2, "", f"xfield-media-r2: {code}\n"))

    def test_real_sdk_stdio_all_tools_and_media(self):
        async def scenario():
            async with self.client() as mcp:
                tools = (await mcp.list_tools()).tools
                self.assertEqual({tool.name for tool in tools}, {"list_models", "describe_model", "prepare", "submit",
                                                                 "status", "list_jobs", "fetch", "cancel"})
                self.assertTrue(all(tool.input_schema["additionalProperties"] is False for tool in tools))
                self.assertEqual((await self.call(mcp, "list_models", kind="image"))["state"], "CATALOG")
                self.assertEqual((await self.call(mcp, "describe_model", model_id=QWEN))["state"], "MODEL")
                self.assertEqual((await self.call(mcp, "list_jobs"))["jobs"], [])
                self.assertEqual(self.transport.count("POST"), 0)
                for i, (model, refs) in enumerate(((KREA, []), (QWEN, ["blue.png", "red.png"]),
                                                     (WAN, ["red.png", "blue.png"]), (I2V, ["red.png"]))):
                    plan = await self.prepare(mcp, model, references=refs)
                    self.assertEqual(plan["state"], "PREPARED", plan)
                    self.assertEqual(self.transport.count("POST"), i)
                    denied = await self.call(mcp, "submit", plan_id=plan["plan_id"], approved=True)
                    self.assertEqual(denied["state"], "INVALID_INPUT")
                    job = await self.call(mcp, "submit", plan_id=plan["plan_id"])
                    await self.complete(mcp, job)
                    fetched = await self.call(mcp, "fetch", job_id=job["job_id"])
                    self.assertEqual(fetched["state"], "FETCHED", fetched)
                    self.assertEqual(fetched["result"]["seed"], 842)
                    self.assertEqual((await self.call(mcp, "cancel", job_id=job["job_id"]))["state"], "COMPLETED")
                self.assertEqual(self.transport.count("POST"), 4)
                self.assertEqual(self.transport.billings(), 4)
                self.assertEqual(self.transport.count("PUT"), 0)

            async with self.client(installed=True) as mcp:
                plan = await self.prepare(mcp)
                self.assertEqual((await self.call(mcp, "submit", plan_id=plan["plan_id"]))["state"], "CONSENT_REQUIRED")

        run_stdio(scenario)

    def test_stdio_marks_all_tool_results_as_unverified_simulation(self):
        async def scenario():
            async with self.client() as mcp:
                for name in ("list_models", "describe_model", "prepare", "submit", "status", "fetch", "cancel", "unknown"):
                    with self.subTest(tool=name):
                        self.assertEqual((await self.call(mcp, name))["state"], "INVALID_INPUT")

        run_stdio(scenario)

    def test_sdk_fallback_error_keeps_live_mode_without_claiming_access(self):
        async def scenario():
            async with self.client("fail-live") as mcp:
                response = await mcp.call_tool("list_jobs", {})
                reply = response.structured_content
                self.assertEqual((response.is_error, reply["state"], reply["mode"], reply["account_access_verified"]),
                                 (True, "INTERNAL", "live", False))

        run_stdio(scenario)

    def test_two_processes_serialize_operation_and_replay_winner(self):
        async def scenario():
            async with self.client() as first, self.client() as second:
                a, b = await self.prepare(first), await self.prepare(second)
                self.assertNotEqual(a["plan_id"], b["plan_id"])
                self.assertEqual(a["operation_key"], b["operation_key"])
                answers = []

                async def submit(client, plan):
                    answers.append(await self.call(client, "submit", plan_id=plan["plan_id"]))

                async with anyio.create_task_group() as tg:
                    tg.start_soon(submit, first, a)
                    tg.start_soon(submit, second, b)
                self.assertEqual({a["state"] for a in answers}, {"ACCEPTED", "STALE_PLAN"}, answers)
                job = next(a for a in answers if a["ok"])
                async with anyio.create_task_group() as tg:
                    tg.start_soon(submit, first, job)
                    tg.start_soon(submit, second, job)
                self.assertEqual({a["job_id"] for a in answers[-2:]}, {job["job_id"]})
                self.assertEqual(self.transport.count("POST"), 1)
                await self.complete(first, job)
            async with self.client() as restarted:
                actual = await self.call(restarted, "submit", plan_id=job["plan_id"])
                self.assertEqual(actual["request_id"], job["request_id"])
                self.assertEqual(actual["state"], "COMPLETED")
            self.assertEqual(self.transport.billings(), 1)
            self.assertEqual(self.transport.count("POST"), 1)

        run_stdio(scenario)

    def test_two_processes_cannot_reserve_the_last_money_twice(self):
        owner, _, _ = simulation.open_session(self.root)
        self.addCleanup(owner.close)
        owner.journal.save_policy(replace(owner.journal.policy(), daily=30))

        async def scenario():
            async with self.client() as first, self.client() as second:
                options = dict(references=["red.png"], parameters={"duration": 7})
                a = await self.prepare(first, WAN, prompt="alpha", **options)
                b = await self.prepare(second, WAN, prompt="beta", **options)
                replies = []

                async def submit(client, plan):
                    replies.append(await self.call(client, "submit", plan_id=plan["plan_id"]))

                async with anyio.create_task_group() as tg:
                    tg.start_soon(submit, first, a)
                    tg.start_soon(submit, second, b)
                self.assertEqual({r["state"] for r in replies}, {"ACCEPTED", "BUDGET_LIMIT"}, replies)
            self.assertEqual(self.transport.count("POST"), 1)
            self.assertEqual(owner.journal.budget()["reserved"], 26)

        run_stdio(scenario)

    def test_waiting_disappears_after_process_death_and_cannot_submit_on_restart(self):
        from mcp.shared.exceptions import MCPError

        owner, _, _ = simulation.open_session(self.root)
        self.addCleanup(owner.close)
        owner.journal.save_policy(replace(owner.journal.policy(), slots=1))

        async def scenario():
            async with self.client() as observer:
                active = await self.call(observer, "submit", plan_id=(await self.prepare(observer))["plan_id"])
                self.assertEqual(active["state"], "ACCEPTED")
                async with self.client("crash-waiting") as waiting:
                    plan = await self.prepare(waiting, prompt="must not start")
                    pid = plan["plan_id"]
                    self.assertEqual((await self.call(waiting, "submit", plan_id=pid))["state"], "NO_SLOT")
                    row, = (await self.call(observer, "list_jobs"))["waiting"]
                    self.assertEqual((row["plan_id"], row["state"]), (pid, "WAITING_SLOT"))
                    with self.assertRaises((MCPError, anyio.EndOfStream, anyio.ClosedResourceError)):
                        await self.call(waiting, "list_jobs")
                self.assertEqual((await self.call(observer, "list_jobs"))["waiting"], [])
                await self.complete(observer, active)
                async with self.client() as restarted:
                    self.assertEqual((await self.call(restarted, "list_jobs"))["waiting"], [])
                    self.assertEqual((await self.call(restarted, "submit", plan_id=pid))["state"], "UNKNOWN_PLAN")
                self.assertEqual(self.transport.count("POST"), 1)

        run_stdio(scenario)

    def test_same_plan_id_across_processes_while_post_is_in_flight(self):
        async def scenario():
            async with self.client("hold") as first, self.client() as second:
                plan = await self.prepare(first)
                self.assertEqual((await self.call(second, "submit", plan_id=plan["plan_id"]))["state"], "UNKNOWN_PLAN")
                replies = []

                async def submit():
                    replies.append(await self.call(first, "submit", plan_id=plan["plan_id"]))

                async with anyio.create_task_group() as tg:
                    tg.start_soon(submit)
                    with anyio.fail_after(5):
                        while self.transport.count("POST") == 0:
                            await anyio.sleep(0.02)
                    try:
                        running = await self.call(second, "submit", plan_id=plan["plan_id"])
                        self.assertEqual(running["state"], "SUBMITTING")
                    finally:
                        (self.root / "state" / "release-submit").touch()
                accepted, = replies
                self.assertEqual(accepted["state"], "ACCEPTED")
                self.assertEqual(accepted["job_id"], running["job_id"])
            async with self.client() as restarted:
                known = await self.call(restarted, "status", job_id=accepted["job_id"])
                self.assertEqual(known["state"], "IN_QUEUE")
                self.assertEqual(known["request_id"], accepted["request_id"])
                for state in ("IN_PROGRESS", "COMPLETED"):
                    self.assertEqual((await self.call(restarted, "status", job_id=known["job_id"]))["state"], state)
                self.assertEqual((await self.call(restarted, "fetch", job_id=known["job_id"]))["state"], "FETCHED")
            self.assertEqual(self.transport.count("POST"), 1)

        run_stdio(scenario)

    def test_both_confirmation_timings_reject_stale_b_after_a_finishes(self):
        async def scenario():
            for behavior in ("late", "approve"):
                async with self.client() as first, self.client(behavior) as second:
                    before = self.transport.count("POST")
                    a = await self.prepare(first, prompt=behavior)
                    b = await self.prepare(second, prompt=behavior)
                    job = await self.call(first, "submit", plan_id=a["plan_id"])
                    await self.complete(first, job)
                    self.assertEqual((await self.call(second, "submit", plan_id=b["plan_id"]))["state"], "STALE_PLAN")
                    self.assertEqual(self.transport.count("POST"), before + 1)
                    c = await self.prepare(second, prompt=behavior)
                    self.assertEqual((await self.call(second, "submit", plan_id=c["plan_id"]))["state"], "ACCEPTED")
                    self.assertEqual(self.transport.count("POST"), before + 2)

        run_stdio(scenario)

    def test_restarts_after_process_dies_between_post_and_save(self):
        async def scenario():
            from mcp.shared.exceptions import MCPError

            async with self.client("crash") as crashing:
                plan = await self.prepare(crashing)
                with self.assertRaises((MCPError, anyio.EndOfStream, anyio.ClosedResourceError)):
                    await self.call(crashing, "submit", plan_id=plan["plan_id"])
            self.assertEqual(self.transport.count("POST"), 1)
            async with self.client() as restarted:
                unknown = await self.call(restarted, "submit", plan_id=plan["plan_id"])
                self.assertEqual(unknown["state"], "UNKNOWN_SUBMISSION")
                self.assertNotIn("request_id", unknown)
                self.assertEqual((await self.prepare(restarted, ceiling="2"))["state"], "OPERATION_BUSY")
                self.assertEqual((await self.call(restarted, "list_jobs"))["jobs"][0]["job_id"], unknown["job_id"])
                self.assertEqual(self.transport.count("POST"), 1)

        run_stdio(scenario)

    def test_status_lease_blocks_other_process_then_recovers_after_owner_dies(self):
        async def scenario():
            from mcp.shared.exceptions import MCPError

            async with self.client("crash-status") as first, self.client() as second:
                job = await self.call(first, "submit", plan_id=(await self.prepare(first))["plan_id"])
                other = await self.call(second, "submit", plan_id=(await self.prepare(second, prompt="independent"))["plan_id"])
                args = {"job_id": job["job_id"]}

                async def crash_during_status():
                    with self.assertRaises((MCPError, anyio.EndOfStream, anyio.ClosedResourceError)):
                        await self.call(first, "status", **args)

                async with anyio.create_task_group() as tg:
                    tg.start_soon(crash_during_status)
                    with anyio.fail_after(5):
                        while self.transport.count("GET", "/status") == 0:
                            await anyio.sleep(0.02)
                    try:
                        self.assertEqual((await self.call(second, "status", job_id=other["job_id"]))["state"], "IN_QUEUE")
                        blocked = await self.call(second, "status", **args)
                        before_crash = self.transport.count("GET", "/status")
                    finally:
                        (self.root / "state" / "crash-status").touch()
                self.assertEqual((blocked["state"], before_crash), ("POLL_IN_PROGRESS", 2))
                self.assertEqual((blocked["job_id"], blocked["request_id"]), (job["job_id"], job["request_id"]))
                recovering = await self.call(second, "status", **args)
                self.assertEqual((recovering["state"], recovering["request_id"]), ("POLL_TOO_SOON", job["request_id"]))
                self.assertEqual(self.transport.count("GET", "/status"), before_crash)
                for expected in ("IN_PROGRESS", "COMPLETED"):
                    resumed = await self.call(second, "status", **args)
                    self.assertEqual((resumed["state"], resumed["request_id"]), (expected, job["request_id"]))
                self.assertEqual((await self.call(second, "fetch", **args))["state"], "FETCHED")
                self.assertEqual((await self.call(second, "submit", plan_id=job["plan_id"]))["state"], "COMPLETED")
                self.assertEqual(self.transport.count("POST"), 2)

        run_stdio(scenario)
