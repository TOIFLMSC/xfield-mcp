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

from xfield_mcp import service, simulation
from xfield_mcp.adapter import ORIGIN, Adapter, Reply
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
            ("seedream-5.5-edit", {"operation": "image.edit", "references": ["red.png"],
                                   "parameters": {"num_images": 2}}, "INVALID_INPUT"),
            (WAN, {"references": ["red.png"], "parameters": {"num_images": 1}}, "PREPARED"),
            (WAN, {"references": ["red.png"], "parameters": {"num_images": 2}}, "INVALID_INPUT"),
            (WAN, {"references": ["red.png"] * 9, "parameters": {"duration": 15}}, "PREPARED"),
            (WAN, {"references": ["red.png"] * 10}, "INVALID_INPUT"),
            (WAN, {"references": ["red.png"], "parameters": {"duration": 16}}, "INVALID_INPUT"),
            (WAN, {"references": ["red.png"], "parameters": {"duration": 2.5}}, "INVALID_INPUT"),
            ("pinkcherry-1.8", {"operation": "video.generate", "parameters": {"duration": 2.5}}, "INVALID_INPUT"),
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

    def test_catalog_dimensions_can_omit_nested_closure_but_local_input_cannot(self):
        route = ("GET", "/models?kind=image")
        pricing = dict(currency="USD", unit="request", amount="0.10")
        preset = dict(type="string", enum=["square", "portrait"])
        dimensions = dict(type="object", required=["width", "height"],
                          properties={axis: dict(type="integer") for axis in ("width", "height")})
        size = dict(width=512, height=768)
        for model, overrides in ((KREA, {}), ("qwen-image-edit-2511-nsfw",
                                              dict(operation="image.edit", references=["red.png"]))):
            mapping = self.app.adapter.maps[model]

            def with_dimensions(spec):
                option = dict(anyOf=[preset, spec], default="square")
                return dict(mapping.schema, properties=dict(mapping.schema["properties"], image_size=option))

            self.app.adapter.maps[model] = replace(mapping, schema=with_dimensions(dict(dimensions, additionalProperties=False)))
            for value, state in (("portrait", "PREPARED"), (size, "PREPARED"),
                                 (dict(size, extra=1), "INVALID_INPUT"),
                                 ({"width": 512}, "INVALID_INPUT"), (dict(size, height=1.5), "INVALID_INPUT")):
                with self.subTest(model=model, value=value):
                    self.transport.replies[route] = Reply(200, {"data": [
                        dict(id=model, xfield=dict(input_schema=with_dimensions(dimensions), pricing=pricing))]})
                    result = self.prepare(model, parameters={"image_size": value}, **overrides)
                    self.assertEqual(result["state"], state, result)
                    if state == "PREPARED":
                        self.assertEqual(result["settings"]["image_size"], value)
            for spec in (dict(dimensions, additionalProperties=True),
                         dict(dimensions, properties={"width": {"$ref": "fixture-ref"}, "height": dict(type="integer")}),
                         dict(dimensions, properties=dict(dimensions["properties"], height=dict(type="integer", maximum=512))),
                         dict(dimensions, properties=dict(dimensions["properties"], webhook_url=dict(type="string"))),
                         dict(type="object")):
                with self.subTest(model=model, spec=spec):
                    self.transport.replies[route] = Reply(200, {"data": [
                        dict(id=model, xfield=dict(input_schema=with_dimensions(spec), pricing=pricing))]})
                    self.assertEqual(self.prepare(model, **overrides)["state"], "UNSUPPORTED_SCHEMA")
        self.assertEqual(self.transport.count("POST"), 0)

    def test_catalog_never_closes_the_root_or_overlapping_one_of_alternatives(self):
        mapping = self.app.adapter.maps[KREA]
        dims = dict(type="object", properties=dict(width=dict(type="integer")), required=["width"])
        extended = dict(dims, properties=dict(dims["properties"], height=dict(type="integer")),
                        required=["width", "height"], additionalProperties=False)

        def schema(option):
            return dict(mapping.schema, properties=dict(mapping.schema["properties"], dimensions=option))

        closed = schema(dict(oneOf=[dict(dims, additionalProperties=False), extended]))
        self.app.adapter.maps[KREA] = replace(mapping, schema=closed)
        for remote in ({k: v for k, v in closed.items() if k != "additionalProperties"},
                       schema(dict(oneOf=[dims, extended]))):
            with self.subTest(remote=remote):
                self.transport.replies["GET", "/models?kind=image"] = Reply(200, {"data": [
                    dict(id=KREA, input_schema=remote, pricing=dict(currency="USD", unit="request", amount="0.10"))]})
                self.assertEqual(self.prepare(parameters={"dimensions": {"width": 512, "height": 768}})["state"],
                                 "UNSUPPORTED_SCHEMA")
        self.assertEqual(self.transport.count("POST"), 0)

    def test_catalog_supports_a_bounded_nullable_point_with_prefix_items(self):
        mapping = self.app.adapter.maps[KREA]
        axis = dict(type="number", minimum=0, maximum=1)
        point = dict(type="array", minItems=2, maxItems=2, prefixItems=[axis, axis], items=False)

        def schema(array):
            option = dict(anyOf=[array, dict(type="null")], default=None)
            return dict(mapping.schema, properties=dict(mapping.schema["properties"], subject_point=option))

        self.app.adapter.maps[KREA] = replace(mapping, schema=schema(point))
        remote = schema(dict(point, prefixItems=[dict(axis, description="synthetic x"), axis]))
        route = ("GET", "/models?kind=image")
        pricing = dict(currency="USD", unit="request", amount="0.10")
        for value, state in ((None, "PREPARED"), ([0.25, 1], "PREPARED"), ([0.25], "INVALID_INPUT"),
                             ([0.25, 1, 0], "INVALID_INPUT"), ([0.25, 1.1], "INVALID_INPUT"),
                             (["0.25", 1], "INVALID_INPUT")):
            with self.subTest(value=value):
                self.transport.replies[route] = Reply(200, {"data": [dict(id=KREA, input_schema=remote, pricing=pricing)]})
                result = self.prepare(parameters={"subject_point": value})
                self.assertEqual(result["state"], state, result)
                if state == "PREPARED":
                    self.assertEqual(result["settings"]["subject_point"], value)
        for array in (dict(point, maxItems=3, items=True), dict(point, prefixItems=[axis, {"$ref": "fixture-ref"}])):
            with self.subTest(array=array):
                remote = schema(array)
                self.app.adapter.maps[KREA] = replace(mapping, schema=remote)
                self.transport.replies[route] = Reply(200, {"data": [dict(id=KREA, input_schema=remote, pricing=pricing)]})
                self.assertEqual(self.prepare()["state"], "UNSUPPORTED_SCHEMA")
        self.assertEqual(self.transport.count("POST"), 0)

    def test_approval_requires_exactly_one_result_even_without_a_schema_default(self):
        mapping = self.app.adapter.maps[KREA]
        for minimum, state in ((2, "INVALID_INPUT"), (1, "PREPARED")):
            props = dict(mapping.schema["properties"], num_images=dict(type="integer", minimum=minimum, maximum=4))
            updated = replace(mapping, schema=dict(mapping.schema, properties=props))
            self.app.adapter.maps[KREA] = self.transport.maps[KREA] = updated
            plan = self.prepare()
            self.assertEqual(plan["state"], state)
        self.assertEqual(plan["settings"]["num_images"], 1)

    def test_catalog_subset_never_sends_or_accepts_excluded_fields(self):
        base = self.app.adapter.maps[KREA].schema
        character = dict(type="object", properties={"path": dict(type="string", format="uri")})
        excluded = dict(webhook_url=dict(type="string", format="uri"),
                        character=character, characters=dict(type="array", items=character),
                        loras=dict(type="array", items=character))
        props = dict(base["properties"], **excluded)
        steps = props["num_inference_steps"]
        props["num_inference_steps"] = dict(steps, description="synthetic provider wording", examples=[12])
        schema = dict(base, title="synthetic provider title", properties=props)
        route = ("GET", "/models?kind=image")
        pricing = dict(currency="USD", unit="request", amount="0.10")

        def respond(remote):
            self.transport.replies[route] = Reply(200, {"data": [dict(id=KREA, xfield=dict(input_schema=remote, pricing=pricing))]})

        for field in excluded:
            with self.subTest(field=field):
                respond(schema)
                self.assertEqual(self.prepare(parameters={field: None})["state"], "INVALID_INPUT")
        for spec in ({"$ref": "fixture-ref"}, dict(type=42), {"$schema": "urn:fixture", "type": "string"},
                     dict(type="array", items={"$schema": "urn:fixture", "type": "string"}),
                     dict(allOf=[dict(type="string", default="https://unused.invalid")]),
                     dict(anyOf=[dict(type="null"), dict(type="string", default="https://unused.invalid")])):
            with self.subTest(webhook=spec):
                respond(dict(schema, properties=dict(props, webhook_url=spec)))
                self.assertEqual(self.prepare()["state"], "UNSUPPORTED_SCHEMA")
        for remote in (dict(schema, required=[*schema["required"], "loras"]),
                       dict(schema, properties=dict(props, webhook_url=dict(type="string", default="https://unused.invalid"))),
                       dict(schema, properties=dict(props, loras=dict(excluded["loras"], default=[{"path": "fixture"}]))),
                       dict(schema, properties=dict(props, loras=dict(type="array", items=dict(character, properties=dict(
                           character["properties"], scale=dict(type="number", default=1)))))),
                       dict(schema, dependentRequired={"prompt": ["webhook_url"]}),
                       dict(schema, allOf=[dict(type="object", additionalProperties=False,
                                                properties={"character": dict(type="string")})]),
                       dict(schema, properties=dict(props, num_inference_steps=dict(steps, **{"$ref": "fixture-ref"}))),
                       dict(schema, properties=dict(props, num_inference_steps=dict(steps, maximum=19))),
                       dict(schema, properties=dict(props, num_inference_steps=dict(steps, default=11)))):
            with self.subTest(remote=remote):
                respond(remote)
                self.assertEqual(self.prepare()["state"], "UNSUPPORTED_SCHEMA")
        respond(schema)
        self.assertEqual(self.prepare(parameters={"num_inference_steps": 21})["state"], "INVALID_INPUT")
        respond(schema)
        plan = self.prepare()
        self.assertEqual(plan["state"], "PREPARED", plan)
        self.assertTrue(self.approve(plan))
        respond(dict(schema, description="another annotation"))
        self.assertEqual(self.submit(plan)["state"], "ACCEPTED")
        self.assertEqual(self.transport.count("POST"), 1)
        self.assertEqual(json.loads(self.transport.last_post.body),
                         dict(prompt="only synthetic", num_inference_steps=12, num_images=1, image_size="square"))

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

    def test_prepare_defaults_to_usd_and_uses_fresh_catalog_instead_of_local_tariff(self):
        local = self.app.adapter.maps[KREA]
        self.app.adapter.maps[KREA] = replace(local, tariff_expiry=1, currency="EUR", per_second=True)
        self.transport.maps[KREA] = replace(self.transport.maps[KREA], rates=(("", "0.11"),))
        args = dict(operation="image.generate", model_id=KREA, prompt="fresh catalog", parameters={}, references=[])
        plan = self.call("prepare", **args)
        self.assertEqual(plan["state"], "PREPARED", plan)
        self.assertEqual((plan["amount"], plan["currency"], plan["ceiling"]), ("0.11", "USD", None))
        self.assertEqual((plan["price"]["rate"], plan["price"]["unit"], plan["price"]["quantity"]), ("0.11", "request", 1))
        described = self.call("describe_model", model_id=KREA)["tariff"]
        self.assertEqual((described["currency"], described["unit"], described["rates"]), ("USD", "request", {"": "0.11"}))
        self.assertEqual(self.call("prepare", **args, ceiling="0.10")["state"], "PRICE_LIMIT")
        self.assertTrue(self.approve(plan))
        self.assertEqual(self.submit(plan)["state"], "ACCEPTED")

    def test_reprice_needs_new_manual_approval_and_new_submit_fingerprint(self):
        plan = self.prepare(QWEN, references=["red.png"])
        original = self.app.plans[plan["plan_id"]]
        self.assertEqual(plan["amount"], "0.10")
        self.assertTrue(self.approve(plan))
        self.transport.maps[QWEN] = replace(self.transport.maps[QWEN], rates=(("", "0.11"),))
        updated = self.submit(plan)
        self.assertEqual(updated["state"], "PRICE_CHANGED", updated)
        self.assertEqual((updated["plan_id"], updated["amount"], updated["previous_amount"]), (plan["plan_id"], "0.11", "0.10"))
        (review,) = self.app.review_plans()
        self.assertEqual((review.snapshot, review.references, review.op_key),
                         (original.snapshot, original.references, original.op_key))
        self.assertEqual(self.call("list_jobs", plan_id=plan["plan_id"])["review"]["state"], "CONSENT_REQUIRED")
        with self.assertRaisesRegex(Fault, "PLAN_CHANGED"):
            self.app.owner_decision(plan["plan_id"], plan["fingerprint"], True)
        self.assertTrue(self.approve(updated))
        for args in ({}, {"fingerprint": plan["fingerprint"]}):
            self.assertEqual(self.call("submit", plan_id=plan["plan_id"], **args)["state"], "PLAN_CHANGED")
        self.assertEqual(self.transport.count("POST"), 0)
        job = self.call("submit", plan_id=plan["plan_id"], fingerprint=updated["fingerprint"])
        self.assertEqual((job["state"], job["amount"]), ("ACCEPTED", "0.11"))
        self.assertEqual(self.transport.count("POST"), 1)

    def test_manual_observation_during_input_read_returns_same_plan_to_review(self):
        plan = self.prepare(QWEN, references=["red.png"])
        pid = plan["plan_id"]
        original = self.app.plans[pid]
        self.assertEqual(plan["amount"], "0.10")
        self.assertTrue(self.approve(plan))
        adapter = self.app.adapter
        manual = Adapter(self.transport, adapter.maps, adapter.allowed, (), adapter.now, offers=adapter.offers)
        read = service.read_reference
        reading, resume = Event(), Event()

        def slow_read(*args, **kwargs):
            reading.set()  # The submission has a quote but hasn't finished compiling its body.
            self.assertTrue(resume.wait(5))
            return read(*args, **kwargs)

        route = "/models?kind=image"
        before = self.transport.count("GET", route)
        with patch.object(service, "read_reference", slow_read), ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.submit, plan)
            try:
                self.assertTrue(reading.wait(5))
                self.transport.maps[QWEN] = replace(self.transport.maps[QWEN], rates=(("", "0.11"),))
                self.assertEqual(manual.describe(QWEN)["tariff"]["rates"], {"": "0.11"})
            finally:
                resume.set()
            updated = pending.result(timeout=5)

        self.assertEqual(updated["state"], "PRICE_CHANGED", updated)
        self.assertEqual((updated["plan_id"], updated["amount"], updated["previous_amount"]), (pid, "0.11", "0.10"))
        self.assertEqual(self.transport.count("GET", route) - before, 3)  # Initial recheck, Manual, one fresh retry.
        (review,) = self.app.review_plans()
        self.assertEqual((review.snapshot, review.references, review.request_sha256),
                         (original.snapshot, original.references, original.request_sha256))
        self.assertEqual(self.submit(plan)["state"], "CONSENT_REQUIRED")
        self.assertTrue(self.approve(updated))
        self.assertEqual(self.call("submit", plan_id=pid, fingerprint=plan["fingerprint"])["state"], "PLAN_CHANGED")
        self.assertEqual(self.transport.count("POST"), 0)
        job = self.call("submit", plan_id=pid, fingerprint=updated["fingerprint"])
        self.assertEqual((job["state"], job["amount"], self.transport.count("POST")), ("ACCEPTED", "0.11", 1))

    def test_manual_observation_during_input_read_keeps_dispatch_guards(self):
        adapter = self.app.adapter
        manual = Adapter(self.transport, adapter.maps, adapter.allowed, (), adapter.now, offers=adapter.offers)
        read = service.read_reference
        route = "/models?kind=image"
        mapping = self.transport.maps[QWEN]
        cases = (("changes twice", ["0.11", "0.12"], 2, "PLAN_CHANGED"),
                 ("unavailable", ["invalid"], 1, "PLAN_CHANGED"),
                 ("file changed", ["0.11"], 2, "PLAN_CHANGED"),
                 ("revoked", ["0.11"], 2, "CONSENT_REVOKED"))
        for case, rates, expected_reads, state in cases:
            with self.subTest(case=case):
                reference = self.root / "inputs" / "red.png"
                reference.write_bytes(png("red"))
                self.transport.maps[QWEN] = mapping
                plan = self.prepare(QWEN, references=["red.png"])
                self.assertTrue(self.approve(plan))
                observed = iter(rates)

                def race(*args, **kwargs):
                    if (rate := next(observed, None)) is not None:
                        self.transport.maps[QWEN] = replace(mapping, rates=(("", rate),))
                        manual.catalog("image", fresh=True)
                        if case == "file changed":
                            reference.write_bytes(png("blue"))
                        if case == "revoked":
                            self.assertTrue(self.app.revoke_waiting(plan["plan_id"]))
                    return read(*args, **kwargs)

                before = self.transport.count("GET", route)
                with patch.object(service, "read_reference", side_effect=race) as reader:
                    self.assertEqual(self.submit(plan)["state"], state)
                    self.assertEqual(reader.call_count, expected_reads)
                self.assertEqual(self.transport.count("GET", route) - before, expected_reads + len(rates))
                self.assertEqual(self.app.review_plans(), ())
                self.assertEqual(self.transport.count("POST"), 0)

    def test_repriced_plan_stays_reviewable_without_enough_daily_budget(self):
        policy = replace(self.app.journal.policy(), daily=20, create=20, edit=20, video=20)
        self.app.journal.save_policy(policy)
        plan = self.prepare(prompt="will reprice")
        self.assertTrue(self.approve(plan))
        other = self.prepare(prompt="uses half the budget")
        self.assertTrue(self.approve(other))
        self.assertEqual(self.submit(other)["state"], "ACCEPTED")
        self.transport.maps[KREA] = replace(self.transport.maps[KREA], rates=(("", "0.11"),))
        updated = self.submit(plan)
        self.assertEqual(updated["state"], "PRICE_CHANGED", updated)
        self.assertEqual(self.app.journal.budget()["available"], 10)
        self.assertEqual([p.plan_id for p in self.app.review_plans()], [plan["plan_id"]])
        with self.assertRaises(Fault) as blocked:
            self.approve(updated)
        self.assertEqual(blocked.exception.code, "BUDGET_LIMIT")
        self.assertEqual(self.transport.count("POST"), 1)

    def test_nested_schema_with_matching_catalog_price_can_submit(self):
        schema = self.app.adapter.maps[KREA].schema
        pricing = dict(currency="USD", unit="request", rates={"": "0.100"})
        route = ("GET", "/models?kind=image")
        for legacy in ({}, {"input_schema": schema}):
            with self.subTest(legacy=bool(legacy)):
                reply = Reply(200, {"data": [
                    dict(id=KREA, xfield=dict(input_schema=schema, pricing=pricing), **legacy)]})
                self.app.adapter.cache.clear()
                self.transport.replies[route] = reply
                self.assertIn("input_schema", self.call("describe_model", model_id=KREA))
                self.transport.replies[route] = reply
                plan = self.prepare(prompt=str(bool(legacy)))
                self.assertEqual((plan["state"], plan.get("amount")), ("PREPARED", "0.10"), plan)
                self.assertTrue(self.approve(plan))
                self.transport.replies[route] = reply
                self.assertEqual(self.submit(plan)["state"], "ACCEPTED")
        self.assertEqual(self.transport.count("POST"), 2)

    def test_per_resolution_rate_checks_exact_selected_key_without_guessing(self):
        schema = self.app.adapter.maps[WAN].schema
        route = ("GET", "/models?kind=video")
        for rates, state in (({"480p": "0.037", "720p": "0.081"}, "PREPARED"),
                             ({"720p": "0.037"}, "PRICE_UNAVAILABLE"),
                             ({"480p": "0.0370000001"}, "PREPARED")):
            with self.subTest(rates=rates):
                pricing = dict(currency="USD", unit="second", by_resolution=rates)
                self.transport.replies[route] = Reply(200, {"data": [
                    dict(id=WAN, xfield=dict(input_schema=schema, tariff=pricing))]})
                plan = self.prepare(WAN, references=["red.png"], parameters={"resolution": "480p", "duration": 7})
                self.assertEqual(plan["state"], state, plan)
                if state == "PREPARED":
                    self.assertEqual(plan["amount"], "0.26")
                    self.assertEqual((plan["price"]["rate"], plan["price"]["quantity"], plan["price"]["unit"]),
                                     (rates["480p"], 7, "second"))
        self.assertEqual(self.transport.count("POST"), 0)

    def test_conflicting_schema_never_falls_back_to_the_local_match(self):
        schema = self.app.adapter.maps[KREA].schema
        wrong = dict(type="object")
        for flat, nested in ((schema, wrong), (wrong, schema), (schema, None)):
            with self.subTest(flat=flat, nested=nested):
                self.transport.replies["GET", "/models?kind=image"] = Reply(200, {"data": [
                    dict(id=KREA, input_schema=flat, xfield=dict(input_schema=nested))]})
                self.assertEqual(self.prepare()["state"], "UNSUPPORTED_SCHEMA")
        self.assertEqual(self.transport.count("POST"), 0)

    def test_reserve_invalidates_consent_when_only_remote_tariff_changes(self):
        schema = self.app.adapter.maps[KREA].schema
        pricing = dict(currency="USD", unit="request", rates={"": "0.10"})
        route = "/models?kind=image"

        def catalog(**fields):
            self.transport.replies["GET", route] = Reply(200, {"data": [dict(id=KREA, input_schema=schema, **fields)]})

        changes = ({}, dict(pricing=dict(pricing, expires_at=int(self.now))),
                   dict(pricing=pricing, tariff=dict(pricing, currency="EUR")),
                   dict(pricing=dict(pricing, rates={"": "private malformed price"})))
        for index, fields in enumerate(changes):
            with self.subTest(fields=fields):
                catalog(pricing=pricing)
                plan = self.prepare(prompt=f"synthetic change {index}")
                self.assertEqual(plan["state"], "PREPARED", plan)
                self.assertTrue(self.approve(plan))
                catalog(**fields)
                self.assertEqual(self.submit(plan)["state"], "PLAN_CHANGED")
                catalog(pricing=pricing)
                self.assertEqual(self.submit(plan)["state"], "UNKNOWN_PLAN")
        self.assertEqual(self.call("list_jobs")["jobs"], [])
        self.assertEqual(self.transport.count("POST"), 0)

    def test_exact_rate_change_requires_consent_even_if_rounding_keeps_amount(self):
        plan = self.prepare()
        self.assertTrue(self.approve(plan))
        self.transport.maps[KREA] = replace(self.transport.maps[KREA], rates=(("", "0.0999999999"),))
        replacement = self.submit(plan)
        self.assertEqual((replacement["state"], replacement["amount"], replacement["price"]["rate"]),
                         ("PRICE_CHANGED", "0.10", "0.0999999999"))
        self.assertNotEqual(replacement["fingerprint"], plan["fingerprint"])
        self.assertEqual(self.transport.count("POST"), 0)

    def test_repricing_does_not_raise_an_explicit_legacy_ceiling(self):
        plan = self.prepare(ceiling="0.10")
        self.assertTrue(self.approve(plan))
        self.transport.maps[KREA] = replace(self.transport.maps[KREA], rates=(("", "0.11"),))
        replacement = self.submit(plan)
        self.assertEqual((replacement["state"], replacement["ceiling"]), ("PRICE_CHANGED", "0.10"))
        with self.assertRaisesRegex(Fault, "PRICE_LIMIT"):
            self.approve(replacement)
        self.assertEqual(self.transport.count("POST"), 0)

    def test_new_quote_during_dispatch_invalidates_the_reserved_request(self):
        plan = self.prepare()
        competing = self.prepare()
        self.assertTrue(self.approve(plan))
        self.assertTrue(self.approve(competing))
        ready, resume = Event(), Event()
        submit = self.app.adapter.submit

        def paused(*args):
            ready.set()
            self.assertTrue(resume.wait(10))
            return submit(*args)

        with patch.object(self.app.adapter, "submit", paused), ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.submit, plan)
            try:
                self.assertTrue(ready.wait(5))
                self.transport.maps[KREA] = replace(self.transport.maps[KREA], rates=(("", "0.11"),))
                self.assertEqual(self.prepare(prompt="other")["amount"], "0.11")
            finally:
                resume.set()
            result = first.result(timeout=5)
        self.assertEqual(self.transport.count("POST"), 0)
        self.assertEqual(self.app.journal.policy_and_budget()[1]["active"], 0)
        self.assertEqual((result["state"], result["plan_id"], result["amount"]), ("PRICE_CHANGED", plan["plan_id"], "0.11"))
        self.assertEqual(self.submit(competing)["state"], "STALE_PLAN")
        self.assertEqual(self.submit(plan)["state"], "CONSENT_REQUIRED")
        self.assertTrue(self.approve(result))
        self.assertEqual(self.submit(plan)["state"], "PLAN_CHANGED")
        self.assertEqual(self.call("submit", plan_id=plan["plan_id"], fingerprint=result["fingerprint"])["state"], "ACCEPTED")
        self.assertEqual(self.transport.count("POST"), 1)

    def test_catalog_expiry_limits_the_displayed_quote_and_allows_an_unchanged_recheck(self):
        expires = int(self.now + 10)
        reply = self.transport._catalog("/models?kind=image")
        offer = next(row for row in reply.data["data"] if row["id"] == KREA)
        offer["pricing"]["expires_at"] = expires
        self.transport.replies["GET", "/models?kind=image"] = reply
        plan = self.prepare()
        self.assertEqual(plan["price"]["expires_at"], expires)
        self.assertTrue(self.approve(plan))
        self.now += 9
        self.transport.replies["GET", "/models?kind=image"] = reply
        self.assertEqual(self.submit(plan)["state"], "ACCEPTED")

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
        for elapsed, state in ((59, "ACCEPTED"), (60, "PLAN_EXPIRED"), (61, "PLAN_EXPIRED")):
            self.now = base
            reply = self.transport._catalog("/models?kind=image")
            next(row for row in reply.data["data"] if row["id"] == KREA)["pricing"]["expires_at"] = int(base + 60)
            route = "GET", "/models?kind=image"
            self.transport.replies[route] = reply
            plan = self.prepare(prompt=str(elapsed))
            self.assertEqual(plan["expires_at"], base + 60)
            self.assertTrue(self.approve(plan))
            self.transport.replies[route] = reply
            reserve = self.app.journal.reserve

            def delayed(plan, attempt):
                self.now = base + elapsed
                return reserve(plan, attempt)

            with patch.object(self.app.journal, "reserve", side_effect=delayed):
                self.assertEqual(self.submit(plan)["state"], state)
        self.assertEqual(self.transport.count("POST"), 1)

    def test_changes_after_consent_invalidate_exact_snapshot(self):
        refs = self.root / "inputs" / "red.png"
        for what in ("file", "currency", "expiry", "map", "snapshot", "seed"):
            with self.subTest(what=what):
                refs.write_bytes(png("red"))
                plan = self.prepare(QWEN, references=["red.png"])
                self.approve(plan)
                original = self.app.plans[plan["plan_id"]]
                record = self.app.adapter.maps[QWEN]
                if what == "file":
                    refs.write_bytes(png("green"))
                elif what in ("currency", "expiry"):
                    reply = self.transport._catalog("/models?kind=image")
                    pricing = next(row for row in reply.data["data"] if row["id"] == QWEN)["pricing"]
                    pricing.update({"currency": "EUR"} if what == "currency" else {"expires_at": int(self.now)})
                    self.transport.replies["GET", "/models?kind=image"] = reply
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
