from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "skills/asynx/runtime"))

from asxlib import batches, cli, state, tasks
from asxlib.errors import AsxError
from test_audit_regressions import FakeClient

SAMPLE_MODEL = "gpt-image-2.5-sunburst"  # any catalog name; the Skill has no default of its own


def rejection(code, status, next_step, *, task_created=False):
    """A refusal of POST /v1/tasks carrying the service's own verdict."""
    return AsxError(
        "rejected", code=code, http_status=status, task_created=task_created, next_step=next_step,
    )


class ResultClient(FakeClient):
    def __init__(self):
        super().__init__()
        self.queried = []
        self.asset_attempts = []
        self.asset_count = 1
        self.failing_index = None

    def task(self, task_id, *, wait=0):
        self.queried.append(task_id)
        result, request_id = super().task(task_id)
        result["result"]["assets"] = [
            {"index": index} for index in range(self.asset_count)
        ]
        return result, request_id

    def asset(self, task_id, index, url, *, metrics):
        self.asset_attempts.append((task_id, index))
        if index == self.failing_index:
            raise AsxError("download interrupted", code="network_error")
        return super().asset(task_id, index, url, metrics=metrics)


class TaskContractTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = {
            key: value for key, value in os.environ.items()
            if not key.startswith("ASYNX_")
        }
        environment.update({
            "ASYNX_CONFIG_PATH": str(self.root / "config.json"),
            "ASYNX_STATE_PATH": str(self.root / "state.db"),
            "ASYNX_CACHE_PATH": str(self.root / "cache.json"),
        })
        env = patch.dict(os.environ, environment, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.client = ResultClient()

    def test_advanced_options_survive_batch_append_without_client_defaults(self):
        created = batches.create_batch(
            self.client, operation="generate", prompt="first", model_selector=None,
            image_size=None, aspect_ratio=None, quality=None, count=1, output_format="svg",
            references=[], mask=None, total=1, name=None, output_dir=str(self.root),
            options={"size": "1536x1024", "svg": {"model": "test-svg", "reasoning": {"effort": "medium"}}},
        )
        batches.add_to_batch(
            self.client, created["id"], total=1, prompt="second", references=None,
            mask=None, count=None, image_size=None, aspect_ratio=None, quality=None,
            output_format=None, options={"background": "transparent"},
        )
        with state.connect_db() as connection:
            first = json.loads(connection.execute("SELECT template_json FROM batches WHERE id = ?", (created["id"],)).fetchone()[0])["input"]
            second = json.loads(connection.execute("SELECT body_json FROM batch_items WHERE batch_id = ? AND sequence = 2", (created["id"],)).fetchone()[0])["input"]
        # Quality was never named: the service decides it, the Skill adds nothing.
        self.assertNotIn("quality", second)
        self.assertEqual(second["size"], first["size"])
        self.assertEqual(second["svg"], first["svg"])
        self.assertEqual(second["background"], "transparent")
        self.assertNotIn("image_size", second)
        self.assertNotIn("aspect_ratio", second)
        # A ratio override replaces an inherited exact size without inventing a tier.
        batches.add_to_batch(
            self.client, created["id"], total=1, prompt="third", references=None,
            mask=None, count=None, image_size=None, aspect_ratio="16:9", quality=None,
            output_format=None, options={"svg": {"reasoning": {"effort": "high"}}},
        )
        with state.connect_db() as connection:
            third = json.loads(connection.execute(
                "SELECT body_json FROM batch_items WHERE batch_id = ? AND sequence = 3",
                (created["id"],),
            ).fetchone()[0])["input"]
        self.assertNotIn("size", third)
        self.assertNotIn("image_size", third)
        self.assertEqual(third["aspect_ratio"], "16:9")
        self.assertEqual(third["svg"], {"model": "test-svg", "reasoning": {"effort": "high"}})
        self.assertEqual(first["svg"], {"model": "test-svg", "reasoning": {"effort": "medium"}})
        # A plain continuation keeps the author the batch was created with.
        batches.add_to_batch(
            self.client, created["id"], total=1, prompt="continued", references=None,
            mask=None, count=None, image_size=None, aspect_ratio=None, quality=None,
            output_format=None,
        )
        with state.connect_db() as connection:
            fourth = json.loads(connection.execute(
                "SELECT body_json FROM batch_items WHERE batch_id = ? AND sequence = 4",
                (created["id"],),
            ).fetchone()[0])["input"]
        self.assertEqual(fourth["svg"], first["svg"])

    def test_parameter_file_cannot_replace_transport_or_task_identity(self):
        from asxlib.image_options import options_from_args
        path = self.root / "params.json"
        path.write_text('{"base_url":"https://other.example"}')
        args = cli.parser().parse_args(["generate", "--prompt", "cat", "--params-file", str(path)])
        with self.assertRaises(AsxError):
            options_from_args(args)
        path.write_text('{"background":"opaque","output_compression":0}')
        args = cli.parser().parse_args(["generate", "--prompt", "cat", "--params-file", str(path), "--background", "transparent"])
        self.assertEqual(options_from_args(args), {"background": "transparent", "output_compression": 0})
        path.write_text(json.dumps({"background": "transparent", "svg": {
            "model": "json-model", "reasoning": {"effort": "medium"},
        }}))
        args = cli.parser().parse_args([
            "generate", "--prompt", "cat", "--params-file", str(path), "--svg-model", "cli-model",
        ])
        self.assertEqual(options_from_args(args), {"background": "transparent", "svg": {
            "model": "cli-model", "reasoning": {"effort": "medium"},
        }})
        args = cli.parser().parse_args([
            "generate", "--prompt", "cat", "--params-file", str(path), "--svg-reasoning-effort", "high",
        ])
        self.assertEqual(options_from_args(args)["svg"], {"model": "json-model", "reasoning": {"effort": "high"}})
        # An effort-only SVG command names no author: the service supplies its default.
        result, code = self.execute([
            "generate", "--prompt", "icon", "--output-format", "svg",
            "--svg-reasoning-effort", "high", "--detach", "--output-dir", str(self.root),
        ])
        self.assertEqual(code, 0)
        self.assertTrue(result["ok"])
        self.assertEqual(self.client.submitted[-1][0]["input"]["svg"], {"reasoning": {"effort": "high"}})
        for invalid in (
            {"model": ""},
            {"model": None},
            {"model": "model", "reasoning": "high"},
            {"model": "model", "reasoning": {"effort": 1}},
            {"model": "model", "reasoning": {"effort": "high", "secret": "value"}},
            {"model": "model", "endpoint": "https://other.example"},
        ):
            path.write_text(json.dumps({"svg": invalid}))
            args = cli.parser().parse_args(["generate", "--prompt", "cat", "--params-file", str(path)])
            with self.subTest(svg=invalid), self.assertRaises(AsxError):
                options_from_args(args)

    def test_batch_format_change_drops_inherited_options_but_preserves_explicit_values(self):
        # Avoid sending stale format settings while retaining this request's intent.
        for source_format, options in (
            ("gif", {"frame_count": 9, "frame_duration_ms": 200}),
            ("svg", {"svg": {"model": "test-svg"}}),
            ("webp", {"output_compression": 75}),
        ):
            with self.subTest(source_format=source_format):
                created = batches.create_batch(
                    self.client, operation="generate", prompt="first",
                    model_selector="gpt-image-2.6-sunburst", image_size=None,
                    aspect_ratio=None, quality=None, count=1, output_format=source_format,
                    references=[], mask=None, total=1, name=None, output_dir=str(self.root),
                    options=options,
                )
                for explicit in ({}, options):
                    arguments = dict(
                        total=1, prompt="next", references=None, mask=None, count=None,
                        image_size=None, aspect_ratio=None, quality=None,
                        output_format="png", options=explicit,
                    )
                    if explicit and source_format == "gif":
                        # The service rejects frames on static output; fail before saving the item.
                        with self.assertRaises(AsxError):
                            batches.add_to_batch(self.client, created["id"], **arguments)
                        continue
                    batches.add_to_batch(self.client, created["id"], **arguments)
                with state.connect_db() as connection:
                    bodies = [json.loads(row[0])["input"] for row in connection.execute(
                        "SELECT body_json FROM batch_items WHERE batch_id = ? AND sequence > 1 ORDER BY sequence",
                        (created["id"],),
                    )]
                    template = json.loads(connection.execute(
                        "SELECT template_json FROM batches WHERE id = ?", (created["id"],),
                    ).fetchone()[0])["input"]
                self.assertEqual(bodies[0]["output_format"], "png")
                self.assertEqual(len(bodies), 1 if source_format == "gif" else 2)
                for key, value in options.items():
                    self.assertNotIn(key, bodies[0])
                    if source_format != "gif":
                        self.assertEqual(bodies[1][key], value)
                    self.assertEqual(template[key], value)
        self.assertEqual(self.client.submitted, [])

    def test_gif_omitted_dimensions_are_auto_before_edit_ratio_inference(self):
        # Avoid paid 1K-frame requests and accidental inheritance of a reference's aspect ratio.
        from PIL import Image
        original = self.root / "landscape.png"
        Image.new("RGB", (32, 16), "red").save(original)
        base = ["--prompt", "run", "--output-format", "gif", "--detach", "--output-dir", str(self.root)]
        for command in (["generate"], ["edit", "--image", str(original)]):
            result, code = self.execute([*command, *base])
            self.assertEqual(code, 0)
            self.assertTrue(result["ok"])
            request = self.client.submitted[-1][0]["input"]
            self.assertEqual(request["size"], "auto")
            for key in ("image_size", "aspect_ratio", "complexity", "quality"):
                self.assertNotIn(key, request)
        for arguments, expected in (
            (["--size", "512x512"], {"size": "512x512"}),
            (["--image-size", "2K", "--aspect-ratio", "16:9"], {"image_size": "2K", "aspect_ratio": "16:9"}),
            (["--aspect-ratio", "3:2"], {"aspect_ratio": "3:2"}),
        ):
            self.execute(["generate", *base, *arguments])
            request = self.client.submitted[-1][0]["input"]
            for key, value in expected.items():
                self.assertEqual(request[key], value)
            if "size" not in expected:
                self.assertNotIn("size", request)

    def test_gif_client_resource_bounds_are_rejected_before_paid_submit(self):
        # Reject invalid resource values locally, without creating any remote task.
        for arguments in (
            ["--frame-count", "4"],
            ["--output-format", "webp", "--frame-duration-ms", "100"],
            ["--output-format", "gif", "--frame-count", "65"],
            ["--output-format", "gif", "--frame-count", "1"],
            ["--output-format", "gif", "--frame-duration-ms", "19"],
            ["--output-format", "gif", "--frame-duration-ms", "2001"],
        ):
            with self.subTest(arguments=arguments), self.assertRaises(AsxError):
                self.execute(["generate", "--prompt", "run", "--detach", *arguments])
        self.assertEqual(self.client.submitted, [])
        for count, duration in ((2, 20), (64, 2000)):
            self.execute(["generate", "--prompt", "run", "--output-format", "gif", "--frame-count", str(count), "--frame-duration-ms", str(duration), "--detach", "--output-dir", str(self.root)])
            request = self.client.submitted[-1][0]["input"]
            self.assertEqual((request["frame_count"], request["frame_duration_ms"]), (count, duration))

    def test_gif_keeps_protocol_validation_at_service_boundary(self):
        # Catalog aliases do not identify the selected protocol; service owns vendor validation.
        self.execute([
            "generate", "--model", "other-image-1", "--prompt", "run", "--output-format", "gif",
            "--frame-count", "64", "--output-compression", "50", "--detach", "--output-dir", str(self.root),
        ])
        request = self.client.submitted[-1][0]["input"]
        self.assertEqual(request["size"], "auto")
        self.assertEqual(request["frame_count"], 64)
        self.assertEqual(request["output_compression"], 50)
        self.execute(["generate", "--model", "gpt-image-2.6-sunburst", "--prompt", "run", "--output-format", "gif", "--frame-count", "17", "--detach", "--output-dir", str(self.root)])
        self.assertEqual(self.client.submitted[-1][0]["input"]["frame_count"], 17)
        with self.assertRaises(AsxError):
            self.execute(["generate", "--model", "other-image-1", "--prompt", "run", "--output-format", "gif", "--frame-count", "65", "--detach"])

    def test_gif_batch_keeps_saved_dimensions_and_validates_merged_format(self):
        # New defaults must not overwrite inherited/explicit dimensions or stored recovery requests.
        created = batches.create_batch(
            self.client, operation="generate", prompt="run", model_selector="gpt-image-2.6-sunburst",
            image_size=None, aspect_ratio=None, quality=None, count=1, output_format="gif",
            references=[], mask=None, total=1, name=None, output_dir=str(self.root),
            options={"frame_count": 16, "frame_duration_ms": 50},
        )
        append = dict(total=1, prompt=None, references=None, mask=None, count=None,
                      image_size=None, aspect_ratio=None, quality=None, output_format=None)
        batches.add_to_batch(self.client, created["id"], **append)
        batches.add_to_batch(self.client, created["id"], **{**append, "image_size": "2K", "aspect_ratio": "16:9"})
        with state.connect_db() as connection:
            template = json.loads(connection.execute("SELECT template_json FROM batches WHERE id = ?", (created["id"],)).fetchone()[0])
            body = json.loads(connection.execute("SELECT body_json FROM batch_items WHERE batch_id = ? AND sequence = 3", (created["id"],)).fetchone()[0])
        self.assertEqual(template["input"]["size"], "auto")
        self.assertNotIn("size", body["input"])
        self.assertEqual(body["input"]["image_size"], "2K")
        self.assertEqual(body["input"]["aspect_ratio"], "16:9")
        with self.assertRaises(AsxError):
            batches.add_to_batch(self.client, created["id"], **append, options={"frame_count": 65})
        self.assertEqual(batches.batch_status(created["id"])["batch"]["total"], 3)
        import io
        from PIL import Image
        animation = io.BytesIO()
        Image.new("RGB", (4, 4), "red").save(
            animation, format="GIF", save_all=True,
            append_images=[Image.new("RGB", (4, 4), "blue")], duration=50, loop=0,
        )
        with patch.object(self.client, "asset", return_value=(animation.getvalue(), "image/gif")):
            batches.poll_batch(self.client, created["id"], submissions_limit=3)
        self.assertEqual(self.client.submitted[0][0]["input"]["size"], "auto")
        self.assertEqual(self.client.submitted[1][0]["input"]["size"], "auto")
        before = self.client.submitted[0][0]
        submitted_count = len(self.client.submitted)
        with patch("asxlib.images.resolved_image_options", side_effect=AssertionError("must not rebuild")), patch.object(
            self.client, "asset", return_value=(animation.getvalue(), "image/gif"),
        ):
            tasks.wait_and_download(self.client, "task_1", str(self.root))
        self.assertEqual(self.client.submitted[0][0], before)
        self.assertEqual(len(self.client.submitted), submitted_count)

    def test_batch_replacing_original_requires_matching_overlay_before_adding_items(self):
        # Same-size replacement must not silently reuse another image's annotations.
        from PIL import Image
        original = self.root / "original.png"
        replacement = self.root / "replacement.png"
        layer = self.root / "layer.png"
        Image.new("RGB", (4, 4), "red").save(original)
        Image.new("RGB", (4, 4), "blue").save(replacement)
        overlay = Image.new("RGBA", (4, 4), (0, 0, 0, 0))
        overlay.putpixel((0, 0), (255, 0, 0, 255))
        overlay.save(layer)
        for kind in ("markup", "mask"):
            with self.subTest(kind=kind):
                created = batches.create_batch(
                    self.client, operation="edit", prompt="first", model_selector=None,
                    image_size=None, aspect_ratio=None, quality=None, count=1, output_format="png",
                    references=[str(original)], mask=str(layer) if kind == "mask" else None,
                    total=1, name=None, output_dir=str(self.root),
                    options={"markup": str(layer)} if kind == "markup" else None,
                )
                arguments = {"total": 1, "prompt": "next", "references": [str(replacement)],
                             "mask": None, "count": None, "image_size": None, "aspect_ratio": None,
                             "quality": None, "output_format": None}
                with self.assertRaises(AsxError) as raised:
                    batches.add_to_batch(self.client, created["id"], **arguments)
                self.assertEqual(raised.exception.code, f"batch_{kind}_required")
                self.assertEqual(batches.batch_status(created["id"])["batch"]["total"], 1)
                # Keeping the original still permits a prompt-only continuation.
                batches.add_to_batch(self.client, created["id"], **{**arguments, "references": None})
                explicit = {"mask": str(layer)} if kind == "mask" else {"options": {"markup": str(layer)}}
                batches.add_to_batch(self.client, created["id"], **{**arguments, **explicit})
                self.assertEqual(batches.batch_status(created["id"])["batch"]["total"], 3)
        self.assertEqual(self.client.submitted, [])

    def test_batch_on_the_service_default_cannot_switch_to_a_format_with_another_default(self):
        # The service's default model differs by output format; one batch must not mix two models.
        created = batches.create_batch(
            self.client, operation="generate", prompt="first", model_selector=None,
            image_size=None, aspect_ratio=None, quality=None, count=1, output_format="png",
            references=[], mask=None, total=1, name=None, output_dir=str(self.root),
        )
        for output_format in ("svg", "gif"):
            with self.subTest(output_format=output_format), self.assertRaises(AsxError) as raised:
                batches.add_to_batch(
                    self.client, created["id"], total=1, prompt=None, references=None,
                    mask=None, count=None, image_size=None, aspect_ratio=None, quality=None,
                    output_format=output_format,
                )
            self.assertEqual(raised.exception.code, "batch_model_format_conflict")
        snapshot = batches.batch_status(created["id"])["batch"]
        self.assertEqual(snapshot["model"], "default")
        self.assertEqual(snapshot["total"], 1)
        self.assertEqual(self.client.submitted, [])
        # Prompt-only append keeps omitted dimensions; explicit size removes inherited fields.
        for options in ({}, {"size": "1000x1000"}):
            batches.add_to_batch(
                self.client, created["id"], total=1, prompt="next", references=None,
                mask=None, count=None, image_size=None, aspect_ratio=None, quality=None,
                output_format=None, options=options,
            )
        with state.connect_db() as connection:
            inputs = [json.loads(row[0])["input"] for row in connection.execute(
                "SELECT body_json FROM batch_items WHERE batch_id = ? AND sequence > 1 ORDER BY sequence",
                (created["id"],),
            )]
        for item in inputs:
            self.assertNotIn("image_size", item)
            self.assertNotIn("aspect_ratio", item)
        self.assertNotIn("size", inputs[0])
        self.assertEqual(inputs[1]["size"], "1000x1000")

    def intent(self, name, *, remote_id=None, status="intent"):
        with state.connect_db() as connection:
            row = state.create_task_intent(
                connection,
                operation="generate",
                model=SAMPLE_MODEL,
                idempotency_key=f"asx-contract-{name}",
                request={
                    "task_type": "image.generate", "model": SAMPLE_MODEL,
                    "input": {"prompt": name, "aspect_ratio": "1:1"},
                },
                output_dir=str(self.root / name),
                base_url=self.client.base_url,
                credential_scope=self.client.submission_scope,
                local_id=f"local_{name}",
                status=status,
            )
            if remote_id:
                row = state.bind_remote_task(
                    connection, row["local_id"], remote_id,
                    status=status,
                    remote={"id": remote_id, "status": status},
                )
            return row

    def execute(self, arguments):
        with patch.object(cli, "_client", return_value=self.client):
            return cli.execute(cli.parser().parse_args(arguments))

    def test_refused_submission_is_final_and_recovery_never_submits_it(self):
        # A refused request must not become a paid task later, whatever its code is.
        for code, status, step in (
            ("unsupported_image_size", 422, "change_request"),
            ("api_key_spending_limit_exceeded", 402, "fix_account"),
            ("model_unavailable", 503, "retry_later"),
            ("code_from_a_newer_service", 418, "contact_support"),
        ):
            error = rejection(code, status, step)
            with self.subTest(code=code), patch.object(self.client, "submit", side_effect=error) as submit:
                with self.assertRaises(AsxError) as caught:
                    self.execute(["generate", "--prompt", "cat", "--detach", "--output-dir", str(self.root)])
                local_id = caught.exception.details["local_id"]
                self.assertNotIn("next_action_args", caught.exception.details)
                self.assertIs(caught.exception.payload()["error"]["task_created"], False)
                self.assertEqual(tasks.local_task_status(local_id)["task"]["status"], "failed")
                tasks.recover_tasks(self.client, local_id)
                self.assertEqual(submit.call_count, 1)

    def test_unanswered_submission_is_settled_by_lookup_without_sending_it_again(self):
        # Replaying an unanswered submission creates the task when the first attempt
        # never arrived. Recovery asks the service instead, so it can never charge.
        self.client.reject_submit = True
        with self.assertRaises(AsxError) as caught:
            self.execute(["generate", "--prompt", "cat", "--detach", "--output-dir", str(self.root)])
        local_id = caught.exception.details["local_id"]
        self.assertEqual(caught.exception.details["next_action_args"], ["task", "recover", local_id])
        self.client.reject_submit = False

        # Too soon after sending: the request may still be in flight.
        pending = tasks.recover_tasks(self.client, local_id)
        self.assertEqual(pending["tasks"][0]["error"]["code"], "submission_pending")
        self.assertEqual(tasks.local_task_status(local_id)["task"]["status"], "submitting")

        with patch.object(tasks, "SUBMISSION_SETTLE_SECONDS", 0):
            settled = tasks.recover_tasks(self.client, local_id)
        task = settled["tasks"][0]
        self.assertIs(task["task_created"], False)
        self.assertEqual(task["error"]["code"], "submission_not_created")
        self.assertNotIn("next_action_args", task)
        self.assertEqual(tasks.local_task_status(local_id)["task"]["status"], "failed")
        self.assertEqual(self.client.submitted, [])
        self.assertEqual(len(self.client.lookups), 2)

    def test_recovery_binds_the_task_an_unanswered_submission_did_create(self):
        row = self.intent("arrived", status="submitting")
        # The first attempt reached the service although its answer was lost.
        self.client.submitted.append((row["request"], row["idempotency_key"]))
        self.intent("other", status="submitting")
        result, code = self.execute(["task", "recover", row["local_id"]])
        self.assertEqual((code, len(result["tasks"])), (0, 1))
        self.assertEqual(result["tasks"][0]["task_id"], "task_1")
        self.assertEqual(result["tasks"][0]["status"], "succeeded")
        self.assertEqual(len(self.client.submitted), 1)
        self.assertEqual(tasks.local_task_status("local_other")["task"]["status"], "submitting")

    def test_official_domain_change_preserves_duplicate_guard_and_same_key_recovery(self):
        self.client.base_url = "https://asynx.llmapi.site/api"
        arguments = ["generate", "--prompt", "cat", "--detach", "--output-dir", str(self.root)]
        self.client.reject_submit = True
        with self.assertRaises(AsxError) as lost:
            self.execute(arguments)
        local_id = lost.exception.details["local_id"]
        self.client.reject_submit = False
        self.client.base_url = "https://asynx.llmapi.io/api"
        with self.assertRaises(AsxError) as stopped:
            self.execute(arguments)
        self.assertEqual(stopped.exception.code, "unconfirmed_submission_exists")
        self.assertEqual(self.client.submitted, [])
        with patch.object(self.client, "submission_scope", "b" * 64):
            mismatch = tasks.recover_tasks(self.client, local_id)["tasks"][0]
            self.assertEqual(mismatch["error"]["code"], "submission_identity_mismatch")
        self.assertEqual(self.client.lookups, [])
        with state.connect_db() as connection:
            row = state.get_task(connection, local_task_id=local_id)
        self.client.submitted.append((row["request"], row["idempotency_key"]))
        result = tasks.recover_tasks(self.client, local_id)["tasks"][0]
        self.assertEqual(result["task_id"], "task_1")
        self.assertEqual(len(self.client.submitted), 1)

    def test_changed_identity_cannot_settle_or_replay_an_unanswered_submission(self):
        # A different key's empty lookup must never declare the old task uncreated.
        self.client.reject_submit = True
        arguments = ["generate", "--prompt", "cat", "--detach", "--output-dir", str(self.root),
                     "--idempotency-key", "uncertain-order"]
        with self.assertRaises(AsxError) as lost:
            self.execute(arguments)
        local_id = lost.exception.details["local_id"]
        self.client.reject_submit = False
        with state.connect_db() as connection:
            original = state.get_task(connection, local_task_id=local_id)
        for changed in ({"submission_scope": "b" * 64}, {"base_url": "https://other.test"}):
            with self.subTest(changed=changed), patch.multiple(self.client, **changed):
                recovered = tasks.recover_tasks(self.client, local_id)["tasks"][0]
                self.assertEqual(recovered["error"]["code"], "submission_identity_mismatch")
                self.assertNotIn("task_created", recovered["error"])
                self.assertEqual(recovered["status"], "submitting")
                with self.assertRaises(AsxError) as replay:
                    self.execute(arguments)
                self.assertEqual(replay.exception.code, "submission_identity_mismatch")
                with state.connect_db() as connection:
                    self.assertEqual(state.get_task(connection, local_task_id=local_id), original)
        self.assertEqual(self.client.lookups, [])
        self.assertEqual(self.client.submitted, [])
        # The original key can still recover the task that did arrive.
        self.client.submitted.append((original["request"], original["idempotency_key"]))
        recovered = tasks.recover_tasks(self.client, local_id)["tasks"][0]
        self.assertEqual(recovered["task_id"], "task_1")
        self.assertEqual(len(self.client.submitted), 1)

    def test_legacy_unconfirmed_record_cannot_be_bound_to_another_keys_matching_request(self):
        row = self.intent("legacy", status="submitting")
        with state.connect_db() as connection:
            connection.execute("UPDATE tasks SET credential_scope = NULL WHERE local_id = ?", (row["local_id"],))
        # Idempotency keys are scoped per API key; even a matching string is not proof of ownership.
        self.client.submitted.append((row["request"], row["idempotency_key"]))
        unresolved = tasks.recover_tasks(self.client, row["local_id"])["tasks"][0]
        self.assertEqual(unresolved["error"]["code"], "submission_identity_unknown")
        self.assertEqual(unresolved["status"], "submitting")
        self.assertNotIn("task_created", unresolved)
        self.assertEqual(self.client.lookups, [])
        self.assertEqual(tasks.local_task_status(row["local_id"])["task"]["status"], "submitting")

    def test_same_request_is_not_sent_again_while_its_first_submission_is_unconfirmed(self):
        # Rerunning the command after a lost answer is how one request became two paid tasks.
        arguments = ["generate", "--prompt", "cat", "--detach", "--output-dir", str(self.root)]
        self.client.reject_submit = True
        with self.assertRaises(AsxError) as lost:
            self.execute(arguments)
        local_id = lost.exception.details["local_id"]
        self.client.reject_submit = False
        with self.assertRaises(AsxError) as stopped:
            self.execute(arguments)
        self.assertEqual(stopped.exception.code, "unconfirmed_submission_exists")
        self.assertEqual(
            stopped.exception.details["next_action_args"], ["task", "recover", local_id]
        )
        self.assertEqual(self.client.submitted, [])
        # A different request is unaffected, and so is this one once the first is settled.
        other, _ = self.execute(["generate", "--prompt", "dog", "--detach", "--output-dir", str(self.root)])
        self.assertTrue(other["ok"])
        with patch.object(tasks, "SUBMISSION_SETTLE_SECONDS", 0):
            tasks.recover_tasks(self.client, local_id)
        again, _ = self.execute(arguments)
        self.assertTrue(again["ok"])
        self.assertEqual(len(self.client.submitted), 2)

    def test_reused_key_with_an_unanswered_attempt_is_looked_up_before_sending(self):
        # Sending again under the same key is how one request became two tasks.
        arguments = ["generate", "--prompt", "cat", "--detach", "--output-dir", str(self.root),
                     "--idempotency-key", "order-1001"]
        self.client.reject_submit = True
        with self.assertRaises(AsxError):
            self.execute(arguments)
        self.client.reject_submit = False
        self.client.submitted.append(({"arrived": True}, "order-1001"))
        result, code = self.execute(arguments)
        self.assertEqual((code, result["task_id"]), (0, "task_1"))
        self.assertEqual(self.client.lookups, ["order-1001"])
        self.assertEqual(len(self.client.submitted), 1)

    def batch(self, total, **overrides):
        options = {
            "operation": "generate", "prompt": "cat", "model_selector": None, "image_size": None,
            "aspect_ratio": None, "quality": None, "count": 1, "output_format": None, "references": [],
            "mask": None, "total": total, "name": None, "output_dir": str(self.root / "batch"),
            **overrides,
        }
        return batches.create_batch(self.client, **options)["id"]

    def item_statuses(self, batch_id):
        with batches.connect_db() as connection:
            return [row[0] for row in connection.execute(
                "SELECT status FROM batch_items WHERE batch_id = ? ORDER BY sequence", (batch_id,)
            )]

    def test_account_rejection_pauses_batch_without_failing_or_resending_items(self):
        # A spending limit used to be retried every round for as long as `batch wait` ran.
        batch_id = self.batch(3)
        with patch.object(
            self.client, "submit",
            side_effect=rejection("api_key_spending_limit_exceeded", 402, "fix_account"),
        ) as submit:
            first = batches.poll_batch(self.client, batch_id)
            batches.poll_batch(self.client, batch_id)
            self.assertEqual(submit.call_count, 1)
        self.assertFalse(first["ok"])
        self.assertTrue(first["auto_paused"])
        self.assertEqual(first["batch"]["status"], "paused")
        self.assertIn("batch resume", first["batch"]["action_required"])
        self.assertEqual(self.item_statuses(batch_id), ["pending"] * 3)
        # The server explicitly refused creation, so switching keys is a valid way to retry.
        self.client.submission_scope = "b" * 64
        batches.set_batch_paused(batch_id, False)
        resumed = batches.poll_batch(self.client, batch_id)
        self.assertNotIn("submission_blocked", resumed["batch"])
        self.assertEqual(len(self.client.submitted), 3)
        with state.connect_db() as connection:
            self.assertEqual({row["credential_scope"] for row in state.list_tasks(connection)}, {"b" * 64})

    def test_batch_retry_with_another_key_preserves_the_unconfirmed_item(self):
        batch_id = self.batch(2)
        self.client.reject_submit = True
        batches.poll_batch(self.client, batch_id)
        self.client.reject_submit = False
        with state.connect_db() as connection:
            original = state.list_tasks(connection)[0]
        batches.set_batch_paused(batch_id, False)
        with patch.object(self.client, "submission_scope", "b" * 64):
            blocked = batches.poll_batch(self.client, batch_id)
        self.assertTrue(blocked["auto_paused"])
        self.assertEqual(blocked["batch"]["submission_blocked"]["code"], "submission_identity_mismatch")
        self.assertEqual(self.client.submitted, [])
        self.assertEqual(self.client.lookups, [])
        self.assertEqual(self.item_statuses(batch_id), ["pending", "pending"])
        with state.connect_db() as connection:
            self.assertEqual(state.get_task(connection, local_task_id=original["local_id"]), original)

    def test_task_failing_for_the_account_pauses_the_batch_before_more_are_submitted(self):
        # Balance is checked after acceptance: without this every remaining item
        # was accepted only to fail the same way.
        batch_id = self.batch(6)
        fail = self.client.task

        def task(task_id):
            result, request_id = fail(task_id)
            result.update(status="failed", error={
                "code": "insufficient_balance", "message": "developer text",
                "next_step": "fix_account", "user_message": "你的账号余额不足。",
            })
            return result, request_id

        with patch.object(self.client, "task", side_effect=task):
            first = batches.poll_batch(self.client, batch_id, submissions_limit=2)
            batches.poll_batch(self.client, batch_id, submissions_limit=2)
        self.assertTrue(first["auto_paused"])
        self.assertEqual(first["batch"]["status"], "paused")
        self.assertIn("余额不足", first["batch"]["action_required"])
        self.assertEqual(len(self.client.submitted), 2)
        self.assertEqual(self.item_statuses(batch_id), ["failed", "failed", *["pending"] * 4])

    def test_blocked_batch_backs_off_then_pauses_instead_of_retrying_forever(self):
        batch_id = self.batch(2)
        with patch.object(
            self.client, "submit", side_effect=rejection("model_unavailable", 503, "retry_later"),
        ) as submit:
            batches.poll_batch(self.client, batch_id)
            batches.poll_batch(self.client, batch_id)
            self.assertEqual(submit.call_count, 1)  # the second round is inside the back-off
            for _round in range(batches.BLOCKED_ROUNDS_BEFORE_PAUSE + 3):
                with batches.connect_db() as connection:
                    blocked = json.loads(connection.execute(
                        "SELECT blocked_json FROM batches WHERE id = ?", (batch_id,)
                    ).fetchone()[0])
                    blocked["retry_at"] = "2000-01-01T00:00:00+00:00"
                    connection.execute(
                        "UPDATE batches SET blocked_json = ? WHERE id = ?", (json.dumps(blocked), batch_id)
                    )
                    connection.commit()
                batches.poll_batch(self.client, batch_id)
            self.assertEqual(submit.call_count, batches.BLOCKED_ROUNDS_BEFORE_PAUSE)
        summary = batches.batch_status(batch_id)["batch"]
        self.assertEqual(summary["status"], "paused")
        self.assertTrue(summary["submission_blocked"]["auto_paused"])
        self.assertEqual(self.item_statuses(batch_id), ["pending", "pending"])

    def test_concurrency_limit_holds_remaining_items_without_pausing_the_batch(self):
        # Reaching the account's task limit is normal back-pressure, not a failure.
        batch_id = self.batch(3)
        accept = self.client.submit
        answers = iter([accept, rejection("user_concurrency_limit_exceeded", 429, "retry_later")])

        def submit(body, key):
            answer = next(answers)
            if isinstance(answer, AsxError):
                raise answer
            return answer(body, key)

        with patch.object(self.client, "submit", side_effect=submit) as limited:
            result = batches.poll_batch(self.client, batch_id)
            self.assertEqual(limited.call_count, 2)
        self.assertEqual(result["batch"]["status"], "active")
        self.assertNotIn("submission_blocked", result["batch"])
        self.assertEqual(self.item_statuses(batch_id), ["succeeded", "pending", "pending"])
        batches.poll_batch(self.client, batch_id)
        self.assertEqual(len(self.client.submitted), 3)

    def test_items_file_sends_each_prompt_with_its_own_overrides(self):
        items = self.root / "items.jsonl"
        items.write_text(
            '"red cat"\n{"prompt": "blue cat", "image_size": "2K"}\n'
            '{"prompt": "green cat", "size": "1024x1024", "quality": "low"}\n',
            encoding="utf-8",
        )
        arguments = ["batch", "create", "--items-file", str(items), "--aspect-ratio", "16:9",
                     "--output-dir", str(self.root / "listed")]
        with self.assertRaises(AsxError):
            self.execute([*arguments, "--prompt", "cat"])
        result, code = self.execute(arguments)
        self.assertEqual(code, 0)
        self.assertEqual(result["batch"]["total"], 3)
        inputs = [body["input"] for body, _key in self.client.submitted]
        self.assertEqual([value["prompt"] for value in inputs], ["red cat", "blue cat", "green cat"])
        self.assertEqual([value.get("aspect_ratio") for value in inputs], ["16:9", "16:9", None])
        self.assertEqual([value.get("image_size") for value in inputs], [None, "2K", None])
        self.assertEqual((inputs[2]["size"], inputs[2]["quality"]), ("1024x1024", "low"))

    def test_quote_prices_a_request_without_submitting_or_recording_it(self):
        quoted = []

        def quote(body):
            quoted.append(body["input"])
            price = "0.13" if body["input"].get("image_size") == "2K" else "0.10"
            # The request names no model; the quote reports the one the service would use.
            self.assertNotIn("model", body)
            return {"model": "service-default", "currency": "CREDITS", "charge_amount": price}, "quote"

        self.client.quote = quote
        single, code = self.execute(["generate", "--prompt", "cat", "--quote"])
        self.assertEqual((code, single["submitted"], single["quote"]["total_amount"]), (0, False, "0.10"))
        self.assertEqual(single["quote"]["currency"], "CREDITS")
        items = self.root / "items.json"
        items.write_text(json.dumps(["a", "b", {"prompt": "c", "image_size": "2K"}]), encoding="utf-8")
        batch, code = self.execute(["batch", "create", "--items-file", str(items), "--quote"])
        self.assertEqual((code, batch["quote"]["tasks"], batch["quote"]["total_amount"]), (0, 3, "0.33"))
        self.assertEqual(len(quoted), 3)  # one per distinct priced shape, not one per item
        self.assertEqual(self.client.submitted, [])
        self.assertEqual(tasks.local_tasks_payload()["tasks"], [])
        self.assertEqual(batches.list_batches()["batches"], [])

    def test_legacy_bill_and_current_bill_sum_as_credits_without_scaling(self):
        # Upgrading must preserve historical balances and fractional charges.
        batch_id = self.batch(2)
        original = self.client.task

        def priced_task(task_id, *, wait=0):
            task, request_id = original(task_id, wait=wait)
            task["billing"] = {
                "currency": "USD" if task_id == "task_1" else "CREDITS",
                "charge_status": "paid", "estimated_amount": "0.125",
                "actual_amount": "0.085" if task_id == "task_1" else "0.125",
            }
            return task, request_id

        with patch.object(self.client, "task", side_effect=priced_task):
            batches.poll_batch(self.client, batch_id)
        result = batches.batch_status(batch_id)["batch"]
        self.assertEqual(result["billing"], {
            "currency": "CREDITS", "actual_amount": "0.210", "billed_tasks": 2,
        })
        self.assertEqual(len(result["files"]), 2)
        historical = tasks.local_task_status("task_1")["task"]
        self.assertEqual(historical["billing"]["currency"], "CREDITS")
        self.assertEqual(historical["billing"]["actual_amount"], "0.085")
        with state.connect_db() as connection:
            stored = state.get_task(connection, remote_task_id="task_1")
        self.assertEqual(stored["billing"]["currency"], "USD")
        self.assertEqual(len(self.client.submitted), 2)
        # An unrelated unit stays separate while all generated files remain available.
        with state.connect_db() as connection:
            foreign = state.get_task(connection, remote_task_id="task_2")
            remote = foreign["remote"]
            remote["billing"]["currency"] = "EUR"
            state.update_task(connection, foreign["local_id"], remote=remote)
            connection.commit()
        mixed = batches.batch_status(batch_id)["batch"]
        self.assertNotIn("billing", mixed)
        self.assertEqual(mixed["billing_by_currency"], [
            {"currency": "CREDITS", "actual_amount": "0.085", "billed_tasks": 1},
            {"currency": "EUR", "actual_amount": "0.125", "billed_tasks": 1},
        ])
        self.assertEqual(mixed["files"], result["files"])

    def test_batch_quote_refuses_to_add_unrelated_units(self):
        # A new currency must not silently use the last quote's label for a mixed total.
        quotes = iter([
            ({"currency": "CREDITS", "charge_amount": "0.085"}, None),
            ({"currency": "EUR", "charge_amount": "0.125"}, None),
        ])
        self.client.quote = lambda body: next(quotes)
        with self.assertRaises(AsxError) as failure:
            batches.quote_batch(self.client, {"task_type": "image.generate", "input": {}},
                                [{"prompt": "a"}, {"prompt": "b", "image_size": "2K"}], 2)
        self.assertEqual(failure.exception.code, "inconsistent_quote_currency")
        self.assertEqual(self.client.submitted, [])

    def test_native_modes_are_preserved_and_quoted_separately(self):
        # Same real model, different native modes: never reuse the cheaper quote.
        quoted = []
        def quote(body):
            quoted.append(body)
            amount = "0.21" if body["input"]["mode"] == "quality" else "0.105"
            return {"currency": "CREDITS", "charge_amount": amount}, None
        self.client.quote = quote
        result, code = self.execute([
            "generate", "--model", "flux-3.1-image", "--prompt", "cat", "--mode", "fast", "--quote",
        ])
        self.assertEqual(code, 0)
        self.assertEqual(quoted[0]["model"], "flux-3.1-image")
        self.assertEqual(quoted[0]["input"]["mode"], "fast")
        quoted.clear()
        result = batches.quote_batch(self.client, {
            "model": "flux-3.1-image", "task_type": "image.generate", "input": {"prompt": "cat"},
        }, [{"prompt": "a", "mode": "quality"}, {"prompt": "b", "mode": "fast"}], 2)
        self.assertEqual([body["input"]["mode"] for body in quoted], ["quality", "fast"])
        self.assertEqual(self.client.submitted, [])

    def test_wait_limit_returns_the_running_task_without_cancelling_it(self):
        # A host that kills long commands gets a resumable answer instead of no output.
        self.client.statuses["task_1"] = "running"
        running, code = self.execute([
            "generate", "--prompt", "cat", "--max-wait", "0.05", "--output-dir", str(self.root / "bounded"),
        ])
        self.assertEqual((code, running["ok"], running["status"]), (0, True, "queued"))
        self.assertTrue(running["wait_timeout"])
        self.assertEqual(running["next_action_args"], ["wait", running["local_id"]])
        self.assertEqual(self.client.statuses["task_1"], "running")
        self.client.statuses["task_1"] = "succeeded"
        finished, code = self.execute(running["next_action_args"])
        self.assertEqual((code, len(finished["files"])), (0, 1))
        self.assertEqual(len(self.client.submitted), 1)

    def test_answer_without_a_verdict_keeps_the_submission_open_for_lookup(self):
        # A 5xx that does not say whether the task exists must not be read as "no task".
        error = AsxError("unavailable", code="http_503", http_status=503)
        with patch.object(self.client, "submit", side_effect=error), self.assertRaises(AsxError) as caught:
            self.execute(["generate", "--prompt", "cat", "--detach", "--output-dir", str(self.root)])
        local_id = caught.exception.details["local_id"]
        self.assertEqual(caught.exception.details["next_action_args"], ["task", "recover", local_id])
        self.assertNotIn("task_created", caught.exception.payload()["error"])
        self.assertEqual(tasks.local_task_status(local_id)["task"]["status"], "submitting")

    def test_refresh_by_local_or_remote_id_downloads_without_submission(self):
        row = self.intent("bound", remote_id="task_bound", status="queued")
        for identifier in (row["local_id"], "task_bound"):
            with self.subTest(identifier=identifier):
                result, code = self.execute(["task", "status", identifier, "--refresh"])
                self.assertEqual(code, 0)
                self.assertTrue(result["ok"])
                task = result["task"]
                self.assertEqual(task["local_id"], row["local_id"])
                self.assertEqual(task["task_id"], "task_bound")
                self.assertEqual(task["status"], "succeeded")
                self.assertEqual(len(task["files"]), 1)
                self.assertEqual(task["images"][0]["width"], 4)
                self.assertTrue(Path(task["files"][0]).is_file())
        self.assertEqual(self.client.submitted, [])
        self.assertEqual(self.client.queried, ["task_bound", "task_bound"])
        self.assertEqual(self.client.asset_attempts, [("task_bound", 0)])

    def test_local_snapshot_needs_no_client_and_does_not_refresh(self):
        row = self.intent("snapshot", remote_id="task_snapshot", status="queued")
        with patch.object(cli, "_client", side_effect=AssertionError("must remain offline")):
            result, code = cli.execute(cli.parser().parse_args([
                "task", "status", row["local_id"],
            ]))
        self.assertEqual(code, 0)
        self.assertEqual(result["task"]["status"], "queued")

    def test_refresh_unsubmitted_intent_only_offers_scoped_recovery(self):
        row = self.intent("unsubmitted")
        result, code = self.execute(["task", "status", row["local_id"], "--refresh"])
        self.assertEqual(code, 0)
        self.assertEqual(result["task"]["status"], "intent")
        self.assertEqual(
            result["task"]["next_action_args"], ["task", "recover", row["local_id"]],
        )
        self.assertEqual(self.client.queried, [])
        self.assertEqual(self.client.submitted, [])

    def test_unknown_local_refresh_does_not_query_remote_or_submit(self):
        self.intent("unrelated")
        with self.assertRaises(AsxError) as caught:
            self.execute(["task", "status", "local_missing", "--refresh"])
        self.assertEqual(caught.exception.code, "task_not_found")
        self.assertEqual(self.client.queried, [])
        self.assertEqual(self.client.submitted, [])

    def test_untracked_remote_refresh_downloads_without_submission(self):
        with patch.object(tasks, "DEFAULT_OUTPUT_DIR", str(self.root / "untracked")):
            result, code = self.execute(["task", "status", "task_untracked", "--refresh"])
        self.assertEqual(code, 0)
        self.assertEqual(result["task"]["task_id"], "task_untracked")
        self.assertEqual(len(result["task"]["files"]), 1)
        self.assertTrue(Path(result["task"]["files"][0]).is_file())
        self.assertEqual(self.client.submitted, [])

    def test_refresh_rejects_unknown_remote_status(self):
        self.client.statuses["task_unknown_status"] = "unexpected_state"
        with self.assertRaises(AsxError) as caught:
            self.execute(["task", "status", "task_unknown_status", "--refresh"])
        self.assertEqual(caught.exception.code, "invalid_task_status")
        self.assertEqual(self.client.submitted, [])
        self.assertEqual(self.client.asset_attempts, [])

    def test_scoped_recovery_accepts_remote_id_without_resubmitting(self):
        row = self.intent("existing", remote_id="task_existing", status="queued")
        self.intent("pending")
        result = tasks.recover_tasks(self.client, "task_existing")
        self.assertTrue(result["ok"])
        self.assertEqual(len(result["tasks"]), 1)
        self.assertEqual(result["tasks"][0]["local_id"], row["local_id"])
        self.assertEqual(self.client.submitted, [])

    def test_recovering_an_item_of_a_paused_batch_never_submits_it(self):
        batch_id = self.batch(1, output_dir=str(self.root / "paused_batch"))
        self.client.reject_submit = True
        batches.poll_batch(self.client, batch_id)
        local_id = tasks.local_tasks_payload()["tasks"][0]["local_id"]
        batches.set_batch_paused(batch_id, True)
        self.client.reject_submit = False
        result, _code = self.execute(["task", "recover", local_id])
        self.assertEqual(result["tasks"][0]["error"]["code"], "submission_pending")
        self.assertEqual(batches.batch_status(batch_id)["batch"]["status"], "paused")
        self.assertEqual(self.client.submitted, [])
        self.assertNotIn("task_id", tasks.local_task_status(local_id)["task"])

    def test_missing_recovery_id_never_falls_back_to_all_tasks(self):
        self.intent("pending")
        for identifier in ("local_missing", "task_missing"):
            with self.subTest(identifier=identifier):
                with self.assertRaises(AsxError) as caught:
                    self.execute(["task", "recover", identifier])
                self.assertEqual(caught.exception.code, "task_not_found")
        self.assertEqual(self.client.submitted, [])
        self.assertEqual(self.client.queried, [])

    def test_recovery_does_not_resubmit_failed_or_canceled_records(self):
        for status in ("failed", "timeout", "canceled"):
            for bound in (False, True):
                with self.subTest(status=status, bound=bound):
                    name = f"{status}_{bound}"
                    row = self.intent(
                        name, status=status, remote_id=f"task_{name}" if bound else None,
                    )
                    result, code = self.execute(["task", "recover", row["local_id"]])
                    self.assertEqual(code, 4)
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["tasks"][0]["status"], status)
                    self.assertNotIn("next_action_args", result["tasks"][0])
        self.assertEqual(self.client.submitted, [])
        self.assertEqual(self.client.queried, [])

    def test_partial_download_recovers_only_missing_asset_without_regeneration(self):
        row = self.intent("partial", remote_id="task_partial", status="queued")
        self.client.asset_count = 2
        self.client.failing_index = 1
        result, code = self.execute(["task", "status", row["local_id"], "--refresh"])
        self.assertEqual(code, 4)
        self.assertFalse(result["ok"])
        task = result["task"]
        self.assertEqual(task["status"], "succeeded")
        self.assertEqual(task["download_status"], "failed")
        self.assertEqual(task["error"]["phase"], "download")
        self.assertEqual(task["next_action_args"], ["wait", row["local_id"]])
        self.assertEqual(len(task["files"]), 1)
        self.assertEqual(len(task["images"]), 1)
        first_path = Path(task["files"][0])
        first_contents = first_path.read_bytes()
        self.client.failing_index = None
        completed, code = self.execute(task["next_action_args"])
        self.assertEqual(code, 0)
        self.assertTrue(completed["ok"])
        self.assertEqual(completed["download_status"], "downloaded")
        self.assertEqual(len(completed["files"]), 2)
        self.assertEqual(len(completed["images"]), 2)
        self.assertEqual(first_path.read_bytes(), first_contents)
        self.assertTrue(all(Path(path).is_file() for path in completed["files"]))
        self.assertNotIn("next_action_args", completed)
        self.assertEqual(self.client.asset_attempts, [
            ("task_partial", 0), ("task_partial", 1), ("task_partial", 1),
        ])
        self.assertEqual(self.client.submitted, [])

    def test_wait_on_unsubmitted_intent_offers_recovery_without_submitting(self):
        row = self.intent("awaiting_submit")
        with self.assertRaises(AsxError) as caught:
            self.execute(["wait", row["local_id"]])
        self.assertEqual(caught.exception.code, "task_not_submitted")
        self.assertEqual(
            caught.exception.details["next_action_args"], ["task", "recover", row["local_id"]],
        )
        self.assertEqual(self.client.submitted, [])
        self.assertEqual(self.client.queried, [])


if __name__ == "__main__":
    unittest.main()
