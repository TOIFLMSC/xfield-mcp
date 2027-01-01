import socket
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from xfield_mcp import live
from xfield_mcp.adapter import Adapter, ORIGIN, Reply, Request
from xfield_mcp.common import Fault, canonical
from xfield_mcp.policy import ACCOUNT_MAX
from xfield_mcp.transport import API, HTTPTransport

MODEL = "test-verified-image"
LIVE_MODEL = "krea2-gonzalomo-v4-snapshot"


def contract():
    future = int(time.time()) + 3600
    return dict(revision="fixture-v1", account_id="fixture-account", access_until=future,
                access_source="https://brutal.ai/en/models/docs/authentication", account_slots=3,
                delivery_hosts=["delivery.invalid"], allowed_models=[MODEL], maps={MODEL: dict(
                    version="fixture-map-v1", operation="image.generate", ref_field=None, ref_min=0, ref_max=0,
                    slots=2, max_pixels=0, schema=dict(type="object", additionalProperties=False,
                                                      properties={"prompt": {"type": "string"}}, required=["prompt"]),
                    tariff=dict(version="fixture-rate-v1", source="https://brutal.ai/en/models/docs/images-and-video",
                                currency="USD", expires_at=future, unit="request", rates={"": "0.10"}))})


class CatalogDiagnostic(unittest.TestCase):
    def test_contract_accepts_maps_without_static_tariffs(self):
        data = contract()
        del data["maps"][MODEL]["tariff"]
        profile = live.read_contract(canonical(data))
        self.assertEqual(profile.maps[MODEL].rates, ())
        self.assertEqual(profile.maps[MODEL].request_hash(), live.read_contract(canonical(contract())).maps[MODEL].request_hash())

    def test_reuses_fixed_reads_and_returns_only_structural_model_data(self):
        from xfield_mcp import diagnostics

        profile = live.read_contract(canonical(contract()))
        base = profile.maps[MODEL].schema
        changed = dict(base, properties={**base["properties"], "steps": dict(type="integer", minimum=2, maximum=25,
                       default=8, description="do not publish this")})
        new = dict(changed, properties={**changed["properties"],
                   "style": dict(type="string", enum=["sensitive fixture value", "https://private.invalid/path"],
                                 pattern="untrusted regex"),
                   "choice": dict(enum=["another private choice", 1948, 76.238, True, None])})
        webhook = dict(base, properties={**base["properties"], "webhook_url": dict(type="string")})
        rows = [dict(id=MODEL, input_schema=base),
                dict(id="test-disabled", input_schema=base, available=False),
                dict(id="test-not-allowed", input_schema=base),
                dict(id="test-mismatch", input_schema=changed),
                dict(id="test-unknown", input_schema=new, price={"amount": 0.01, "label": "arbitrary data"}),
                dict(id="test-webhook", input_schema=webhook),
                dict(id="test-ref", input_schema={"$ref": "https://private.invalid/schema"}),
                dict(id="test-no-schema")]
        calls = []

        class Transport:
            def request(self, request, **kwargs):
                calls.append((request, kwargs))
                return Reply(200, {"data": rows if request.path.endswith("image") else []})

        maps = {key: profile.maps[MODEL] for key in (MODEL, "test-mismatch", "test-not-allowed")}
        adapter = Adapter(Transport(), maps, (MODEL, "test-mismatch"), (), lambda: self.fail("no cache clock"))
        cached = (0, {"cached-only": {"input_schema": base}})
        adapter.cache["image"] = cached
        image, video = diagnostics.inspect_catalog(adapter)
        self.assertEqual([request for request, _ in calls], [Request("GET", ORIGIN, f"/models?kind={kind}")
                         for kind in ("image", "video")])
        self.assertTrue(all(kwargs["timeout"] == 15 and kwargs.get("before_send") is None for _, kwargs in calls))
        self.assertEqual(adapter.cache, {"image": cached})
        self.assertIs(adapter.cache["image"], cached)
        self.assertEqual((image["kind"], image["state"]), ("image", "ok"))
        self.assertEqual(video, dict(kind="video", state="empty", models=[]))
        found = {model["id"]: model for model in image["models"]}
        self.assertEqual({key: model["state"] for key, model in found.items()},
                         {MODEL: "match", "test-disabled": "disabled", "test-not-allowed": "disabled",
                          "test-mismatch": "mismatch", "test-unknown": "unmapped", "test-webhook": "unmapped",
                          "test-ref": "invalid", "test-no-schema": "invalid"})
        self.assertEqual(found["test-webhook"]["excluded"], ["webhook_url"])
        self.assertEqual(found["test-ref"]["reason"], "schema_unsupported")
        self.assertEqual(found["test-no-schema"]["reason"], "schema_missing")
        properties = found["test-unknown"]["schema"]["properties"]
        self.assertEqual(properties["steps"], dict(type="integer", minimum=2, maximum=25))
        self.assertEqual(properties["style"], dict(type="string", enum_count=2, enum_types=["string"]))
        self.assertEqual(properties["choice"], dict(enum_count=5, enum_types=["boolean", "integer", "null", "number", "string"]))
        self.assertEqual(found["test-webhook"]["schema"]["properties"]["webhook_url"], dict(type="string"))
        self.assertTrue(all({"id", "state", "schema", "price_present", "schema_source"} <= model.keys()
                            for model in found.values()))
        self.assertFalse(found[MODEL]["price_present"])  # A local tariff is not catalog data.
        self.assertTrue(found["test-unknown"]["price_present"])
        for value in ("do not publish this", "sensitive fixture value", "https://", "untrusted regex", "arbitrary data",
                      "another private choice", "1948", "76.238"):
            self.assertNotIn(value, str(image))

    def test_manual_projects_known_exclusions_and_only_allowlisted_enum_values(self):
        from xfield_mcp import diagnostics

        base = contract()["maps"][MODEL]["schema"]
        uri = dict(type="string", format="uri", description="https://private.invalid/path")
        character = dict(type="object", properties={"path": uri}, required=["path"])
        options = dict(resolution=dict(enum=["720p_portrait", "720p_square", "https://private.invalid/res"]),
                       image_size=dict(oneOf=[dict(enum=["square_hd", "private-size"]),
                                               dict(type="object", additionalProperties=False, properties={
                                                   "width": dict(type="integer", enum=[512, 1024])})]),
                       output_format=dict(enum=["png", "webp", "private-format"]),
                       duration=dict(enum=[2, 5, 15]), audio=dict(enum=[True, False]),
                       preset=dict(enum=["png", "720p_portrait"]))
        active = dict(base, properties={**base["properties"], **options})
        extended = dict(active, properties=dict(active["properties"], webhook_url=uri, character=character,
                       characters=dict(type="array", items=character), loras=dict(type="array", items=character)))
        swap = dict(base, properties=dict(video_url=dict(type="string"), webhook_url=uri), required=["video_url"])
        krea, pink, h3 = "krea2-gonzalomo-v4-snapshot", "pinkcherry-1.8", "minimax-h3-character-swap"
        cases = {
            krea: ("image", extended, "match", None, ["character", "characters", "loras", "webhook_url"]),
            pink: ("video", extended, "unmapped", "model_unmapped", ["character", "characters", "loras", "webhook_url"]),
            h3: ("video", swap, "simulation_only", "simulation_only", ["webhook_url"]),
            "other-model": ("image", extended, "invalid", "schema_unsafe", []),
            "required-webhook": ("image", dict(extended, required=["prompt", "webhook_url"]), "invalid", "schema_unsafe", []),
            "dependent-webhook": ("image", dict(extended, dependentRequired={"prompt": ["webhook_url"]}),
                                  "invalid", "schema_unsupported", []),
            "conditional-webhook": ("image", dict(extended, allOf=[dict(type="object", additionalProperties=False,
                                                                     properties={"webhook_url": dict(type="string")})]),
                                    "invalid", "schema_unsafe", []),
            "active-open": ("image", dict(base, properties=dict(base["properties"], options=dict(type="object"))),
                            "invalid", "schema_unsafe", []),
            "active-ref": ("image", dict(base, properties=dict(base["properties"], other={"$ref": "fixture-ref"})),
                           "invalid", "schema_unsupported", []),
            "conflict": ("image", base, "invalid", "schema_conflict", []),
        }

        class Transport:
            def request(self, request, **kwargs):
                rows = [dict(id=model, xfield=dict(input_schema=schema), **({"input_schema": {}} if model == "conflict" else {}))
                        for model, (kind, schema, *_rest) in cases.items() if request.path.endswith(kind)]
                return Reply(200, {"data": rows})

        mapping = replace(live.read_contract(canonical(contract())).maps[MODEL], schema=active)
        groups = diagnostics.inspect_catalog(Adapter(Transport(), {krea: mapping}, [krea], (), lambda: 1))
        models = {model["id"]: model for group in groups for model in group["models"]}
        for model, (_, _, state, reason, excluded) in cases.items():
            with self.subTest(model=model):
                item = models[model]
                self.assertEqual((item["state"], item["reason"], item["excluded"]), (state, reason, excluded))
        props = models[krea]["schema"]["properties"]
        self.assertEqual(props["loras"]["items"]["properties"]["path"], {"type": "string"})
        self.assertEqual(props["resolution"]["enum"], ["720p_portrait", "720p_square"])
        self.assertEqual(props["image_size"]["enum"], ["square_hd"])
        self.assertEqual(props["image_size"]["oneOf"][1]["properties"]["width"]["enum"], [512, 1024])
        self.assertEqual(props["output_format"]["enum"], ["png", "webp"])
        self.assertEqual(props["duration"]["enum"], [2, 5, 15])
        self.assertEqual(props["audio"]["enum"], [True, False])
        self.assertNotIn("enum", props["preset"])
        self.assertNotIn("private", str(groups))
        self.assertNotIn("fixture-ref", str(groups))

    def test_catalog_only_estimates_selectable_resolutions_for_one_result(self):
        from xfield_mcp import diagnostics

        base = contract()["maps"][MODEL]["schema"]
        price = dict(currency="USD", unit="second", rates={"480p": "0.037"})
        props = dict(base["properties"], duration=dict(type="integer", minimum=2, maximum=15),
                     resolution=dict(enum=["480p"]), num_images=dict(type="integer", minimum=1, maximum=4))
        cases = {"ok": props, "batch": dict(props, num_images=dict(type="integer", minimum=2, maximum=4)),
                 "too-long": dict(props, duration=dict(type="integer", minimum=2, maximum=16)),
                 "inverted": dict(props, duration=dict(type="integer", minimum=8, maximum=5)),
                 "open": dict(props, resolution=dict(type="string")),
                 "partial": dict(props, resolution=dict(enum=["720p", "4320p"])),
                 "hidden": dict(props, resolution=dict(enum=["private-size"]))}
        partial = dict(price, rates={"4320p": "0.123"})

        class Transport:
            def request(self, request, **kwargs):
                rows = [dict(id=name, input_schema=dict(base, properties=fields), pricing=partial if name == "partial" else price)
                        for name, fields in cases.items()]
                return Reply(200, {"data": rows if request.path.endswith("video") else []})

        _, video = diagnostics.inspect_catalog(Adapter(Transport(), {}, (), (), lambda: 1))
        self.assertEqual({row["id"] for row in video["models"]}, set(cases))
        for row in video["models"]:
            with self.subTest(model=row["id"]):
                self.assertEqual(row["price"], partial if row["id"] == "partial" else price)
                self.assertEqual(row.get("rates_only", False), row["id"] != "ok")

    def test_media_catalog_distinguishes_request_price_and_resolution_rates(self):
        from xfield_mcp import diagnostics
        from xfield_mcp.transport import parse_json

        base = contract()["maps"][MODEL]["schema"]
        fixed = dict(prompt="0", completion="0", image="0.00", image_output="0", video_output="0", request="0.23")
        timed = dict(fixed, request="0.55", video_second={"480p": "0.07", "720p": "0.11", "720p_square": "0.14"})
        dimensions = dict(type="object", properties={k: dict(type="integer") for k in ("width", "height")},
                          required=["width", "height"], additionalProperties=False)
        size = dict(anyOf=[dict(type="string", enum=["square", "wide"]), dimensions], default="wide")
        image = dict(base, properties=dict(base["properties"], image_size=size))
        duration = parse_json(b'{"type":"number","minimum":2.0,"maximum":15.0,"default":6.0}', catalog=True)
        video = dict(base, properties=dict(base["properties"], duration=duration,
                                           resolution=dict(type="string", enum=["480p", "720p", "720p_square"], default="720p")))
        offers = {"timed": timed, "extra": dict(timed, video_output="0.01"), "empty": dict(timed, video_second={}),
                  "unknown": dict(timed, surcharge="0.01"), "bad": dict(timed, video_second={"720p": False}),
                  "partial": dict(request="0.23"), "ambiguous": dict(timed, currency="EUR")}

        class Transport:
            def request(self, request, **kwargs):
                rows = [dict(id="fixed", xfield=dict(input_schema=image), pricing=fixed)] if request.path.endswith("image") else [
                    dict(id=name, xfield=dict(input_schema=video), pricing=offer) for name, offer in offers.items()]
                return Reply(200, {"data": rows})

        images, videos = diagnostics.inspect_catalog(Adapter(Transport(), {}, (), (), lambda: 1))
        photo, = images["models"]
        self.assertEqual(photo.get("price"), dict(currency="USD", unit="request", rates={"": "0.23"}))
        self.assertEqual(photo["schema"]["properties"]["image_size"]["enum"], ["square", "wide"])
        by_id = {row["id"]: row for row in videos["models"]}
        clip = by_id.pop("timed")
        self.assertEqual(clip.get("price"), dict(currency="USD", unit="second", rates=timed["video_second"]))
        self.assertFalse(clip.get("rates_only"))
        props = clip["schema"]["properties"]
        self.assertEqual((props["resolution"]["default"], props["duration"]["default"]), ("720p", 6))
        self.assertEqual(by_id["extra"]["price_shape"][0]["numbers"]["video_second.720p_square"], "0.14")
        self.assertFalse(any("price" in row for row in by_id.values()))

    def test_price_presence_preserves_zero_and_does_not_return_catalog_values(self):
        from xfield_mcp import diagnostics

        base = contract()["maps"][MODEL]["schema"]
        fixtures = (({}, False), ({"price": None, "pricing": [], "tariff": {}}, False),
                    ({"price": "", "pricing": "  "}, False), ({"price": True, "pricing": False}, False),
                    ({"price": False, "tariff": 0}, True), ({"price": 0.0}, True),
                    ({"pricing": {"key": "private pricing fixture"}}, True),
                    ({"tariff": ["https://private.invalid/tariff"]}, True))
        rows = [dict(id=f"test-price-{n}", input_schema=base, **data) for n, (data, _) in enumerate(fixtures)]

        class Transport:
            def request(self, request, **kwargs):
                return Reply(200, {"data": rows if request.path.endswith("image") else []})

        image, _ = diagnostics.inspect_catalog(Adapter(Transport(), {}, (), (), lambda: 1))
        self.assertEqual([model["price_present"] for model in image["models"]], [present for _, present in fixtures])
        self.assertNotIn("private", str(image))

    def test_catalog_reports_schema_source_and_only_explicit_rates_or_safe_shape(self):
        from xfield_mcp import diagnostics

        schema = contract()["maps"][MODEL]["schema"]
        fixed = dict(currency="USD", unit="request", amount="0.10")
        per_second = dict(currency="USD", unit="second", rates={"480p": "0.037", "720p": "0.081"})
        conflicting = dict(currency="USD", unit="request", amount="0.11")
        rows = [dict(id="nested", xfield=dict(input_schema=schema, price=fixed)),
                dict(id="flat", input_schema=schema, tariff=per_second),
                dict(id="both", input_schema=schema, xfield=dict(input_schema=schema, tariff=per_second), pricing=per_second),
                dict(id="conflict", input_schema=schema, xfield=dict(input_schema={}, tariff=conflicting), pricing=fixed),
                dict(id="unknown", input_schema=schema, xfield=dict(price={"amount": "private value", "private key": "hide"})),
                dict(id="malformed", input_schema=schema, xfield=[]), dict(id="missing"),
                dict(id="expired", input_schema=schema, price=dict(fixed, expires_at=10))]

        class Transport:
            def request(self, request, **kwargs):
                return Reply(200, {"data": rows if request.path.endswith("image") else []})

        image, _ = diagnostics.inspect_catalog(Adapter(Transport(), {}, (), (), lambda: 10))
        models = {model["id"]: model for model in image["models"]}
        self.assertNotIn("price", models["expired"])
        self.assertTrue(models["expired"]["price_expired"])
        self.assertEqual({id: model["schema_source"] for id, model in models.items()},
                         dict(nested="xfield.input_schema", flat="input_schema", both="both", conflict="conflict",
                              unknown="input_schema", malformed="invalid", missing="missing", expired="input_schema"))
        self.assertEqual(models["conflict"]["state"], "invalid")
        self.assertIsNone(models["conflict"]["schema"])
        self.assertNotIn("price", models["conflict"])
        self.assertEqual(models["nested"]["price"], dict(currency="USD", unit="request", rates={"": "0.10"}))
        for id in ("flat", "both"):
            self.assertEqual(models[id]["price"], per_second)
        self.assertEqual(models["unknown"]["price_shape"], [dict(source="xfield.price", type="object",
                                                                fields={"amount": "string"}, other_fields=1)])
        self.assertNotIn("private", str(image))

    def test_numeric_catalog_rates_preserve_exact_http_decimal_digits(self):
        from xfield_mcp import diagnostics

        body = b'{"data":[{"id":"decimal-price","pricing":{"currency":"USD","unit":"request","amount":0.10000000000000001}}]}'

        class Response:
            status = 200

            def __init__(self):
                self.headers = Message()
                self.headers["Content-Length"] = str(len(body))

            def getheader(self, name):
                return self.headers.get(name)

            def read(self, limit):
                return body

        @contextmanager
        def exchange(*args, **kwargs):
            yield Response()

        transport = HTTPTransport(lambda: self.fail("no credential needed by the exchange double"))
        with patch.object(transport, "_exchange", exchange):
            image, _ = diagnostics.inspect_catalog(Adapter(transport, {}, (), (), lambda: 1))
        self.assertEqual(image["models"][0]["price"]["rates"], {"": "0.10000000000000001"})

    def test_invalid_schema_does_not_hide_sibling_models_or_other_catalog(self):
        from xfield_mcp import diagnostics

        base = contract()["maps"][MODEL]["schema"]
        broken = [dict(base, properties=None), dict(base, properties=[]), dict(base, properties={"prompt": 3}),
                  dict(base, properties={**base["properties"], "nested": dict(base, properties=[])})]
        rows = [dict(id=f"bad-{index}", input_schema=schema) for index, schema in enumerate(broken)]
        good = dict(id=MODEL, input_schema=base)

        class Transport:
            def request(self, request, **kwargs):
                return Reply(200, {"data": [*rows, good] if request.path.endswith("image") else [good]})

        image, video = diagnostics.inspect_catalog(Adapter(Transport(), {}, (), (), lambda: 1))
        self.assertEqual((image["state"], video["state"]), ("ok", "ok"))
        self.assertEqual([model["state"] for model in image["models"]], ["invalid"] * len(broken) + ["unmapped"])
        self.assertEqual([model["state"] for model in video["models"]], ["unmapped"])

    def test_diagnostic_only_accepts_declared_required_fields_and_supported_reference_types(self):
        from xfield_mcp import diagnostics

        profile = contract()
        base = profile["maps"][MODEL]["schema"]
        string = dict(type="string")
        integer = dict(type="integer")
        missing = dict(type="object", additionalProperties=False, required=["steps"])
        cases = {
            "bad-root": dict(base, required=["prompt", "steps"]),
            "bad-child": dict(base, properties={**base["properties"], "options": missing}),
            "bad-item": dict(base, properties={**base["properties"], "options": dict(type="array", items=missing)}),
            "bad-branch": dict(base, properties={**base["properties"], "options": dict(allOf=[missing])}),
            "bad-single": dict(base, properties={**base["properties"], "image_url": integer}),
            "bad-multiple": dict(base, properties={**base["properties"], "image_urls": integer}),
            "bad-multiple-items": dict(base, properties={**base["properties"], "image_urls": dict(type="array", items=integer)}),
            "good-required": dict(base, properties={**base["properties"], "options": dict(missing, properties={"steps": integer})}),
            "good-single": dict(base, properties={**base["properties"], "image_url": string}),
            "good-multiple": dict(base, properties={**base["properties"], "image_urls": dict(type="array", items=string)}),
        }

        class Transport:
            def request(self, request, **kwargs):
                rows = [dict(id=model, input_schema=schema) for model, schema in cases.items()]
                return Reply(200, {"data": rows if request.path.endswith("image") else []})

        profile["maps"][MODEL]["schema"] = cases["bad-root"]
        # The existing profile loader is deliberately unchanged, even for the exact same schema.
        mapping = live.read_contract(canonical(profile)).maps[MODEL]
        for mapped in (False, True):
            with self.subTest(mapped=mapped):
                maps = {model: replace(mapping, schema=schema) for model, schema in cases.items()} if mapped else {}
                image, _ = diagnostics.inspect_catalog(Adapter(Transport(), maps, maps, (), lambda: 1))
                accepted = "match" if mapped else "unmapped"
                self.assertEqual({model["id"]: model["state"] for model in image["models"]},
                                 {model: "invalid" if model.startswith("bad-") else accepted for model in cases})

    def test_groups_fail_independently_without_cache_fallback_or_mutation(self):
        from xfield_mcp import diagnostics

        for response, expected, reason in ((Reply(401, "private response"), "denied", None), (Reply(403, {}), "denied", None),
                                           (Reply(503, {}), "error", "server"), (Reply(200, {"data": {}}), "error", "invalid"),
                                           (Reply(200, {"data": [{"id": MODEL}, {"id": MODEL}]}), "error", "invalid"),
                                           (Reply(200, {"data": [{"id": "https://private.invalid"}]}), "error", "invalid"),
                                           (TimeoutError("private error"), "error", "network"),
                                           (Fault("UNSAFE_ROUTE", "private error"), "error", "route"),
                                           (ValueError("unexpected internal error"), "error", None),
                                           (RuntimeError("unexpected internal error"), "error", None)):
            with self.subTest(state=expected, reason=reason, response=type(response).__name__):
                calls = []
                class Transport:
                    def request(self, request, **kwargs):
                        calls.append(request.path)
                        if request.path.endswith("video"):
                            return Reply(200, {"data": []})
                        if isinstance(response, Exception):
                            raise response
                        return response

                adapter = Adapter(Transport(), {}, (), (), lambda: 1)
                cached = {"image": (1, {MODEL: {}})}
                adapter.cache.update(cached)
                group = dict(kind="image", state=expected, models=[])
                if reason is not None:
                    group["reason"] = reason
                self.assertEqual(diagnostics.inspect_catalog(adapter), [group, dict(kind="video", state="empty", models=[])])
                self.assertEqual(calls, ["/models?kind=image", "/models?kind=video"])
                self.assertEqual(adapter.cache, cached)

    def test_diagnostic_dns_failure_does_not_connect_or_retry(self):
        from xfield_mcp import diagnostics

        transport = HTTPTransport(lambda: self.fail("key must not be read"), catalog_only=True)
        adapter = Adapter(transport, {}, (), (), lambda: 1)
        with (patch.object(socket, "getaddrinfo", return_value=[]) as dns,
              patch.object(socket, "socket", side_effect=AssertionError("socket must not be created")) as connect):
            groups = diagnostics.inspect_catalog(adapter)
            self.assertEqual(groups, [dict(kind=kind, state="error", reason="dns", models=[])
                                      for kind in ("image", "video")])
            self.assertEqual(dns.call_count, 2)
            with self.assertRaises(Fault) as error:
                adapter.catalog("image", fresh=True)
            self.assertEqual(error.exception.code, "CATALOG_UNAVAILABLE")
            self.assertEqual(dns.call_count, 3)
            connect.assert_not_called()

    def test_diagnostic_real_transport_does_not_follow_redirect_or_expose_invalid_body(self):
        from xfield_mcp import diagnostics

        class Response:
            def __init__(self, status, body, length):
                self.status, self.body = status, body
                self.headers = Message()
                if status == 302:
                    self.headers["Location"] = "https://private.invalid/redirect"
                self.headers["Content-Length"] = length

            def getheader(self, name):
                return self.headers.get(name)

            def read(self, limit):
                return self.body

        calls = []

        @contextmanager
        def exchange(host, method, target, **kwargs):
            calls.append((host, method, target, kwargs["body"]))
            yield response

        transport = HTTPTransport(lambda: self.fail("no credential needed by the exchange double"))
        adapter = Adapter(transport, {}, (), (), lambda: 1)
        for response, reason in ((Response(302, b"", "0"), None), (Response(200, b"{private", "8"), "invalid"),
                                 (Response(200, b"", "bad"), "invalid"), (Response(200, b"{}", "5"), "network")):
            with self.subTest(status=response.status, reason=reason), patch.object(transport, "_exchange", exchange):
                calls.clear()
                fields = {} if reason is None else dict(reason=reason)
                self.assertEqual(diagnostics.inspect_catalog(adapter),
                                 [dict(kind=kind, state="error", models=[], **fields) for kind in ("image", "video")])
                self.assertEqual(calls, [(API.hostname, "GET", API.path + f"/models?kind={kind}", None)
                                         for kind in ("image", "video")])


