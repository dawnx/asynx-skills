from __future__ import annotations

import argparse
import json
import math
import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, cast

from . import uploads
from .billing import customer_currency
from .audios import AUDIO_TASK_TYPES, SPEECH_FIELDS, SOUND_EFFECT_FIELDS, audio_options_from_args, build_audio_task, validate_audio_input
from .client import AsynxClient
from .config import default_output_root
from .constants import (
    DEFAULT_BATCH_SUBMISSIONS_PER_POLL,
    DEFAULT_OUTPUT_DIR,
    KNOWN_STATUSES,
    LOCAL_ITEM_STATUSES,
    MAX_BATCH_ITEMS,
    SERVICE_DEFAULT_MODEL,
    UTC,
)
from .errors import PAUSING_STEPS, AsxError, task_error
from .image_options import IMAGE_OPTIONS, options_from_args, resolved_image_options
from .image_results import requested_aspect_ratio
from .images import build_task
from .media_results import attach_media_details
from .output import log
from .provider_options import merge_input, parse_extra, validate_extra
from .requests import _constant, _object
from .state import (
    append_event,
    bind_remote_task,
    cancel_blocked_batch_intent,
    create_task_intent,
    ensure_batch_schema,
)
from .state import connect_db as connect_state_db
from .state import (
    get_task as get_state_task,
)
from .state import (
    update_task as update_state_task,
)
from .tasks import (
    download_assets,
    find_submission_for_row,
    index_downloaded_artifacts,
    quote_payload,
    require_submission_identity,
    still_settling,
    wait_limit,
)
from .videos import _media_url, build_video_task, prepare_video_image


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def connect_db() -> sqlite3.Connection:
    connection = connect_state_db()
    ensure_batch_schema(connection)
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        connection.execute("PRAGMA synchronous = NORMAL")
    except sqlite3.DatabaseError:
        pass
    return connection


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _new_batch_id() -> str:
    return f"batch_{secrets.token_hex(6)}"


def _item_id(batch_id: str, sequence: int) -> str:
    return f"item_{batch_id.removeprefix('batch_')}_{sequence:06d}"


def _item_key(batch_id: str, sequence: int) -> str:
    return f"asx-{batch_id}-{sequence:06d}"


# A batch whose submissions keep failing backs off, then pauses itself: an
# unattended ``batch wait`` must not resubmit the same refused request forever.
BLOCKED_ROUNDS_BEFORE_PAUSE = 5
_ITEM_KEY = "_asx_template_overrides"
_IMAGE_ITEM_FIELDS = {"prompt", "aspect_ratio", "image_size", "size", "quality", "mode", "count", "extra"}
_VIDEO_ITEM_FIELDS = {"prompt", "aspect_ratio", "duration", "resolution"}
_PRICE_FIELDS = ("mode", "image_size", "size", "aspect_ratio", "quality", "count", "duration", "resolution", "extra")
MAX_ITEMS_FILE_BYTES = 4 * 1024 * 1024
MAX_QUOTE_GROUPS = 20


def _blocked(batch: sqlite3.Row) -> dict[str, Any] | None:
    try:
        value = json.loads(batch["blocked_json"]) if batch["blocked_json"] else None
    except (ValueError, TypeError, IndexError):
        return None
    return value if isinstance(value, dict) else None


def _set_blocked(connection: sqlite3.Connection, batch_id: str, value: dict[str, Any] | None) -> None:
    connection.execute(
        "UPDATE batches SET blocked_json = ? WHERE id = ?",
        (_json(value) if value is not None else None, batch_id),
    )


def _named_model(batch: sqlite3.Row) -> str | None:
    """The model a batch was created with, or None when it left the choice to the service."""
    model = str(batch["model"])
    return None if model == SERVICE_DEFAULT_MODEL else model


def _block_submissions(
    connection: sqlite3.Connection,
    batch_id: str,
    blocked: dict[str, Any] | None,
    *,
    code: str,
    message: str,
    pause_now: bool,
) -> tuple[dict[str, Any], bool]:
    """Back off after a failed round; pause when told to, or after too many rounds."""
    rounds = int((blocked or {}).get("rounds") or 0) + 1
    paused = pause_now or rounds >= BLOCKED_ROUNDS_BEFORE_PAUSE
    delay = min(10 * 2 ** (rounds - 1), 120)
    state = {
        "code": code,
        "message": message,
        "since": (blocked or {}).get("since") or utc_now(),
        "rounds": rounds,
        "retry_at": (datetime.now(UTC) + timedelta(seconds=delay)).isoformat(timespec="seconds"),
        "auto_paused": paused,
    }
    _set_blocked(connection, batch_id, state)
    if paused:
        connection.execute(
            "UPDATE batches SET status = 'paused', updated_at = ? WHERE id = ? AND status = 'active'",
            (utc_now(), batch_id),
        )
        log(f"批次 {batch_id} 已自动暂停：{message}")
    return state, paused


def _item_request(template: dict[str, Any], item_body: dict[str, Any]) -> dict[str, Any]:
    """The request one batch item sends: the template, its overrides, or its own body."""
    body = dict(item_body)
    overrides = body.pop(_ITEM_KEY, None)
    if not body.pop("_asx_inherit_template", False) and overrides is None:
        return body
    request = json.loads(_json(template))
    request["metadata"] = body.get("metadata", {})
    if isinstance(overrides, dict):
        value = request["input"] = merge_input(request["input"], overrides)
        if "size" in overrides:
            value.pop("image_size", None)
            value.pop("aspect_ratio", None)
        elif "image_size" in overrides or "aspect_ratio" in overrides:
            value.pop("size", None)
    return request


def _positive_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(float(value)) and float(value) > 0


def read_items_file(path: str, *, video: bool, audio: str | None = None) -> list[dict[str, Any]]:
    """Read one batch item per line (JSON Lines) or a JSON array of items.

    An item is a prompt string or an object with ``prompt`` and optional
    overrides of the batch's shared parameters.
    """
    source = Path(path).expanduser()
    try:
        if source.stat().st_size > MAX_ITEMS_FILE_BYTES:
            raise AsxError("清单文件超过 4 MiB，请拆分为多个批次。", code="invalid_items_file")
        text = source.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise AsxError(f"清单文件读取失败，请检查路径与编码（UTF-8）：{source}", code="invalid_items_file") from exc
    try:
        if text.lstrip().startswith("["):
            entries = [(index, value) for index, value in enumerate(json.loads(text, object_pairs_hook=_object, parse_constant=_constant), start=1)]
        else:
            entries = [
                (number, json.loads(line, object_pairs_hook=_object, parse_constant=_constant))
                for number, line in enumerate(text.splitlines(), start=1) if line.strip()
            ]
    except (ValueError, TypeError, RecursionError) as exc:
        raise AsxError(
            "清单文件须为 JSON Lines（每行一个 JSON 对象或字符串）或 JSON 数组。", code="invalid_items_file"
        ) from exc
    if not 1 <= len(entries) <= MAX_BATCH_ITEMS:
        raise AsxError(f"清单须包含 1–{MAX_BATCH_ITEMS} 项。", code="invalid_batch_size")
    allowed = (SPEECH_FIELDS if audio == "audio.speech" else SOUND_EFFECT_FIELDS) if audio else _VIDEO_ITEM_FIELDS if video else _IMAGE_ITEM_FIELDS
    content_field = "text" if audio == "audio.speech" else "prompt"
    items: list[dict[str, Any]] = []
    for number, entry in entries:
        item = {content_field: entry} if isinstance(entry, str) else entry
        if isinstance(item, dict) and "extra" in item:
            validate_extra(item["extra"])
        if audio:
            if not isinstance(item, dict) or not isinstance(item.get(content_field), str) or not item[content_field].strip() or set(item) - allowed:
                raise AsxError(f"清单第 {number} 项须包含 {content_field} 且仅使用对应音频参数。", code="invalid_items_file")
            items.append(dict(item))
            continue
        problem: str | None = None
        if not isinstance(item, dict) or not isinstance(item.get("prompt"), str):
            problem = "缺少 prompt"
        elif set(item) - allowed:
            problem = "不支持的字段 " + "、".join(sorted(set(item) - allowed))
        elif not 1 <= len(item["prompt"].strip()) <= (5000 if video else 32_000):
            problem = "prompt 为空或过长"
        elif "size" in item and ("image_size" in item or "aspect_ratio" in item):
            problem = "size 不能与 image_size/aspect_ratio 同时指定"
        elif "size" in item and not (
            isinstance(item["size"], str) and re.fullmatch(r"auto|[1-9]\d*x[1-9]\d*", item["size"])
        ):
            problem = "size 须为 auto 或 宽x高"
        elif "count" in item and not (type(item["count"]) is int and 1 <= item["count"] <= 10):
            problem = "count 须为 1–10 的整数"
        elif "duration" in item and not _positive_number(item["duration"]):
            problem = "duration 须为正数"
        elif "resolution" in item and item["resolution"] not in ("720p", "1080p", "2K"):
            problem = "resolution 须为 720p、1080p 或 2K"
        else:
            for key in ("aspect_ratio", "image_size", "quality", "mode"):
                if key in item and not (isinstance(item[key], str) and 0 < len(item[key].strip()) <= 32):
                    problem = f"{key} 须为非空文本"
        if problem:
            raise AsxError(f"清单第 {number} 项无效：{problem}。", code="invalid_items_file")
        items.append({key: value.strip() if isinstance(value, str) and key != "prompt" else value
                      for key, value in item.items()})
    return items


