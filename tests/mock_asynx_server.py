"""用于 asynx skill 端到端测试的本地 Mock Asynx 服务。"""

from __future__ import annotations

import argparse
import base64
import io
import json
import secrets
import socket
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from typing import Any
from urllib.parse import parse_qs, urlsplit

from audio_fixtures import audio_result
from local_http import LocalHTTPServer

API_KEY = "asx-mock-test"
SUNBURST_QUALITIES = ("low", "medium", "high", "xhigh", "max", "auto")
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
# A small MP4 container fixture for transport tests, not a playable movie.
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00isommp42" + b"\x00\x00\x00\x0cmdatTEST"
# A minimal binary glTF container for transport tests, not a renderable model:
# magic, version 2, total length (little-endian uint32), then one JSON chunk.
_GLB_JSON = b'{"asset":{"version":"2.0"}} '
GLB = (
    b"glTF" + (2).to_bytes(4, "little") + (20 + len(_GLB_JSON)).to_bytes(4, "little")
    + len(_GLB_JSON).to_bytes(4, "little") + b"JSON" + _GLB_JSON
)
# A binary FBX header for transport tests, not a loadable scene.
FBX = b"Kaydara FBX Binary  \x00\x1a\x00" + (7400).to_bytes(4, "little") + bytes(13)
# A Gaussian splat has no signature; the service declares it as generic binary.
SPLAT = bytes(range(32)) * 4
VIEWS = ("front", "left", "back", "right")


def _archive() -> bytes:
    # A conversion delivered as an archive holding the model. ZipInfo's fixed
    # entry date keeps the bytes identical in the server and the test process.
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(zipfile.ZipInfo("model.obj"), "v 0 0 0\n")
    return buffer.getvalue()


MODEL_ZIP = _archive()


def _model3d(name: str, *task_types: str, pricing: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "modality": "model",
        "task_types": list(task_types),
        "capabilities": {"task_types": list(task_types)},
        "pricing": pricing or {"mode": "per_request", "amount": "0.20000000", "currency": "CREDITS"},
    }


MODEL_3D = _model3d("tripo-h3.1", "model.generate")
# Every operation other than generation, as the one tools entry publishes them.
MODEL_TOOL_TASK_TYPES = (
    "model.convert", "model.rig_check", "model.rig", "model.retarget", "model.texture",
    "model.retopology", "model.uv", "model.segment", "model.complete", "model.multiview",
    "model.multiview_edit", "model.splat",
)
# The tools entry prices each operation on its own.
MODEL_TOOLS = _model3d("tripo-tools", *MODEL_TOOL_TASK_TYPES, pricing={
    "mode": "per_operation", "currency": "CREDITS",
    "operations": {
        task_type: {"amount": "0.20"} for task_type in MODEL_TOOL_TASK_TYPES
    } | {
        "model.texture": {"amount": "0.70", "surcharges": {"texture_hd": "0.70", "texture_8k": "1.40"}},
        "model.retopology": {"amount": "2.45", "surcharges": {"quad": "0.35"}},
        "model.retarget": {"amount": "0.70"},
    },
})
# Generation is its own entry; the other operations share the tools entry.
MODELS_3D = [MODEL_3D, MODEL_TOOLS]


def _model_file(task: dict[str, Any]) -> tuple[bytes, str]:
    """The file a 3D task delivers: GLB unless its request names another format."""
    if task["task_type"] == "model.splat":
        return SPLAT, "application/octet-stream"
    output = task["input"].get("output")
    requested = output["formats"][0] if isinstance(output, dict) and output.get("formats") else "glb"
    if requested == "glb":
        return GLB, "model/gltf-binary"
    if requested == "fbx":
        return FBX, "application/vnd.autodesk.fbx"
    if "[未知形态]" in task["markers"]:
        # A whole file as the service stored it, in a shape this script cannot read.
        return MODEL_ZIP[:-8], "model/3mf"
    if "[图片形态]" in task["markers"]:
        # A whole file as the service stored it, whose bytes look like an image.
        return PNG, "model/3mf"
    # Any other conversion arrives as an archive holding the model.
    return MODEL_ZIP, "application/zip"


