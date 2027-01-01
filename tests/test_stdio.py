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
from jsonschema import Draft202012Validator
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from tests.test_contract import I2V, KREA, QWEN, TEST_POLICY, WAN, png
from xfield_mcp import simulation
from xfield_mcp.adapter import ORIGIN, Request
from xfield_mcp.stdio_loop import run_stdio

PACKAGE = Path(__file__).resolve().parents[1]
OFFLINE = ["-B", "-S", "-m", "tests.offline_acceptance"]
QWEN_CATALOG = "qwen-image-edit-2511-nsfw"
EDITS = ("seedream-5.5-edit", "wan-2.7-edit")
WAN_VIDEOS = (WAN, I2V, "happywan-prime-pro-uncensored")
REF2VA = "minimax-h3-ref2va"
SWAP = "minimax-h3-character-swap"
PINK = "pinkcherry-1.8"
IMAGE_URI = "data:image/png;base64,AA=="
VIDEO_URI = "data:video/mp4;base64,AA=="


class CatalogFixtures(unittest.TestCase):
    def setUp(self):
        self.transport = simulation.SyntheticTransport(None)
        self.entries = {}
        for kind in ("image", "video"):
            reply = self.transport.request(Request("GET", ORIGIN, f"/models?kind={kind}"), timeout=15)
            self.assertEqual(reply.status, 200)
            self.entries.update((entry["id"], entry) for entry in reply.data["data"])

    def assert_schema_cases(self, model, valid, invalid):
        schema = self.transport.maps[model].schema
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
        for override in valid:
            body = {"prompt": "synthetic", **override}
            with self.subTest(model=model, body=body):
                self.assertTrue(validator.is_valid(body), list(validator.iter_errors(body)))
        for override in invalid:
            body = {"prompt": "synthetic", **override}
            with self.subTest(model=model, body=body):
                self.assertFalse(validator.is_valid(body))

    def test_provider_only_fields_are_optional_and_not_in_local_maps(self):
        self.assertCountEqual(self.entries, (KREA, QWEN_CATALOG, *EDITS, *WAN_VIDEOS, REF2VA, SWAP, PINK))
        for model, entry in self.entries.items():
            with self.subTest(model=model):
                self.assertNotIn("input_schema", entry)
                self.assertEqual(self.transport.maps[model].tariff_source, "synthetic")
                provider = entry["xfield"]["input_schema"]
                local = self.transport.maps[model].schema
                Draft202012Validator.check_schema(provider)
                extra = {"webhook_url"} | ({"character", "characters", "loras"} if model in (KREA, PINK) else set())
                self.assertEqual(provider["properties"].keys() - local["properties"].keys(), extra)
                self.assertEqual(local["properties"].keys() - provider["properties"].keys(), set())
                self.assertEqual(provider["required"], local["required"])
                self.assertTrue(extra.isdisjoint(provider["required"]))
                self.assertTrue(extra.isdisjoint(local["properties"]))
                if "loras" not in extra:
                    continue
                validator = Draft202012Validator(provider)
                body = {"prompt": "synthetic", "loras": [{"path": "fixture", "scale": 0},
                                                         {"path": "fixture", "scale": 2}]}
                self.assertTrue(validator.is_valid(body))
                for loras in ([{"scale": 1}], [{"path": "fixture", "scale": -0.1}],
                              [{"path": "fixture", "scale": 2.1}], body["loras"] * 2):
                    self.assertFalse(validator.is_valid(dict(body, loras=loras)))

    def test_native_catalog_prices_are_top_level_and_follow_transport_maps(self):
        zero_components = dict(prompt="0", completion="0", image="0", image_output="0", video_output="0")
        for model, entry in self.entries.items():
            with self.subTest(model=model):
                self.assertEqual(set(entry["xfield"]), {"input_schema"})
                mapping = self.transport.maps[model]
                expected = dict(zero_components, request=dict(mapping.rates).get("", "0.405"))
                if model in WAN_VIDEOS:
                    expected["video_second"] = dict(mapping.rates)
                self.assertEqual(entry.get("pricing"), expected)

        for model, rates, expected in ((KREA, (("", "0.11"),), dict(request="0.11")),
            (WAN, (("720p", "0.083"),), dict(request="0.415", video_second={"720p": "0.083"}))):
            mapping = self.transport.maps[model] = replace(self.transport.maps[model], rates=rates)
            reply = self.transport.request(Request("GET", ORIGIN, f"/models?kind={mapping.kind}"), timeout=15)
            updated = next(entry for entry in reply.data["data"] if entry["id"] == model)
            self.assertEqual(updated.get("pricing"), zero_components | expected)

    def test_image_size_presets_and_provider_only_open_dimensions(self):
        presets = ["square", "portrait", "landscape", "wide", "square_hd", "portrait_4_3", "portrait_16_9",
                   "landscape_4_3", "landscape_16_9"]
        for model in (KREA, QWEN_CATALOG):
            with self.subTest(model=model):
                local = self.transport.maps[model].schema["properties"]["image_size"]
                provider = self.entries[model]["xfield"]["input_schema"]["properties"]["image_size"]
                dims = dict(width=960, height=512, unexpected=1)
                self.assertIn("anyOf", local)
                self.assertIn("anyOf", provider)
                self.assertEqual(provider["anyOf"][0]["enum"], presets)
                self.assertNotIn("additionalProperties", provider["anyOf"][1])
                self.assertIs(local["anyOf"][1]["additionalProperties"], False)
                self.assertEqual((local["default"], provider["default"]), ("square", "square"))
                self.assertTrue(Draft202012Validator(provider).is_valid(dims))
                self.assertFalse(Draft202012Validator(local).is_valid(dims))

        edit_presets = ["square", "portrait", "landscape", "portrait_4_3", "landscape_4_3", "tall", "wide", "ultrawide"]
        for model in EDITS:
            size = self.entries[model]["xfield"]["input_schema"]["properties"]["image_size"]
            validator = Draft202012Validator(size)
            for preset in (*edit_presets, *(name + "_2k" for name in edit_presets)):
                with self.subTest(model=model, preset=preset):
                    self.assertTrue(validator.is_valid(preset))

    def test_image_maps_enforce_reference_and_parameter_bounds(self):
        self.assert_schema_cases(KREA, [{}, dict(num_inference_steps=4, guidance_scale=0, realism_strength=0),
            dict(num_inference_steps=20, guidance_scale=10, realism_strength=2, image_size="landscape", seed=0, num_images=1)],
            [dict(steps=4), dict(num_inference_steps=3), dict(num_inference_steps=21), dict(guidance_scale=-1),
             dict(guidance_scale=11), dict(realism_strength=-1), dict(realism_strength=3), dict(num_images=2)])
        refs = {"image_urls": [IMAGE_URI]}
        self.assert_schema_cases(QWEN_CATALOG,
            [refs, dict(image_urls=[IMAGE_URI] * 3, guidance_scale=3.5, lora_scale=1, negative_prompt="synthetic",
                        image_size=dict(width=960, height=512), num_inference_steps=37, seed=1, num_images=1)],
            [{}, dict(image_urls=[]), dict(image_urls=[IMAGE_URI] * 4), dict(refs, steps=37), dict(refs, num_images=2)])
        for model in EDITS:
            self.assert_schema_cases(model, [refs, dict(image_urls=[IMAGE_URI] * 9, image_size="portrait", seed=1, num_images=2)],
                                     [{}, dict(image_urls=[]), dict(image_urls=[IMAGE_URI] * 10), dict(refs, num_images=0)])

    def test_wan_video_maps_use_resolution_instead_of_orientation(self):
        resolutions = {base + suffix for base in ("480p", "720p", "1080p") for suffix in ("", "_portrait", "_square")}
        for model in WAN_VIDEOS:
            refs = {"image_url": IMAGE_URI} if model == I2V else {"image_urls": [IMAGE_URI] * 9}
            wrong_refs = {"image_urls": [IMAGE_URI]} if model == I2V else {"image_urls": [IMAGE_URI] * 10}
            mapping = self.transport.maps[model]
            self.assertEqual((mapping.ref_min, mapping.ref_max), (1, 1 if model == I2V else 9))
            properties = mapping.schema["properties"]
            self.assertCountEqual(properties["resolution"]["enum"], resolutions)
            self.assertEqual(properties["resolution"]["default"], "480p")
            self.assertEqual(properties["duration"], dict(type="number", minimum=2, maximum=15, default=5))
            rates = self.entries[model]["pricing"]["video_second"]
            self.assertEqual(rates, dict(mapping.rates))
            self.assertEqual(rates.keys(), resolutions)
            self.assertEqual((rates["480p"], rates["720p"]), ("0.037", "0.081"))
            self.assert_schema_cases(model, [dict(refs, duration=2), dict(refs, duration=2.5),
                *(dict(refs, duration=15, audio=True, seed=2, num_images=1, resolution=r) for r in sorted(resolutions))],
                [{}, wrong_refs, dict(refs, duration=1), dict(refs, duration=16), dict(refs, orientation="portrait"),
                 dict(refs, resolution="720p-portrait"), dict(refs, audio="yes")])

    def test_h3_and_pink_video_shapes_and_boundaries(self):
        refs = {"image_urls": [IMAGE_URI]}
        swap = dict(refs, video_url=VIDEO_URI)
        for model, suffix in ((REF2VA, ["portrait", "square"]), (SWAP, ["portrait"]), (PINK, ["sample"])):
            with self.subTest(model=model):
                values = self.transport.maps[model].schema["properties"]["resolution"]
                self.assertEqual(values["enum"], ["draft", "standard", "native", *suffix])
                self.assertIn(values["default"], values["enum"])
        coordinate = dict(type="number", minimum=0, maximum=1)
        point = dict(anyOf=[dict(type="array", minItems=2, maxItems=2, prefixItems=[coordinate, coordinate],
                                items=False), dict(type="null")], default=None)
        self.assertEqual(self.transport.maps[SWAP].schema["properties"]["subject_point"], point)
        self.assertEqual(self.entries[SWAP]["xfield"]["input_schema"]["properties"]["subject_point"], point)
        self.assert_schema_cases(REF2VA, [dict(refs, duration=5), dict(image_urls=[IMAGE_URI] * 9, duration=15)],
                                 [{}, dict(refs, duration=4), dict(refs, duration=16), dict(image_urls=[IMAGE_URI] * 10)])
        self.assert_schema_cases(SWAP, [dict(swap, duration=4, subject_point=None),
            dict(swap, image_urls=[IMAGE_URI] * 3, duration=30, detect_at=0.5, subject=0, subject_point=[0.5, 0.5],
                 match_source=True, swap_strength=0.5, turbo=True, num_inference_steps=12)],
            [refs, dict(video_url=VIDEO_URI), dict(swap, image_urls=[IMAGE_URI] * 4), dict(swap, duration=3),
             dict(swap, duration=31), dict(swap, subject_point=[0.5]), dict(swap, subject_point=[0, 0, 0]),
             dict(swap, subject_point=[0, 1.1]), dict(swap, turbo="yes")])
        self.assert_schema_cases(PINK, [dict(duration=2),
            dict(duration=15, image_url=IMAGE_URI, negative_prompt="synthetic", negative_audio_prompt="synthetic")],
            [dict(duration=1), dict(duration=16), dict(image_url="https://fixture.invalid/image"),
             dict(image_urls=[IMAGE_URI]), dict(negative_audio_prompt=2)])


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

    async def run_client_job(self, behavior, *, timeout=40):
        from xfield_mcp.client import run_job

        async with self.client(behavior) as mcp:
            request = dict(model_id=KREA, operation="image.generate", prompt=f"synthetic {behavior}",
                           parameters={}, references=[])
            with anyio.fail_after(timeout):
                return await run_job(mcp, request)

    async def assert_completed_run(self, result, amount):
        self.assertEqual(result["state"], "FETCHED", result)
        self.assertEqual((self.transport.count("POST"), self.transport.billings()), (1, 1))
        async with self.client() as mcp:
            job, = (await self.call(mcp, "list_jobs"))["jobs"]
        self.assertEqual((job["job_id"], job["state"], job["model_id"], job["amount"]),
                         (result["job_id"], "COMPLETED", KREA, amount))

    def test_run_job_fetches_after_status_delay(self):
        async def scenario():
            await self.assert_completed_run(await self.run_client_job("status-delay"), "0.10")

        run_stdio(scenario)

    def test_run_job_retries_temporary_fetch_failure_without_another_post(self):
        async def scenario():
            await self.assert_completed_run(await self.run_client_job("fetch-retry"), "0.10")

        run_stdio(scenario)

    def test_run_job_returns_status_when_retry_is_beyond_deadline(self):
        async def scenario():
            result = await self.run_client_job("status-long-delay", timeout=8)
            self.assertEqual((result["state"], result["stage"]), ("WAIT_TIMEOUT", "status"), result)
            self.assertIn("retry_at", result)
            self.assertEqual((self.transport.count("POST"), self.transport.billings()), (1, 0))
            async with self.client() as mcp:
                job, = (await self.call(mcp, "list_jobs"))["jobs"]
            self.assertEqual((job["job_id"], job["state"]), (result["job_id"], "ACCEPTED"))

        run_stdio(scenario)

    def test_run_job_uses_short_profile_wait_for_both_reads(self):
        async def scenario():
            for stage, count, billed in (("status", 1, 0), ("fetch", 2, 1)):
                with self.subTest(stage=stage):
                    result = await self.run_client_job(f"{stage}-short-wait", timeout=8)
                    self.assertEqual((result["state"], result["stage"]), ("WAIT_TIMEOUT", stage), result)
                    self.assertIn("job_id", result)
                    self.assertIn("retry_at", result)
                    self.assertEqual((self.transport.count("POST"), self.transport.billings()), (count, billed))

        run_stdio(scenario)

    def test_run_job_reprices_only_after_new_confirmation(self):
        async def scenario():
            denied = await self.run_client_job("reprice-denied")
            self.assertEqual(denied["state"], "NOT_PENDING", denied)
            self.assertEqual((self.transport.count("POST"), self.transport.billings()), (0, 0))
            await self.assert_completed_run(await self.run_client_job("reprice"), "0.11")

        run_stdio(scenario)

    def test_run_job_stops_when_approval_is_revoked_or_expires(self):
        async def scenario():
            for behavior, expected in (("revoke", "CONSENT_REVOKED"), ("expire", "PLAN_EXPIRED")):
                with self.subTest(behavior=behavior):
                    result = await self.run_client_job(behavior)
                    self.assertEqual(result["state"], expected, result)
                    self.assertEqual((self.transport.count("POST"), self.transport.billings()), (0, 0))

        run_stdio(scenario)

    def test_run_job_does_not_retry_uncertain_submit(self):
        async def scenario():
            for count, behavior in enumerate(("unknown-submit", "crash"), 1):
                with self.subTest(behavior=behavior):
                    result = await self.run_client_job(behavior)
                    self.assertEqual(result["state"], "UNKNOWN_SUBMISSION", result)
                    # The simulator bills on completion, not on receipt of a POST.
                    self.assertEqual((self.transport.count("POST"), self.transport.billings()), (count, 0))

        run_stdio(scenario)

    def test_stdio_exposes_profile_recovery_without_available_slots(self):
        async def scenario():
            async with self.client("damaged-profile") as mcp:
                queue = (await mcp.call_tool("list_jobs", {})).structured_content
                self.assertEqual(queue["mode"], "live")  # Synthetic connection, no network.
                self.assertEqual((queue["state"], queue["profile_error"], queue["effective_slots"]),
                                 ("JOBS", "UNVERIFIED_PROFILE", 0))

        run_stdio(scenario)

    def test_stdio_reprice_preserves_plan_but_requires_current_fingerprint(self):
        async def scenario():
            async with self.client("reprice") as mcp:
                schema = next(t.input_schema for t in (await mcp.list_tools()).tools if t.name == "prepare")
                self.assertNotIn("currency", schema["required"])
                self.assertNotIn("ceiling", schema["required"])
                plan = await self.call(mcp, "prepare", model_id=KREA, operation="image.generate", prompt="synthetic",
                                       parameters={}, references=[])
                self.assertEqual((plan["state"], plan["amount"], plan["currency"], plan["ceiling"]),
                                 ("PREPARED", "0.10", "USD", None))
                args = {"plan_id": plan["plan_id"]}
                changed = await self.call(mcp, "submit", **args)
                self.assertEqual((changed["state"], changed["plan_id"], changed["amount"]), ("PRICE_CHANGED", plan["plan_id"], "0.11"))
                self.assertEqual(self.transport.count("POST"), 0)
                review = (await self.call(mcp, "list_jobs", **args))["review"]
                self.assertEqual((review["state"], review["fingerprint"]), ("CONSENT_REQUIRED", changed["fingerprint"]))
                self.assertEqual((await self.call(mcp, "list_jobs", **args))["review"]["state"], "CONFIRMED")
                self.assertEqual((await self.call(mcp, "submit", **args, fingerprint=plan["fingerprint"]))["state"], "PLAN_CHANGED")
                self.assertEqual(self.transport.count("POST"), 0)
                job = await self.call(mcp, "submit", **args, fingerprint=changed["fingerprint"])
                self.assertEqual((job["state"], job["amount"], self.transport.count("POST")), ("ACCEPTED", "0.11", 1))

        run_stdio(scenario)

    def test_stdio_keeps_catalog_only_parameters_out_of_prepare(self):
        async def scenario():
            async with self.client("refuse") as mcp:
                for model, operation, valid, banned in (
                    (KREA, "image.generate", {"num_inference_steps": 20}, {"steps": 20}),
                    (PINK, "video.generate", {"duration": 2}, {"duration": 1}),
                ):
                    with self.subTest(model=model):
                        extra = {"webhook_url": "https://fixture.invalid/hook", "character": "example",
                                 "characters": ["example"], "loras": [{"path": "example", "scale": 1}]}
                        described = await self.call(mcp, "describe_model", model_id=model)
                        self.assertTrue(described["available"], described)
                        self.assertTrue(extra.keys().isdisjoint(described["input_schema"]["properties"]))
                        self.assertTrue(extra.keys() <= set(described["unsupported_fields"]))
                        plan = await self.prepare(mcp, model, operation=operation, parameters=valid)
                        self.assertEqual(plan["state"], "PREPARED", plan)
                        for name, value in (extra | banned).items():
                            rejected = await self.prepare(mcp, model, operation=operation, parameters={name: value})
                            self.assertEqual(rejected["state"], "INVALID_INPUT", rejected)
            self.assertEqual(self.transport.count("POST"), 0)

        run_stdio(scenario)

    def test_stdio_prices_portrait_resolution_and_requires_i2v_first_frame(self):
        async def scenario():
            async with self.client("refuse") as mcp:
                params = dict(resolution="720p_portrait", duration=5)
                accepted = await self.prepare(mcp, I2V, references=["red.png"], parameters=params)
                self.assertEqual(accepted["state"], "PREPARED", accepted)
                self.assertEqual((accepted["settings"]["resolution"], accepted["price"]["rate"], accepted["amount"]),
                                 ("720p_portrait", "0.081", "0.41"))
                missing = await self.prepare(mcp, I2V, parameters=params)
                self.assertEqual(missing["state"], "INVALID_INPUT", missing)
                obsolete = await self.prepare(mcp, I2V, references=["red.png"], parameters=dict(params, orientation="portrait"))
                self.assertEqual(obsolete["state"], "INVALID_INPUT", obsolete)
            self.assertEqual(self.transport.count("POST"), 0)

        run_stdio(scenario)

    def test_stdio_accepts_at_most_nine_names_and_rejects_media_parameters(self):
        async def scenario():
            async with self.client() as mcp:
                prepare = next(tool for tool in (await mcp.list_tools()).tools if tool.name == "prepare")
                self.assertEqual(prepare.input_schema["properties"]["references"],
                                 dict(type="array", maxItems=9, items=dict(type="string", minLength=1, maxLength=512)))
                self.assertEqual((await self.prepare(mcp, WAN, references=["red.png"] * 9))["state"], "PREPARED")
                self.assertEqual((await self.prepare(mcp, WAN, references=["red.png"] * 10))["state"], "INVALID_INPUT")
                for field in ("video_url", "image_url", "image_urls"):
                    reply = await self.prepare(mcp, WAN, references=["red.png"], parameters={field: "https://x.invalid"})
                    self.assertEqual(reply["state"], "INVALID_INPUT")
            self.assertEqual(self.transport.count("POST"), 0)

        run_stdio(scenario)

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