def quote_batch(client: AsynxClient, template: dict[str, Any], items: list[dict[str, Any]] | None, total: int) -> dict[str, Any]:
    """Price a batch before creating it: one service quote per distinct priced shape."""
    from decimal import Decimal

    groups: dict[str, tuple[dict[str, Any], int]] = {}
    shapes: list[dict[str, Any] | None] = list(items) if items is not None else [None]
    for overrides in shapes:
        request = _item_request(template, {_ITEM_KEY: overrides} if overrides else {"_asx_inherit_template": True})
        request.pop("metadata", None)
        # Audio pricing can depend on text and voice settings; image extras can
        # change dimensions or count. Never reuse a quote across distinct extras.
        key = _json(request["input"] if request.get("task_type") in AUDIO_TASK_TYPES else {name: request["input"].get(name) for name in _PRICE_FIELDS})
        body, count = groups.get(key, (request, 0))
        groups[key] = (body, count + (1 if items is not None else total))
    if len(groups) > MAX_QUOTE_GROUPS:
        raise AsxError(
            f"清单中的尺寸、数量等计价参数组合超过 {MAX_QUOTE_GROUPS} 种，无法一次报价；请拆分批次。",
            code="too_many_quote_groups",
        )
    amount = Decimal(0)
    breakdown: list[dict[str, Any]] = []
    payload: dict[str, Any] = {}
    currency: str | None = None
    for key, (body, count) in groups.items():
        payload = quote_payload(client, body, tasks=count)
        quoted_currency = payload["quote"]["currency"]
        if currency is not None and quoted_currency != currency:
            raise AsxError("批次报价的计费单位不一致，无法合计；请联系服务支持。", code="inconsistent_quote_currency")
        currency = quoted_currency
        amount += Decimal(payload["quote"]["total_amount"])
        breakdown.append({
            "parameters": {name: value for name, value in json.loads(key).items() if value is not None},
            "tasks": count,
            "amount_per_task": payload["quote"]["amount_per_task"],
            "total_amount": payload["quote"]["total_amount"],
        })
    payload["quote"].pop("amount_per_task", None)
    payload["quote"].update(tasks=sum(item["tasks"] for item in breakdown), total_amount=str(amount), groups=breakdown)
    payload["message"] = "仅报价，未创建批次，也未产生费用。实际扣费以各任务完成后的计费结果为准。"
    return payload


def _available_files(raw: str | None) -> list[str]:
    try:
        files = json.loads(raw) if raw else None
    except (ValueError, TypeError):
        return []
    if isinstance(files, list) and files and all(
        isinstance(path, str) and Path(path).is_file() for path in files
    ):
        return cast(list[str], files)
    return []


def _pending_downloads(connection: sqlite3.Connection, batch_id: str) -> int:
    return sum(
        not _completed_item_files(row)
        for row in connection.execute(
            "SELECT files_json, error_json FROM batch_items WHERE batch_id = ? AND status = 'succeeded'",
            (batch_id,),
        )
    )


def _completed_item_files(item: sqlite3.Row, *, retry_preview: bool = False) -> list[str]:
    # A missing preview is optional. Do not make batch wait loop indefinitely,
    # but let an explicit refresh retry it using the primary files in the ledger.
    if item["error_json"]:
        try:
            error = json.loads(item["error_json"])
        except (TypeError, ValueError):
            return []
        if retry_preview or not isinstance(error, dict) or error.get("code") != "preview_unavailable":
            return []
    return _available_files(item["files_json"])


def batch_summary(connection: sqlite3.Connection, batch: sqlite3.Row) -> dict[str, Any]:
    rows = connection.execute(
        "SELECT status, COUNT(*) AS count FROM batch_items WHERE batch_id = ? GROUP BY status",
        (batch["id"],),
    ).fetchall()
    counts = {str(row["status"]): int(row["count"]) for row in rows}
    total = sum(counts.values())
    pending_download = _pending_downloads(connection, str(batch["id"]))
    unsuccessful = sum(counts.get(status, 0) for status in ("failed", "timeout", "canceled"))
    finished = (
        sum(counts.get(status, 0) for status in ("succeeded", "failed", "timeout", "canceled"))
        - pending_download
    )
    blocked = _blocked(batch)
    auto_paused = bool(blocked and blocked.get("auto_paused") and batch["status"] == "paused")
    summary = _summary_fields(batch, counts, total, finished, pending_download, unsuccessful)
    if blocked:
        summary["submission_blocked"] = {
            key: blocked[key] for key in ("code", "message", "since", "rounds", "retry_at", "auto_paused")
            if blocked.get(key) is not None
        }
    if blocked and auto_paused:
        summary["action_required"] = (
            f"批次已自动暂停，未再提交剩余项目：{blocked.get('message') or '提交持续失败。'}"
            "问题处理后请恢复批次（batch resume），再继续等待。"
        )
    return summary


def _summary_fields(
    batch: sqlite3.Row, counts: dict[str, int], total: int, finished: int,
    pending_download: int, unsuccessful: int,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "id": batch["id"],
        "name": batch["name"],
        "operation": batch["operation"],
        "task_type": _template(batch).get("task_type", f"image.{batch['operation']}"),
        "modality": str(_template(batch).get("task_type", "image.generate")).split(".", 1)[0],
        "status": batch["status"],
        "model": batch["model"],
        "output_dir": batch["output_dir"],
        "created_at": batch["created_at"],
        "updated_at": batch["updated_at"],
        "total": total,
        "finished": finished,
        "pending_download": pending_download,
        "counts": counts,
        "cancel_requested": bool(batch["cancel_requested"]),
        "partial": bool(unsuccessful),
        **(
            {
                "next_action_args": ["batch", "status", batch["id"], "--refresh"],
                "action_required": "批次已暂停。可刷新已提交任务的状态；如需继续提交剩余项目，请先恢复批次。",
            }
            if batch["status"] == "paused"
            else {"next_action_args": ["batch", "wait", batch["id"]]}
            if finished < total
            else {}
        ),
        **(
            {"action_required": "请查看批次明细，处理失败、超时或已取消的项目。"}
            if unsuccessful and batch["status"] != "paused" else {}
        ),
    }


def get_batch(connection: sqlite3.Connection, batch_id: str | None) -> sqlite3.Row:
    if batch_id:
        row = connection.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
    else:
        active = connection.execute(
            "SELECT * FROM batches WHERE status IN ('active', 'paused') "
            "ORDER BY updated_at DESC LIMIT 2"
        ).fetchall()
        if len(active) > 1:
            raise AsxError(
                "当前存在多个进行中的批次，请指定批次 ID。",
                code="ambiguous_batch",
                details={"batches": [item["id"] for item in active]},
            )
        row = active[0] if active else connection.execute(
            "SELECT * FROM batches ORDER BY updated_at DESC LIMIT 1"
        ).fetchone()
    if row is None:
        raise AsxError(
            f"未找到批次 {batch_id}，请检查批次 ID。" if batch_id else "暂无可用的批次，请先创建批次。",
            code="batch_not_found",
        )
    return cast(sqlite3.Row, row)


def _template(batch: sqlite3.Row) -> dict[str, Any]:
    try:
        body = json.loads(batch["template_json"])
    except json.JSONDecodeError as exc:
        raise AsxError("批次设置读取失败，请保留现有记录并联系服务支持。", code="invalid_batch_state") from exc
    if not isinstance(body, dict):
        raise AsxError("批次设置不完整，无法继续操作；请保留现有记录并联系服务支持。", code="invalid_batch_state")
    return body