_FILE_ID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_IMAGE_SIGNATURES = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"RIFF")
# Model uploads are typed by extension and otherwise left for the provider to judge.
_MODEL_EXTENSIONS = (".glb", ".fbx", ".obj", ".stl")
MAX_MODEL_UPLOAD_BYTES = 150_000_000


def _model_source_file_id(body: dict[str, Any]) -> str | None:
    task_input = body.get("input") if isinstance(body.get("input"), dict) else {}
    source = task_input.get("source")
    file_id = source.get("file_id") if isinstance(source, dict) else None
    return file_id if isinstance(file_id, str) else None


def _file_ids(body: dict[str, Any]) -> list[str]:
    """File IDs a submission names in its image source fields."""
    task_input: dict[str, Any] = body["input"] if isinstance(body.get("input"), dict) else {}
    sources: list[Any] = [
        *(task_input.get("reference_images") or []), *(task_input.get("images") or []),
        task_input.get("mask"), task_input.get("markup"), task_input.get("image"),
        *(item.get("url") for item in task_input.get("inputs") or [] if item.get("type") == "image"),
    ]
    return [source for source in sources if isinstance(source, str) and source.startswith("file_")]


def _uploaded_parts(raw: bytes, content_type: str) -> dict[str, tuple[bytes, str | None]]:
    """Each multipart part by name: its content and its filename, if any."""
    boundary = content_type.partition("boundary=")[2].strip('"').encode("ascii")
    parts: dict[str, tuple[bytes, str | None]] = {}
    for part in raw.split(b"--" + boundary):
        headers, separator, content = part.partition(b"\r\n\r\n")
        disposition = headers.decode("latin-1")
        name = disposition.partition('name="')[2].partition('"')[0]
        filename = disposition.partition('filename="')[2].partition('"')[0] if "filename=" in disposition else None
        if separator and name:
            parts[name] = (content.removesuffix(b"\r\n"), filename)
    return parts


def _default_model(body: dict[str, Any]) -> str:
    """The service's configured default for a request that names no model."""
    task_type = str(body.get("task_type") or "")
    task_input = body.get("input") if isinstance(body.get("input"), dict) else {}
    if task_type.startswith("video."):
        return "MiniMax-H3"
    if task_type == "audio.speech":
        return "eleven-multilingual-v2"
    if task_type == "audio.sound_effect":
        return "eleven-sound-effects-v2"
    if task_type.startswith("image.") and task_input.get("output_format") in {"svg", "gif"}:
        return "gpt-image-2.6-sunburst"
    return "gpt-image-2.5-sunburst"


def _model(name: str, *, mask: bool) -> dict[str, Any]:
    return {
        "name": name,
        "modality": "image",
        "task_types": ["image.generate", "image.edit"],
        "capabilities": {"task_types": ["image.generate", "image.edit"]},
        "pricing": {"mode": "per_request", "amount": "0.01000000", "currency": "CREDITS"},
        "official_discount_percent": None,
    }


