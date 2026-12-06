"""Provider parameters keep explicit JSON values and the public request boundary."""
from __future__ import annotations

import copy
import json
from typing import Any

from .errors import AsxError
from .requests import _constant, _object, _safe_values


# Mirrors the service's reserved extra keys (matched case-insensitively at any
# depth): public request fields, transport and credentials stay outside extra.
RESERVED_EXTRA_KEYS = frozenset({
    "model", "prompt", "count", "n", "image_size", "aspect_ratio", "quality", "output_format",
    "stream", "image", "images", "mask", "markup", "reference_images", "reference_asset_ids",
    "duration", "duration_seconds", "resolution", "generate_audio", "audio", "inputs",
    "input_asset_ids", "headers", "authorization", "api_key", "base_url", "endpoint",
    "callback", "callback_url", "callback_secret",
})


def _reserved_key(value: Any) -> str | None:
    if isinstance(value, dict):
        for key, child in value.items():
            if str(key).lower() in RESERVED_EXTRA_KEYS:
                return str(key)
            found = _reserved_key(child)
            if found is not None:
                return found
    elif isinstance(value, list):
        for child in value:
            found = _reserved_key(child)
            if found is not None:
                return found
    return None


def validate_extra(value: Any) -> None:
    if not isinstance(value, dict):
        raise AsxError("extra 须为 JSON 对象。", code="invalid_extra_parameters")
    if any(str(key).lower().replace("-", "_") in {"model", "task_type", "asset_delivery"} for key in value):
        raise AsxError("extra 不能覆盖模型、任务类型或交付方式。", code="invalid_extra_parameters")
    try:
        reserved = _reserved_key(value)
    except RecursionError as exc:
        raise AsxError("extra 须包含有效 JSON 值。", code="invalid_extra_parameters") from exc
    if reserved is not None:
        raise AsxError(
            f"extra 不能包含 {reserved}；请用对应的公开参数传入，模型专有参数见 models describe。",
            code="invalid_extra_parameters",
        )
    try:
        json.dumps(value, allow_nan=False)
        _safe_values(value)
    except (TypeError, ValueError, RecursionError, AttributeError) as exc:
        raise AsxError("extra 须包含有效 JSON 值。", code="invalid_extra_parameters") from exc


def parse_extra(raw: str) -> dict[str, Any]:
    try:
        if len(raw.encode("utf-8")) > 65536:
            raise ValueError("large provider parameters")
        value = json.loads(raw, object_pairs_hook=_object, parse_constant=_constant)
    except (ValueError, RecursionError) as exc:
        raise AsxError("--extra 须为不超过 64 KiB 的 JSON 对象，不能包含重复字段或非有限数值。", code="invalid_extra_parameters") from exc
    validate_extra(value)
    return value


def merge_input(base: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """Merge extra by first-level key; nested values replace and never alias items."""
    result = copy.deepcopy({**base, **overrides})
    if "extra" in overrides:
        validate_extra(overrides["extra"])
        if "extra" in base:
            validate_extra(base["extra"])
            result["extra"] = copy.deepcopy({**base["extra"], **overrides["extra"]})
    return result