def _insert_items(
    connection: sqlite3.Connection,
    batch_id: str,
    body: dict[str, Any],
    *,
    first_sequence: int,
    total: int,
    now: str,
    inherit_template: bool = False,
    overrides: list[dict[str, Any]] | None = None,
) -> None:
    for sequence in range(first_sequence, first_sequence + total):
        item_body = {"_asx_inherit_template": True} if inherit_template else json.loads(_json(body))
        if overrides is not None:
            # Stored as differences from the template, so shared reference images are
            # kept once. The marker is deliberately not "_asx_inherit_template": a
            # version that predates it must fail the item, not send the template prompt.
            item_body = {_ITEM_KEY: overrides[sequence - first_sequence]}
        item_body["metadata"] = {
            "asx_batch_id": batch_id,
            "asx_item_id": _item_id(batch_id, sequence),
        }
        connection.execute(
            "INSERT INTO batch_items "
            "(batch_id, sequence, body_json, idempotency_key, status, updated_at) "
            "VALUES (?, ?, ?, ?, 'pending', ?)",
            (batch_id, sequence, _json(item_body), _item_key(batch_id, sequence), now),
        )


def _reject_image_options(
    image_size: str | None, quality: str | None, count: int | None,
    output_format: str | None, mask: str | None,
) -> None:
    if any(value is not None for value in (image_size, quality, output_format, mask)) or count not in (None, 1):
        raise AsxError("视频批次不支持图片尺寸、质量、蒙版、输出格式及单任务多图参数。", code="conflicting_batch_options")


