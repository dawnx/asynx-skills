from __future__ import annotations

import base64
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, cast
from urllib.request import Request, urlopen

from PIL import Image  # type: ignore[import-not-found]

ROOT = Path(__file__).parents[1]
CLI = ROOT / "skills" / "asynx" / "scripts" / "asynx.py"
SERVER = ROOT / "tests" / "mock_asynx_server.py"
sys.path.insert(0, str(ROOT))

VALID_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class CLIE2ETestCase(unittest.TestCase):
    def setUp(self) -> None:
        # Every process runs inside the temporary directory: the default output
        # directory is relative to the working directory, not to the repository.
        self.temporary = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temporary.name)
        self.server = subprocess.Popen(
            [sys.executable, str(SERVER), "--port", "0"],
            cwd=self.temp_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True, encoding="utf-8",
        )
        assert self.server.stdout is not None
        self.base_url = self.server.stdout.readline().strip()
        if not self.base_url:
            stderr = self.server.stderr.read() if self.server.stderr else ""
            self.fail(f"Mock Asynx 服务启动失败：{stderr}")
        self.environment = os.environ.copy()
        self.environment.update(
            {
                "ASYNX_API_KEY": "asx-mock-test",
                "ASYNX_BASE_URL": self.base_url,
                "ASYNX_CONFIG_PATH": str(self.temp_path / "config.json"),
                "ASYNX_STATE_PATH": str(self.temp_path / "state.db"),
                "ASYNX_CACHE_PATH": str(self.temp_path / "models.json"),
            }
        )

    def tearDown(self) -> None:
        self.server.terminate()
        try:
            self.server.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.server.kill()
            self.server.wait(timeout=3)
        if self.server.stdout is not None:
            self.server.stdout.close()
        if self.server.stderr is not None:
            self.server.stderr.close()
        self.temporary.cleanup()

    def run_cli(
        self, *arguments: str, with_credentials: bool = True, expected_returncode: int = 0
    ) -> dict[str, Any]:
        environment = self.environment.copy()
        if not with_credentials:
            environment.pop("ASYNX_API_KEY", None)
            environment.pop("ASYNX_BASE_URL", None)
        result = subprocess.run(
            [sys.executable, str(CLI), *arguments],
            cwd=self.temp_path,
            env=environment,
            text=True, encoding="utf-8",
            capture_output=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(
            result.returncode, expected_returncode,
            msg=f"stderr:\n{result.stderr}\nstdout:\n{result.stdout}",
        )
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError:
            self.fail(f"CLI stdout 不是单个 JSON 对象：{result.stdout!r}")
        self.assertIsInstance(payload, dict)
        return cast(dict[str, Any], payload)

    def poll_until_finished(self, batch_id: str) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for _attempt in range(10):
            result = self.run_cli("batch", "poll", batch_id, "--limit", "2")
            if result["batch"]["status"] in {"completed", "canceled"}:
                return result
        self.fail(f"批次未在预期轮询次数内完成：{result}")

    def test_uploaded_file_and_public_request_share_idempotency_after_a_lost_reply(self) -> None:
        source = self.temp_path / "reference.png"
        source.write_bytes(VALID_PNG)
        upload = self.run_cli("file", "upload", str(source), "--purpose", "vision")
        body = {"task_type": "image.generate", "input": {
            "prompt": "[断线测试] 原请求继续", "reference_images": [upload["file_id"]],
            "quality": "custom-quality", "extra": {"new_field": False},
        }}
        request = self.temp_path / "request.json"
        request.write_text(json.dumps(body), encoding="utf-8")
        arguments = ("task", "submit", "--request-file", str(request), "--idempotency-key", "public-request-001", "--detach")
        first = self.run_cli(*arguments)
        second = self.run_cli(*arguments)
        self.assertEqual(first["task_id"], second["task_id"])
        task = self.run_cli("history", "--limit", "1")["tasks"][0]
        self.assertEqual(task["input"], body["input"])
        with urlopen(f"{self.base_url}/__mock__/stats", timeout=5) as response:
            stats = json.load(response)["data"]
        self.assertEqual((stats["tasks"], stats["uploads"]), (1, 1))

    def test_keep_reference_original_reaches_submission(self) -> None:
        source = self.temp_path / "source.png"
        source.write_bytes(VALID_PNG)

        submitted = self.run_cli(
            "generate",
            "--prompt",
            "保留参考图编码",
            "--reference",
            str(source),
            "--keep-reference-original",
            "--detach",
        )
        history = self.run_cli("history", "--limit", "1")
        task = history["tasks"][0]

        self.assertEqual(task["id"], submitted["task_id"])
        # The service received a file ID, and the file holds the original bytes.
        reference = task["input"]["reference_images"][0]
        with urlopen(f"{self.base_url}/__mock__/files/{reference}", timeout=5) as response:
            self.assertEqual(response.read(), VALID_PNG)

    def test_file_the_service_no_longer_has_is_uploaded_again_without_a_second_task(self) -> None:
        # A recorded upload can vanish before its stated expiry; the paid request
        # must then go through once, not fail and not run twice.
        source = self.temp_path / "source.png"
        source.write_bytes(VALID_PNG)
        arguments = ("generate", "--prompt", "参考图已过期", "--reference", str(source), "--detach")
        first = self.run_cli(*arguments)
        with urlopen(Request(f"{self.base_url}/__mock__/expire-files", method="POST"), timeout=5):
            pass

        second = self.run_cli(*arguments)

        self.assertNotEqual(second["task_id"], first["task_id"])
        with urlopen(f"{self.base_url}/__mock__/stats", timeout=5) as response:
            stats = json.load(response)["data"]
        self.assertEqual((stats["tasks"], stats["uploads"]), (2, 2))

    def test_doctor_verify_uses_configured_mock_api(self) -> None:
        result = self.run_cli("doctor", "--verify")

        self.assertTrue(result["verification"]["ok"])
        self.assertGreaterEqual(result["verification"]["image_model_count"], 1)

    def test_explicit_quality_values_reach_generate_and_edit_unchanged(self) -> None:
        source = self.temp_path / "source.png"
        source.write_bytes(VALID_PNG)
        cases = [("generate", quality) for quality in ("low", "medium", "high", "xhigh", "max", "auto")]
        cases.append(("edit", "max"))
        for operation, quality in cases:
            with self.subTest(operation=operation, quality=quality):
                image_options = ["--image", str(source)] if operation == "edit" else []
                submitted = self.run_cli(
                    operation, "--prompt", f"显式质量 {quality}",
                    "--model", "gpt-image-2.5-sunburst",
                    "--quality", quality, *image_options, "--detach",
                    "--output-dir", str(self.temp_path / "outputs"),
                )
                self.run_cli("task", "poll", submitted["task_id"])
                finished = self.run_cli("task", "poll", submitted["task_id"])
                self.assertEqual(finished["tasks"][0]["status"], "succeeded")
                remote = self.run_cli("history", "--limit", "1")["tasks"][0]
                self.assertEqual(remote["id"], submitted["task_id"])
                self.assertEqual(remote["task_type"], f"image.{operation}")
                self.assertEqual(remote["input"]["quality"], quality)

    def test_rejected_quality_fails_without_assets_and_releases_billing(self) -> None:
        output_dir = self.temp_path / "rejected"
        failed = self.run_cli(
            "generate", "--prompt", "旧质量参数不能被 mock 静默接受",
            "--model", "gpt-image-2.5-sunburst",
            "--quality", "standard", "--output-dir", str(output_dir),
            expected_returncode=4,
        )

        self.assertFalse(failed["ok"])
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"]["code"], "provider_request_rejected")
        # The service's explanation is shown; its developer text names upstream details.
        self.assertEqual(failed["error"]["next_step"], "change_request")
        self.assertIn("提示词", failed["error"]["message"])
        self.assertNotIn("Supported values", failed["error"]["message"])
        self.assertEqual(failed["billing"]["status"], "released")
        self.assertEqual(failed["billing"]["captured_amount"], "0.00000000")
        self.assertEqual(failed["billing"]["released_amount"], "0.01000000")
        self.assertEqual(list(output_dir.glob("*")), [])
        assets = self.run_cli("asset", "list", failed["task_id"], with_credentials=False)
        self.assertEqual(assets["assets"], [])
        remote = self.run_cli("history", "--limit", "1")["tasks"][0]
        self.assertEqual(remote["input"]["quality"], "standard")
        self.assertIsNone(remote["result"])

    def test_batch_quality_is_inherited_and_per_item_override_is_preserved(self) -> None:
        output_dir = self.temp_path / "batch-quality"
        created = self.run_cli(
            "batch", "create", "--prompt", "批次默认质量",
            "--model", "gpt-image-2.5-sunburst",
            "--quality", "max", "--output-dir", str(output_dir),
        )
        batch_id = created["batch"]["id"]
        self.run_cli("batch", "add", batch_id, "--prompt", "追加时继承质量")
        self.run_cli(
            "batch", "add", batch_id, "--prompt", "本次覆盖质量", "--quality", "xhigh"
        )
        self.run_cli("batch", "add", batch_id, "--prompt", "仍然继承批次质量")

        finished = self.poll_until_finished(batch_id)
        self.assertEqual(finished["batch"]["status"], "completed")
        self.assertEqual(len(list(output_dir.glob("*.png"))), 4)
        history = self.run_cli("history", "--limit", "10")
        qualities = {
            task["input"]["prompt"]: task["input"]["quality"]
            for task in history["tasks"]
            if task["metadata"].get("asx_batch_id") == batch_id
        }
        self.assertEqual(qualities, {
            "批次默认质量": "max",
            "追加时继承质量": "max",
            "本次覆盖质量": "xhigh",
            "仍然继承批次质量": "max",
        })

    def test_local_task_commands_resume_detached_submission(self) -> None:
        submitted = self.run_cli("generate", "--prompt", "本地账本任务", "--detach")
        local_id = submitted["local_id"]
        task_id = submitted["task_id"]

        snapshot = self.run_cli("task", "status", local_id, with_credentials=False)
        self.assertEqual(snapshot["task"]["task_id"], task_id)
        self.assertEqual(snapshot["task"]["status"], "queued")

        polled = self.run_cli("task", "poll", local_id)
        self.assertEqual(polled["tasks"][0]["status"], "running")
        recovered = self.run_cli("task", "recover")
        self.assertEqual(recovered["tasks"][0]["status"], "succeeded")

        assets = self.run_cli("asset", "list", task_id, with_credentials=False)
        self.assertEqual(len(assets["assets"]), 1)
        self.assertFalse(assets["assets"][0]["state"] in {"missing", "deleted"})

        listed = self.run_cli("task", "list", "--status", "succeeded", with_credentials=False)
        self.assertTrue(any(item["local_id"] == local_id for item in listed["tasks"]))

    def test_wait_completes_detached_local_task(self) -> None:
        submitted = self.run_cli("generate", "--prompt", "等待本地任务完成", "--detach")

        waited = self.run_cli("wait", submitted["task_id"])

        self.assertEqual(waited["status"], "succeeded")
        self.assertEqual(len(waited["files"]), 1)

    def test_edit_inherits_ratio_and_refresh_delivers_without_resubmission(self) -> None:
        source = self.temp_path / "portrait.png"
        Image.new("RGB", (120, 180), "red").save(source)
        submitted = self.run_cli(
            "edit", "--image", str(source), "--prompt", "换成蓝色", "--detach",
            "--output-dir", str(self.temp_path / "edited"),
        )
        running = self.run_cli("task", "status", submitted["local_id"], "--refresh")
        self.assertEqual(running["task"]["status"], "running")
        completed = self.run_cli("task", "status", submitted["task_id"], "--refresh")
        self.assertEqual(completed["task"]["download_status"], "downloaded")
        self.assertEqual(len(completed["task"]["images"]), 1)
        history = self.run_cli("history", "--limit", "10")["tasks"]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["input"]["aspect_ratio"], "2:3")

    def test_batch_refresh_does_not_advance_queue_and_returns_downloads(self) -> None:
        created = self.run_cli(
            "batch", "create", "--prompt", "仅查询已提交任务", "--total", "3", "--limit", "1",
            "--output-dir", str(self.temp_path / "batch"),
        )
        batch_id = created["batch"]["id"]
        self.run_cli("batch", "pause", batch_id)
        refreshed = self.run_cli("batch", "status", batch_id, "--refresh")["batch"]
        self.assertEqual(refreshed["status"], "paused")
        self.assertEqual(refreshed["counts"].get("pending"), 2)
        self.assertEqual(len(refreshed["files"]), 1)
        self.assertEqual(len(refreshed["images"]), 1)
        self.assertEqual(len(self.run_cli("history", "--limit", "10")["tasks"]), 1)

    def test_wait_reuses_deterministic_asset_path(self) -> None:
        generated = self.run_cli("generate", "--prompt", "重复等待测试")
        first = generated["files"]
        second = self.run_cli("wait", generated["task_id"])
        self.assertEqual(second["files"], first)
        self.assertEqual(len(list(Path(first[0]).parent.glob("*.png"))), 1)

    def test_generation_edit_and_recovery_return_dimensions_without_extra_queries(self) -> None:
        generated = self.run_cli(
            "generate", "--prompt", "生成竖版图片", "--aspect-ratio", "2:3",
            "--output-dir", str(self.temp_path / "outputs"),
        )
        edited = self.run_cli(
            "edit", "--from-task", generated["task_id"], "--prompt", "换个颜色",
            "--aspect-ratio", "2:3", "--output-dir", str(self.temp_path / "outputs"),
        )
        waited = self.run_cli("wait", edited["task_id"])
        polled = self.run_cli("task", "poll", edited["task_id"])["tasks"][0]
        for result in (generated, edited, waited, polled):
            self.assertTrue(result["ok"])
            self.assertNotIn("next_action", result)
            self.assertEqual(result["images"][0]["path"], result["files"][0])
            # The mock deliberately returns a square PNG for the portrait request.
            self.assertEqual((result["images"][0]["width"], result["images"][0]["height"]), (1, 1))
            self.assertEqual(result["images"][0]["format"], "png")
            self.assertEqual(result["warnings"][0]["code"], "aspect_ratio_mismatch")
            self.assertEqual(result["warnings"][0]["requested_aspect_ratio"], "2:3")
        history = self.run_cli("history", "--limit", "10")
        self.assertEqual(len(history["tasks"]), 2)

    def test_local_artifact_index_supports_recent_query_and_edit_from_task(self) -> None:
        generated = self.run_cli("generate", "--prompt", "可编辑的机械键盘")
        task_id = generated["task_id"]

        recent = self.run_cli(
            "recent",
            "--query",
            "机械键盘",
            "--limit",
            "5",
            with_credentials=False,
        )
        self.assertEqual(len(recent["artifacts"]), 1)
        self.assertEqual(recent["artifacts"][0]["task_id"], task_id)
        self.assertFalse(recent["artifacts"][0]["missing"])

        edited = self.run_cli(
            "edit",
            "--prompt",
            "改成深蓝色",
            "--from-task",
            task_id,
        )
        self.assertEqual(edited["status"], "succeeded")
        self.assertEqual(len(edited["files"]), 1)
        history = self.run_cli("history", "--limit", "2")
        # Neither request named a model or a quality: the service chose the model,
        # and the Skill sent no quality of its own.
        self.assertEqual(
            {task["task_type"]: (task["model"], task["input"].get("quality")) for task in history["tasks"]},
            {
                "image.generate": ("gpt-image-2.5-sunburst", None),
                "image.edit": ("gpt-image-2.5-sunburst", None),
            },
        )

    def test_recent_query_matches_the_prompt_not_the_reference_images(self) -> None:
        # Stored requests also name their reference images, so searching the
        # whole request turned those characters into hits for ordinary words.
        generated = self.run_cli("generate", "--prompt", "黄铜台灯")
        encoded = "https://images.example/brass-lamp-reference.png"
        with contextlib.closing(sqlite3.connect(self.temp_path / "state.db")) as ledger:
            request = json.loads(ledger.execute("SELECT request_json FROM tasks").fetchone()[0])
            request["input"]["reference_images"] = [encoded]
            ledger.execute("UPDATE tasks SET request_json = ?", (json.dumps(request),))
            ledger.commit()

        by_prompt = self.run_cli("recent", "--query", "台灯", with_credentials=False)
        by_reference = self.run_cli("recent", "--query", "brass-lamp", with_credentials=False)
        # A word in a parent directory ("Application Support") used to match every result.
        by_parent_directory = self.run_cli(
            "recent", "--query", self.temp_path.name, with_credentials=False
        )

        self.assertEqual(
            [item["task_id"] for item in by_prompt["artifacts"]], [generated["task_id"]]
        )
        self.assertEqual(by_reference["artifacts"], [])
        self.assertIn(self.temp_path.name, generated["files"][0])
        self.assertEqual(by_parent_directory["artifacts"], [])

    def test_real_cli_processes_resume_append_edit_cancel_and_history(self) -> None:
        source = self.temp_path / "source.png"
        source.write_bytes(VALID_PNG)

        fast = self.run_cli("generate", "--prompt", "快速路径", "--detach")
        self.assertEqual(fast["model"], "gpt-image-2.5-sunburst")
        self.assertIn("prepare_seconds", fast["timings"])
        self.assertIn("submit_seconds", fast["timings"])

        recovered_reference = self.run_cli(
            "generate",
            "--prompt",
            "参考该图片的风格生成新图",
            "--reference",
            str(source),
            "--detach",
        )
        self.assertEqual(recovered_reference["status"], "queued")

        output_dir = self.temp_path / "generated"
        created = self.run_cli(
            "batch",
            "create",
            "--prompt",
            "[断线测试] 城市夜景",
            "--model",
            "gpt-image-2",
            "--total",
            "3",
            "--limit",
            "1",
            "--output-dir",
            str(output_dir),
        )
        batch_id = created["batch"]["id"]
        self.assertEqual(created["batch"]["submitted_now"], 1)

        added = self.run_cli(
            "batch",
            "add",
            batch_id,
            "--total",
            "2",
            "--prompt",
            "雨夜城市",
            "--limit",
            "1",
        )
        self.assertEqual(added["batch"]["total"], 5)

        local_status = self.run_cli("batch", "status", batch_id, "--items", with_credentials=False)
        self.assertEqual(local_status["batch"]["total"], 5)

        finished = self.poll_until_finished(batch_id)
        self.assertEqual(finished["batch"]["status"], "completed")
        self.assertEqual(len(list(output_dir.glob("*.png"))), 5)

        edit_output = self.temp_path / "edited"
        edit = self.run_cli(
            "batch",
            "create",
            "--operation",
            "edit",
            "--prompt",
            "替换为白色背景",
            "--image",
            str(source),
            "--model",
            "gpt-image-2",
            "--total",
            "1",
            "--output-dir",
            str(edit_output),
        )
        edit_id = edit["batch"]["id"]
        self.poll_until_finished(edit_id)
        self.assertEqual(len(list(edit_output.glob("*.png"))), 1)

        canceled = self.run_cli(
            "batch",
            "create",
            "--prompt",
            "需要取消的批次",
            "--total",
            "2",
            "--limit",
            "1",
        )
        cancel_id = canceled["batch"]["id"]
        canceled = self.run_cli("batch", "cancel", cancel_id)
        self.assertEqual(canceled["batch"]["status"], "canceled")

        batches = self.run_cli("batch", "list", with_credentials=False)
        self.assertEqual(len(batches["batches"]), 3)
        history = self.run_cli("history", "--limit", "20")
        self.assertEqual(len(history["tasks"]), 9)
        # No request named a quality, so none carries one, whichever model ran.
        for task in history["tasks"]:
            self.assertIsNone(task["input"].get("quality"), task["model"])
        self.assertEqual(
            {task["model"] for task in history["tasks"]},
            {"gpt-image-2.5-sunburst", "gpt-image-2"},
        )
        recovered = next(
            task
            for task in history["tasks"]
            if task["id"] == recovered_reference["task_id"]
        )
        self.assertEqual(recovered["input"]["prompt"], "参考该图片的风格生成新图")
        self.assertEqual(len(recovered["input"]["reference_images"]), 1)
        self.assertTrue(recovered["input"]["reference_images"][0].startswith("file_"))

        with urlopen(f"{self.base_url}/__mock__/stats", timeout=5) as response:
            stats = json.load(response)["data"]
        self.assertEqual(stats["tasks"], 9)
        self.assertGreaterEqual(stats["idempotent_replays"], 1)
        # Only an edit reads the catalog, for the size tier of the model it runs on;
        # the cached catalog serves every later one.
        self.assertEqual(stats["model_requests"], 1)


if __name__ == "__main__":
    unittest.main()
