"""Pinned public contracts. Import is explicit; execution never fetches latest."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .constants import VERSION
from .errors import AsxError

CONTRACT_DIRECTORY = Path(__file__).with_name("contracts")
SCHEMA_VERSION = 1
# The CLI journal never accepts credentials, routing identities or callback secrets.
TASK_ENVELOPE_FIELDS = frozenset({"task_type", "model", "input", "metadata", "asset_delivery"})


def _read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain an object")
    return value


def _resolve(document: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    seen: set[str] = set()
    while "$ref" in schema:
        reference = schema["$ref"]
        if not isinstance(reference, str) or not reference.startswith("#/components/schemas/") or reference in seen:
            raise ValueError("unsupported or circular schema reference")
        seen.add(reference)
        schema = document["components"]["schemas"][reference.removeprefix("#/components/schemas/")]
    return schema


def _allowed_values(document: dict[str, Any], schema: dict[str, Any]) -> list[Any]:
    # Pydantic renders a single-value Literal as ``const`` and several as ``enum``.
    schema = _resolve(document, schema)
    if "const" in schema:
        return [schema["const"]]
    return list(schema.get("enum", []))


def request_contract(document: dict[str, Any]) -> dict[str, Any]:
    """Extract the public envelope vocabulary, not a second model rules engine."""
    schema = _resolve(document, document["paths"]["/v1/tasks"]["post"]["requestBody"]["content"]["application/json"]["schema"])
    variants = schema.get("oneOf", schema.get("anyOf", [schema]))
    operations: dict[str, Any] = {}
    for variant in variants:
        definition = _resolve(document, variant)
        properties = definition["properties"]
        task_type = properties["task_type"]
        values = [task_type["const"]] if "const" in task_type else task_type["enum"]
        for name in values:
            operations[name] = {
                "fields": sorted(set(properties) & TASK_ENVELOPE_FIELDS),
                "required": sorted(set(definition.get("required", [])) & TASK_ENVELOPE_FIELDS),
                "asset_delivery": _allowed_values(document, properties.get("asset_delivery", {})),
            }
    if not operations:
        raise ValueError("no public task definitions")
    return {"schema_version": SCHEMA_VERSION, "api_version": document["info"]["version"], "operations": operations}


def import_contract(source: Path, destination: Path = CONTRACT_DIRECTORY) -> dict[str, Any]:
    """Verify every artifact before changing the local, reviewable snapshot."""
    manifest = _read_json(source / "manifest.json")
    if type(manifest.get("schema_version")) is not int or manifest["schema_version"] != SCHEMA_VERSION:
        raise ValueError("unsupported contract schema_version; expected 1")
    api_version = manifest.get("api_version")
    if not isinstance(api_version, str) or not api_version.strip():
        raise ValueError("contract api_version is required")
    payloads: dict[str, bytes] = {}
    decoded: dict[str, Any] = {}
    for name in ("openapi.json", "client-contract.json"):
        raw = (source / name).read_bytes()
        expected = manifest["files"][name]["sha256"]
        if not isinstance(expected, str) or hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError(f"contract digest mismatch: {name}")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError(f"{name} must contain an object")
        payloads[name] = raw
        decoded[name] = value
    if decoded["openapi.json"].get("info", {}).get("version") != api_version:
        raise ValueError("manifest and OpenAPI versions differ")
    generated = request_contract(decoded["openapi.json"])
    runtime_manifest = {
        "schema_version": SCHEMA_VERSION, "runtime_version": VERSION,
        "contract_api_version": api_version,
        "contract_manifest_sha256": hashlib.sha256((source / "manifest.json").read_bytes()).hexdigest(),
    }
    payloads.update({
        "manifest.json": (source / "manifest.json").read_bytes(),
        "task-envelope.json": (json.dumps(generated, ensure_ascii=False, indent=2) + "\n").encode(),
        "runtime-manifest.json": (json.dumps(runtime_manifest, indent=2) + "\n").encode(),
    })
    destination.mkdir(parents=True, exist_ok=True)
    for name, raw in payloads.items():
        temporary = destination / (name + ".tmp")
        temporary.write_bytes(raw)
        temporary.replace(destination / name)
    return runtime_manifest


def task_envelope() -> dict[str, Any]:
    try:
        result = _read_json(CONTRACT_DIRECTORY / "task-envelope.json")
        if result.get("schema_version") != SCHEMA_VERSION:
            raise ValueError("unsupported contract")
        return result
    except (OSError, ValueError, KeyError) as exc:
        raise AsxError("运行时的 API 契约缺失或不兼容，请安装带完整契约的 Asynx 版本。", code="invalid_contract") from exc


def contract_status() -> dict[str, Any]:
    return {"ok": True, **_read_json(CONTRACT_DIRECTORY / "runtime-manifest.json")}


def command_reference() -> str:
    contract = task_envelope()
    names = "\n".join(f"| `{name}` | `input` 的具体字段见公开 OpenAPI 与当前模型说明 |" for name in sorted(contract["operations"]))
    return ("# 通用任务契约\n\n"
            "本文件从已固定版本的公开 OpenAPI 生成，不手工维护。\n\n"
            f"API 版本：`{contract['api_version']}`；契约格式：`{contract['schema_version']}`。\n\n"
            "`task submit --request-file request.json` 接受 `task_type`、`model`、`input`、`metadata`、`asset_delivery`；"
            "不接受身份、分组、服务地址、认证及 callback 配置。`input` 由服务校验，省略字段保持省略。\n\n"
            "| task_type | 参数来源 |\n| --- | --- |\n" + names + "\n")