def create_batch(
    client: AsynxClient,
    *,
    operation: str,
    prompt: str,
    model_selector: str | None,
    image_size: str | None,
    aspect_ratio: str | None,
    quality: str | None,
    count: int,
    output_format: str | None,
    references: list[str],
    mask: str | None,
    total: int,
    name: str | None,
    output_dir: str | None,
    keep_reference_original: bool = False,
    options: dict[str, Any] | None = None,
    duration: float = 5,
    resolution: str = "720p",
    first_frame: str | None = None,
    last_frame: str | None = None,
    reference_videos: list[str] | None = None,
    reference_audios: list[str] | None = None,
    items: list[dict[str, Any]] | None = None,
    quote_only: bool = False,
    audio_options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if items is not None:
        total = len(items)
    if not 1 <= total <= MAX_BATCH_ITEMS:
        raise AsxError(
            f"批次数量须为 1–{MAX_BATCH_ITEMS}，请调整 --total。", code="invalid_batch_size"
        )
    if operation not in AUDIO_TASK_TYPES and audio_options:
        raise AsxError("此批次类型不支持音频参数。", code="conflicting_batch_options")
    if operation in AUDIO_TASK_TYPES:
        if references or options or any(value is not None for value in (image_size, aspect_ratio, quality, mask, first_frame, last_frame, reference_videos, reference_audios)) or count != 1:
            raise AsxError("音频批次不支持图片或视频参数。", code="conflicting_batch_options")
        value = dict(audio_options or {})
        value["text" if operation == "audio.speech" else "prompt"] = prompt
        if output_format is not None:
            value["output_format"] = output_format
        body, selected_model, catalog_request_id = build_audio_task(operation, merge_input(value, items[0] if items else {}), model_selector)
        body["input"] = value
        for item in items or []:
            validate_audio_input(operation, merge_input(value, item))
    elif operation == "video.generate":
        if options:
            raise AsxError("视频批次不支持图片高级参数。", code="conflicting_batch_options")
        _reject_image_options(image_size, quality, count, output_format, mask)
        body, selected_model, catalog_request_id = build_video_task(
            client, prompt=prompt, model_selector=model_selector, duration=duration,
            resolution=resolution, aspect_ratio=aspect_ratio or "16:9", references=references,
            first_frame=first_frame, last_frame=last_frame,
            reference_videos=reference_videos, reference_audios=reference_audios,
        )
    else:
        body, selected_model, catalog_request_id = build_task(
            client,
            task_type=f"image.{operation}",
            model_selector=model_selector,
            prompt=prompt,
            image_size=image_size,
            aspect_ratio=aspect_ratio,
            quality=quality,
            count=count,
            output_format=output_format,
            references=references,
            mask=mask,
            keep_reference_original=keep_reference_original,
            options=options,
        )
    if quote_only:
        return quote_batch(client, body, items, total)
    batch_id = _new_batch_id()
    now = utc_now()
    resolved_output_dir = str(
        (
            Path(output_dir).expanduser() if output_dir
            else Path(default_output_root(DEFAULT_OUTPUT_DIR)).expanduser() / batch_id
        ).resolve()
    )
    batch_name = name.strip() if name and name.strip() else batch_id
    connection = connect_db()
    try:
        connection.execute(
            "INSERT INTO batches "
            "(id, operation, name, status, model, output_dir, template_json, created_at, updated_at) "
            "VALUES (?, ?, ?, 'active', ?, ?, ?, ?, ?)",
            (
                batch_id,
                "generate" if operation == "video.generate" or operation in AUDIO_TASK_TYPES else operation,
                batch_name,
                selected_model,
                resolved_output_dir,
                _json(body),
                now,
                now,
            ),
        )
        _insert_items(
            connection,
            batch_id,
            body,
            first_sequence=1,
            total=total,
            now=now,
            inherit_template=True,
            overrides=items,
        )
        connection.commit()
        summary = batch_summary(connection, get_batch(connection, batch_id))
    except sqlite3.Error as exc:
        connection.rollback()
        raise AsxError(
            "批次记录保存失败，请检查数据目录的写入权限与磁盘空间。", code="batch_state_write_failed"
        ) from exc
    finally:
        connection.close()
    if catalog_request_id:
        summary["catalog_request_id"] = catalog_request_id
    return summary


def add_to_batch(
    client: AsynxClient,
    batch_id: str | None,
    *,
    total: int,
    prompt: str | None,
    references: list[str] | None,
    mask: str | None,
    count: int | None,
    image_size: str | None,
    aspect_ratio: str | None,
    quality: str | None,
    output_format: str | None,
    keep_reference_original: bool = False,
    options: dict[str, Any] | None = None,
    duration: float | None = None,
    resolution: str | None = None,
    first_frame: str | None = None,
    last_frame: str | None = None,
    reference_videos: list[str] | None = None,
    reference_audios: list[str] | None = None,
    audio_options: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if (options or {}).get("size") is not None and (image_size is not None or aspect_ratio is not None):
        raise AsxError("精确尺寸不能与尺寸档位或画幅比例同时指定。", code="conflicting_image_options")
    if not 1 <= total <= MAX_BATCH_ITEMS:
        raise AsxError(
            f"追加数量须为 1–{MAX_BATCH_ITEMS}，请调整 --total。",
            code="invalid_batch_size",
        )
    connection = connect_db()
    try:
        batch = get_batch(connection, batch_id)
        if batch["status"] not in {"active", "paused"}:
            raise AsxError(
                "该批次已结束或已取消，无法追加任务；请新建批次。", code="batch_not_appendable"
            )
        body = _template(batch)
        is_audio = body.get("task_type") in AUDIO_TASK_TYPES
        is_video = body.get("task_type") == "video.generate"
        if extra is not None:
            validate_extra(extra)
            if is_audio:
                audio_options = merge_input(audio_options or {}, {"extra": extra})
            else:
                options = merge_input(options or {}, {"extra": extra})
        has_overrides = any(
            value is not None
            for value in (
                prompt,
                references,
                mask,
                count,
                image_size,
                aspect_ratio,
                quality,
                output_format,
                duration, resolution, first_frame, last_frame, reference_videos, reference_audios,
                options or None, audio_options or None,
            )
        )
        if is_video and options:
            raise AsxError("视频批次不支持图片高级参数。", code="conflicting_batch_options")
        if not is_audio and audio_options:
            raise AsxError("此批次不支持音频参数。", code="conflicting_batch_options")
        if is_audio:
            if references or options or any(value is not None for value in (image_size, aspect_ratio, quality, mask, resolution, first_frame, last_frame, reference_videos, reference_audios)) or count not in (None, 1):
                raise AsxError("音频批次不支持图片或视频参数。", code="conflicting_batch_options")
            value = merge_input(body["input"], audio_options or {})
            if prompt is not None:
                value["text" if body["task_type"] == "audio.speech" else "prompt"] = prompt
            if duration is not None:
                value["duration_seconds"] = duration
            if output_format is not None:
                value["output_format"] = output_format
            body, _model, _rid = build_audio_task(body["task_type"], value, _named_model(batch))
        elif is_video and has_overrides:
            _reject_image_options(image_size, quality, count, output_format, mask)
            value = body["input"]
            existing = value.get("inputs", [])
            body, _model, _rid = build_video_task(
                client, prompt=prompt if prompt is not None else value["prompt"],
                model_selector=_named_model(batch),
                duration=duration if duration is not None else value["duration"],
                resolution=resolution if resolution is not None else value["resolution"],
                aspect_ratio=aspect_ratio if aspect_ratio is not None else value["aspect_ratio"],
            )
            inputs: list[dict[str, str]] = []
            for kind, role, replacement in (
                ("image", "reference", references),
                ("image", "first_frame", [first_frame] if first_frame is not None else None),
                ("image", "last_frame", [last_frame] if last_frame is not None else None),
                ("video", "reference", reference_videos), ("audio", "reference", reference_audios),
            ):
                if replacement is None:
                    inputs.extend(dict(item) for item in existing if item["type"] == kind and item["role"] == role)
                else:
                    prepare = prepare_video_image if kind == "image" else _media_url
                    inputs.extend({"type": kind, "role": role, "url": prepare(source)} for source in replacement)
            if any(item["role"] == "last_frame" for item in inputs) and not any(item["role"] == "first_frame" for item in inputs):
                raise AsxError("使用尾帧时必须同时提供首帧。", code="missing_first_frame")
            body["input"]["inputs"] = inputs
        elif has_overrides:
            if any(value is not None for value in (duration, resolution, first_frame, last_frame, reference_videos, reference_audios)):
                raise AsxError("图片批次不支持视频参数。", code="conflicting_batch_options")
            input_value = body.get("input")
            if not isinstance(input_value, dict):
                raise AsxError("批次输入设置读取失败，请保留现有记录并联系服务支持。", code="invalid_batch_state")
            existing_references = (
                input_value.get("reference_images")
                if batch["operation"] == "generate"
                else input_value.get("images")
            )
            if not isinstance(existing_references, list) or not all(
                isinstance(item, str) for item in existing_references
            ):
                raise AsxError(
                    "批次中的参考图片记录无效，无法继续操作；请保留现有记录并联系服务支持。", code="invalid_batch_state"
                )
            inherited_options = {key: value for key, value in input_value.items() if key in IMAGE_OPTIONS}
            previous_format = str(input_value.get("output_format", "png")).strip().lower()
            requested_format = output_format.strip().lower() if output_format is not None else previous_format
            if (
                requested_format != previous_format
                and {requested_format, previous_format} & {"svg", "gif"}
                and str(batch["model"]) == SERVICE_DEFAULT_MODEL
            ):
                # The service picks the default model per output format, so one
                # batch would silently mix two models.
                raise AsxError(
                    "此批次使用服务的默认模型，而默认模型随输出格式不同。更换为该输出格式请新建批次；原批次保持不变。",
                    code="batch_model_format_conflict",
                )
            if requested_format != previous_format:
                if requested_format != "svg":
                    inherited_options.pop("svg", None)
                if requested_format != "gif":
                    inherited_options.pop("frame_count", None)
                    inherited_options.pop("frame_duration_ms", None)
                if requested_format not in {"jpeg", "webp"}:
                    inherited_options.pop("output_compression", None)
            if batch["operation"] == "edit" and references is not None:
                if input_value.get("markup") and not (options or {}).get("markup"):
                    raise AsxError(
                        "重新指定原图时，请同时提供对应的 --markup 标注；若不再需要标注，请新建不带标注的批次。原批次未修改。",
                        code="batch_markup_required",
                    )
                if input_value.get("mask") and mask is None:
                    raise AsxError(
                        "重新指定原图时，请同时提供对应的 --mask 蒙版；若不再需要蒙版，请新建不带蒙版的批次。原批次未修改。",
                        code="batch_mask_required",
                    )
            if image_size is not None or aspect_ratio is not None:
                inherited_options.pop("size", None)
            overrides = dict(options or {})
            if isinstance(inherited_options.get("svg"), dict) and isinstance(overrides.get("svg"), dict):
                saved_svg = inherited_options["svg"]
                new_svg = overrides["svg"]
                merged_svg = {**saved_svg, **new_svg}
                if isinstance(saved_svg.get("reasoning"), dict) and isinstance(new_svg.get("reasoning"), dict):
                    merged_svg["reasoning"] = {**saved_svg["reasoning"], **new_svg["reasoning"]}
                overrides["svg"] = merged_svg
            inherited_options = merge_input(inherited_options, overrides)
            inherited_size = image_size if image_size is not None else input_value.get("image_size")
            inherited_ratio = aspect_ratio if aspect_ratio is not None else input_value.get("aspect_ratio")
            if inherited_options.get("size") is not None:
                inherited_size = None
                inherited_ratio = None
            body, _selected_model, _request_id = build_task(
                client,
                task_type=f"image.{batch['operation']}",
                model_selector=_named_model(batch),
                prompt=prompt if prompt is not None else str(input_value.get("prompt", "")),
                image_size=inherited_size,
                aspect_ratio=inherited_ratio,
                quality=(
                    quality
                    if quality is not None
                    else input_value.get("quality")
                ),
                count=count or int(input_value.get("count", 1)),
                output_format=output_format or str(input_value.get("output_format", "png")),
                references=references if references is not None else existing_references,
                mask=(
                    mask
                    if mask is not None
                    else str(input_value.get("mask"))
                    if batch["operation"] == "edit" and input_value.get("mask")
                    else None
                ),
                options=inherited_options,
                keep_reference_original=(
                    keep_reference_original if references is not None else True
                ),
            )
        inherit_template = not has_overrides
        if not is_video and not is_audio and not has_overrides:
            # New appended items must obey format rules even for an old template;
            # leave saved requests and already-submitted intents untouched.
            value = body["input"]
            resolved = resolved_image_options(
                str(value.get("output_format", "png")),
                {key: item for key, item in value.items() if key in IMAGE_OPTIONS},
                image_size=value.get("image_size"), aspect_ratio=value.get("aspect_ratio"),
            )
            if any(value.get(key) != item for key, item in resolved.items()):
                inherit_template = False
            value.update(resolved)
        connection.execute("BEGIN IMMEDIATE")
        max_sequence = int(
            connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) FROM batch_items WHERE batch_id = ?",
                (batch["id"],),
            ).fetchone()[0]
        )
        now = utc_now()
        _insert_items(
            connection,
            batch["id"],
            body,
            first_sequence=max_sequence + 1,
            total=total,
            now=now,
            inherit_template=inherit_template,
        )
        connection.execute(
            "UPDATE batches SET updated_at = ? WHERE id = ?", (now, batch["id"])
        )
        connection.commit()
        return batch_summary(connection, get_batch(connection, batch["id"]))
    except sqlite3.Error as exc:
        connection.rollback()
        raise AsxError(
            "追加的任务保存失败，请检查数据目录的写入权限与磁盘空间。", code="batch_state_write_failed"
        ) from exc
    finally:
        connection.close()


def list_batches() -> dict[str, Any]:
    connection = connect_db()
    try:
        rows = connection.execute("SELECT * FROM batches ORDER BY updated_at DESC LIMIT 100").fetchall()
        return {"ok": True, "batches": [batch_summary(connection, row) for row in rows]}
    finally:
        connection.close()


def _item_error(row: sqlite3.Row) -> dict[str, Any] | None:
    error = json.loads(row["error_json"]) if row["error_json"] else None
    remote = json.loads(row["remote_json"]) if row["remote_json"] else {}
    # Older records may contain the original remote error.  Local download and
    # state errors already have their own actionable messages.
    if error is not None and remote.get("error") == error:
        return task_error(error, status=row["status"])
    return cast(dict[str, Any] | None, error)