class MockState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.tasks: dict[str, dict[str, Any]] = {}
        self.files: dict[str, bytes] = {}
        self.file_purposes: dict[str, str] = {}
        self.uploads = 0
        self.idempotency: dict[str, str] = {}
        self.dropped: set[str] = set()
        self.submissions = 0
        self.replays = 0
        self.model_requests = 0

    def markers(self, body: dict[str, Any]) -> str | None:
        """Test markers for a new task: its prompt, or for a 3D follow-up those of its source.

        ``None`` means the request names a source task that does not exist.
        """
        task_input = body.get("input")
        source = task_input.get("source") if isinstance(task_input, dict) else None
        if not isinstance(source, dict):
            prompt = task_input.get("prompt", task_input.get("text")) if isinstance(task_input, dict) else None
            return prompt if isinstance(prompt, str) else ""
        if "file_id" in source:
            # An uploaded model carries no markers; the submission checked the file exists.
            return ""
        with self.lock:
            task = self.tasks.get(str(source.get("task_id")))
        return None if task is None else str(task["markers"])

    def submit(
        self, body: dict[str, Any], idempotency_key: str, markers: str
    ) -> tuple[dict[str, Any], bool, bool]:
        with self.lock:
            existing_id = self.idempotency.get(idempotency_key)
            if existing_id:
                self.replays += 1
                return self.tasks[existing_id], True, False
            self.submissions += 1
            task_id = f"task_mock_{self.submissions:04d}"
            task = {
                "id": task_id,
                "task_type": body.get("task_type"),
                "model": body.get("model") or _default_model(body),
                "input": body.get("input"),
                "metadata": body.get("metadata", {}),
                "markers": markers,
                "idempotency_key": idempotency_key,
                "status": "queued",
                "polls": 0,
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "deadline_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(
                    timespec="seconds"
                ),
            }
            self.tasks[task_id] = task
            self.idempotency[idempotency_key] = task_id
            prompt = body.get("input", {}).get("prompt", body.get("input", {}).get("text")) if isinstance(body.get("input"), dict) else None
            drop = isinstance(prompt, str) and "[断线测试]" in prompt and idempotency_key not in self.dropped
            if drop:
                self.dropped.add(idempotency_key)
            return task, False, drop

    def read(self, task_id: str) -> dict[str, Any] | None:
        with self.lock:
            task = self.tasks.get(task_id)
            if task is None:
                return None
            if task["status"] not in {"succeeded", "failed", "timeout", "canceled"}:
                task["polls"] += 1
                prompt = task.get("input", {}).get("prompt") if isinstance(task.get("input"), dict) else ""
                if task["polls"] == 1:
                    task["status"] = "running"
                elif (
                    task.get("model") == "gpt-image-2.5-sunburst"
                    and isinstance(task.get("input"), dict)
                    and "quality" in task["input"]
                    and task["input"]["quality"] not in SUNBURST_QUALITIES
                ):
                    task["status"] = "failed"
                    task["error"] = {
                        "code": "provider_request_rejected",
                        # Developer text carrying upstream wording: clients must not show it.
                        "message": (
                            f"Invalid value for quality: {task['input'].get('quality', 'standard')!r}. "
                            f"Supported values are: {', '.join(SUNBURST_QUALITIES)}."
                        ),
                        "next_step": "change_request",
                        "user_message": "生成服务未接受本次请求，请检查所选模型、提示词和参考素材。",
                    }
                elif isinstance(prompt, str) and "[失败测试]" in prompt:
                    task["status"] = "failed"
                else:
                    task["status"] = "succeeded"
            return task

    def cancel(self, task_id: str) -> dict[str, Any] | None:
        with self.lock:
            task = self.tasks.get(task_id)
            if task is None:
                return None
            if task["status"] not in {"succeeded", "failed", "timeout", "canceled"}:
                task["status"] = "canceled"
            return task

    def list(
        self, status: str | None, model: str | None, limit: int, key: str | None = None,
    ) -> list[dict[str, Any]]:
        with self.lock:
            tasks = list(reversed(self.tasks.values()))
            if key is not None:
                tasks = [task for task in tasks if task.get("idempotency_key") == key]
            if status:
                tasks = [task for task in tasks if task["status"] == status]
            if model:
                tasks = [task for task in tasks if task["model"] == model]
            return tasks[:limit]