class LiveProfile(unittest.TestCase):
    def test_manual_creates_one_profile_without_import_and_reuses_the_dpapi_context(self):
        for redirected in (False, True):
            with self.subTest(redirected=redirected), self.profile_paths(redirected=redirected) as paths:
                project, source, logical, physical = paths
                source.unlink()
                state = physical if redirected else logical
                app = live.open_manual(project, now=lambda: 123)
                try:
                    connection = app.adapter.connection
                    profile = connection.contract()
                    self.assertTrue(profile.automatic)
                    self.assertEqual((profile.maps, profile.slots, profile.hosts), ({}, ACCOUNT_MAX, None))
                    self.assertEqual(profile.allowed, frozenset(live.AUTO_MODELS))
                    self.assertIn(LIVE_MODEL, profile.allowed)
                    self.assertEqual((app.journal.now(), app.journal.policy().daily, app.journal.policy().enabled), (123, 0, False))
                    self.assertEqual(app.journal.path, state / "journal.sqlite3")
                    self.assertEqual(app.call("list_jobs", {})["jobs"], [])
                    with self.assertRaisesRegex(Fault, "KEY_REQUIRED"):
                        connection.credential()
                    connection.save_key("offline-fixture")
                    identity, context = app.journal.identity, connection.context
                    binding = (state / "binding.json").read_bytes()
                    self.assertTrue(state.with_suffix(".initialized").is_file())
                finally:
                    app.close()

                app = live.open_manual(project)
                try:
                    connection = app.adapter.connection
                    self.assertEqual((app.journal.identity, connection.context), (identity, context))
                    self.assertEqual(connection.credential(), "offline-fixture")
                    self.assertEqual((state / "binding.json").read_bytes(), binding)
                    self.assertEqual(connection.contract(), profile)
                finally:
                    app.close()

    def test_manual_never_recreates_damaged_or_missing_profile_parts(self):
        cases = (("state", None, "UNSAFE_ROOT"), ("binding.json", None, "UNSAFE_ROOT"),
                 ("binding.json", b"{}", "UNSAFE_ROOT"), ("journal.sqlite3", None, "JOURNAL_UNAVAILABLE"),
                 ("journal.sqlite3", b"damaged", "JOURNAL_UNAVAILABLE"),
                 ("journal-witness.sqlite3", None, "JOURNAL_UNAVAILABLE"))
        for leaf, data, error in cases:
            with self.subTest(leaf=leaf, data=data), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                project, state = root / "project", root / "state"
                project.mkdir()
                live.open_manual(project, state=state).close()
                target = state if leaf == "state" else state / leaf
                if data is None:
                    target.rename(root / "saved")
                else:
                    target.write_bytes(data)
                with self.assertRaisesRegex(Fault, error):
                    live.open_manual(project, state=state).close()
                self.assertTrue(state.with_suffix(".initialized").is_file())
                if data is None:
                    self.assertFalse(target.exists())
                else:
                    self.assertEqual(target.read_bytes(), data)

    def test_manual_recovers_queue_and_manages_key_without_a_readable_contract(self):
        for broken in (None, b"{}"):
            with self.subTest(broken=broken), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                project, state = root / "project", root / "state"
                project.mkdir()
                old = contract()
                live.provision_bytes(state, project, canonical(old))
                app = live.open_live(project, state=state)
                target = state / "contract.json"
                args = dict(model_id=MODEL, operation="image.generate", prompt="offline fixture", parameters={}, references=[])
                try:
                    connection = app.adapter.connection
                    connection.save_key("offline-original")
                    policy = app.journal.save_policy(replace(app.journal.policy(), daily=500, create=500, currency="USD",
                                                            slots=2, enabled=True))
                    status = connection.owner_status(app.journal)[1]
                    self.assertEqual(connection.owner_status(app.journal, include_models=True),
                                     (policy, status, connection.contract()))
                    row = dict(id=MODEL, input_schema=old["maps"][MODEL]["schema"],
                               pricing=dict(currency="USD", unit="request", amount="0.10"))
                    with patch.object(app.adapter.transport, "request", return_value=Reply(200, dict(data=[row]))):
                        prepared = app.call("prepare", args)
                        approved = app.call("prepare", dict(args, prompt="another offline fixture"))
                    self.assertEqual(prepared["state"], "PREPARED")
                    self.assertEqual(approved["state"], "PREPARED")
                    plan = app.plans[prepared["plan_id"]]
                    with app.journal.attempt_lease() as attempt:
                        self.assertTrue(app.journal.confirm_waiting(plan, attempt))
                        self.assertTrue(app.journal.reserve(plan, attempt)[1])
                    identity = app.journal.identity
                    app.owner_decision(approved["plan_id"], approved["fingerprint"], True)
                    if broken is None:
                        target.unlink()
                    else:
                        target.write_bytes(broken)
                    with patch.object(app.adapter.transport, "request") as request:
                        submission = app.call("submit", dict(plan_id=approved["plan_id"], fingerprint=approved["fingerprint"]))
                        self.assertEqual(submission["state"], "PLAN_CHANGED")
                        request.assert_not_called()
                finally:
                    app.close()

                app = live.open_manual(project, state=state)
                try:
                    self.assertEqual(app.journal.identity, identity)
                    queue = app.call("list_jobs", {})
                    self.assertEqual((queue["state"], queue["profile_error"], queue["effective_slots"]),
                                     ("JOBS", "UNVERIFIED_PROFILE", 0))
                    job, = queue["jobs"]
                    self.assertEqual((job["job_id"], job["state"]), (attempt, "UNKNOWN_SUBMISSION"))
                    with patch.object(app.adapter.transport, "request") as request:
                        self.assertEqual(app.call("prepare", args)["state"], "UNVERIFIED_PROFILE")
                        request.assert_not_called()

                    connection = app.adapter.connection
                    self.assertEqual(connection.owner_status(app.journal, include_models=True), (policy, status, None))
                    self.assertEqual(connection.owner_status(app.journal), (policy, status))
                    self.assertEqual(connection.update_key(app.journal, status["revision"], "offline-replacement")[0], "saved")
                    self.assertEqual(connection.credential(), "offline-replacement")
                    if broken is None:
                        self.assertFalse(target.exists())
                    else:
                        self.assertEqual(target.read_bytes(), broken)
                finally:
                    app.close()

    def test_manual_migrates_legacy_live_maps_without_changing_owner_settings(self):
        for hosts, account_slots, model_slots, expected_slots in ((None, 1, 2, 1), ([], 4, 2, 2),
                                                                 (["delivery.invalid"], 4, 4, 3)):
            with self.subTest(hosts=hosts, account_slots=account_slots), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                project, state = root / "project", root / "state"
                project.mkdir()
                old = contract()
                supported = dict(old["maps"][MODEL], slots=model_slots)
                old.update(access_until=1, account_slots=account_slots, allowed_models=[LIVE_MODEL, MODEL],
                           maps={LIVE_MODEL: supported, MODEL: dict(supported, slots=1),
                                 "seedream-5.5-edit": dict(supported, slots=1)})
                if hosts is None:
                    del old["delivery_hosts"]
                else:
                    old["delivery_hosts"] = hosts
                live.provision_bytes(state, project, canonical(old))
                app = live.open_live(project, state=state)
                try:
                    connection = app.adapter.connection
                    connection.save_key("offline-existing")
                    identity = app.journal.identity
                    before = app.journal.save_policy(replace(app.journal.policy(), daily=670, create=170, edit=0,
                                                             video=470, currency="USD", slots=3, paused=True,
                                                             enabled=True, wait=40))
                    binding, key = ((state / name).read_bytes() for name in ("binding.json", "key.dpapi"))
                finally:
                    app.close()

                app = live.open_manual(project, state=state)
                try:
                    connection = app.adapter.connection
                    profile = connection.contract()
                    self.assertEqual(profile.account, old["account_id"])
                    self.assertEqual(profile.hosts, None if hosts is None else frozenset(hosts))
                    self.assertEqual(profile.allowed, frozenset({LIVE_MODEL}))
                    self.assertTrue(profile.automatic)
                    self.assertEqual((profile.slots, profile.maps), (ACCOUNT_MAX, {}))
                    self.assertEqual(connection.credential(), "offline-existing")
                    if hosts == []:
                        with self.assertRaisesRegex(Fault, "UNVERIFIED_PROFILE"):
                            connection.check_ready(paid=True)
                    else:
                        self.assertEqual(connection.check_ready(paid=True)[0], profile)
                    self.assertEqual(app.journal.identity, identity)
                    after = app.journal.policy()
                    self.assertGreater(after.revision, before.revision)
                    self.assertEqual(replace(after, revision=before.revision), replace(before, slots=expected_slots))
                    self.assertEqual((state / "binding.json").read_bytes(), binding)
                    self.assertEqual((state / "key.dpapi").read_bytes(), key)
                    stored = (state / "contract.json").read_bytes()
                    for obsolete in (b'"maps"', b'"schema"', b'"tariff"', b'"access_until"', b'"account_slots"'):
                        self.assertNotIn(obsolete, stored)
                finally:
                    app.close()
                app = live.open_manual(project, state=state)
                try:
                    self.assertEqual(app.journal.policy(), after)
                    self.assertEqual((state / "contract.json").read_bytes(), stored)
                finally:
                    app.close()

    def test_open_live_leaves_a_synthetic_contract_unchanged(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            project, state = root / "project", root / "state"
            project.mkdir()
            raw = canonical(contract())
            live.provision_bytes(state, project, raw)
            app = live.open_live(project, state=state)
            try:
                profile = app.adapter.connection.contract()
                self.assertFalse(profile.automatic)
                self.assertIn(MODEL, profile.maps)
                self.assertEqual(profile.allowed, frozenset({MODEL}))
                self.assertEqual((state / "contract.json").read_bytes(), raw)
                self.assertEqual(app.journal.policy().revision, 0)
            finally:
                app.close()

    def test_manual_with_only_retired_ids_starts_with_no_models_and_allows_owner_to_enable_one(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            project, state = root / "project", root / "state"
            project.mkdir()
            old = dict(contract(), access_until=1, account_slots=1)
            live.provision_bytes(state, project, canonical(old))
            app = live.open_manual(project, state=state)
            try:
                connection = app.adapter.connection
                profile = connection.contract()
                self.assertTrue(profile.automatic)
                self.assertEqual((profile.allowed, profile.slots, profile.access_until), (frozenset(), ACCOUNT_MAX, None))
                connection.save_key("offline-existing")
                with self.assertRaisesRegex(Fault, "UNVERIFIED_PROFILE"):
                    connection.check_ready(paid=True)
                with self.assertRaisesRegex(Fault, "UNSUPPORTED_MODEL"):
                    connection.set_model(app.journal, app.journal.policy().revision, MODEL, True)
                connection.set_model(app.journal, app.journal.policy().revision, LIVE_MODEL, True)
                self.assertEqual(connection.check_ready(paid=True)[0].allowed, frozenset({LIVE_MODEL}))
                self.assertEqual(app.journal.policy().slots, 0)
            finally:
                app.close()

    def test_manual_slot_migration_applies_once_to_visible_limits_and_dispatch(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            project, state = root / "project", root / "state"
            project.mkdir()
            old = contract()
            mapping = old["maps"][MODEL]
            old.update(account_slots=1, allowed_models=[LIVE_MODEL], maps={LIVE_MODEL: mapping})
            live.provision_bytes(state, project, canonical(old))
            app = live.open_live(project, state=state)
            try:
                app.adapter.connection.save_key("offline-existing")
                app.journal.save_policy(replace(app.journal.policy(), daily=500, create=500, currency="USD",
                                                slots=3, enabled=True))
            finally:
                app.close()

            row = dict(id=LIVE_MODEL, input_schema=mapping["schema"], pricing=dict(currency="USD", unit="request", amount="0.10"))

            def reserve(app, index):
                with patch.object(app.adapter.transport, "request", return_value=Reply(200, dict(data=[row]))):
                    prepared = app.call("prepare", dict(model_id=LIVE_MODEL, operation="image.generate",
                                                        prompt=f"offline slot {index}", parameters={}, references=[]))
                self.assertEqual(prepared["state"], "PREPARED", prepared)
                plan = app.plans[prepared["plan_id"]]
                with app.journal.attempt_lease() as attempt:
                    self.assertTrue(app.journal.confirm_waiting(plan, attempt))
                    result, reserved = app.journal.reserve(plan, attempt)
                    if not reserved:
                        return result.code
                    return app.journal.submitted(attempt, "ACCEPTED", f"offline-{index}", 0)["state"]

            app = live.open_manual(project, state=state)
            try:
                policy = app.journal.policy()
                self.assertEqual((policy.slots, app.call("list_jobs", {})["effective_slots"]), (1, 1))
                self.assertEqual(reserve(app, 1), "ACCEPTED")
                self.assertEqual(reserve(app, 2), "NO_SLOT")
                app.journal.save_policy(replace(policy, slots=3))
                self.assertEqual(app.call("list_jobs", {})["effective_slots"], 3)
                self.assertEqual(reserve(app, 3), "ACCEPTED")
            finally:
                app.close()
            app = live.open_manual(project, state=state)
            try:
                self.assertEqual((app.journal.policy().slots, app.call("list_jobs", {})["effective_slots"]), (3, 3))
                self.assertEqual(reserve(app, 4), "ACCEPTED")
                self.assertEqual(reserve(app, 5), "NO_SLOT")
                queue = app.call("list_jobs", {})
                self.assertEqual({item["request_id"] for item in queue["jobs"]}, {"offline-1", "offline-3", "offline-4"})
                self.assertEqual(queue["budget"]["reserved"], 30)
            finally:
                app.close()

    def test_manual_model_changes_reject_stale_and_invalid_input_and_persist(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            project, state = root / "project", root / "state"
            project.mkdir()
            app = live.open_manual(project, state=state)
            other = live.open_manual(project, state=state)
            try:
                connection = app.adapter.connection
                policy = app.journal.save_policy(replace(app.journal.policy(), daily=710, create=710, edit=710,
                                                        video=710, currency="USD", slots=2, enabled=True,
                                                        paused=True, shared_budget=True))
                connection.save_key("offline-original")
                status = connection.owner_status(app.journal)[1]
                raw = (state / "contract.json").read_bytes()
                for revision, model, enabled in ((policy.revision - 1, LIVE_MODEL, False), (True, LIVE_MODEL, False),
                                                  (policy.revision, [], False), (policy.revision, LIVE_MODEL, 0),
                                                  (policy.revision, "unknown-model", True)):
                    with self.subTest(revision=revision, model=model, enabled=enabled), self.assertRaises(Fault):
                        connection.set_model(app.journal, revision, model, enabled)
                self.assertEqual(app.journal.policy(), policy)
                self.assertEqual((state / "contract.json").read_bytes(), raw)

                self.assertIsNone(connection.set_model(app.journal, policy.revision, LIVE_MODEL, False))
                saved = app.journal.policy()
                self.assertGreater(saved.revision, policy.revision)
                self.assertEqual(replace(saved, revision=policy.revision), policy)
                peer = other.adapter.connection
                switched = peer.owner_status(other.journal)[1]
                self.assertNotEqual(switched["revision"], status["revision"])
                self.assertEqual(switched["key_version"], status["key_version"])
                self.assertNotIn(LIVE_MODEL, peer.contract().allowed)
                with self.assertRaisesRegex(Fault, "POLICY_CONFLICT"):
                    peer.set_model(other.journal, policy.revision, LIVE_MODEL, True)
                self.assertIsNone(peer.set_model(other.journal, saved.revision, LIVE_MODEL, False))
                self.assertEqual(app.journal.policy(), saved)
            finally:
                other.close()
                app.close()
            app = live.open_manual(project, state=state)
            try:
                connection = app.adapter.connection
                self.assertNotIn(LIVE_MODEL, connection.contract().allowed)
                self.assertIsNone(connection.set_model(app.journal, saved.revision, LIVE_MODEL, True))
                self.assertIn(LIVE_MODEL, connection.contract().allowed)
                self.assertGreater(app.journal.policy().revision, saved.revision)
                restored = connection.owner_status(app.journal)[1]
                self.assertEqual(restored["key_version"], status["key_version"])
                result, replaced = connection.update_key(app.journal, restored["revision"], "offline-replacement")
                self.assertEqual(result, "saved")
                self.assertNotEqual(replaced["key_version"], restored["key_version"])
            finally:
                app.close()

    def test_only_an_omitted_delivery_field_enables_automatic_delivery(self):
        document = contract()
        del document["delivery_hosts"]
        automatic = live.read_contract(canonical(document))
        closed = live.read_contract(canonical(dict(document, delivery_hosts=[])))
        explicit = live.read_contract(canonical(contract()))
        self.assertIsNone(automatic.hosts)
        self.assertEqual(closed.hosts, frozenset())
        self.assertEqual(explicit.hosts, frozenset({"delivery.invalid"}))
        for invalid in (None, "delivery.invalid", ["localhost"], ["127.0.0.1"], ["relay.invalid:443"]):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(Fault, "UNVERIFIED_PROFILE"):
                live.read_contract(canonical(dict(document, delivery_hosts=invalid)))

        connection = live.LiveConnection.__new__(live.LiveConnection)
        with (patch.object(connection, "contract", side_effect=[automatic, explicit, closed]),
              patch.object(connection, "_blob", return_value=b"fixture"), patch.object(connection, "_decrypt") as decrypt):
            self.assertIs(connection.check_ready(paid=True)[0], automatic)
            self.assertIs(connection.check_ready(paid=True)[0], explicit)
            with self.assertRaisesRegex(Fault, "UNVERIFIED_PROFILE"):
                connection.check_ready(paid=True)
            self.assertEqual(decrypt.call_count, 2)

    def test_local_verified_map_alone_is_not_a_payable_live_tariff(self):
        from types import SimpleNamespace

        profile = live.read_contract(canonical(contract()))
        mapping = profile.maps[MODEL]
        clock = mapping.tariff_expiry - 360
        args = (MODEL, "image.generate", "synthetic offline fixture", {}, (),
                lambda _: self.fail("no files in fixture"), "1", "USD")
        pricing = dict(currency="USD", unit="request", rates={"": "0.10"})

        class Transport:
            def request(self, request, **kwargs):
                self_method.assertEqual(request.method, "GET")
                return Reply(200, {"data": [row]})

        self_method = self
        connection = SimpleNamespace(check_ready=lambda **kwargs: (profile, "fixture-revision"))
        adapter = Adapter(Transport(), profile.maps, profile.allowed, (), lambda: clock, connection=connection)
        for extra in ({}, {"pricing": False}, {"pricing": dict(pricing, currency="EUR")},
                      {"pricing": dict(pricing, unit="second")}, {"pricing": dict(pricing, expires_at=clock)}):
            with self.subTest(extra=extra):
                row = dict(id=MODEL, input_schema=mapping.schema, **extra)
                with self.assertRaises(Fault) as fault:
                    adapter.prepare(*args)
                self.assertEqual(fault.exception.code, "PRICE_UNAVAILABLE")
        row = dict(id=MODEL, input_schema=mapping.schema, pricing=dict(pricing, expires_at=clock + 60))
        _, _, _, amount, _, _, _, expiry = adapter.prepare(*args)
        self.assertEqual((amount, expiry), ("0.10", clock + 60))

    @contextmanager
    def profile_paths(self, *, redirected=True, wrong_target=False, cache_exists=True):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            project, local, source = root / "project", root / "local", root / "contract.json"
            project.mkdir()
            local.mkdir()
            source.write_bytes(canonical(contract()))
            logical = local / "XField-MCP"
            physical = local / live.CatalogConnection._amp_cache / logical.name
            if cache_exists:
                physical.parent.mkdir(parents=True)
            target = root / logical.name if wrong_target else physical
            mkdir, create = Path.mkdir, live.win32file.CreateFile

            def make_directory(path, *args, **kwargs):
                return mkdir(target if redirected and path == logical else path, *args, **kwargs)

            def open_file(name, *args):
                path = Path(name)
                # lstat cannot see the directory; Windows can still open its logical name.
                if redirected and path == logical and target.is_dir():
                    name = str(target)
                if redirected and path == logical.with_suffix(".initialized") and not path.exists():
                    name = str(physical.with_suffix(".initialized"))
                return create(name, *args)

            with (patch.object(live.shell, "SHGetFolderPath", return_value=str(local)),
                  patch.object(Path, "mkdir", make_directory), patch.object(live.win32file, "CreateFile", open_file),
                  patch.object(live.ctypes.windll.kernel32, "GetCurrentPackageFamilyName", return_value=15700)):
                yield project, source, logical, physical

    def test_amp_profile_without_package_identity_reopens_the_physical_journal(self):
        with self.profile_paths() as (project, source, logical, physical):
            live.provision(live.state_path(), project, source)
            self.assertFalse(logical.exists())
            self.assertFalse(logical.with_suffix(".initialized").exists())
            self.assertTrue(physical.with_suffix(".initialized").is_file())
            lstat = Path.lstat

            def observe_alias(path):
                if visible_alias and path in (logical, logical.with_suffix(".initialized")):
                    path = physical.with_name(path.name)
                return lstat(path)

            for visible_alias in (False, True):
                with self.subTest(visible_alias=visible_alias), patch.object(Path, "lstat", observe_alias):
                    app = live.open_live(project)
                    try:
                        self.assertEqual(app.adapter.connection.state, physical)
                        self.assertEqual(app.journal.path, physical / "journal.sqlite3")
                        self.assertEqual(app.journal.policy().daily, 0)
                        self.assertEqual(app.adapter.connection.contract().account, "fixture-account")
                    finally:
                        app.close()

    def test_default_reopen_refuses_two_observable_profiles_in_either_namespace(self):
        with self.profile_paths(redirected=False) as (project, source, logical, physical):
            for state, daily in ((logical, 21), (physical, 73)):
                live.provision(state, project, source)
                app = live.open_live(project, state=state)
                try:
                    app.journal.save_policy(replace(app.journal.policy(), daily=daily))
                finally:
                    app.close()
            create = live.win32file.CreateFile

            for redirected in (False, True):
                def open_file(name, *args):
                    if redirected and Path(name) in (logical, logical.with_suffix(".initialized")):
                        name = str(physical.with_name(Path(name).name))
                    return create(name, *args)

                with self.subTest(redirected=redirected), patch.object(live.win32file, "CreateFile", open_file):
                    with self.assertRaisesRegex(Fault, "PROFILE_CONFLICT"):
                        live.open_live(project).close()

    def test_default_reopen_refuses_an_orphaned_alternate_marker(self):
        for redirected in (False, True):
            with self.subTest(redirected=redirected), self.profile_paths(redirected=redirected) as paths:
                project, source, logical, physical = paths
                live.provision(logical, project, source)
                alternate = (logical if redirected else physical).with_suffix(".initialized")
                alternate.write_bytes(b"keep alternate marker")
                with self.assertRaisesRegex(Fault, "PROFILE_CONFLICT"):
                    live.open_live(project).close()
                self.assertEqual(alternate.read_bytes(), b"keep alternate marker")

    def test_setup_does_not_replace_existing_binding_or_contract_after_mkdir(self):
        for leaf in ("binding.json", "contract.json"):
            with self.subTest(leaf=leaf), self.profile_paths(redirected=False) as paths:
                project, source, logical, _ = paths
                mkdir = Path.mkdir

                def replace_directory(path, *args, **kwargs):
                    result = mkdir(path, *args, **kwargs)
                    if path == logical:
                        path.rmdir()
                        mkdir(path)
                        (path / leaf).write_bytes(b"existing file")
                    return result

                with patch.object(Path, "mkdir", replace_directory), self.assertRaises(FileExistsError):
                    live.provision(logical, project, source)
                self.assertEqual((logical / leaf).read_bytes(), b"existing file")
                self.assertFalse((logical / "journal.sqlite3").exists())

    def test_amp_reopen_requires_the_marker_adjacent_to_the_pinned_profile(self):
        with self.profile_paths() as (project, source, logical, physical):
            # Stage a valid journal at the physical name without needing default-path provisioning.
            live.provision(physical, project, source)
            marker = physical.with_suffix(".initialized")
            marker.rename(logical.with_suffix(".initialized"))
            with self.assertRaisesRegex(Fault, "UNSAFE_ROOT"):
                live.open_live(project)
            self.assertFalse(marker.exists())
            self.assertTrue((physical / "journal.sqlite3").is_file())
            self.assertTrue(logical.with_suffix(".initialized").is_file())

    def test_default_profile_refuses_existing_state_or_marker_in_either_location(self):
        for side in ("logical", "physical"):
            for kind in ("directory", "marker"):
                with self.subTest(side=side, kind=kind), self.profile_paths(redirected=False) as paths:
                    project, source, logical, physical = paths
                    taken = logical if side == "logical" else physical
                    if kind == "directory":
                        taken.mkdir()
                        (taken / "untouched").write_bytes(b"existing state")
                    else:
                        taken = taken.with_suffix(".initialized")
                        taken.write_bytes(b"existing marker")
                    with self.assertRaisesRegex(Fault, "PROFILE_EXISTS"):
                        live.provision(live.state_path(), project, source)
                    self.assertEqual([path for path in (logical, logical.with_suffix(".initialized"),
                                                       physical, physical.with_suffix(".initialized")) if path.exists()], [taken])
                    kept = taken / "untouched" if kind == "directory" else taken
                    self.assertEqual(kept.read_bytes(), b"existing state" if kind == "directory" else b"existing marker")
                    self.assertEqual(list(project.iterdir()), [])

    def test_default_profile_does_not_use_an_unexpected_redirect_target(self):
        with self.profile_paths(wrong_target=True) as (project, source, logical, physical):
            with self.assertRaises(OSError):
                live.provision(live.state_path(), project, source)
            self.assertEqual(list((project.parent / logical.name).iterdir()), [])
            self.assertFalse(logical.with_suffix(".initialized").exists())
            self.assertFalse(physical.with_suffix(".initialized").exists())
            with self.assertRaisesRegex(Fault, "UNSAFE_ROOT"):
                live.open_live(project)

    def test_provision_does_not_probe_below_a_reparse_point_in_the_cache_path(self):
        with self.profile_paths(redirected=False) as (project, source, logical, physical):
            cache_root = logical.parent / live.CatalogConnection._amp_cache.parts[0]
            create = live.win32file.CreateFile
            info = live.win32file.GetFileInformationByHandle

            def checked_open(name, *args):
                self.assertNotIn(cache_root, Path(name).parents, "must not traverse an unpinned cache root")
                return create(name, *args)

            def reparse_info(handle):
                row = info(handle)
                if Path(live.win32file.GetFinalPathNameByHandle(handle, 0)[4:]) == cache_root:
                    return (row[0] | live.REPARSE, *row[1:])
                return row

            with (patch.object(live.win32file, "CreateFile", checked_open),
                  patch.object(live.win32file, "GetFileInformationByHandle", reparse_info),
                  self.assertRaises(OSError)):
                live.provision(live.state_path(), project, source)
            self.assertFalse(logical.exists())
            self.assertFalse(physical.exists())

    def test_native_default_profile_ignores_unused_or_missing_amp_cache(self):
        for cache_exists in (True, False):
            with self.subTest(cache_exists=cache_exists), self.profile_paths(redirected=False, cache_exists=cache_exists) as paths:
                project, source, logical, physical = paths
                live.provision(live.state_path(), project, source)
                app = live.open_live(project)
                try:
                    self.assertEqual(app.adapter.connection.state, logical)
                    self.assertTrue(logical.with_suffix(".initialized").is_file())
                    self.assertEqual(physical.parent.exists(), cache_exists)
                    if cache_exists:
                        self.assertEqual(list(physical.parent.iterdir()), [])
                finally:
                    app.close()

    def test_media_directory_collision_is_recoverable_before_provisioning(self):
        for name in ("inputs", "outputs"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                project, state = root / "project", root / "state"
                project.mkdir()
                verified = root / "test-contract.json"
                verified.write_bytes(canonical(contract()))
                collision = project / name
                collision.write_text("keep me", encoding="utf-8")
                with self.assertRaises(OSError):
                    live.provision(state, project, verified)
                self.assertFalse(state.exists())
                self.assertFalse(state.with_suffix(".initialized").exists())
                self.assertEqual(collision.read_text(encoding="utf-8"), "keep me")
                collision.rename(project / "saved")
                live.provision(state, project, verified)
                self.assertTrue((state / "journal.sqlite3").is_file())
                state.rename(root / "saved-state")
                with self.assertRaises(Fault) as conflict:
                    live.provision(state, project, verified)
                self.assertEqual(conflict.exception.code, "PROFILE_EXISTS")
                self.assertFalse(state.exists())

    def test_first_launch_missing_key_wrong_root_and_missing_journal_fail_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            project, other, state = (root / name for name in ("project", "wrong", "state"))
            project.mkdir()
            other.mkdir()
            verified = root / "test-contract.json"
            verified.write_bytes(canonical(contract()))
            live.provision(state, project, verified)
            app = live.open_live(project, state=state)
            try:
                self.assertFalse(app.journal.policy().enabled)
                self.assertEqual((app.journal.policy().slots, app.journal.policy().daily), (0, 0))
                missing = app.call("list_models", {"kind": "image"})
                self.assertEqual((missing["state"], missing["mode"], missing["account_access_verified"]),
                                 ("KEY_REQUIRED", "live", False))
                self.assertEqual(app.call("list_jobs", {})["jobs"], [])

                connection = app.adapter.connection
                token = "only-a-dpapi-fixture"
                revision = app.journal.policy().revision
                app.journal.update_connection(revision, lambda: connection.save_key(token))
                self.assertNotIn(token.encode(), (state / "key.dpapi").read_bytes())
                self.assertEqual(connection.credential(), token)
                self.assertEqual(app.journal.policy().revision, revision + 2)
                self.assertFalse(app.journal.policy().enabled)
            finally:
                app.close()
            with self.assertRaises(Fault) as wrong:
                live.open_live(other, state=state)
            self.assertEqual(wrong.exception.code, "UNSAFE_ROOT")
            (state / "journal.sqlite3").rename(state / "saved.sqlite3")
            with self.assertRaises(Fault) as unavailable:
                live.open_live(project, state=state)
            self.assertEqual(unavailable.exception.code, "JOURNAL_UNAVAILABLE")
            self.assertFalse((state / "journal.sqlite3").exists())

    def test_unverified_schema_blocks_local_import(self):
        original = contract()
        original["maps"][MODEL]["schema"]["properties"]["prompt"] = {"$ref": "https://invalid.test/prompt"}
        with self.assertRaises(Fault) as rejected:
            live.read_contract(canonical(original))
        self.assertEqual(rejected.exception.code, "UNVERIFIED_PROFILE")

    def test_working_key_replacement_and_deletion_preserve_binding_on_reopen(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            project, state = root / "project", root / "state"
            project.mkdir()
            live.provision_bytes(state, project, canonical(contract()))
            app = live.open_live(project, state=state)
            binding, journal = (state / "binding.json").read_bytes(), app.journal.identity
            try:
                connection = app.adapter.connection
                connection.save_key("fixture-old")  # Legacy profile format still opens.
                _, saved = connection.owner_status(app.journal)
                result, replaced = connection.update_key(app.journal, saved["revision"], "fixture-new")
                self.assertEqual((result, replaced["state"], connection.credential()), ("saved", "saved", "fixture-new"))
                self.assertNotEqual(saved["revision"], replaced["revision"])
                result, deleted = connection.update_key(app.journal, replaced["revision"], None)
                self.assertEqual((result, deleted["state"]), ("deleted", "empty"))
            finally:
                app.close()
            app = live.open_live(project, state=state)
            try:
                connection = app.adapter.connection
                self.assertEqual(connection.owner_status(app.journal)[1], deleted)
                with self.assertRaises(Fault) as missing:
                    connection.credential()
                self.assertEqual(missing.exception.code, "KEY_REQUIRED")
                self.assertEqual((state / "binding.json").read_bytes(), binding)
                self.assertEqual(app.journal.identity, journal)
            finally:
                app.close()

    def test_first_post_write_and_owner_key_change_cannot_overlap(self):
        with tempfile.TemporaryDirectory() as folder, ThreadPoolExecutor(1) as pool:
            root = Path(folder)
            project, state = root / "project", root / "state"
            project.mkdir()
            live.provision_bytes(state, project, canonical(contract()))
            app = live.open_live(project, state=state)
            try:
                connection = app.adapter.connection
                connection.save_key("fixture-original")
                revision = connection.owner_status(app.journal)[1]["revision"]

                @contextmanager
                def first_write(*_, post_guard, **__):
                    with post_guard():
                        future = pool.submit(connection.update_key, app.journal, revision, "fixture-replacement")
                        self.assertEqual(future.result(timeout=3)[0], "busy")
                        self.assertEqual(connection.credential(), "fixture-original")
                    yield None

                transport = app.adapter.transport
                with patch.object(transport, "_exchange", first_write):
                    transport.request(Request("POST", ORIGIN, f"/queue/{MODEL}", b"{}"), timeout=1, post_guard=nullcontext)
                self.assertEqual(connection.update_key(app.journal, revision, "fixture-replacement")[0], "saved")
            finally:
                app.close()

    def test_local_maps_cannot_define_catalog_exclusions(self):
        model = "krea2-gonzalomo-v4-snapshot"
        for field in ("character", "characters", "loras", "webhook_url"):
            with self.subTest(field=field):
                profile = contract()
                profile["allowed_models"] = [model]
                spec = profile["maps"][model] = profile["maps"].pop(MODEL)
                spec["schema"]["properties"][field] = dict(type="null", default=None)
                with self.assertRaises(Fault) as rejected:
                    live.read_contract(canonical(profile))
                self.assertEqual(rejected.exception.code, "UNVERIFIED_PROFILE")

    def test_import_rejects_unbounded_shapes_and_nested_defaults(self):
        integer = {"type": "integer"}
        closed = dict(type="object", additionalProperties=False, properties={"steps": integer})
        open_object = dict(type="object", properties=closed["properties"])
        nested_default = dict(closed, properties={"steps": dict(integer, default=12.0)})
        schemas = {
            "open object": open_object,
            "open item": dict(type="array", items=open_object),
            "unspecified items": dict(type="array", maxItems=1),
            "untyped property bag": {"properties": closed["properties"], "additionalProperties": False},
            "untyped constraint": {"minLength": 1},
            "untyped object literal": {"const": {"webhook_url": None}},
            "untyped array literal": {"enum": [[{"num_images": 2}]]},
            "untyped alternative": {"anyOf": [closed, {}]},
            "open alternative": {"oneOf": [open_object, integer]},
            "unbounded conjunction": {"allOf": [{"minLength": 1}, {"maxLength": 8}]},
            "nested image address": dict(closed, properties={"image_url": {"type": "string"}}),
            "nested webhook": dict(closed, properties={"webhook_url": {"type": "null"}}),
            "nested character": dict(closed, properties={"character": {"type": "string"}}),
            "nested LoRA": dict(type="array", items=dict(closed, properties={"loras": integer})),
            "nested default": nested_default,
            "default in item object": dict(type="array", items=nested_default),
            "default in alternative": {"oneOf": [dict(integer, default=12.0), {"const": "auto"}]},
        }
        for label, shape in schemas.items():
            with self.subTest(shape=label):
                profile = contract()
                profile["maps"][MODEL]["schema"]["properties"]["options"] = shape
                with self.assertRaises(Fault) as rejected:
                    live.read_contract(canonical(profile))
                self.assertEqual(rejected.exception.code, "UNVERIFIED_PROFILE")
