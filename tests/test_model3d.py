from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.request import urlopen

from PIL import Image

sys.path.insert(0, str(Path(__file__).parents[1] / "skills/asynx-image/scripts"))

import test_cli_e2e as image_e2e
from asxlib import cli, models3d, state, uploads
from asxlib.errors import AsxError
from mock_asynx_server import FBX, GLB, MODEL_3D, MODEL_TOOLS, MODEL_ZIP, MODELS_3D, PNG, SPLAT
from test_audit_regressions import FakeClient

GLB_OUTPUT = {"formats": ["glb"]}


class CatalogClient:
    base_url = "https://contract.test"
    cache_scope = "d" * 64

    def __init__(self, *names):
        self.names = names
        self.catalog_requests = 0

    def models(self):
        self.catalog_requests += 1
        return [{**MODEL_3D, "name": name} for name in self.names], "catalog"


class ModelRequestBodyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        env = patch.dict(os.environ, {"ASYNX_CACHE_PATH": str(self.root / "models.json")})
        env.start()
        self.addCleanup(env.stop)
        self.client = CatalogClient("tripo-h3.1")

    def body(self, *flags):
        args = cli.parser().parse_args(["model", "generate", *flags])
        return models3d.body_from_model_args(self.client, args)[0]

    def test_text_mode_body_carries_only_the_fields_the_service_accepts(self):
        self.assertEqual(self.body("--prompt", "一只陶瓷茶壶"), {
            "task_type": "model.generate", "model": "tripo-h3.1", "asset_delivery": "asynx",
            "input": {"mode": "text", "prompt": "一只陶瓷茶壶", "output": GLB_OUTPUT},
        })
        detailed = self.body(
            "--prompt", "一只陶瓷茶壶", "--negative-prompt", "裂纹", "--no-pbr",
            "--max-faces", "50000", "--seed", "3", "--texture-seed", "7", "--model", "tripo-h3.1",
        )
        self.assertEqual(detailed["input"], {
            "mode": "text", "prompt": "一只陶瓷茶壶", "negative_prompt": "裂纹",
            "texture": {"pbr": False, "seed": 7}, "geometry": {"max_faces": 50000, "seed": 3},
            "output": GLB_OUTPUT,
        })
        # Geometry only: pbr stays unset so the service never sees pbr=true without a texture.
        self.assertEqual(self.body("--prompt", "茶壶", "--no-texture")["input"]["texture"], {"enabled": False})

    def test_image_mode_never_sends_prompt_fields(self):
        url = "https://example.test/teapot.png"
        self.assertEqual(self.body("--image", url), {
            "task_type": "model.generate", "model": "tripo-h3.1", "asset_delivery": "asynx",
            "input": {"mode": "image", "image": url, "output": GLB_OUTPUT},
        })
        source = self.root / "teapot.png"
        Image.new("RGB", (8, 6), "white").save(source)
        local = self.body("--image", str(source), "--max-faces", "20000")["input"]
        self.assertEqual(set(local), {"mode", "image", "geometry", "output"})
        self.assertEqual(uploads.read(local["image"]), source.read_bytes())
        requests_before = self.client.catalog_requests
        for flags in (
            ["--image", url, "--prompt", "茶壶"], ["--image", url, "--negative-prompt", "裂纹"],
            ["--negative-prompt", "裂纹"], [],
        ):
            with self.subTest(flags=flags), self.assertRaises(AsxError) as caught:
                self.body(*flags)
            self.assertIn(caught.exception.code, {"conflicting_model_inputs", "missing_model_input"})
        self.assertEqual(self.client.catalog_requests, requests_before)

    def test_omitted_model_is_not_guessed_when_several_3d_models_are_available(self):
        self.client = CatalogClient("tripo-h3.1", "tripo-v3.0")
        with self.assertRaises(AsxError) as caught:
            self.body("--prompt", "茶壶")
        self.assertEqual(caught.exception.code, "model_required")
        self.assertIn("models --modality model", caught.exception.message)
        self.assertEqual(self.body("--prompt", "茶壶", "--model", "tripo-v3.0")["model"], "tripo-v3.0")


class ModelFollowUpBodyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        env = patch.dict(os.environ, {
            "ASYNX_STATE_PATH": str(self.root / "state.db"),
            "ASYNX_CONFIG_PATH": str(self.root / "config.json"),
            "ASYNX_CACHE_PATH": str(self.root / "models.json"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.client = FakeClient()
        self.client.catalog = MODELS_3D

    def finished(self, name, task_type):
        """A succeeded task in the local ledger: ``local_<name>`` here, ``task_<name>`` on the service."""
        with state.connect_db() as connection:
            state.create_task_intent(
                connection, operation=task_type, model="tripo-h3.1", idempotency_key=f"asx-{name}",
                request={"task_type": task_type, "model": "tripo-h3.1", "input": {}},
                output_dir=str(self.root), local_id=f"local_{name}", status="succeeded",
            )
            state.bind_remote_task(
                connection, f"local_{name}", f"task_{name}", status="succeeded",
                remote={"id": f"task_{name}", "status": "succeeded"},
            )

    def sent(self, *flags):
        args = cli.parser().parse_args(["model", *flags, "--detach"])
        with patch.object(cli, "_client", return_value=self.client):
            cli.execute(args)
        return self.client.submitted[-1][0]

    def test_follow_up_bodies_name_the_server_task_and_carry_only_contract_fields(self):
        # The service knows no local IDs and refuses unknown fields: either one loses the request.
        self.finished("generate", "model.generate")
        self.finished("rig", "model.rig")
        generated, rigged = {"task_id": "task_generate"}, {"task_id": "task_rig"}
        self.assertEqual(self.sent("rig-check", "--from-task", "local_generate"), {
            "task_type": "model.rig_check", "model": "tripo-tools", "input": {"source": generated},
        })
        self.assertEqual(
            self.sent("rig", "--from-task", "local_generate", "--rig-type", "biped", "--skeleton", "mixamo"),
            {"task_type": "model.rig", "model": "tripo-tools", "input": {
                "source": generated, "rig": {"type": "biped", "skeleton_profile": "mixamo"},
                "output": {"formats": ["glb"]},
            }},
        )
        # Unset rig options are left to the service instead of being sent as a guess.
        self.assertEqual(
            self.sent("rig", "--from-task", "local_generate", "--format", "fbx")["input"],
            {"source": generated, "output": {"formats": ["fbx"]}},
        )
        self.assertEqual(self.sent("animate", "--from-task", "local_rig", "--animation", "preset:walk"), {
            "task_type": "model.retarget", "model": "tripo-tools", "input": {
                "source": rigged, "animations": ["preset:walk"], "output": {"formats": ["glb"]},
            },
        })
        # Several motions go out as one task, in the order given.
        self.assertEqual(
            self.sent(
                "animate", "--from-task", "local_rig",
                "--animation", "preset:walk", "--animation", "preset:hurt", "--animation", "preset:slash",
            )["input"]["animations"],
            ["preset:walk", "preset:hurt", "preset:slash"],
        )
        self.assertEqual(self.sent("convert", "--from-task", "local_rig", "--format", "fbx"), {
            "task_type": "model.convert", "model": "tripo-tools", "input": {
                "source": rigged, "output": {"formats": ["fbx"]},
            },
        })
        # A task this machine has no record of is named as given; the service decides.
        self.assertEqual(
            self.sent("convert", "--from-task", "task_elsewhere", "--format", "usdz")["input"]["source"],
            {"task_id": "task_elsewhere"},
        )

    def test_a_local_model_the_service_cannot_take_is_refused_before_any_upload_or_charge(self):
        # Each of these would otherwise upload up to 150 MB and then fail, or (an
        # animation) reach a paid path that needs the service's own rig.
        glb, gltf, huge = self.root / "robot.glb", self.root / "robot.gltf", self.root / "huge.stl"
        glb.write_bytes(GLB)
        gltf.write_text('{"asset":{"version":"2.0"}}')
        with huge.open("wb") as handle:
            handle.truncate(models3d.MAX_MODEL_SOURCE_BYTES + 1)
        for flags, code in (
            (["animate", "--file", str(glb), "--animation", "preset:walk"], "model_file_needs_rig"),
            (["rig", "--file", str(gltf)], "unsupported_model_file"),
            (["convert", "--file", str(huge), "--format", "obj"], "model_file_too_large"),
        ):
            with self.subTest(code=code), self.assertRaises(AsxError) as caught:
                self.sent(*flags)
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(caught.exception.details["max_bytes"], 150_000_000)
        self.assertEqual((self.client.uploaded, self.client.submitted), ([], []))

    def test_motions_beyond_one_task_or_repeated_are_refused_before_any_charge(self):
        # Six motions would be refused by the service; a repeat would be paid twice for one clip.
        six = [flag for index in range(6) for flag in ("--animation", f"preset:m{index}")]
        for flags in (six, ["--animation", "preset:walk", "--animation", "preset:walk"]):
            with self.subTest(flags=flags), self.assertRaises(AsxError) as caught:
                self.sent("animate", "--from-task", "task_elsewhere", *flags)
            self.assertEqual(caught.exception.code, "invalid_animation")
        self.assertEqual(self.client.submitted, [])


class ModelOperationBodyTests(unittest.TestCase):
    """The Tripo-backed operations: what goes out, and what is refused before any charge."""

    finished = ModelFollowUpBodyTests.finished
    sent = ModelFollowUpBodyTests.sent

    def setUp(self):
        ModelFollowUpBodyTests.setUp(self)

    def test_generate_options_and_multiview_mode_map_to_public_fields_only(self):
        sent = self.sent(
            "generate", "--prompt", "茶壶", "--texture-quality", "extreme", "--geometry-quality", "detailed",
            "--quad", "--low-poly",
        )["input"]
        self.assertEqual((sent["texture"], sent["geometry"]), (
            {"quality": "extreme"}, {"quality": "detailed", "topology": "quad", "low_poly": True},
        ))
        parts = self.sent("generate", "--prompt", "茶壶", "--parts", "--no-texture")["input"]
        self.assertEqual((parts["texture"], parts["geometry"]), ({"enabled": False}, {"parts": True}))
        front, back = "https://example.test/front.png", "https://example.test/back.png"
        views = self.sent("generate", "--front", front, "--back", back)["input"]
        self.assertEqual(views, {"mode": "multiview", "views": {"front": front, "back": back}, "output": GLB_OUTPUT})
        self.finished("views", "model.multiview")
        self.assertEqual(
            self.sent("generate", "--source", "local_views")["input"],
            {"mode": "multiview", "source": {"task_id": "task_views"}, "output": GLB_OUTPUT},
        )

    def test_follow_up_operations_send_their_contract_fields(self):
        self.finished("generate", "model.generate")
        self.finished("segment", "model.segment")
        self.finished("views", "model.multiview")
        generated = {"task_id": "task_generate"}
        self.assertEqual(self.sent(
            "texture", "--source", "local_generate", "--prompt", "青铜质感", "--texture-quality", "detailed",
            "--part", "lid",
        ), {"task_type": "model.texture", "model": "tripo-tools", "input": {
            "source": generated, "texture": {"prompt": "青铜质感", "quality": "detailed"},
            "part_names": ["lid"], "output": GLB_OUTPUT,
        }})
        self.assertEqual(self.sent("retopology", "--source", "local_generate", "--max-faces", "8000", "--quad")["input"], {
            "source": generated, "geometry": {"max_faces": 8000, "topology": "quad"}, "output": GLB_OUTPUT,
        })
        self.assertEqual(self.sent("uv", "--source", "local_generate")["input"], {"source": generated, "output": GLB_OUTPUT})
        self.assertEqual(self.sent("segment", "--source", "local_generate", "--granularity", "detailed")["input"], {
            "source": generated, "granularity": "detailed", "output": GLB_OUTPUT,
        })
        # The service's own default is an AI completion: the client sends no guess either way.
        self.assertEqual(self.sent("complete", "--source", "local_segment")["input"], {
            "source": {"task_id": "task_segment"}, "output": GLB_OUTPUT,
        })
        self.assertEqual(
            self.sent("multiview-edit", "--source", "local_views", "--edit", "front=戴上帽子", "--edit", "back=加背包"),
            {"task_type": "model.multiview_edit", "model": "tripo-tools", "input": {
                "source": {"task_id": "task_views"},
                "edits": [{"view": "front", "prompt": "戴上帽子"}, {"view": "back", "prompt": "加背包"}],
            }},
        )
        image = "https://example.test/cat.png"
        self.assertEqual(self.sent("multiview", "--image", image)["input"], {"image": image})
        self.assertEqual(self.sent("splat", "--image", image, "--seed", "4")["input"], {"image": image, "seed": 4})
        converted = self.sent(
            "convert", "--source", "local_generate", "--format", "fbx", "--quad", "--force-symmetry",
            "--texture-size", "2048", "--texture-format", "png", "--scale-factor", "0.5",
        )["input"]
        self.assertEqual(converted["options"], {
            "quad": True, "force_symmetry": True, "texture_size": 2048, "texture_format": "png", "scale_factor": 0.5,
        })
        # A plain conversion stays plain: an empty options object would be charged as advanced.
        self.assertNotIn("options", self.sent("convert", "--source", "local_generate", "--format", "fbx")["input"])

    def test_requests_that_would_be_paid_twice_or_refused_are_stopped_before_any_charge(self):
        self.finished("generate", "model.generate")
        self.finished("views", "model.multiview")
        self.finished("edited", "model.multiview_edit")
        local = self.root / "robot.glb"
        local.write_bytes(GLB)
        for flags, code in (
            # Two edits of one view are paid twice and one is lost.
            (["multiview-edit", "--source", "local_views", "--edit", "front=a", "--edit", "front=b"], "invalid_view_edit"),
            (["multiview-edit", "--source", "local_views", "--edit", "top=a"], "invalid_view_edit"),
            # Tripo edits only the original views; an edit of an edit is refused upstream.
            (["multiview-edit", "--source", "local_edited", "--edit", "front=a"], "model_source_incompatible"),
            # Parts and views exist only in the service's own task: a file cannot stand in.
            (["complete", "--file", str(local)], "model_source_requires_task"),
            (["multiview-edit", "--file", str(local), "--edit", "front=a"], "model_source_requires_task"),
            # The generate task would be refused, or a priced option sent where it has no effect.
            (["generate", "--prompt", "茶壶", "--parts"], "conflicting_model_inputs"),
            (["generate", "--prompt", "茶壶", "--no-texture", "--texture-quality", "detailed"], "conflicting_model_inputs"),
            (["generate", "--front", "https://example.test/f.png"], "missing_model_input"),
            (["generate", "--front", "https://example.test/f.png", "--left", "https://example.test/l.png",
              "--prompt", "茶壶"], "conflicting_model_inputs"),
            (["generate", "--source", "local_generate"], "model_source_incompatible"),
            (["convert", "--source", "local_generate", "--format", "fbx", "--force-symmetry"], "conflicting_model_inputs"),
            (["texture", "--source", "local_generate", "--style-image", "https://example.test/s.png"], "conflicting_model_inputs"),
        ):
            with self.subTest(flags=flags), self.assertRaises(AsxError) as caught:
                self.sent(*flags)
            self.assertEqual(caught.exception.code, code)
        self.assertEqual((self.client.uploaded, self.client.submitted), ([], []))

    def test_quote_names_each_surcharge_and_the_units_it_is_multiplied_by(self):
        # Without the breakdown a person cannot tell which option makes a quote dear, or drop it.
        pricing = {"mode": "per_request", "amount": "0.30", "currency": "USD",
                   "surcharges": {"texture_hd": "0.10", "quad": "0.05"}}
        self.client.catalog = [{**MODEL_3D, "pricing": pricing}]
        self.client.quote = lambda body: ({"model": "tripo-h3.1", "charge_amount": "0.45", "pricing": pricing}, "quote")
        args = cli.parser().parse_args(
            ["model", "generate", "--prompt", "茶壶", "--texture-quality", "detailed", "--quad", "--quote"]
        )
        with patch.object(cli, "_client", return_value=self.client):
            quoted, _code = cli.execute(args)
        self.assertEqual(quoted["quote"]["amount_per_task"], "0.45")
        self.assertEqual(quoted["quote"]["surcharges"], {"quad": "0.05", "texture_hd": "0.10"})
        self.assertEqual(quoted["quote"]["base_amount"], "0.30")
        self.assertEqual(self.client.submitted, [])

    def test_quote_of_a_tool_reads_the_price_of_its_own_operation(self):
        # A per_operation entry has no top-level amount: reading it would show no base
        # price, or another operation's, beside a service total that disagrees.
        self.finished("generate", "model.generate")
        self.client.quote = lambda body: (
            {"model": "tripo-tools", "charge_amount": "1.40", "pricing": MODEL_TOOLS["pricing"]}, "quote",
        )
        args = cli.parser().parse_args([
            "model", "texture", "--source", "local_generate", "--texture-quality", "detailed", "--quote",
        ])
        with patch.object(cli, "_client", return_value=self.client):
            quoted, _code = cli.execute(args)
        self.assertEqual(quoted["quote"]["model"], "tripo-tools")
        self.assertEqual(quoted["quote"]["base_amount"], "0.70")
        self.assertEqual(quoted["quote"]["surcharges"], {"texture_hd": "0.70"})
        self.assertEqual(self.client.submitted, [])

    def test_an_unpriced_operation_sends_the_user_to_support_instead_of_a_retry(self):
        # No change to the request can help; suggesting one would only buy a second refusal.
        def refuse(body, key):
            raise AsxError(
                "所选模型尚未为这项功能开放计费，暂不可用；请联系服务支持。", code="model_operation_not_priced",
                http_status=422, details={"operation": "model.uv"}, task_created=False, next_step="contact_support",
            )
        self.finished("generate", "model.generate")
        self.client.submit = refuse
        with self.assertRaises(AsxError) as caught:
            self.sent("uv", "--source", "local_generate")
        error = caught.exception.payload()["error"]
        self.assertEqual((error["task_created"], error["next_step"]), (False, "contact_support"))
        self.assertIn("UV 展开", error["message"])
        self.assertIn("联系服务支持", error["message"])
        self.assertNotIn("重新提交", error["message"])
        self.assertNotIn("next_action_args", error["details"])

    def test_an_unpriced_option_says_how_to_proceed_without_a_retry_of_the_same_request(self):
        def refuse(body, key):
            raise AsxError(
                "所选模型没有为请求中的某个选项定价。", code="model_option_not_priced", http_status=422,
                details={"option": "geometry_detailed"}, task_created=False, next_step="change_request",
            )
        self.client.submit = refuse
        with self.assertRaises(AsxError) as caught:
            self.sent("generate", "--prompt", "茶壶", "--geometry-quality", "detailed")
        error = caught.exception.payload()["error"]
        self.assertEqual((error["task_created"], error["next_step"]), (False, "change_request"))
        self.assertIn("--geometry-quality detailed", error["message"])
        self.assertEqual(error["details"]["next_action_args"], ["models", "--modality", "model"])


    def test_an_unpriced_option_on_an_unconfirmed_retry_points_to_recover_not_a_resubmit(self):
        # Guards a double charge: the earlier attempt may have been accepted, so
        # "not created, change and resubmit" would buy the same model twice.
        error = AsxError(
            "所选模型没有为请求中的某个选项定价。", code="model_option_not_priced", http_status=422,
            details={"option": "geometry_detailed"}, task_created=False, next_step="change_request",
        )
        error.replayed = True
        models3d.explain_unpriced(error)
        payload = error.payload()["error"]
        self.assertNotIn("task_created", payload)
        self.assertIn("task recover", payload["message"])
        self.assertNotIn("next_action_args", payload["details"])

class ModelCLITests(unittest.TestCase):
    setUp = image_e2e.CLIE2ETestCase.setUp
    tearDown = image_e2e.CLIE2ETestCase.tearDown
    run_cli = image_e2e.CLIE2ETestCase.run_cli

    def submissions(self):
        with urlopen(self.base_url + "/__mock__/stats", timeout=5) as response:
            return json.load(response)["data"]["submissions"]

    def test_killed_wait_resumes_the_original_model_without_a_second_generation(self):
        output_dir = self.temp_path / "model"
        process = subprocess.Popen(
            [sys.executable, str(image_e2e.CLI), "model", "generate", "--prompt", "一只陶瓷茶壶",
             "--output-dir", str(output_dir)],
            cwd=image_e2e.ROOT, env=self.environment, text=True, encoding="utf-8",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        watchdog = threading.Timer(30, process.kill)
        watchdog.start()
        try:
            assert process.stderr is not None
            # Stop the command the way a host would, while it is polling the running task.
            polling = any("生成中" in line for line in process.stderr)
        finally:
            process.kill()
            process.communicate(timeout=10)
            watchdog.cancel()
        self.assertTrue(polling, "the command ended before it was waiting on a running task")
        self.assertEqual(list(output_dir.glob("*")), [])

        local = self.run_cli("task", "list", with_credentials=False)["tasks"][0]
        self.assertEqual(local["task_type"], "model.generate")
        resumed = self.run_cli("wait", local["local_id"])
        self.assertTrue(resumed["ok"])
        self.assertEqual(resumed["task_id"], local["task_id"])
        model_path, preview_path = (Path(value) for value in resumed["files"])
        self.assertEqual([item["path"] for item in resumed["models"]], [str(model_path)])
        self.assertEqual([item["path"] for item in resumed["images"]], [str(preview_path)])
        self.assertTrue(model_path.is_absolute() and preview_path.is_absolute())
        self.assertEqual(model_path.suffix, ".glb")
        self.assertEqual(model_path.read_bytes(), GLB)
        self.assertEqual(self.submissions(), 1)
        recent = self.run_cli("recent", "--modality", "model", with_credentials=False)["artifacts"]
        self.assertEqual([(item["kind"], item["path"]) for item in recent], [("model", str(model_path))])
        assets = self.run_cli("asset", "list", local["task_id"], with_credentials=False)["assets"]
        self.assertEqual([item["remote_index"] for item in assets], [0, 1])

    def test_a_download_that_is_not_the_file_the_service_stored_is_a_download_failure_not_a_model(self):
        for marker in ("[截断模型]", "[非模型文件]"):
            with self.subTest(marker=marker):
                code, output_dir = "incomplete_model_file", self.temp_path / marker
                submitted = self.run_cli(
                    "model", "generate", "--prompt", f"一只陶瓷茶壶 {marker}", "--detach",
                    "--output-dir", str(output_dir),
                )
                self.run_cli("task", "status", submitted["local_id"], "--refresh")
                failed = self.run_cli(
                    "task", "status", submitted["local_id"], "--refresh", expected_returncode=4,
                )["task"]
                self.assertEqual(failed["status"], "succeeded")
                self.assertFalse(failed["ok"])
                self.assertEqual(failed["download_status"], "failed")
                self.assertEqual((failed["error"]["code"], failed["error"]["phase"]), (code, "download"))
                self.assertEqual((failed["files"], failed["models"]), ([], []))
                self.assertEqual(list(output_dir.glob("*")), [])
                self.assertEqual(failed["next_action_args"], ["wait", submitted["local_id"]])
        self.assertEqual(self.submissions(), 2)

    def test_four_views_are_saved_as_images_named_by_view_and_a_splat_as_its_own_file(self):
        # A view set saved as models, or a splat refused for lacking a signature, loses a paid result.
        image = "https://example.test/cat.png"
        views = self.run_cli("model", "multiview", "--image", image, "--output-dir", str(self.temp_path / "views"))
        self.assertTrue(views["ok"])
        self.assertEqual(
            sorted(Path(path).name.rsplit("-", 1)[1] for path in views["files"]),
            ["back.png", "front.png", "left.png", "right.png"],
        )
        self.assertEqual(len(views["images"]), 4)
        self.assertEqual(views["models"], [])
        edited = self.run_cli(
            "model", "multiview-edit", "--source", views["local_id"], "--edit", "front=戴上帽子",
            "--output-dir", str(self.temp_path / "edited"),
        )
        self.assertEqual(len(edited["files"]), 4)
        sent = self.run_cli("history", "--limit", "1")["tasks"][0]["input"]
        self.assertEqual(sent["source"], {"task_id": views["task_id"]})

        splat = self.run_cli("model", "splat", "--image", image, "--output-dir", str(self.temp_path / "splat"))
        self.assertTrue(splat["ok"])
        (path,) = (Path(value) for value in splat["files"])
        self.assertEqual((path.suffix, path.read_bytes()), (".splat", SPLAT))
        self.assertEqual(splat["models"][0]["format"], "splat")
        again = self.run_cli("wait", splat["local_id"])
        self.assertEqual(again["timings"]["asset_downloads"][0]["source"], "local_cache")
        self.assertEqual(self.submissions(), 3)

    def finished_model(self, prompt):
        """A generated model this machine knows as succeeded, to serve as a follow-up's source."""
        submitted = self.run_cli(
            "model", "generate", "--prompt", prompt, "--detach", "--output-dir", str(self.temp_path / "source"),
        )
        self.run_cli("task", "status", submitted["local_id"], "--refresh")
        self.run_cli("task", "status", submitted["local_id"], "--refresh")
        return submitted["local_id"]

    def test_a_local_model_is_uploaded_once_as_a_model_and_its_rig_can_be_animated(self):
        # A local file must reach the service as a model upload named by file_id in one
        # paid task, and the documented way to animate it is through that rig task.
        source = self.temp_path / "robot.glb"
        source.write_bytes(GLB)
        rigged = self.run_cli(
            "model", "rig", "--file", str(source), "--detach", "--output-dir", str(self.temp_path / "rig"),
        )
        sent = self.run_cli("history", "--limit", "1")["tasks"][0]
        self.assertEqual(sent["id"], rigged["task_id"])
        self.assertEqual(set(sent["input"]["source"]), {"file_id"})
        with urlopen(f"{self.base_url}/__mock__/files/{sent['input']['source']['file_id']}", timeout=5) as response:
            self.assertEqual(response.read(), GLB)
        self.run_cli("task", "status", rigged["local_id"], "--refresh")
        self.assertTrue(self.run_cli("task", "status", rigged["local_id"], "--refresh")["task"]["ok"])

        animated = self.run_cli(
            "model", "animate", "--from-task", rigged["local_id"], "--animation", "preset:walk", "--detach",
        )
        sent = self.run_cli("history", "--limit", "1")["tasks"][0]
        self.assertEqual((sent["id"], sent["input"]["source"]), (animated["task_id"], {"task_id": rigged["task_id"]}))
        with urlopen(self.base_url + "/__mock__/stats", timeout=5) as response:
            stats = json.load(response)["data"]
        self.assertEqual((stats["uploads"], stats["submissions"]), (1, 2))

    def test_unriggable_answer_is_a_successful_result_without_files(self):
        # "Not riggable" is the answer that was asked for; reporting it as a failed or
        # empty task would make an agent retry a check that already ran.
        source = self.finished_model("一只陶瓷茶壶 [不可绑定]")
        submitted = self.run_cli("model", "rig-check", "--from-task", source, "--detach")
        self.run_cli("task", "status", submitted["local_id"], "--refresh")
        answer = {"riggable": False, "recommended_rig_type": None}
        waited = self.run_cli("wait", submitted["local_id"])
        refreshed = self.run_cli("task", "status", submitted["task_id"], "--refresh")["task"]
        polled = self.run_cli("task", "poll", submitted["local_id"])["tasks"][0]
        for payload in (waited, refreshed, polled):
            self.assertTrue(payload["ok"])
            self.assertEqual((payload["status"], payload["rig_check"], payload["files"]), ("succeeded", answer, []))
            self.assertNotIn("error", payload)
            self.assertNotIn("next_action_args", payload)
        saved = self.run_cli("task", "status", submitted["local_id"], with_credentials=False)["task"]
        self.assertEqual(saved["rig_check"], answer)
        self.assertEqual(self.run_cli("history", "--limit", "1")["tasks"][0]["result"]["data"], answer)
        recent = self.run_cli("recent", "--query", submitted["task_id"], with_credentials=False)
        self.assertEqual(recent["artifacts"], [])
        self.assertEqual(self.submissions(), 2)

    def test_a_conversion_is_delivered_in_whatever_shape_the_service_stored(self):
        # A 3MF archive this script's own check could not read was refused although it was
        # the complete, paid result. Only a download that differs from the stored file fails.
        for marker, content in (("[未知形态]", MODEL_ZIP[:-8]), ("[图片形态]", PNG)):
            with self.subTest(marker=marker):
                source = self.finished_model(f"一只陶瓷茶壶 {marker}")
                submitted = self.run_cli(
                    "model", "convert", "--from-task", source, "--format", "3mf", "--detach",
                    "--output-dir", str(self.temp_path / marker),
                )
                self.run_cli("task", "status", submitted["local_id"], "--refresh")
                task = self.run_cli("task", "status", submitted["local_id"], "--refresh")["task"]
                self.assertTrue(task["ok"])
                model_path = Path(task["models"][0]["path"])
                self.assertEqual((model_path.suffix, model_path.read_bytes()), (".3mf", content))
                self.assertEqual(task["models"][0]["format"], "3mf")
                self.assertNotIn(str(model_path), [item["path"] for item in task["images"]])
                # The saved file stays a model for a later run, so it is not downloaded again.
                again = self.run_cli("wait", submitted["local_id"])
                self.assertEqual([item["path"] for item in again["models"]], [str(model_path)])
                self.assertEqual(again["timings"]["asset_downloads"][0]["source"], "local_cache")

    def test_truncated_fbx_or_archive_conversion_is_a_download_failure_not_a_model(self):
        def converted(source, output_format, expected_returncode=0):
            output_dir = self.temp_path / f"{source}-{output_format}"
            submitted = self.run_cli(
                "model", "convert", "--from-task", source, "--format", output_format, "--detach",
                "--output-dir", str(output_dir),
            )
            self.run_cli("task", "status", submitted["local_id"], "--refresh")
            task = self.run_cli(
                "task", "status", submitted["local_id"], "--refresh", expected_returncode=expected_returncode,
            )["task"]
            return task, submitted["local_id"], output_dir

        whole = self.finished_model("一只陶瓷茶壶")
        cut = self.finished_model("一只陶瓷茶壶 [截断后续]")
        for output_format, content, suffix in (("fbx", FBX, ".fbx"), ("obj", MODEL_ZIP, ".zip")):
            with self.subTest(format=output_format):
                # The same conversion is delivered when it arrives whole, kept as the
                # service sent it, so the refusal below is about the missing bytes.
                delivered, _local_id, _output_dir = converted(whole, output_format)
                model_path, preview_path = (Path(value) for value in delivered["files"])
                self.assertEqual((model_path.suffix, model_path.read_bytes()), (suffix, content))
                self.assertEqual([item["path"] for item in delivered["models"]], [str(model_path)])
                self.assertEqual([item["path"] for item in delivered["images"]], [str(preview_path)])

                failed, local_id, output_dir = converted(cut, output_format, expected_returncode=4)
                self.assertEqual(failed["status"], "succeeded")
                self.assertFalse(failed["ok"])
                self.assertEqual(failed["download_status"], "failed")
                self.assertEqual(
                    (failed["error"]["code"], failed["error"]["phase"]), ("incomplete_model_file", "download"),
                )
                self.assertEqual((failed["files"], failed["models"]), ([], []))
                self.assertEqual(list(output_dir.glob("*")), [])
                self.assertEqual(failed["next_action_args"], ["wait", local_id])
        # An FBX or an archive is listed as a model although its media type is application/*.
        recent = self.run_cli("recent", "--modality", "model", with_credentials=False)["artifacts"]
        self.assertEqual({item["kind"] for item in recent}, {"model"})
        self.assertEqual(sorted(Path(item["path"]).suffix for item in recent), [".fbx", ".glb", ".glb", ".zip"])
        self.assertEqual(self.submissions(), 6)


if __name__ == "__main__":
    unittest.main()
