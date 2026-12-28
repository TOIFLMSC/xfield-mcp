import tempfile
import time
import unittest
from pathlib import Path

from xfield_mcp import live
from xfield_mcp.common import Fault, canonical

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
