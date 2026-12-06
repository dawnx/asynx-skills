"""Protect paid submissions and credential boundaries of the public JSON entrypoint."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "skills/asynx/runtime"))
from asxlib import cli
from asxlib.contracts import CONTRACT_DIRECTORY, import_contract
from asxlib.errors import AsxError
from asxlib.requests import read_request, submit_request


class AcceptedLostReplyClient:
    base_url = "https://example.test/api"
    cache_scope = "test-account"
    submission_scope = "a" * 64

    def __init__(self):
        self.submissions = []

    def submit(self, body, key):
        self.submissions.append((body, key))
        raise AsxError("reply lost", code="network_error")

    def find_submission(self, key):
        if self.submissions and key == self.submissions[0][1]:
            return self.task("task_accepted")
        return None, "req_lookup"

    def task(self, task_id, *, wait=0):
        body, key = self.submissions[0]
        return {
            "id": task_id, "task_type": body["task_type"], "status": "queued",
            "model": body.get("model") or "service-default", "idempotency_key": key,
            "billing": {"charge_status": "unbilled", "currency": "CREDITS", "estimated_amount": "0.01", "actual_amount": None},
        }, "req_get"

    def quote(self, body):
        self.quoted = body
        return {"charge_amount": "0.125", "currency": "CREDITS"}, "req_quote"


class PublicRequestTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "request.json"
        self.body = {
            "task_type": "image.generate",
            "input": {"prompt": "明确参数", "quality": "custom-value", "extra": {"new_option": False}},
        }
        self.path.write_text(json.dumps(self.body), encoding="utf-8")
        environment = {name: value for name, value in os.environ.items() if not name.startswith("ASYNX_")}
        environment.update({
            "ASYNX_STATE_PATH": str(self.root / "state.db"),
            "ASYNX_CONFIG_PATH": str(self.root / "config.json"),
            "ASYNX_CACHE_PATH": str(self.root / "cache.json"),
        })
        self.environment = patch.dict(os.environ, environment, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.client = AcceptedLostReplyClient()

    def args(self, *extra):
        return cli.parser().parse_args([
            "task", "submit", "--request-file", str(self.path),
            "--output-dir", str(self.root / "output"), "--detach", *extra,
        ])

    def test_lost_reply_is_recovered_without_a_second_paid_submission(self):
        with self.assertRaises(AsxError) as lost:
            submit_request(self.client, self.args())
        key = lost.exception.details["idempotency_key"]
        with self.assertRaises(AsxError) as blocked:
            submit_request(self.client, self.args())
        self.assertEqual(blocked.exception.code, "unconfirmed_submission_exists")
        recovered, _ = submit_request(self.client, self.args("--idempotency-key", key))
        self.assertEqual(recovered["task_id"], "task_accepted")
        self.assertEqual(len(self.client.submissions), 1)
        # The generic path must neither insert model defaults nor strip new input options.
        self.assertEqual(self.client.submissions[0][0], self.body)
        self.body["input"]["prompt"] = "different paid request"
        self.path.write_text(json.dumps(self.body))
        with self.assertRaises(AsxError) as conflict:
            submit_request(self.client, self.args("--idempotency-key", key))
        self.assertEqual(conflict.exception.code, "idempotency_conflict")
        self.assertEqual(len(self.client.submissions), 1)

    def test_quote_has_no_task_intent_and_preserves_omitted_fields(self):
        result, code = submit_request(self.client, self.args("--quote"))
        self.assertEqual(code, 0)
        self.assertEqual(result["quote"]["total_amount"], "0.125")
        self.assertEqual(result["quote"]["currency"], "CREDITS")
        self.assertFalse(result["submitted"])
        self.assertEqual(self.client.quoted, self.body)
        self.assertEqual(self.client.submissions, [])
        self.assertFalse((self.root / "state.db").exists())

    def test_request_file_cannot_change_identity_transport_or_read_internal_blobs(self):
        for extra in (
            {"base_url": "https://other.example"}, {"user_id": "other-user"},
            {"asynx_group_id": "other-group"}, {"callback": {"url": "https://other.example", "secret": "secret"}},
            {"input": {"prompt": "x", "extra": {"api_key": "secret"}}},
            {"input": {"images": ["asx-upload:" + "a" * 64]}},
        ):
            with self.subTest(extra=extra):
                self.path.write_text(json.dumps({**self.body, **extra}))
                with self.assertRaises(AsxError) as failure:
                    submit_request(self.client, self.args())
                self.assertEqual(failure.exception.code, "invalid_task_request")
        self.assertEqual(self.client.submissions, [])
        self.assertFalse((self.root / "state.db").exists())

    def test_ambiguous_or_nonfinite_json_never_becomes_a_paid_request(self):
        for raw in (
            '{"task_type":"image.generate","task_type":"video.generate","input":{}}',
            '{"task_type":"image.generate","input":{"count":NaN}}',
            '{"task_type":"image.generate","input":{"count":1e999}}',
        ):
            self.path.write_text(raw)
            with self.assertRaises(AsxError):
                read_request(str(self.path))

    def test_single_value_asset_delivery_is_accepted(self):
        # Audio and 3D render their only delivery mode as ``const``; reading only
        # ``enum`` once rejected every request file that named it.
        for task_type, task_input in (
            ("audio.speech", {"text": "原文", "voice_id": "voice_1"}),
            ("model.convert", {"model_task_id": "task_1", "format": "fbx"}),
        ):
            with self.subTest(task_type=task_type):
                self.path.write_text(json.dumps({"task_type": task_type, "asset_delivery": "asynx", "input": task_input}))
                self.assertEqual(read_request(str(self.path))["asset_delivery"], "asynx")

    def test_contract_digest_failure_keeps_the_existing_snapshot(self):
        # A partial/corrupt release must never replace a usable contract.
        source = self.root / "release"
        target = self.root / "installed"
        shutil.copytree(CONTRACT_DIRECTORY, source)
        shutil.copytree(CONTRACT_DIRECTORY, target)
        before = {p.name: p.read_bytes() for p in target.iterdir()}
        (source / "openapi.json").write_text('{}')
        with self.assertRaises(ValueError):
            import_contract(source, target)
        self.assertEqual({p.name: p.read_bytes() for p in target.iterdir()}, before)
