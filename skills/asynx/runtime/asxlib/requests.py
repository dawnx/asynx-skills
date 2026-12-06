"""Explicit public requests share the same journal and submission path as shortcuts."""
from __future__ import annotations

import argparse
import json
import math
import time
from pathlib import Path
from typing import Any

from . import uploads
from .client import AsynxClient
from .constants import SERVICE_DEFAULT_MODEL
from .contracts import task_envelope
from .errors import AsxError

MAX_REQUEST_BYTES = 1024 * 1024
_FORBIDDEN_KEYS = frozenset({
    "api_key", "authorization", "headers", "base_url", "endpoint", "user_id",
    "tenant_id", "asynx_group_id", "credentials", "access_token", "refresh_token", "xi_api_key",
})


def _invalid(message: str) -> AsxError:
    return AsxError(message, code="invalid_task_request", next_step="change_request", task_created=False)


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _constant(value: str) -> Any:
    raise ValueError("non-finite JSON number")


def _safe_values(value: Any, depth: int = 0) -> None:
    if depth > 64:
        raise _invalid("任务参数嵌套过深。")
    if isinstance(value, dict):
        if any(key.lower().replace("-", "_") in _FORBIDDEN_KEYS for key in value):
            raise _invalid("请求文件不能包含认证、服务地址、请求头或用户/分组身份字段。")
        for child in value.values():
            _safe_values(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            _safe_values(child, depth + 1)
    elif isinstance(value, float) and not math.isfinite(value):
        raise _invalid("任务参数不能包含非有限数值。")
    elif isinstance(value, str) and value.startswith(uploads.TOKEN_PREFIX):
        raise _invalid("请求文件不能引用本机内部缓存。请先用 file upload 上传素材，再使用返回的 file_id。")


def read_request(path_text: str) -> dict[str, Any]:
    path = Path(path_text).expanduser()
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_REQUEST_BYTES + 1)
        if len(raw) > MAX_REQUEST_BYTES:
            raise ValueError("request too large")
        body = json.loads(raw, object_pairs_hook=_object, parse_constant=_constant)
    except (OSError, ValueError, RecursionError) as exc:
        raise _invalid("请求文件须为不超过 1 MiB 的 JSON 对象，不能包含重复字段或非有限数值。") from exc
    if not isinstance(body, dict):
        raise _invalid("请求文件须为 JSON 对象。")
    _safe_values(body)
    operation = body.get("task_type")
    if not isinstance(operation, str):
        raise _invalid("请求文件须包含 task_type。")
    definition = task_envelope()["operations"].get(operation)
    if definition is None:
        raise _invalid("当前固定版本的公开契约没有该任务类型，请更新 Asynx runtime 后重试。")
    if set(body) - set(definition["fields"]):
        raise _invalid("请求文件包含非公开或受限制的顶层字段；支持 task_type、model、input、metadata、asset_delivery。")
    if set(definition["required"]) - set(body) or not isinstance(body.get("input"), dict):
        raise _invalid("请求文件须提供必填字段，input 必须为 JSON 对象。")
    model = body.get("model")
    if model is not None and (not isinstance(model, str) or not model.strip() or len(model) > 160):
        raise _invalid("model 须为 1–160 个字符；使用服务默认模型时省略 model。")
    if "metadata" in body and not isinstance(body["metadata"], dict):
        raise _invalid("metadata 必须为 JSON 对象。")
    if "asset_delivery" in body and body["asset_delivery"] not in definition["asset_delivery"]:
        raise _invalid("asset_delivery 不在当前公开契约支持的范围内。")
    # No parameter normalization or default injection: the server owns input rules.
    return body


def submit_request(client: AsynxClient, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from .tasks import submit_prepared
    started_at = time.perf_counter()
    body = read_request(args.request_file)
    return submit_prepared(
        client, args, body=body, model=body.get("model") or SERVICE_DEFAULT_MODEL,
        task_type=body["task_type"], started_at=started_at, prepared_at=time.perf_counter(),
    )


def upload_file(client: AsynxClient, args: argparse.Namespace) -> dict[str, Any]:
    # Only this explicit command reads local input paths for a generic request.
    if not Path(args.path).expanduser().is_file():
        raise _invalid("请提供存在的本地素材文件路径。")
    if args.purpose == "model":
        from .models3d import model_file_source
        body = model_file_source(args.path, "model.convert")
    else:
        from .reference_media import prepare_inputs
        prepared, _ = prepare_inputs([args.path], mask=None, keep_original=args.keep_original)
        body = {"file_id": prepared[0]}
    resolved = uploads.materialize(client, body)
    return {"ok": True, "purpose": args.purpose, "file_id": resolved["file_id"], "submitted": False}
