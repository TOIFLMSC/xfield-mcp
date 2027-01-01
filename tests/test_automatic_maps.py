import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from xfield_mcp import adapter, diagnostics
from xfield_mcp.policy import ACCOUNT_MAX
from xfield_mcp.transport import parse_json
from tests.test_contract import I2V, KREA, WAN, Rig


def row(model=KREA, kind="image", *, extra=None, required=(), amount="0.231"):
    schema = dict(type="object", additionalProperties=False, required=["prompt", *required],
                  properties=dict(prompt=dict(type="string"), **(extra or {})))
    return dict(id=model, kind=kind, xfield=dict(input_schema=schema),
                pricing=dict(prompt="0", completion="0", image="0", image_output="0", video_output="0", request=amount))


def reply(*rows):
    return adapter.Reply(200, {"data": list(rows)})


class Maps(unittest.TestCase):
    def test_route_matrix_and_reference_bounds_are_from_the_catalog(self):
        build = adapter.automatic_map
        routes = {
            KREA: ("image", "image.generate", None, 0, 0),
            "qwen-image-edit-2511-nsfw": ("image", "image.edit", "image_urls", 2, 3),
            "seedream-5.5-edit": ("image", "image.edit", "image_urls", 2, 8),
            "wan-2.7-edit": ("image", "image.edit", "image_urls", 2, 8),
            "pinkcherry-1.8": ("video", "video.generate", "image_url", 0, 1),
            "minimax-h3-ref2va": ("video", "video.generate", "image_urls", 2, 8),
            WAN: ("video", "video.generate", "image_urls", 2, 8),
            I2V: ("video", "video.generate", "image_url", 1, 1),
            "happywan-prime-pro-uncensored": ("video", "video.generate", "image_urls", 2, 8),
        }
        self.assertEqual(adapter.AUTO_MODELS, {model: values[0] for model, values in routes.items()})
        for model, (kind, op, field, minimum, maximum) in routes.items():
            with self.subTest(model=model):
                ref = dict(type="array", items=dict(type="string"), minItems=2, maxItems=8) if field == "image_urls" else dict(type="string")
                fields = {field: ref} if field else {}
                if model == "pinkcherry-1.8":
                    fields["num_images"] = dict(type="integer", minimum=1, maximum=5, default=1)
                entry = row(model, kind, extra=fields, required=[field] if minimum else [])
                mapping = build(model, kind, entry)
                self.assertIsNotNone(mapping)
                self.assertEqual((mapping.kind, mapping.operation, mapping.ref_field, mapping.ref_min, mapping.ref_max),
                                 (kind, op, field, minimum, maximum))
                self.assertEqual((mapping.rates, mapping.slots), ((), ACCOUNT_MAX))
                self.assertEqual(mapping.max_pixels, 4_194_304 if kind == "image" else 0)

    def test_projection_preserves_constraints_and_rejects_new_sending_shapes(self):
        build = adapter.automatic_map
        dimensions = dict(type="object", properties={side: dict(type="integer", minimum=123, maximum=321)
                                                      for side in ("width", "height")}, required=["width", "height"])
        good = row(extra=dict(image_size=dict(anyOf=[dict(enum=["catalog_preset"]), dimensions], default="catalog_preset"),
                              num_inference_steps=dict(type="integer", minimum=7, maximum=13, default=8),
                              webhook_url=dict(type="string", format="uri"), character=dict(type="string")))
        active = build(KREA, "image", good)
        self.assertIsNotNone(active)
        props = active.schema["properties"]
        self.assertEqual(set(props), {"prompt", "image_size", "num_inference_steps"})
        self.assertEqual(props["num_inference_steps"], good["xfield"]["input_schema"]["properties"]["num_inference_steps"])
        self.assertFalse(props["image_size"]["anyOf"][1]["additionalProperties"])
        for unsupported in (
            row(extra=dict(unrecognized=dict(type="boolean"))),
            row(extra=dict(webhook_url=dict(type="string")), required=["webhook_url"]),
            row(extra=dict(webhook_url=dict(type="string", default="preset"))),
            row(extra=dict(num_inference_steps=dict(type="integer", minimum=7, default=2))),
            row(extra=dict(num_inference_steps=dict(type="string"))),
            row(extra=dict(num_images=dict(type="integer", minimum=2))),
            row(extra=dict(image_size=dict(enum=["https://external.invalid/size"]))),
            row(extra=dict(image_size=dict(type="object", additionalProperties=False,
                                           properties=dict(width=dict(type="integer"), command=dict(type="string"))))),
            row() | dict(input_schema={}),
            row() | dict(provider="another-provider"),
            row() | dict(available=False),
        ):
            self.assertIsNone(build(KREA, "image", unsupported), unsupported)
        self.assertIsNone(build("test-krea-extra", "image", row("test-krea-extra")))
        self.assertIsNone(build(adapter.CHARACTER_SWAP, "video", row(adapter.CHARACTER_SWAP, "video")))