def batch_status(batch_id: str | None, *, include_items: bool = False) -> dict[str, Any]:
    connection = connect_db()
    try:
        batch = get_batch(connection, batch_id)
        summary = batch_summary(connection, batch)
        _attach_batch_results(connection, batch, summary)
        if include_items:
            items = connection.execute(
                "SELECT i.sequence, i.status, i.task_id, i.files_json, i.error_json, i.updated_at, t.remote_json "
                "FROM batch_items i LEFT JOIN tasks t ON t.idempotency_key = i.idempotency_key "
                "WHERE i.batch_id = ? ORDER BY i.sequence LIMIT 1000",
                (batch["id"],),
            ).fetchall()
            summary["items"] = [
                {
                    "sequence": row["sequence"],
                    "status": row["status"],
                    "task_id": row["task_id"],
                    "files": json.loads(row["files_json"]) if row["files_json"] else [],
                    "error": _item_error(row),
                    "updated_at": row["updated_at"],
                }
                for row in items
            ]
        return {"ok": True, "batch": summary}
    finally:
        connection.close()


def _attach_batch_results(
    connection: sqlite3.Connection, batch: sqlite3.Row, summary: dict[str, Any]
) -> None:
    """Collect deliverables only when returning to the caller, never on each wait tick."""
    rows = connection.execute(
        "SELECT i.*, t.remote_json FROM batch_items i LEFT JOIN tasks t "
        "ON t.idempotency_key = i.idempotency_key WHERE i.batch_id = ? ORDER BY i.sequence",
        (batch["id"],),
    ).fetchall()
    ledger_files: dict[str, list[str]] = {}
    for asset in connection.execute(
        "SELECT t.idempotency_key, a.path FROM assets a "
        "JOIN tasks t ON t.local_id = a.local_task_id "
        "JOIN batch_items i ON i.idempotency_key = t.idempotency_key "
        "WHERE i.batch_id = ? AND a.state = 'available' ORDER BY i.sequence, a.remote_index",
        (batch["id"],),
    ):
        ledger_files.setdefault(str(asset["idempotency_key"]), []).append(str(asset["path"]))
    files: list[str] = []
    images: list[dict[str, Any]] = []
    videos: list[dict[str, Any]] = []
    audios: list[dict[str, Any]] = []
    media: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    download_errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    seen: set[str] = set()
    template = _template(batch)
    charges: dict[str, tuple[Decimal, int]] = {}
    for row in rows:
        identity = {"sequence": row["sequence"], "task_id": row["task_id"]}
        error = _item_error(row)
        if row["status"] in {"failed", "timeout", "canceled"}:
            failures.append({**identity, "status": row["status"], "error": error})
        stored_files = json.loads(row["files_json"]) if row["files_json"] else []
        stored_files = list(dict.fromkeys([
            *stored_files, *ledger_files.get(str(row["idempotency_key"]), []),
        ]))
        available = [path for path in stored_files if isinstance(path, str) and Path(path).is_file()]
        if row["status"] == "succeeded" and not _completed_item_files(row):
            download_errors.append({
                **identity,
                "error": error or {
                    "code": "download_pending",
                    "message": "结果已生成，但尚未完成下载；刷新或等待该批次即可继续下载，无需重新生成。",
                },
            })
        elif error and row["status"] not in {"failed", "timeout", "canceled"}:
            warnings.append({**identity, **error})
        remote = json.loads(row["remote_json"]) if row["remote_json"] else {}
        billing = remote.get("billing")
        if isinstance(billing, dict) and billing.get("actual_amount") is not None:
            try:
                currency = customer_currency(billing.get("currency"))
                charged, billed = charges.get(currency, (Decimal(0), 0))
                amount = Decimal(str(billing["actual_amount"]))
                if not amount.is_finite() or amount < 0:
                    raise InvalidOperation
                charges[currency] = (charged + amount, billed + 1)
            except InvalidOperation:
                pass
        if remote.get("result_quality") == "degraded":
            warnings.append({
                **identity, "code": "result_degraded", "result_quality": "degraded",
                "message": "该结果被服务标记为降级，请确认是否符合预期。",
            })
        ratio = requested_aspect_ratio(_item_request(template, json.loads(row["body_json"])))
        new_files = [path for path in available if path not in seen]
        seen.update(new_files)
        files.extend(new_files)
        details: dict[str, Any] = {}
        if new_files:
            attach_media_details(details, new_files, expected_ratio=ratio, task=remote)
        images.extend({**image, **identity} for image in details.get("images", []))
        videos.extend({**video, **identity} for video in details.get("videos", []))
        audios.extend({**audio, **identity} for audio in details.get("audios", []))
        media.extend({**item, **identity} for item in details.get("media", []))
        warnings.extend({**warning, **identity} for warning in details.get("warnings", []))
    summary.update(files=files, images=images, videos=videos, media=media, failed_items=failures, download_errors=download_errors)
    if audios or template.get("task_type") in AUDIO_TASK_TYPES:
        summary["audios"] = audios
    if download_errors:
        warnings.append({
            "code": "batch_download_incomplete",
            "message": "部分结果尚未完成下载，请继续等待或刷新该批次；请勿重新提交生成任务。",
        })
    totals = [
        {"currency": currency, "actual_amount": str(charged), "billed_tasks": billed}
        for currency, (charged, billed) in sorted(charges.items())
    ]
    if len(totals) == 1:
        summary["billing"] = totals[0]
    elif totals:
        # Preserve deliverables when historical records contain unrelated units.
        summary["billing_by_currency"] = totals
        warnings.append({
            "code": "mixed_billing_currencies",
            "message": "任务账单包含不同计费单位，已分别列出，未合并成单一费用。",
        })
    if failures:
        paused_notice = summary.get("action_required", "") if batch["status"] == "paused" else ""
        summary["action_required"] = (
            paused_notice + "请处理未成功的项目；重新生成将产生费用。"
        )
    if warnings:
        summary.setdefault("warnings", []).extend(warnings)


def _finish_batch_result(result: dict[str, Any]) -> dict[str, Any]:
    connection = connect_db()
    try:
        batch = get_batch(connection, result["batch"]["id"])
        _attach_batch_results(connection, batch, result["batch"])
        return result
    finally:
        connection.close()


def _update_item(
    connection: sqlite3.Connection,
    item_id: int,
    *,
    status: str,
    task_id: str | None = None,
    request_id: str | None = None,
    files: list[str] | None = None,
    error: dict[str, Any] | None = None,
) -> None:
    if status not in LOCAL_ITEM_STATUSES:
        raise AsxError("批次进度记录异常，无法更新；请保留现有记录并联系服务支持。", code="invalid_batch_state")
    connection.execute(
        "UPDATE batch_items SET status = ?, task_id = COALESCE(?, task_id), "
        "request_id = COALESCE(?, request_id), files_json = COALESCE(?, files_json), "
        "error_json = ?, updated_at = ? WHERE id = ?",
        (
            status,
            task_id,
            request_id,
            _json(files) if files is not None else None,
            _json(error) if error is not None else None,
            utc_now(),
            item_id,
        ),
    )


def _refresh_batch_status(connection: sqlite3.Connection, batch_id: str) -> None:
    total = int(
        connection.execute(
            "SELECT COUNT(*) FROM batch_items WHERE batch_id = ?", (batch_id,)
        ).fetchone()[0]
    )
    unfinished = int(
        connection.execute(
            "SELECT COUNT(*) FROM batch_items WHERE batch_id = ? AND "
            "status NOT IN ('succeeded', 'failed', 'timeout', 'canceled')",
            (batch_id,),
        ).fetchone()[0]
    )
    if total and unfinished == 0 and _pending_downloads(connection, batch_id) == 0:
        connection.execute(
            "UPDATE batches SET status = CASE WHEN cancel_requested = 1 "
            "THEN 'canceled' ELSE 'completed' END, updated_at = ? WHERE id = ?",
            (utc_now(), batch_id),
        )
    else:
        connection.execute("UPDATE batches SET updated_at = ? WHERE id = ?", (utc_now(), batch_id))


