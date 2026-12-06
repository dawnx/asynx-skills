"""Audio creation uses the gateway contract and the shared task journal."""
from __future__ import annotations

import argparse
import json
import math
import re
from typing import Any

from .constants import SERVICE_DEFAULT_MODEL
from .errors import AsxError
from .provider_options import parse_extra, validate_extra

AUDIO_TASK_TYPES = frozenset({"audio.speech", "audio.sound_effect"})
SPEECH_FIELDS = frozenset({"text", "voice_id", "language_code", "voice_settings", "seed", "output_format", "extra"})
SOUND_EFFECT_FIELDS = frozenset({"prompt", "duration_seconds", "loop", "prompt_influence", "output_format", "extra"})
# Bounds of the public audio schema; model-specific ranges stay with the service.
CONTENT_LIMITS = {"text": 100_000, "prompt": 32_000}
MAX_DURATION_SECONDS = 3600
VOICE_SETTING_RANGES = {"stability": (0, 1), "similarity_boost": (0, 1), "style": (0, 1), "speed": (0, None)}
# The service rejects these top-level extra keys for audio: each has its own field.
AUDIO_EXTRA_RESERVED = frozenset({
    "text", "voice_id", "voice_settings", "language_code", "seed", "model_id",
    "duration_seconds", "loop", "prompt_influence", "output_format",
})


def validate_audio_input(task_type: str, value: dict[str, Any]) -> None:
    fields = SPEECH_FIELDS if task_type == "audio.speech" else SOUND_EFFECT_FIELDS
    content = "text" if task_type == "audio.speech" else "prompt"
    if set(value) - fields or not isinstance(value.get(content), str) or not value[content].strip():
        raise AsxError(f"音频请求须提供非空 {content}，且只能包含对应任务的公开参数。", code="invalid_audio_input")
    if len(value[content]) > CONTENT_LIMITS[content]:
        raise AsxError(f"{content} 最多 {CONTENT_LIMITS[content]} 个字符，请拆分后分别生成。", code="invalid_audio_input")
    if "extra" in value:
        validate_extra(value["extra"])
        reserved = sorted(key for key in value["extra"] if str(key).lower() in AUDIO_EXTRA_RESERVED)
        if reserved:
            raise AsxError(f"extra 不能包含 {reserved[0]}，请使用对应的公开参数。", code="invalid_extra_parameters")
    if task_type == "audio.speech" and (not isinstance(value.get("voice_id"), str) or not value["voice_id"].strip()):
        raise AsxError("请先通过 audio voices 选择音色，再提供 --voice-id。", code="missing_voice_id")
    if task_type == "audio.speech" and not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", value["voice_id"]):
        raise AsxError("voice_id 须为 audio voices 返回的音色 ID（字母、数字、下划线或连字符）。", code="invalid_audio_input")
    output = value.get("output_format")
    if output is not None and (not isinstance(output, str) or not re.fullmatch(r"(?:mp3_[1-9]\d*_[1-9]\d*|wav_[1-9]\d*)", output)):
        raise AsxError("音频输出格式须为 mp3_<采样率>_<比特率> 或 wav_<采样率>，具体支持范围以模型说明为准。", code="invalid_audio_format")
    for key in ("duration_seconds", "prompt_influence"):
        if key in value and (type(value[key]) not in (int, float) or not math.isfinite(value[key])):
            raise AsxError(f"{key} 须为有限数值。", code="invalid_audio_input")
    if "duration_seconds" in value and not 0 < value["duration_seconds"] <= MAX_DURATION_SECONDS:
        raise AsxError("音效时长须为正数且不超过 3600 秒；模型支持的范围见 models describe。", code="invalid_audio_input")
    if "prompt_influence" in value and not 0 <= value["prompt_influence"] <= 1:
        raise AsxError("prompt_influence 须介于 0 和 1 之间。", code="invalid_audio_input")
    if "loop" in value and type(value["loop"]) is not bool:
        raise AsxError("loop 须为布尔值。", code="invalid_audio_input")
    if "seed" in value and (type(value["seed"]) is not int or not 0 <= value["seed"] <= 4294967295):
        raise AsxError("seed 须为 0–4294967295 的整数。", code="invalid_audio_input")
    if "language_code" in value and (not isinstance(value["language_code"], str) or not 2 <= len(value["language_code"]) <= 16):
        raise AsxError("language_code 须为 2–16 个字符的语言代码，例如 zh、en。", code="invalid_audio_input")
    if "voice_settings" in value:
        if not isinstance(value["voice_settings"], dict):
            raise AsxError("voice_settings 须为 JSON 对象。", code="invalid_audio_input")
        _validate_voice_settings(value["voice_settings"])


def _validate_voice_settings(settings: dict[str, Any]) -> None:
    known = {*VOICE_SETTING_RANGES, "use_speaker_boost"}
    unknown = sorted(set(settings) - known)
    if unknown:
        raise AsxError(
            f"voice_settings 不支持 {unknown[0]}；可用 stability、similarity_boost、style、speed、use_speaker_boost。",
            code="invalid_audio_input",
        )
    if settings.get("use_speaker_boost") is not None and type(settings["use_speaker_boost"]) is not bool:
        raise AsxError("voice_settings.use_speaker_boost 须为布尔值。", code="invalid_audio_input")
    for key, (low, high) in VOICE_SETTING_RANGES.items():
        number = settings.get(key)
        if number is None:
            continue
        if type(number) not in (int, float) or not math.isfinite(number) or not (
            (number >= low if key != "speed" else number > low) and (high is None or number <= high)
        ):
            limit = "大于 0" if key == "speed" else "介于 0 和 1 之间"
            raise AsxError(f"voice_settings.{key} 须为{limit}的数值。", code="invalid_audio_input")


def build_audio_task(task_type: str, task_input: dict[str, Any], model_selector: str | None = None) -> tuple[dict[str, Any], str, None]:
    if task_type not in AUDIO_TASK_TYPES:
        raise AsxError("不支持的音频任务类型。", code="invalid_audio_input")
    value = {key: item for key, item in task_input.items() if item is not None}
    validate_audio_input(task_type, value)
    if model_selector is not None and (not model_selector.strip() or len(model_selector) > 160):
        raise AsxError("模型名称须为 1–160 个字符。", code="invalid_model")
    body: dict[str, Any] = {"task_type": task_type, "input": value, "asset_delivery": "asynx"}
    if model_selector is not None:
        body["model"] = model_selector
    return body, model_selector or SERVICE_DEFAULT_MODEL, None


def audio_options_from_args(args: argparse.Namespace, *, include_extra: bool = True) -> dict[str, Any]:
    value = {key: getattr(args, key) for key in (
        "text", "voice_id", "language_code", "voice_settings", "seed", "loop", "prompt_influence",
    ) if getattr(args, key, None) is not None}
    if "voice_settings" in value and isinstance(value["voice_settings"], str):
        try:
            value["voice_settings"] = json.loads(value["voice_settings"])
        except ValueError as exc:
            raise AsxError("--voice-settings 须为 JSON 对象。", code="invalid_audio_input") from exc
    if include_extra and getattr(args, "extra", None) is not None:
        value["extra"] = parse_extra(args.extra)
    return value


def body_from_audio_args(args: argparse.Namespace, task_type: str) -> tuple[dict[str, Any], str, None]:
    value = audio_options_from_args(args)
    if task_type == "audio.sound_effect":
        value["prompt"] = args.prompt
        value["duration_seconds"] = getattr(args, "duration", None)
    value["output_format"] = getattr(args, "output_format", None)
    return build_audio_task(task_type, value, getattr(args, "model", None))