class AutomaticConnection(Rig, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.profile = SimpleNamespace(automatic=True, allowed=frozenset({KREA, WAN}), maps={}, slots=ACCOUNT_MAX, hosts=None)
        self.revision = "automatic-1"
        self.app.adapter.connection = SimpleNamespace(check_ready=lambda **_: (self.profile, self.revision))

    def image_catalog(self, *entries):
        self.transport.replies["GET", "/models?kind=image"] = reply(*entries)

    def test_prepare_by_id_prices_live_shape_and_repeated_submit_never_reads_again(self):
        model = row(extra=dict(num_inference_steps=dict(type="integer", minimum=7, maximum=13, default=8)))
        self.image_catalog(model)
        plan = self.prepare()
        self.assertEqual(plan["state"], "PREPARED", plan)
        self.assertEqual(plan["amount"], "0.24")
        self.assertEqual(plan["price"]["source"], "catalog")
        self.assertEqual(plan["settings"]["num_inference_steps"], 8)
        self.assertEqual(self.app.plans[plan["plan_id"]].model_slots, ACCOUNT_MAX)
        self.approve(plan)
        self.image_catalog(model)
        job = self.submit(plan)
        self.assertEqual(job["state"], "ACCEPTED", job)
        self.assertEqual(json.loads(self.transport.last_post.body), dict(prompt="only synthetic", num_inference_steps=8))
        self.assertEqual(self.submit(plan)["job_id"], job["job_id"])
        self.assertEqual(self.transport.count("GET", "kind=image"), 2)
        self.assertEqual(self.transport.count("POST"), 1)

    def test_list_describe_refresh_and_isolate_unknown_bad_or_disabled_siblings(self):
        disabled = row("wan-2.7-edit", extra=dict(image_urls=dict(type="array", items=dict(type="string"))))
        bad = row("seedream-5.5-edit", extra=dict(video_url=dict(type="string")))
        self.image_catalog(row(), row("unknown"), disabled, bad)
        listed = self.call("list_models", kind="image")
        models = {item["model_id"]: item for item in listed["models"]}
        self.assertTrue(models[KREA]["available"])
        self.assertFalse(models["unknown"]["available"])
        self.assertFalse(models["wan-2.7-edit"]["available"])
        self.assertFalse(models["seedream-5.5-edit"]["available"])
        self.image_catalog(row(extra=dict(seed=dict(type="integer", default=15))))
        described = self.call("describe_model", model_id=KREA)
        self.assertEqual(described["input_schema"]["properties"]["seed"]["default"], 15)
        self.transport.replies["GET", "/models?kind=image"] = adapter.Reply(503, {})
        stale = self.call("list_models", kind="image")
        self.assertTrue(stale["stale"])
        self.assertFalse(stale["models"][0]["available"])
        self.transport.replies["GET", "/models?kind=image"] = adapter.Reply(503, {})
        self.assertEqual(self.prepare()["state"], "CATALOG_UNAVAILABLE")

    def test_manual_adapter_keeps_maps_for_disabled_routes(self):
        disabled = row("wan-2.7-edit", extra=dict(image_urls=dict(type="array", items=dict(type="string"))))
        self.image_catalog(row(), disabled)
        manual = adapter.Adapter(self.transport, {}, {KREA}, (), lambda: self.now, offers=self.app.adapter.offers, automatic=True)
        by_id = {item["id"]: item for item in diagnostics.inspect_catalog(manual)[0]["models"]}
        self.assertEqual(by_id[KREA]["state"], "match")
        self.assertEqual(by_id["wan-2.7-edit"]["state"], "disabled")
        self.assertIn("wan-2.7-edit", manual.maps)

    def test_changed_or_removed_schema_revokes_approval_and_does_not_resume(self):
        for after in (reply(), reply(row(extra=dict(seed=dict(type="integer")))), adapter.Reply(503, {})):
            with self.subTest(after=after):
                self.image_catalog(row())
                plan = self.prepare()
                self.assertEqual(plan["state"], "PREPARED", plan)
                self.approve(plan)
                self.transport.replies["GET", "/models?kind=image"] = after
                self.assertEqual(self.submit(plan)["state"], "PLAN_CHANGED")
                self.image_catalog(row())
                self.assertNotEqual(self.submit(plan)["state"], "ACCEPTED")
                self.assertEqual(self.transport.count("POST"), 0)

    def test_manual_observed_schema_round_trip_cannot_reuse_grant(self):
        self.image_catalog(row())
        plan = self.prepare()
        self.assertEqual(plan["state"], "PREPARED", plan)
        self.approve(plan)
        manual = adapter.Adapter(self.transport, {}, self.profile.allowed, (), lambda: self.now,
                                 offers=self.app.adapter.offers, automatic=True)
        self.image_catalog(row(extra=dict(seed=dict(type="integer"))))
        manual._read_catalog("image")
        self.image_catalog(row())
        self.assertEqual(self.submit(plan)["state"], "PLAN_CHANGED")
        self.assertEqual(self.transport.count("POST"), 0)

    def test_manual_schema_observation_between_reservation_and_write_blocks_post(self):
        self.image_catalog(row())
        plan = self.prepare()
        self.assertEqual(plan["state"], "PREPARED", plan)
        self.approve(plan)
        self.image_catalog(row())
        manual = adapter.Adapter(self.transport, {}, self.profile.allowed, (), lambda: self.now,
                                 offers=self.app.adapter.offers, automatic=True)
        request = self.transport.request

        def observe(request_data, **kwargs):
            if request_data.method == "POST":
                self.image_catalog(row(extra=dict(seed=dict(type="integer"))))
                manual._read_catalog("image")
                self.image_catalog(row())
            return request(request_data, **kwargs)

        with patch.object(self.transport, "request", side_effect=observe):
            pending = self.submit(plan)
        self.assertEqual(pending["state"], "NOT_SENT", pending)
        self.assertEqual(self.submit(plan)["job_id"], pending["job_id"])
        self.assertEqual(self.transport.count("POST"), 0)

    def test_price_change_requires_explicit_review_and_uses_exact_rate(self):
        self.image_catalog(row())
        plan = self.prepare()
        self.assertEqual(plan["state"], "PREPARED", plan)
        self.approve(plan)
        self.image_catalog(row(amount="0.232"))
        changed = self.submit(plan)
        self.assertEqual(changed["state"], "PRICE_CHANGED", changed)
        self.assertEqual(changed["amount"], "0.24")
        self.assertNotEqual(changed["fingerprint"], plan["fingerprint"])
        self.assertEqual(self.transport.count("POST"), 0)

    def test_selected_video_rate_never_uses_request_example_or_adjacent_orientation(self):
        video = row(WAN, "video", extra=dict(image_urls=dict(type="array", minItems=1, items=dict(type="string")),
                                             duration=dict(type="number", minimum=3, maximum=8, default=3),
                                             resolution=dict(enum=["720p_landscape", "720p_portrait"], default="720p_portrait")),
                    required=("image_urls",), amount="99")
        video["pricing"]["video_second"] = {"720p_portrait": "0.041"}
        for settings, expected in (({}, "PREPARED"), ({"resolution": "720p_landscape"}, "PRICE_UNAVAILABLE"),
                                   ({"duration": 2}, "INVALID_INPUT"), ({"orientation": "portrait"}, "INVALID_INPUT")):
            with self.subTest(settings=settings):
                self.transport.replies["GET", "/models?kind=video"] = reply(video)
                plan = self.prepare(WAN, references=["red.png"], parameters=settings)
                self.assertEqual(plan["state"], expected, plan)
                if expected == "PREPARED":
                    self.assertEqual(plan["amount"], "0.13")
                    self.assertEqual((plan["price"]["rate"], plan["price"]["quantity"]), ("0.041", 3))

    def test_unknown_submission_is_never_replayed(self):
        self.image_catalog(row())
        plan = self.prepare()
        self.assertEqual(plan["state"], "PREPARED", plan)
        self.approve(plan)
        self.image_catalog(row())
        self.transport.timeout_after_post = True
        job = self.submit(plan)
        self.assertEqual(job["state"], "UNKNOWN_SUBMISSION", job)
        self.assertEqual(self.submit(plan)["job_id"], job["job_id"])
        self.assertEqual(self.transport.count("POST"), 1)

    def test_unknown_submission_blocks_integer_equivalent_to_catalog_default(self):
        model = row(extra=dict(guidance_scale=dict(type="number", default=1.0)))
        parsed = adapter.Reply(200, parse_json(json.dumps({"data": [model]}).encode("utf-8"), catalog=True))
        route = "GET", "/models?kind=image"
        self.transport.replies[route] = parsed
        plan = self.prepare()
        self.assertEqual(plan["state"], "PREPARED", plan)
        self.approve(plan)
        self.transport.replies[route] = parsed
        self.transport.timeout_after_post = True
        self.assertEqual(self.submit(plan)["state"], "UNKNOWN_SUBMISSION")

        self.transport.replies[route] = parsed
        duplicate = self.prepare(parameters={"guidance_scale": 1})
        self.assertEqual(duplicate["state"], "OPERATION_BUSY", duplicate)
        self.assertEqual(self.transport.count("POST"), 1)

    def test_integral_catalog_duration_default_is_priced_in_whole_seconds(self):
        model = row(WAN, "video", extra=dict(image_urls=dict(type="array", items=dict(type="string")),
                                             duration=dict(type="number", minimum=2, maximum=10, default=3.0),
                                             resolution=dict(enum=["720p"], default="720p")), required=("image_urls",))
        model["pricing"]["video_second"] = {"720p": 0.041}
        parsed = adapter.Reply(200, parse_json(json.dumps({"data": [model]}).encode("utf-8"), catalog=True))
        self.transport.replies["GET", "/models?kind=video"] = parsed
        plan = self.prepare(WAN, references=["red.png"])

        self.assertEqual(plan["state"], "PREPARED", plan)
        self.assertIs(type(plan["settings"]["duration"]), int)
        self.assertEqual((plan["settings"]["duration"], plan["price"]["quantity"], plan["amount"]), (3, 3, "0.13"))

    def test_removed_permission_is_checked_even_with_a_matching_catalog(self):
        self.image_catalog(row())
        plan = self.prepare()
        self.assertEqual(plan["state"], "PREPARED", plan)
        self.approve(plan)
        self.profile.allowed = frozenset({WAN})
        self.revision = "automatic-2"
        self.image_catalog(row())
        self.assertEqual(self.submit(plan)["state"], "PLAN_CHANGED")
        self.assertEqual(self.transport.count("POST"), 0)