def poll_batch(
    client: AsynxClient,
    batch_id: str | None,
    *,
    submissions_limit: int = DEFAULT_BATCH_SUBMISSIONS_PER_POLL,
    _refresh_only: bool = False,
    _include_results: bool = True,
) -> dict[str, Any]:
    if not 1 <= submissions_limit <= 50:
        raise AsxError("单次提交数量须为 1–50，请调整 --limit。", code="invalid_submission_limit")
    connection = connect_db()
    try:
        batch = get_batch(connection, batch_id)
        summary = batch_summary(connection, batch)
        if batch["status"] == "paused" and not _refresh_only:
            if _include_results:
                _attach_batch_results(connection, batch, summary)
            stopped = bool((summary.get("submission_blocked") or {}).get("auto_paused"))
            return {
                "ok": not summary["partial"] and not stopped, "batch": summary, "paused": True,
                **({"auto_paused": True} if stopped else {}),
            }
        if (
            batch["status"] == "completed"
            or (batch["status"] == "canceled" and not batch["cancel_requested"])
        ) and not summary["pending_download"] and not _refresh_only:
            if _include_results:
                _attach_batch_results(connection, batch, summary)
            return {"ok": not summary["partial"], "batch": summary, "finished": True}
        stale_before = datetime.now(UTC) - timedelta(minutes=5)
        connection.execute(
            "UPDATE batch_items SET status = 'pending', updated_at = ? "
            "WHERE batch_id = ? AND status = 'submitting' AND updated_at < ? AND ? = 0",
            (utc_now(), batch["id"], stale_before.isoformat(timespec="seconds"), _refresh_only),
        )
        connection.commit()

        submitted = 0
        artifact_warnings: list[dict[str, Any]] = []
        asset_downloads: list[dict[str, Any]] = []
        refresh_errors: list[dict[str, Any]] = []
        template = _template(batch)
        blocked = _blocked(batch)
        auto_paused = False
        backing_off = bool(
            blocked and isinstance(blocked.get("retry_at"), str)
            and blocked["retry_at"] > utc_now()
        )
        pending = [] if backing_off else connection.execute(
            "SELECT * FROM batch_items WHERE batch_id = ? AND status = 'pending' "
            "AND EXISTS (SELECT 1 FROM batches WHERE id = batch_id "
            "AND cancel_requested = 0 AND status = 'active') "
            "AND ? = 0 "
            "ORDER BY sequence LIMIT ?",
            (batch["id"], _refresh_only, submissions_limit),
        ).fetchall()
        for item in pending:
            claim = connection.execute(
                "UPDATE batch_items SET status = 'submitting', error_json = NULL, updated_at = ? "
                "WHERE id = ? AND status = 'pending' "
                "AND EXISTS (SELECT 1 FROM batches WHERE id = batch_id "
                "AND cancel_requested = 0 AND status = 'active')",
                (utc_now(), item["id"]),
            )
            if claim.rowcount != 1:
                continue
            connection.commit()
            local_task_id = f"batchitem_{int(item['id'])}"
            in_flight = False
            try:
                body = _item_request(template, json.loads(item["body_json"]))
                earlier = get_state_task(connection, local_task_id)
                unanswered = (
                    earlier is not None
                    and not earlier.get("remote_task_id")
                    and str(earlier.get("status")) == "submitting"
                )
                intent = create_task_intent(
                    connection,
                    operation=(str(template["task_type"]) if template.get("task_type") == "video.generate" or template.get("task_type") in AUDIO_TASK_TYPES else str(batch["operation"])),
                    model=str(batch["model"]),
                    idempotency_key=str(item["idempotency_key"]),
                    request=body,
                    output_dir=str(batch["output_dir"]),
                    base_url=client.base_url,
                    credential_scope=client.submission_scope,
                    local_id=local_task_id,
                    status="submitting",
                )
                if earlier is not None and not intent.get("remote_task_id"):
                    if unanswered:
                        require_submission_identity(client, intent)
                    else:
                        intent = update_state_task(connection, local_task_id,
                                                   credential_scope=client.submission_scope,
                                                   base_url=client.base_url)
                if not intent.get("remote_task_id") and intent.get("status") != "submitting":
                    intent = update_state_task(connection, local_task_id, status="submitting")
                connection.commit()
                if cancel_blocked_batch_intent(connection, str(item["idempotency_key"])):
                    connection.commit()
                    continue
                task: dict[str, Any] | None = None
                request_id: str | None = None
                if intent.get("remote_task_id"):
                    task, request_id = client.task(str(intent["remote_task_id"]))
                elif unanswered:
                    # An earlier attempt got no answer: ask what became of it first.
                    task, request_id = find_submission_for_row(client, intent)
                    in_flight = task is None and still_settling(earlier)
                if task is None:
                    # Stored rows keep upload tokens; file IDs exist only in what is sent.
                    task, request_id = uploads.submit(
                        client, body, item["idempotency_key"], settled=not in_flight
                    )
                if not intent.get("remote_task_id"):
                    bind_remote_task(
                        connection,
                        local_task_id,
                        str(task.get("id")),
                        remote=task,
                        status=(
                            task.get("status")
                            if isinstance(task.get("status"), str)
                            else "queued"
                        ),
                        last_polled=utc_now(),
                    )
                    append_event(
                        connection,
                        local_task_id,
                        "submitted",
                        {"request_id": request_id},
                    )
                submitted_task_id = task.get("id")
                status = task.get("status") if isinstance(task.get("status"), str) else "queued"
                if not isinstance(submitted_task_id, str):
                    raise AsxError("服务未返回任务 ID，无法确认提交结果；请勿重复生成。", code="invalid_task_response")
                state_task = get_state_task(connection, local_task_id=local_task_id)
                if state_task is not None:
                    previous_state = str(state_task.get("status"))
                    update_state_task(
                        connection,
                        local_task_id,
                        status=status,
                        remote=task,
                        billing=task.get("billing"),
                        last_polled=utc_now(),
                    )
                    if previous_state != status:
                        append_event(
                            connection,
                            local_task_id,
                            "status_changed",
                            {"from": previous_state, "to": status, "request_id": request_id},
                        )
                _update_item(
                    connection,
                    int(item["id"]),
                    status=status if status in LOCAL_ITEM_STATUSES else "submitted",
                    task_id=submitted_task_id,
                    request_id=request_id,
                    error=task_error(task.get("error"), status=status) if status in {"failed", "timeout", "canceled"} else None,
                )
                if blocked is not None:
                    blocked = None
                    _set_blocked(connection, batch["id"], None)
                connection.commit()
                submitted += 1
            except AsxError as exc:
                canceled = cancel_blocked_batch_intent(connection, str(item["idempotency_key"]))
                # While the earlier attempt may still arrive, this refusal settles nothing.
                exc.replayed = exc.replayed or in_flight
                # The service says what to do; an unanswered request is retried later.
                step = exc.next_step or "retry_later"
                refused = exc.submission_rejected and step == "change_request"
                unsent = get_state_task(connection, local_task_id)
                if unsent is not None and not unsent.get("remote_task_id") and not canceled:
                    if refused:
                        update_state_task(connection, local_task_id, status="failed", error=exc.payload().get("error"))
                    elif exc.submission_rejected:
                        # Certainly not created: the next round sends it fresh.
                        update_state_task(connection, local_task_id, status="intent")
                _update_item(
                    connection,
                    int(item["id"]),
                    status="canceled" if canceled else "failed" if refused else "pending",
                    error=exc.payload().get("error"),
                )
                # A full account is ordinary back-pressure: hold the rest for the next round.
                waiting_for_slot = (
                    exc.submission_rejected and exc.http_status == 429 and step == "retry_later" and not canceled
                )
                log(
                    f"批次 {batch['id']} 第 {item['sequence']} 项暂未提交，等待空闲名额后继续。"
                    if waiting_for_slot
                    else f"批次 {batch['id']} 第 {item['sequence']} 项提交失败：{exc.message}"
                )
                if canceled or refused:
                    connection.commit()
                    continue
                # The remaining items would meet the same answer: stop this round.
                if not waiting_for_slot:
                    blocked, auto_paused = _block_submissions(
                        connection, batch["id"], blocked, code=exc.code, message=exc.message,
                        pause_now=step in PAUSING_STEPS,
                    )
                connection.commit()
                break

        remote_items = connection.execute(
            "SELECT * FROM batch_items WHERE batch_id = ? AND status IN "
            "('submitted', 'queued', 'running', 'delayed', 'canceling', 'succeeded') "
            "ORDER BY sequence",
            (batch["id"],),
        ).fetchall()
        downloaded = 0
        for item in remote_items:
            retry_preview = False
            if item["status"] == "succeeded" and _completed_item_files(item):
                if not (_refresh_only and item["error_json"]):
                    continue
                retry_preview = True
            remote_task_id: str | None = item["task_id"]
            if not isinstance(remote_task_id, str):
                continue
            state_task_row = get_state_task(connection, remote_task_id=remote_task_id)
            batch_local_task_id = str(state_task_row["local_id"]) if state_task_row else None
            try:
                task, request_id = client.task(remote_task_id)
                task.setdefault("task_type", template.get("task_type"))
            except AsxError as exc:
                refresh_errors.append({
                    "sequence": item["sequence"], "task_id": remote_task_id,
                    "error": exc.payload().get("error"),
                })
                if retry_preview:
                    # Preserve both the successful task and the warning on query failure.
                    continue
                permanent = exc.http_status in {400, 404, 410, 422}
                if state_task_row is not None and permanent:
                    update_state_task(
                        connection,
                        str(state_task_row["local_id"]),
                        status="failed",
                        error=exc.payload().get("error"),
                        last_polled=utc_now(),
                    )
                    append_event(
                        connection,
                        str(state_task_row["local_id"]),
                        "task_error",
                        exc.payload().get("error"),
                    )
                _update_item(
                    connection,
                    int(item["id"]),
                    status="failed" if permanent else item["status"],
                    error=exc.payload().get("error"),
                )
                connection.commit()
                continue
            status = task.get("status")
            if retry_preview and status != "succeeded":
                continue
            if not isinstance(status, str) or status not in KNOWN_STATUSES:
                refresh_errors.append({
                    "sequence": item["sequence"], "task_id": remote_task_id,
                    "error": {
                        "code": "invalid_task_status",
                        "message": "无法识别服务返回的任务进度，请稍后刷新原任务。",
                    },
                })
                _update_item(
                    connection,
                    int(item["id"]),
                    status=item["status"],
                    request_id=request_id,
                    error={
                        "code": "invalid_task_status",
                        "message": "无法识别服务返回的任务进度，请稍后刷新原任务。",
                    },
                )
                connection.commit()
                continue
            if state_task_row is not None:
                previous_state = str(state_task_row.get("status"))
                update_state_task(
                    connection,
                    str(state_task_row["local_id"]),
                    status=status,
                    remote=task,
                    billing=task.get("billing"),
                    error=task_error(task.get("error"), status=status) if status in {"failed", "timeout", "canceled"} else None,
                    last_polled=utc_now(),
                )
                if previous_state != status:
                    append_event(
                        connection,
                        str(state_task_row["local_id"]),
                        "status_changed",
                        {"from": previous_state, "to": status, "request_id": request_id},
                    )
                connection.commit()
            files: list[str] | None = None
            preview_warnings: list[dict[str, Any]] = []
            if status == "succeeded":
                files = _completed_item_files(item, retry_preview=retry_preview)
                if not files:
                    completed_files: list[str] = []
                    try:
                        files = download_assets(
                            client,
                            task,
                            batch["output_dir"],
                            prefix=f"{batch['id']}-{int(item['sequence']):06d}",
                            metrics=asset_downloads,
                            local_task_id=batch_local_task_id,
                            completed_files=completed_files,
                            warnings=preview_warnings,
                        )
                        downloaded += len(files)
                    except AsxError as exc:
                        downloaded += len(completed_files)
                        _update_item(
                            connection,
                            int(item["id"]),
                            status="succeeded",
                            request_id=request_id,
                            files=completed_files,
                            error=exc.payload().get("error"),
                        )
                        connection.commit()
                        continue
                if files and not batch_local_task_id:
                    artifact_warning = index_downloaded_artifacts(
                        task, files, operation=(str(template["task_type"]) if template.get("task_type") == "video.generate" or template.get("task_type") in AUDIO_TASK_TYPES else batch["operation"])
                    )
                    if artifact_warning:
                        artifact_warnings.append(artifact_warning)
                        log(f"提示：{artifact_warning['message']}")
            failure = task_error(task.get("error"), status=status) if status in {"failed", "timeout", "canceled"} else None
            _update_item(
                connection,
                int(item["id"]),
                status=status,
                request_id=request_id,
                files=files,
                error=failure or ({
                    "code": preview_warnings[0]["code"],
                    "message": "结果已保存，预览图暂时无法下载。需要预览图时可刷新原批次，无需重新生成。",
                    "next_action_args": ["batch", "status", batch["id"], "--refresh"],
                } if preview_warnings else None),
            )
            if failure is not None and status == "failed" and failure["next_step"] in PAUSING_STEPS and not auto_paused:
                # Balance and budgets are checked after acceptance, so they arrive as a
                # failed task. The remaining items would be accepted only to fail too.
                has_pending = connection.execute(
                    "SELECT 1 FROM batch_items WHERE batch_id = ? AND status = 'pending' LIMIT 1",
                    (batch["id"],),
                ).fetchone()
                if has_pending is not None:
                    blocked, auto_paused = _block_submissions(
                        connection, batch["id"], blocked, code=failure["code"],
                        message=failure["message"], pause_now=True,
                    )
            connection.commit()
        _refresh_batch_status(connection, batch["id"])
        connection.commit()
        result = batch_summary(connection, get_batch(connection, batch["id"]))
        result["submitted_now"] = submitted
        result["downloaded_now"] = downloaded
        if asset_downloads:
            result["asset_downloads_now"] = asset_downloads
        if artifact_warnings:
            result["warnings"] = artifact_warnings
        if refresh_errors:
            result["refresh_errors"] = refresh_errors
            result["next_action_args"] = ["batch", "status", batch["id"], "--refresh"]
            result.setdefault("warnings", []).append({
                "code": "batch_refresh_incomplete",
                "message": "部分任务未能查询到最新状态，当前进度可能不是最新；请再次刷新该批次，无需重新提交。",
            })
        if _include_results:
            _attach_batch_results(connection, get_batch(connection, batch["id"]), result)
        outcome_payload: dict[str, Any] = {
            "ok": not bool(result.get("partial") or refresh_errors or auto_paused), "batch": result,
        }
        if auto_paused:
            outcome_payload["paused"] = True
            outcome_payload["auto_paused"] = True
        return outcome_payload
    finally:
        connection.close()


