from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "skills/asynx/runtime"))

from asxlib import batches, cli
from asxlib.errors import AsxError
from asxlib.image_options import options_from_args
from asxlib.images import build_task
from asxlib.provider_options import parse_extra


class ExtraParametersTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = {key: value for key, value in os.environ.items() if not key.startswith("ASYNX_")}
        environment.update({
            "ASYNX_CONFIG_PATH": str(self.root / "config.json"),
            "ASYNX_STATE_PATH": str(self.root / "state.db"),
            "ASYNX_CACHE_PATH": str(self.root / "cache.json"),
        })
        env = patch.dict(os.environ, environment, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_image_file_and_cli_extras_keep_values_and_optimization_in_actual_request(self):
        path = self.root / "parameters.json"
        path.write_text(json.dumps({"extra": {"seed": 7, "provider_options": {"old": True},
                                                "nullable": None},
                                    "optimize_prompt_options": {"mode": "standard"}}))
        args = cli.parser().parse_args([
            "generate", "--prompt", "a forest", "--params-file", str(path),
            "--extra", '{"seed":0,"provider_options":{"enabled":false}}',
            "--optimize-prompt-mode", "fast",
        ])
        body, _, _ = build_task(
            Namespace(), task_type="image.generate", model_selector=None, prompt=args.prompt,
            image_size=None, aspect_ratio=None, quality=None, count=1, output_format=None,
            references=[], options=options_from_args(args),
        )
        self.assertEqual(body["input"]["extra"], {
            "seed": 0, "provider_options": {"enabled": False}, "nullable": None,
            "optimize_prompt_options": {"mode": "fast"},
        })

    def test_extra_cannot_smuggle_credentials_or_ambiguous_json(self):
        for raw in ('{"nested":{"Authorization":"secret"}}', '{"nested":{"xi-api-key":"secret"}}',
                    '{"value":"asx-upload:internal"}',
                    '{"seed":1,"seed":0}', '{"seed":NaN}', '[]',
                    # The service reserves public fields at any depth; reject before a paid call.
                    '{"prompt":"other"}', '{"provider":{"Image":"https://x"}}', '{"list":[{"callback_url":"u"}]}'):
            with self.subTest(raw=raw), self.assertRaises(AsxError):
                parse_extra(raw)

    def test_image_batch_quotes_distinct_extras_and_preserves_template_on_append(self):
        """Different provider counts must not share an estimate or mutate another paid request."""
        path = self.root / "items.json"
        path.write_text(json.dumps([
            {"prompt": "one", "extra": {"num_images": 4, "seed": 0, "provider_options": {"enabled": False}}},
            {"prompt": "two"},
        ]))
        items = batches.read_items_file(str(path), video=False)
        shared = {"num_images": 1, "seed": 8, "provider_options": {"mode": "shared"}}
        template = {"task_type": "image.generate", "input": {"prompt": "base", "extra": shared}}
        requests = []

        def quote(body):
            requests.append(copy.deepcopy(body))
            return {"charge_amount": str(body["input"]["extra"]["num_images"]), "currency": "CREDITS"}, None

        result = batches.quote_batch(Namespace(quote=quote), template, items, 2)
        self.assertEqual(result["quote"]["total_amount"], "5")
        self.assertEqual([request["input"]["extra"]["num_images"] for request in requests], [4, 1])
        self.assertEqual(template["input"]["extra"], shared)
        created = batches.create_batch(
            Namespace(), operation="generate", prompt="base", model_selector=None,
            image_size=None, aspect_ratio=None, quality=None, count=1, output_format=None,
            references=[], mask=None, total=2, name=None, output_dir=str(self.root),
            options={"extra": shared}, items=items,
        )
        batches.add_to_batch(
            Namespace(), created["id"], total=1, prompt="three", references=None, mask=None,
            count=None, image_size=None, aspect_ratio=None, quality=None, output_format=None,
            extra={"seed": 0, "provider_options": {"enabled": False}},
        )
        with batches.connect_db() as connection:
            saved = json.loads(connection.execute("SELECT template_json FROM batches WHERE id = ?", (created["id"],)).fetchone()[0])
            bodies = [json.loads(row[0]) for row in connection.execute(
                "SELECT body_json FROM batch_items WHERE batch_id = ? ORDER BY sequence", (created["id"],),
            )]
        values = [batches._item_request(saved, body)["input"]["extra"] for body in bodies]
        self.assertEqual(values, [items[0]["extra"], shared,
                                 {"num_images": 1, "seed": 0, "provider_options": {"enabled": False}}])
        self.assertEqual(saved["input"]["extra"], shared)

    def test_audio_input_outside_the_public_schema_fails_locally(self):
        # Each case is a 422 at admission; the CLI should say why before sending.
        from asxlib.audios import build_audio_task
        speech = {"text": "原文", "voice_id": "voice_1"}
        for task_type, value in (
            ("audio.speech", {**speech, "voice_id": "voice 1"}),
            ("audio.speech", {**speech, "language_code": "e"}),
            ("audio.speech", {**speech, "voice_settings": {"pitch": 1}}),
            ("audio.speech", {**speech, "voice_settings": {"stability": 2}}),
            ("audio.speech", {**speech, "voice_settings": {"speed": 0}}),
            ("audio.speech", {**speech, "extra": {"voice_id": "other"}}),
            ("audio.sound_effect", {"prompt": "雷声", "duration_seconds": 3601}),
        ):
            with self.subTest(value=value), self.assertRaises(AsxError):
                build_audio_task(task_type, value)
        body, _, _ = build_audio_task("audio.speech", {**speech, "language_code": "zh",
                                                       "voice_settings": {"stability": 0, "speed": 1.2, "use_speaker_boost": False}})
        self.assertEqual(body["input"]["voice_settings"], {"stability": 0, "speed": 1.2, "use_speaker_boost": False})

    def test_image_and_video_batches_reject_audio_only_flags_before_submission(self):
        for operation in ("generate", "video.generate"):
            args = cli.parser().parse_args([
                "batch", "create", "--operation", operation, "--prompt", "scene", "--voice-id", "voice",
            ])
            with self.subTest(operation=operation), self.assertRaises(AsxError) as caught:
                batches.execute_batch(Namespace(), args)
            self.assertEqual(caught.exception.code, "conflicting_batch_options")


if __name__ == "__main__":
    unittest.main()