def _public_task(task: dict[str, Any], base_url: str) -> dict[str, Any]:
    status = task["status"]
    response: dict[str, Any] = {
        "id": task["id"],
        "idempotency_key": task.get("idempotency_key"),
        "object": "task",
        "task_type": task["task_type"],
        "model": task["model"],
        "status": status,
        "created_at": task["created_at"],
        "deadline_at": task["deadline_at"],
        "started_at": task["created_at"] if status != "queued" else None,
        "finished_at": task["created_at"] if status in {"succeeded", "failed", "canceled"} else None,
        "attempt_count": 1 if status != "queued" else 0,
        "input": task["input"],
        "metadata": task["metadata"],
        "result": None,
        "error": None,
        "billing": {
            "currency": "CREDITS",
            "charge_status": "paid" if status == "succeeded" else "unbilled",
            "estimated_amount": "0.01000000",
            "actual_amount": "0.01000000" if status == "succeeded" else "0.00000000" if status in {"failed", "canceled"} else None,
        },
    }
    if status == "succeeded":
        video = task["task_type"] == "video.generate"
        response["result_quality"] = "expected"
        if task["task_type"].startswith("audio."):
            content, content_type = audio_result(task["input"])
            response["result"] = {"assets": [{
                "index": 0, "id": f"asset_{task['id']}", "kind": "audio", "role": "output_audio",
                "content_type": content_type, "size_bytes": len(content),
                "download_url": f"{base_url}/v1/tasks/{task['id']}/assets/0",
            }]}
            return response
        if task["task_type"] == "model.rig_check":
            # A check delivers its answer as data and no files; "not riggable" still succeeds.
            riggable = "[不可绑定]" not in task["markers"]
            response["result"] = {
                "assets": [],
                "data": {"riggable": riggable, "recommended_rig_type": "biped" if riggable else None},
            }
            return response
        if task["task_type"] in {"model.multiview", "model.multiview_edit"}:
            # Four views, one image each, at fixed positions.
            response["result"] = {
                "assets": [{
                    "index": index, "id": f"asset_{task['id']}_{view}", "kind": "image", "role": "output_view",
                    "content_type": "image/png", "size_bytes": len(PNG), "width": 1, "height": 1,
                    "view": view,
                    "download_url": f"{base_url}/v1/tasks/{task['id']}/assets/{index}",
                } for index, view in enumerate(VIEWS)],
                "auxiliary_assets": [], "image_count": None,
            }
            return response
        if task["task_type"].startswith("model."):
            links = [f"{base_url}/v1/tasks/{task['id']}/assets/{index}" for index in (0, 1)]
            content, content_type = _model_file(task)
            response["result"] = {
                "assets": [{
                    "index": 0, "id": f"asset_{task['id']}", "role": "output_model",
                    "kind": "file" if task["task_type"] == "model.splat" else "model",
                    "content_type": content_type, "size_bytes": len(content),
                    "width": None, "height": None, "download_url": links[0],
                }],
                # Rigged and animated models come without a preview image.
                "auxiliary_assets": [{
                    "index": 1, "id": f"asset_{task['id']}_preview", "kind": "image", "role": "output_preview",
                    "content_type": "image/png", "width": 1, "height": 1, "download_url": links[1],
                }] if task["task_type"] in {"model.generate", "model.convert"} else [],
                "image_count": None,
            }
            return response
        response["result"] = {
            "assets": [
                {
                    "index": 0,
                    "id": f"asset_{task['id']}",
                    "kind": "video" if video else "image",
                    "content_type": "video/mp4" if video else "image/png",
                    "size_bytes": len(MP4) if video else len(PNG),
                    "width": 1,
                    "height": 1,
                    "download_url": f"{base_url}/v1/tasks/{task['id']}/assets/0",
                    "download_url_expires_at": None,
                    "retention_expires_at": task["deadline_at"],
                }
            ]
        }
    elif status == "failed":
        response["error"] = task.get("error") or {
            "code": "mock_failure", "message": "developer text for mock_failure",
            "next_step": "retry_later", "user_message": "Mock 任务按测试要求失败",
        }
    elif status == "canceled":
        response["error"] = {
            "code": "canceled", "message": "The task was canceled",
            "next_step": "change_request", "user_message": "Mock 任务已取消",
        }
    return response