def refresh_batch(client: AsynxClient, batch_id: str | None) -> dict[str, Any]:
    """Refresh already submitted tasks and downloads without advancing the queue."""
    return poll_batch(client, batch_id, _refresh_only=True)


def set_batch_paused(batch_id: str | None, paused: bool) -> dict[str, Any]:
    connection = connect_db()
    try:
        batch = get_batch(connection, batch_id)
        if batch["status"] in {"completed", "canceled"}:
            raise AsxError("该批次已结束或已取消，无法暂停或继续；如需更多结果请新建批次。", code="batch_finished")
        status = "paused" if paused else "active"
        connection.execute(
            "UPDATE batches SET status = ?, blocked_json = NULL, updated_at = ? WHERE id = ?",
            (status, utc_now(), batch["id"]),
        )
        connection.commit()
        return {"ok": True, "batch": batch_summary(connection, get_batch(connection, batch["id"]))}
    finally:
        connection.close()


def cancel_batch(client: AsynxClient, batch_id: str | None) -> dict[str, Any]:
    connection = connect_db()
    try:
        batch = get_batch(connection, batch_id)
        if batch["status"] == "completed":
            return {"ok": True, "batch": batch_summary(connection, batch), "finished": True}
        connection.execute(
            "UPDATE batches SET cancel_requested = 1, updated_at = ? WHERE id = ?",
            (utc_now(), batch["id"]),
        )
        connection.execute(
            "UPDATE tasks SET status = 'canceled', updated_at = ? "
            "WHERE remote_task_id IS NULL AND idempotency_key IN "
            "(SELECT idempotency_key FROM batch_items WHERE batch_id = ? "
            "AND status IN ('pending', 'submitting'))",
            (utc_now(), batch["id"]),
        )
        connection.execute(
            "UPDATE batch_items SET status = 'canceled', error_json = NULL, updated_at = ? "
            "WHERE batch_id = ? AND status IN ('pending', 'submitting')",
            (utc_now(), batch["id"]),
        )
        connection.commit()
        remote = connection.execute(
            "SELECT * FROM batch_items WHERE batch_id = ? AND task_id IS NOT NULL "
            "AND status IN ('submitted', 'queued', 'running', 'delayed', 'canceling')",
            (batch["id"],),
        ).fetchall()
        for item in remote:
            try:
                task, request_id = client.cancel(str(item["task_id"]))
                status = task.get("status") if isinstance(task.get("status"), str) else "canceling"
                _update_item(
                    connection,
                    int(item["id"]),
                    status=cast(str, status),
                    request_id=request_id,
                )
            except AsxError as exc:
                _update_item(
                    connection,
                    int(item["id"]),
                    status=item["status"],
                    error=exc.payload().get("error"),
                )
            connection.commit()
        _refresh_batch_status(connection, batch["id"])
        connection.commit()
        summary = batch_summary(connection, get_batch(connection, batch["id"]))
        payload: dict[str, Any] = {"ok": True, "batch": summary}
        if summary["status"] != "canceled":
            payload["cancel_requested"] = True
            payload["warning"] = "取消请求可能仍在处理中，已开始的任务可能继续执行并产生费用。"
        else:
            payload["finished"] = True
        return payload
    finally:
        connection.close()


