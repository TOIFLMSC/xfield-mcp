import tempfile
import time
import unittest
from contextlib import contextmanager
from dataclasses import replace
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from xfield_mcp import live
from xfield_mcp.adapter import Adapter, ORIGIN, Reply, Request
from xfield_mcp.common import Fault, canonical
from xfield_mcp.transport import API, HTTPTransport

MODEL = "test-verified-image"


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
                          "test-mismatch": "mismatch", "test-unknown": "unmapped", "test-webhook": "invalid",
                          "test-ref": "invalid", "test-no-schema": "invalid"})
        properties = found["test-unknown"]["schema"]["properties"]
        self.assertEqual(properties["steps"], dict(type="integer", minimum=2, maximum=25))
        self.assertEqual(properties["style"], dict(type="string", enum_count=2, enum_types=["string"]))
        self.assertEqual(properties["choice"], dict(enum_count=5, enum_types=["boolean", "integer", "null", "number", "string"]))
        self.assertEqual(found["test-webhook"]["schema"]["properties"]["webhook_url"], dict(type="string"))
        self.assertTrue(all(set(model) == {"id", "state", "schema", "price_present"} for model in found.values()))
        self.assertFalse(found[MODEL]["price_present"])  # A local tariff is not catalog data.
        self.assertTrue(found["test-unknown"]["price_present"])
        for value in ("do not publish this", "sensitive fixture value", "https://", "untrusted regex", "arbitrary data",
                      "another private choice", "1948", "76.238"):
            self.assertNotIn(value, str(image))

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

        for response, expected in ((Reply(401, "private response"), "denied"), (Reply(403, {}), "denied"),
                                   (Reply(503, {}), "error"), (Reply(200, {"data": {}}), "error"),
                                   (Reply(200, {"data": [{"id": MODEL}, {"id": MODEL}]}), "error"),
                                   (Reply(200, {"data": [{"id": "https://private.invalid"}]}), "error"),
                                   (TimeoutError("private error"), "error")):
            with self.subTest(expected=expected, response=type(response).__name__):
                class Transport:
                    def request(self, request, **kwargs):
                        if request.path.endswith("video"):
                            return Reply(200, {"data": []})
                        if isinstance(response, Exception):
                            raise response
                        return response

                adapter = Adapter(Transport(), {}, (), (), lambda: 1)
                cached = {"image": (1, {MODEL: {}})}
                adapter.cache.update(cached)
                self.assertEqual(diagnostics.inspect_catalog(adapter), [dict(kind="image", state=expected, models=[]),
                                 dict(kind="video", state="empty", models=[])])
                self.assertEqual(adapter.cache, cached)

    def test_diagnostic_real_transport_does_not_follow_redirect(self):
        from xfield_mcp import diagnostics

        class Redirect:
            status = 302

            def __init__(self):
                self.headers = Message()
                self.headers["Location"] = "https://private.invalid/redirect"
                self.headers["Content-Length"] = "0"

            def getheader(self, name):
                return self.headers.get(name)

            def read(self, limit):
                return b""

        calls = []

        @contextmanager
        def exchange(host, method, target, **kwargs):
            calls.append((host, method, target, kwargs["body"]))
            yield Redirect()

        transport = HTTPTransport(lambda: self.fail("no credential needed by the exchange double"))
        adapter = Adapter(transport, {}, (), (), lambda: 1)
        with patch.object(transport, "_exchange", exchange):
            self.assertEqual(diagnostics.inspect_catalog(adapter),
                             [dict(kind=kind, state="error", models=[]) for kind in ("image", "video")])
        self.assertEqual(calls, [(API.hostname, "GET", API.path + f"/models?kind={kind}", None)
                                 for kind in ("image", "video")])


class LiveProfile(unittest.TestCase):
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