class MockHandler(BaseHTTPRequestHandler):
    server: MockServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    @property
    def base_url(self) -> str:
        host, port = self.server.server_address[:2]
        host_text = host.decode("ascii") if isinstance(host, bytes) else str(host)
        return f"http://{host_text}:{int(port)}"

    def _authorized(self) -> bool:
        if self.headers.get("Authorization") == f"Bearer {API_KEY}":
            return True
        self._error(401, "invalid_api_key", "Mock API Key 无效")
        return False

    def _send(self, status: int, body: dict[str, Any], *, headers: dict[str, str] | None = None) -> None:
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Request-ID", "req_mock")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(raw)

    def _ok(self, data: dict[str, Any], status: int = 200, **headers: str) -> None:
        self._send(
            status,
            {"code": "ok", "message": None, "data": data, "request_id": "req_mock"},
            headers=headers,
        )

    def _error(
        self, status: int, code: str, message: str, *, details: dict[str, Any] | None = None
    ) -> None:
        submitting = self.command == "POST" and urlsplit(self.path).path == "/v1/tasks"
        self._send(
            status,
            {
                "code": code,
                "message": f"developer text for {code}",
                "data": {
                    "task_id": None,
                    "details": details,
                    # Every refusal this mock issues happens before a task exists.
                    "task_created": False if submitting else None,
                    "next_step": "fix_account" if status in {401, 402, 403}
                    else "retry_later" if status == 429 or status >= 500 else "change_request",
                    "user_message": message,
                },
                "request_id": "req_mock",
            },
        )

    def _json_body(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            value = json.loads(self.rfile.read(length))
        except (ValueError, json.JSONDecodeError):
            self._error(400, "invalid_json", "请求体不是有效 JSON")
            return None
        if not isinstance(value, dict):
            self._error(422, "validation_error", "请求体必须是 JSON Object")
            return None
        return value

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        if path == "/health":
            self._ok({"status": "ok"})
            return
        if path == "/__mock__/stats":
            state = self.server.state
            with state.lock:
                self._ok(
                    {
                        "tasks": len(state.tasks),
                        "submissions": state.submissions,
                        "idempotent_replays": state.replays,
                        "model_requests": state.model_requests,
                        "uploads": state.uploads,
                    }
                )
            return
        if path.startswith("/__mock__/files/"):
            # Lets a test read back exactly what was uploaded.
            with self.server.state.lock:
                content = self.server.state.files[path.rsplit("/", 1)[1]]
            self.send_response(200)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return
        if not self._authorized():
            return
        if path == "/v1/audio/voices":
            self._ok({"voices": [{"voice_id": "public-voice", "name": "Public voice", "labels": {"language": "zh"}}],
                      "has_more": False, "next_page_token": None})
            return
        if path == "/v1/tasks/models":
            with self.server.state.lock:
                self.server.state.model_requests += 1
            self._ok({"items": [
                _model("gpt-image-2", mask=True), _model("gemini-3.1-flash-image", mask=False), *MODELS_3D,
                {"name": "eleven-multilingual-v2", "modality": "audio", "task_types": ["audio.speech"]},
                {"name": "eleven-sound-effects-v2", "modality": "audio", "task_types": ["audio.sound_effect"]},
            ], "credential_scope": "a" * 64})
            return
        if path == "/v1/tasks":
            query = parse_qs(parsed.query)
            status = query.get("status", [None])[0]
            model = query.get("model", [None])[0]
            try:
                limit = int(query.get("limit", ["20"])[0])
            except ValueError:
                limit = 20
            items = [
                _public_task(task, self.base_url)
                for task in self.server.state.list(
                    status, model, limit, query.get("idempotency_key", [None])[0]
                )
            ]
            self._ok({"items": items, "next_cursor": None})
            return
        match = re_task(path)
        if match:
            task = self.server.state.read(match[0])
            if task is None:
                self._error(404, "not_found", "Mock Task 不存在")
                return
            views = task["task_type"] in {"model.multiview", "model.multiview_edit"}
            model3d = task["task_type"].startswith("model.") and not views
            if match[1] == "view" and not views:
                self._error(404, "not_found", "Mock 路由不存在")
                return
            if (
                match[1] == "preview" and not views
                and task["task_type"] not in {"model.generate", "model.convert"}
            ) or (match[1] == "asset" and task["task_type"] == "model.rig_check"):
                self._error(404, "not_found", "Mock 路由不存在")
                return
            if match[1] in {"asset", "preview", "view"}:
                if task["status"] != "succeeded":
                    self._error(409, "task_not_succeeded", "Task 尚未成功")
                    return
                self.send_response(200)
                video = task["task_type"] == "video.generate"
                content = MP4 if video else PNG
                content_type = "video/mp4" if video else "image/png"
                if task["task_type"].startswith("audio."):
                    content, content_type = audio_result(task["input"])
                if model3d and match[1] == "asset":
                    content, content_type = _model_file(task)
                    markers = task["markers"]
                    follow_up = isinstance(task["input"].get("source"), dict)
                    # Both bodies arrive whole but differ in size from the file the task records.
                    if "[截断模型]" in markers or (follow_up and "[截断后续]" in markers):
                        content = content[:-4]
                    elif "[非模型文件]" in markers:
                        content = b"<html>Access denied</html>"
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return
            self._ok(_public_task(task, self.base_url))
            return
        self._error(404, "not_found", "Mock 路由不存在")

    def _file_error(
        self, status: int, code: str, message: str, details: dict[str, Any] | None = None
    ) -> None:
        # File routes answer without the envelope, errors nested under "error".
        self._send(status, {"error": {
            "code": code, "message": f"developer text for {code}", "request_id": "req_mock",
            "details": details, "next_step": "change_request", "user_message": message,
        }})

    def _upload(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        parts = _uploaded_parts(raw, self.headers.get("Content-Type", ""))
        purpose = parts.get("purpose", (b"vision", None))[0].decode("utf-8", "replace")
        content, filename = parts.get("file", (None, None))
        if purpose == "model":
            # Typed by extension (only an unknown one would make the service look at the content).
            if content is None or not str(filename or "").lower().endswith(_MODEL_EXTENSIONS):
                self._file_error(422, "unsupported_model_file", "Mock 仅接受 GLB、FBX、OBJ 或 STL 模型文件")
                return
            if not content:
                self._file_error(422, "empty_model_file", "Mock 模型文件为空")
                return
            if len(content) > MAX_MODEL_UPLOAD_BYTES:
                self._file_error(
                    413, "model_file_too_large", "Mock 模型文件超过 150 MB",
                    {"max_bytes": MAX_MODEL_UPLOAD_BYTES},
                )
                return
        elif content is None or not content.startswith(_IMAGE_SIGNATURES):
            self._file_error(422, "unsupported_asset_type", "Mock 仅接受 PNG、JPEG 或 WebP 图片")
            return
        file_id = "file_" + "".join(secrets.choice(_FILE_ID_ALPHABET) for _ in range(26))
        now = int(time.time())
        with self.server.state.lock:
            self.server.state.files[file_id] = content
            self.server.state.file_purposes[file_id] = purpose
            self.server.state.uploads += 1
        self._send(200, {
            "id": file_id, "object": "file", "bytes": len(content), "created_at": now,
            "filename": filename or "reference", "purpose": purpose, "expires_at": now + 24 * 60 * 60,
        })

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path == "/__mock__/expire-files":
            # Every uploaded file reaches the end of its retention at once.
            with self.server.state.lock:
                self.server.state.files.clear()
            self._ok({})
            return
        if not self._authorized():
            return
        if path == "/v1/tasks/quote":
            from decimal import Decimal
            body = self._json_body()
            if body is None:
                return
            value = body.get("input", {})
            units = len(value["text"]) if body.get("task_type") == "audio.speech" else value.get("duration_seconds", 1)
            self._ok({"charge_amount": str(Decimal(str(units)) * Decimal("0.001")), "currency": "CREDITS", "model": body.get("model") or _default_model(body)})
            return
        if path == "/v1/files":
            self._upload()
            return
        if path == "/v1/tasks":
            body = self._json_body()
            if body is None:
                return
            key = self.headers.get("Idempotency-Key")
            if not key:
                self._error(400, "invalid_idempotency_key", "缺少 Idempotency-Key")
                return
            task_input = body.get("input") if isinstance(body.get("input"), dict) else {}
            source = task_input.get("source")
            model_file = _model_source_file_id(body)
            if isinstance(source, dict) and (
                ("task_id" in source) == ("file_id" in source)
                or (model_file is not None and body.get("task_type") == "model.retarget")
            ):
                # Exactly one of task_id or file_id; an animation needs a rig task, never a file.
                self._error(422, "validation_error", "Mock 来源须为一个任务或一个模型文件")
                return
            with self.server.state.lock:
                state = self.server.state
                missing = [
                    file_id for file_id in _file_ids(body)
                    if file_id not in state.files and key not in state.idempotency
                ]
                if (
                    model_file is not None and key not in state.idempotency
                    and (model_file not in state.files or state.file_purposes.get(model_file) != "model")
                ):
                    missing.append(model_file)
            if missing:
                self._error(404, "file_not_found", "Mock 文件不存在或已过期", details={"file_id": missing[0]})
                return
            markers = self.server.state.markers(body)
            if markers is None:
                self._error(404, "model_source_not_found", "Mock 来源 Task 不存在")
                return
            task, replayed, drop = self.server.state.submit(body, key, markers)
            if drop:
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                self.connection.close()
                return
            headers = {"Idempotent-Replayed": "true"} if replayed else {}
            self._ok(_public_task(task, self.base_url), 202, **headers)
            return
        match = re_task(path)
        if match and match[1] == "cancel":
            canceled_task = self.server.state.cancel(match[0])
            if canceled_task is None:
                self._error(404, "not_found", "Mock Task 不存在")
                return
            self._ok(_public_task(canceled_task, self.base_url))
            return
        self._error(404, "not_found", "Mock 路由不存在")


def re_task(path: str) -> tuple[str, str] | None:
    parts = path.strip("/").split("/")
    if len(parts) == 3 and parts[:2] == ["v1", "tasks"]:
        return parts[2], "task"
    if len(parts) == 4 and parts[:2] == ["v1", "tasks"] and parts[3] == "cancel":
        return parts[2], "cancel"
    if len(parts) == 5 and parts[:2] == ["v1", "tasks"] and parts[3:] == ["assets", "0"]:
        return parts[2], "asset"
    if len(parts) == 5 and parts[:2] == ["v1", "tasks"] and parts[3:] == ["assets", "1"]:
        return parts[2], "preview"
    if len(parts) == 5 and parts[:2] == ["v1", "tasks"] and parts[3] == "assets" and parts[4] in {"2", "3"}:
        return parts[2], "view"
    return None


class MockServer(LocalHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int]) -> None:
        super().__init__(address, MockHandler)
        self.state = MockState()


def main() -> None:
    parser = argparse.ArgumentParser(description="启动本地 Mock Asynx 服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    server = MockServer((args.host, args.port))
    host, port = server.server_address[:2]
    host_text = host.decode("ascii") if isinstance(host, bytes) else str(host)
    print(f"http://{host_text}:{int(port)}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