def wait_for_batch(
    client: AsynxClient,
    batch_id: str | None,
    *,
    interval: float,
    max_wait: float,
) -> dict[str, Any]:
    if interval < 1 or interval > 300:
        raise AsxError(
            "查询间隔须为 1–300 秒，请调整 --interval。", code="invalid_poll_interval"
        )
    if max_wait < 0:
        raise AsxError("最长等待时间不能为负数；--max-wait 设为 0 表示不限时。", code="invalid_max_wait")
    started = time.monotonic()
    known_id = batch_id
    try:
        while True:
            result = poll_batch(client, batch_id, _include_results=False)
            batch = result["batch"]
            known_id = batch["id"]
            if result.get("paused"):
                return _finish_batch_result(result)
            if batch["status"] in {"completed", "canceled"} and not batch["pending_download"]:
                return _finish_batch_result(result)
            if max_wait and time.monotonic() - started >= max_wait:
                result["wait_timeout"] = True
                return _finish_batch_result(result)
            time.sleep(interval)
    except KeyboardInterrupt:
        raise AsxError(
            "等待已中断，已提交的任务未取消，剩余项目尚未提交。请继续等待该批次，无需重新创建。",
            code="interrupted",
            exit_code=130,
            details={"next_action_args": ["batch", "wait", *([known_id] if known_id else [])]},
        ) from None


def execute_batch(
    client: AsynxClient | None, args: argparse.Namespace
) -> tuple[dict[str, Any], int]:
    action = args.batch_command
    if action == "list":
        return list_batches(), 0
    if action == "status":
        refresh_warnings: list[dict[str, Any]] = []
        refresh_errors: list[dict[str, Any]] = []
        if args.refresh:
            if client is None:
                from .oauth import login_required
                raise login_required()
            # Status reads may download existing results, but never create paid tasks.
            refreshed = poll_batch(client, args.batch_id, _refresh_only=True, _include_results=False)
            refresh_warnings = refreshed["batch"].get("warnings", [])
            refresh_errors = refreshed["batch"].get("refresh_errors", [])
        snapshot = batch_status(args.batch_id, include_items=args.items)
        if refresh_warnings:
            snapshot["batch"].setdefault("warnings", []).extend(refresh_warnings)
        if refresh_errors:
            snapshot["ok"] = False
            snapshot["batch"]["refresh_errors"] = refresh_errors
            snapshot["batch"]["next_action_args"] = [
                "batch", "status", snapshot["batch"]["id"], "--refresh",
            ]
        return snapshot, 4 if refresh_errors else 0
    if action in {"pause", "resume"}:
        return set_batch_paused(args.batch_id, paused=action == "pause"), 0
    if client is None:
        from .oauth import login_required
        raise login_required()
    if action == "poll":
        result = poll_batch(client, args.batch_id, submissions_limit=args.limit)
        return result, 0 if result["ok"] else 4
    if action == "wait":
        result = wait_for_batch(
            client, args.batch_id, interval=args.interval, max_wait=wait_limit(args)
        )
        return result, 0 if result["ok"] else 4
    if action == "cancel":
        return cancel_batch(client, args.batch_id), 0
    if action == "create":
        duration = getattr(args, "duration", None)
        is_audio = args.operation in AUDIO_TASK_TYPES
        audio_options = audio_options_from_args(args, include_extra=is_audio)
        if not is_audio and audio_options:
            raise AsxError("此批次类型不支持音频参数。", code="conflicting_batch_options")
        content = getattr(args, "text", None) if args.operation == "audio.speech" else args.prompt
        if is_audio and (args.operation == "audio.speech" and args.prompt is not None or args.operation == "audio.sound_effect" and getattr(args, "text", None) is not None):
            raise AsxError("语音使用 --text，音效使用 --prompt。", code="conflicting_batch_options")
        if is_audio and (args.image or args.reference or any(getattr(args, field, None) is not None for field in ("resolution", "first_frame", "last_frame", "reference_video", "reference_audio"))):
            raise AsxError("音频批次不支持图片或视频输入。", code="conflicting_batch_options")
        if is_audio and duration is not None:
            audio_options["duration_seconds"] = duration
        log("正在计算批次报价……" if getattr(args, "quote", False) else "正在创建批次并提交任务……")
        references = args.reference if args.operation in {"generate", "video.generate"} else args.image
        if args.operation == "video.generate" and args.image:
            raise AsxError("视频参考图请通过 --reference 或 --first-frame 传入。", code="conflicting_batch_options")
        if args.operation != "video.generate" and not is_audio and any(
            getattr(args, field, None) is not None
            for field in ("duration", "resolution", "first_frame", "last_frame", "reference_video", "reference_audio")
        ):
            raise AsxError("图片批次不支持视频参数。", code="conflicting_batch_options")
        if args.operation == "edit" and not references:
            raise AsxError("编辑批次至少需要一张输入图片。", code="missing_edit_image")
        items_file = getattr(args, "items_file", None)
        if (content is None) == (items_file is None):
            raise AsxError(
                "请提供 --prompt / 语音 --text（同一内容生成多份）或 --items-file，二者选一。",
                code="conflicting_batch_options",
            )
        items = read_items_file(items_file, video=args.operation == "video.generate", audio=args.operation if is_audio else None) if items_file else None
        if items is not None and args.total != 1:
            raise AsxError("使用 --items-file 时任务数由清单决定，请不要同时指定 --total。", code="conflicting_batch_options")
        created = create_batch(
            client,
            operation=args.operation,
            prompt=content if items is None else items[0]["text" if args.operation == "audio.speech" else "prompt"],
            model_selector=args.model,
            image_size=args.image_size,
            aspect_ratio=args.aspect_ratio,
            quality=args.quality,
            count=args.count,
            output_format=args.output_format,
            references=references,
            mask=args.mask,
            total=args.total,
            name=args.name,
            output_dir=args.output_dir,
            keep_reference_original=args.keep_reference_original,
            options=options_from_args(args, include_extra=not is_audio),
            duration=duration if duration is not None else 5,
            resolution=getattr(args, "resolution", None) or "720p",
            first_frame=getattr(args, "first_frame", None), last_frame=getattr(args, "last_frame", None),
            reference_videos=getattr(args, "reference_video", None),
            reference_audios=getattr(args, "reference_audio", None),
            items=items,
            quote_only=bool(getattr(args, "quote", False)),
            audio_options=audio_options if is_audio else None,
        )
        if getattr(args, "quote", False):
            return created, 0
        progressed = poll_batch(client, created["id"], submissions_limit=args.limit)
        progressed["created"] = True
        return progressed, 0 if progressed["ok"] else 4
    if action == "add":
        if args.prompt is not None and getattr(args, "text", None) is not None:
            raise AsxError("--prompt 与 --text 不能同时使用。", code="conflicting_batch_options")
        references = args.reference if args.reference else args.image if args.image else None
        result = add_to_batch(
            client,
            args.batch_id,
            total=args.total,
            prompt=args.prompt,
            references=references,
            mask=args.mask,
            count=args.count,
            image_size=args.image_size,
            aspect_ratio=args.aspect_ratio,
            quality=args.quality,
            output_format=args.output_format,
            keep_reference_original=args.keep_reference_original,
            options=options_from_args(args, include_extra=False),
            duration=getattr(args, "duration", None), resolution=getattr(args, "resolution", None),
            first_frame=getattr(args, "first_frame", None), last_frame=getattr(args, "last_frame", None),
            reference_videos=getattr(args, "reference_video", None),
            reference_audios=getattr(args, "reference_audio", None),
            audio_options=audio_options_from_args(args, include_extra=False),
            extra=parse_extra(args.extra) if getattr(args, "extra", None) is not None else None,
        )
        progressed = poll_batch(client, result["id"], submissions_limit=args.limit)
        progressed["added"] = args.total
        return progressed, 0 if progressed["ok"] else 4
    raise AssertionError("unreachable")
