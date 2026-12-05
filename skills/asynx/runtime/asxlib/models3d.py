"""3D model requests use the public model.* contract, never provider fields."""
from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Any

from . import uploads
from .constants import MAX_MODEL_SOURCE_BYTES
from .errors import AsxError
from .images import _cached_models, _looks_canonical, cache_models, resolve_model
from .reference_media import prepare_inputs

MODEL_TASK_TYPE = "model.generate"
RIG_CHECK_TASK_TYPE = "model.rig_check"
SPLAT_TASK_TYPE = "model.splat"
# `model <command>` and the task type it submits.
MODEL_COMMAND_TASK_TYPES = {
    "generate": MODEL_TASK_TYPE, "rig-check": RIG_CHECK_TASK_TYPE, "rig": "model.rig",
    "animate": "model.retarget", "convert": "model.convert", "texture": "model.texture",
    "retopology": "model.retopology", "uv": "model.uv", "segment": "model.segment",
    "complete": "model.complete", "multiview": "model.multiview",
    "multiview-edit": "model.multiview_edit", "splat": SPLAT_TASK_TYPE,
}
# Task types whose result is a model the next operation can work on.
_GEOMETRY = (
    "model.generate", "model.rig", "model.retarget", "model.texture", "model.retopology",
    "model.uv", "model.segment", "model.complete",
)
_RIGGABLE = ("model.generate", "model.texture", "model.retopology", "model.uv")
_EDITABLE = (*_RIGGABLE, "model.segment", "model.complete")
# Four fixed views exist only in the provider account that made them.
MULTIVIEW_SOURCE_TASK_TYPES = ("model.multiview", "model.multiview_edit")
# Which earlier task each follow-up accepts as its source. A local model file can
# stand in for a generated model; retarget needs the service's own rig, completion
# the service's own segmentation, and a view edit the service's own views.
MODEL_SOURCE_TASK_TYPES = {
    RIG_CHECK_TASK_TYPE: _RIGGABLE,
    "model.rig": _RIGGABLE,
    "model.retarget": ("model.rig",),
    "model.convert": _GEOMETRY,
    "model.texture": _EDITABLE,
    "model.retopology": _EDITABLE,
    "model.uv": _EDITABLE,
    "model.segment": _EDITABLE,
    "model.complete": ("model.segment",),
    # Only the original views can be edited; an edit cannot be edited again.
    "model.multiview_edit": ("model.multiview",),
}
# Follow-ups that start from one image instead of an earlier task.
MODEL_IMAGE_TASK_TYPES = frozenset({"model.multiview", SPLAT_TASK_TYPE})
# Follow-ups whose result is four images, one per view, instead of a model.
VIEW_TASK_TYPES = frozenset(MULTIVIEW_SOURCE_TASK_TYPES)
VIEW_NAMES = ("front", "left", "back", "right")
MODEL_OPERATION_NAMES = {
    MODEL_TASK_TYPE: "生成", RIG_CHECK_TASK_TYPE: "绑定检查", "model.rig": "骨骼绑定",
    "model.retarget": "动画", "model.convert": "格式转换", "model.texture": "重新贴图",
    "model.retopology": "重拓扑", "model.uv": "UV 展开", "model.segment": "部件分割",
    "model.complete": "部件补全", "model.multiview": "四视图", "model.multiview_edit": "四视图修改",
    SPLAT_TASK_TYPE: "高斯泼溅",
}
# The model file a follow-up of these types delivers; GLB is all this client verifies.
_GLB_OUTPUT_TYPES = frozenset({"model.texture", "model.retopology", "model.uv", "model.segment", "model.complete"})
RIG_TYPES = ("biped", "quadruped", "hexapod", "octopod", "avian", "serpentine", "aquatic", "others")
SKELETON_PROFILES = ("tripo", "mixamo", "actorcore", "unity", "unreal", "vrm")
RIGGED_FORMATS = ("glb", "fbx")
CONVERT_FORMATS = ("gltf", "fbx", "usdz", "obj", "stl", "3mf")
# Local model files the service accepts as a source, by extension.
MODEL_SOURCE_FORMATS = tuple(uploads.MODEL_UPLOAD_TYPES)
MAX_MODEL_PROMPT_CHARACTERS = 1024
MAX_MODEL_NEGATIVE_PROMPT_CHARACTERS = 255
MAX_MODEL_FACES = 2_000_000
# Motions one animation task can carry; each is charged.
MAX_MODEL_ANIMATIONS = 5
MAX_MODEL_SEED = 2**31 - 1
TEXTURE_QUALITIES = ("fast", "standard", "detailed", "extreme")
GEOMETRY_QUALITIES = ("standard", "detailed")
TEXTURE_ALIGNMENTS = ("original_image", "geometry")
SEGMENT_GRANULARITIES = ("simple", "balanced", "detailed")
COMPLETION_MODES = ("ai", "quick_cap")
CONVERT_TEXTURE_FORMATS = ("jpeg", "png", "webp", "bmp", "tiff", "tga", "exr", "hdr", "dpx")
MAX_PART_NAMES = 64
MAX_PART_NAME_CHARACTERS = 128
# The options a model may price on top of an operation's amount, and the flags
# that request each one; a model that lists none of them charges its base price.
PRICED_OPTION_FLAGS = {
    "texture_hd": "--texture-quality detailed",
    "texture_8k": "--texture-quality extreme",
    "geometry_detailed": "--geometry-quality detailed",
    "quad": "--quad",
    "low_poly": "--low-poly",
    "parts": "--parts",
    "convert_advanced": "高级转换参数（--max-faces，或 --quad、--texture-size 等任一项设为非默认值）",
    "ai_completion": "AI 补全（model complete 的默认方式，可改用 --completion quick_cap）",
}
_ANIMATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_-]{0,127}")
_LIST_MODELS_ARGS = ["models", "--modality", "model"]
_LIST_MODELS_HINT = "可运行 models --modality model 查看可用的 3D 模型及各自提供的操作。"


def _offering(models: list[dict[str, Any]], task_type: str) -> list[dict[str, Any]]:
    return [
        model for model in models
        if task_type in model.get("task_types", []) and isinstance(model.get("name"), str)
    ]


def resolve_model3d(
    client: Any, selector: str | None, task_type: str = MODEL_TASK_TYPE
) -> tuple[str, str | None]:
    """Pick the catalog entry for one 3D operation without a built-in default.

    Names are operator-defined. Generation is usually offered by several entries;
    the other operations are usually served together by one tools entry.
    """
    scope = getattr(client, "cache_scope", None)
    models = _cached_models(client.base_url, scope=scope)
    request_id: str | None = None
    requested = selector.strip() if selector is not None else None
    if requested is not None:
        if not 1 <= len(requested) <= 160:
            raise AsxError("模型名称须为 1–160 个字符，请检查名称是否正确。", code="invalid_model")
        exact = [
            model for model in _offering(models or [], task_type)
            if str(model["name"]).casefold() == requested.casefold()
        ]
        if len(exact) == 1:
            return str(exact[0]["name"]), None
        if _looks_canonical(requested):
            return requested, None
    # A catalog cached before this operation was listed must not hide it.
    if models is None or not _offering(models, task_type):
        models, request_id = client.models()
        cache_models(client.base_url, models, scope=scope)
    available = [str(model["name"]) for model in _offering(models, task_type)]
    operation = MODEL_OPERATION_NAMES[task_type]
    if not available:
        raise AsxError(
            f"当前账户没有可用于{operation}的 3D 模型，暂时无法执行该操作。" + _LIST_MODELS_HINT,
            code="no_compatible_model",
            details={"task_type": task_type, "next_action_args": _LIST_MODELS_ARGS},
        )
    if requested is not None:
        return str(resolve_model(models, requested, task_type)["name"]), request_id
    if len(available) == 1:
        return available[0], request_id
    raise AsxError(
        f"当前账户有 {len(available)} 个可用于{operation}的 3D 模型，请通过 --model 指定其中一个。"
        + _LIST_MODELS_HINT,
        code="model_required",
        details={"task_type": task_type, "available": available, "next_action_args": _LIST_MODELS_ARGS},
    )


def _bounded_integer(value: Any, *, minimum: int, maximum: int, message: str, code: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise AsxError(message, code=code)
    return value


def _prepared_image(value: str) -> str:
    """One input image: same limits and encoding as image references; URLs are passed through."""
    prepared, _mask = prepare_inputs([value], mask=None, keep_original=False)
    return prepared[0]


def _model_text(value: str, *, label: str) -> str:
    if not value.strip() or len(value) > MAX_MODEL_PROMPT_CHARACTERS:
        raise AsxError(f"{label}须为 1–{MAX_MODEL_PROMPT_CHARACTERS} 个字符。", code="invalid_prompt")
    return value


def _seed(value: int) -> int:
    return _bounded_integer(
        value, minimum=0, maximum=MAX_MODEL_SEED,
        message=f"随机种子须为 0–{MAX_MODEL_SEED} 的整数。", code="invalid_model_seed",
    )


def _max_faces(value: int) -> int:
    return _bounded_integer(
        value, minimum=1, maximum=MAX_MODEL_FACES,
        message=f"面数上限须为 1–{MAX_MODEL_FACES} 的整数。", code="invalid_max_faces",
    )


def build_model_task(
    client: Any, *, prompt: str | None = None, image: str | None = None,
    negative_prompt: str | None = None, model_selector: str | None = None,
    texture: bool = True, pbr: bool = True, max_faces: int | None = None,
    seed: int | None = None, texture_seed: int | None = None,
    texture_quality: str | None = None, geometry_quality: str | None = None,
    quad: bool = False, low_poly: bool = False, parts: bool = False,
    views: dict[str, str] | None = None, source: dict[str, str] | None = None,
) -> tuple[dict[str, Any], str, str | None]:
    """A model.generate body: text, one image, or several views (``views`` or a multiview ``source``)."""
    task_input: dict[str, Any]
    if views is not None or source is not None:
        if prompt is not None or image is not None or negative_prompt is not None:
            raise AsxError(
                "多视图生成只接受视角图（--front 等）或四视图任务（--source），"
                "不能与 --prompt、--image、--negative-prompt 或 --from-task 同时使用。",
                code="conflicting_model_inputs",
            )
        if views is not None and source is not None:
            raise AsxError(
                "--front/--left/--back/--right 与 --source 只能选一种：传入视角图，或指定一个四视图任务。",
                code="conflicting_model_inputs",
            )
        task_input = {"mode": "multiview"}
        if source is not None:
            task_input["source"] = dict(source)
    elif prompt is not None and image is not None:
        raise AsxError(
            "--prompt 与 --image 不能同时使用：文字生成只接受描述，图片生成只接受一张参考图。",
            code="conflicting_model_inputs",
        )
    elif prompt is None and image is None:
        raise AsxError(
            "请通过 --prompt 提供文字描述，或通过 --image 提供一张参考图，二者选其一；"
            "多视图生成用 --front 加至少一张 --left/--back/--right，或用 --source 指定四视图任务。",
            code="missing_model_input",
        )
    elif image is not None:
        if negative_prompt is not None:
            raise AsxError("--negative-prompt 仅用于文字生成，不能与参考图同时使用。", code="conflicting_model_inputs")
        task_input = {"mode": "image"}
    else:
        text = prompt if prompt is not None else ""
        if not text.strip() or len(text) > MAX_MODEL_PROMPT_CHARACTERS:
            raise AsxError(f"3D 模型描述须为 1–{MAX_MODEL_PROMPT_CHARACTERS} 个字符。", code="invalid_prompt")
        task_input = {"mode": "text", "prompt": text}
        if negative_prompt is not None:
            if not 1 <= len(negative_prompt) <= MAX_MODEL_NEGATIVE_PROMPT_CHARACTERS:
                raise AsxError(
                    f"排除内容描述须为 1–{MAX_MODEL_NEGATIVE_PROMPT_CHARACTERS} 个字符；无需排除时请省略该参数。",
                    code="invalid_negative_prompt",
                )
            task_input["negative_prompt"] = negative_prompt
    if views is not None:
        if "front" not in views or len(views) < 2:
            raise AsxError(
                "多视图生成须提供正面图 --front，并至少再提供 --left、--back、--right 中的一张。",
                code="missing_model_input",
            )
    texture_options: dict[str, Any] = {}
    if not texture:
        # Each of these is paid or meaningless on a model without a texture.
        if texture_seed is not None or texture_quality is not None:
            raise AsxError(
                "--texture-seed 与 --texture-quality 仅在生成贴图时有效，不能与 --no-texture 同时使用。",
                code="conflicting_model_inputs",
            )
        texture_options["enabled"] = False
    elif parts:
        raise AsxError(
            "--parts（分部件生成）的结果不带贴图，须同时加 --no-texture。", code="conflicting_model_inputs",
        )
    if texture_quality is not None:
        texture_options["quality"] = texture_quality
    if not pbr:
        texture_options["pbr"] = False
    if texture_seed is not None:
        texture_options["seed"] = _seed(texture_seed)
    geometry: dict[str, Any] = {}
    if max_faces is not None:
        geometry["max_faces"] = _max_faces(max_faces)
    if seed is not None:
        geometry["seed"] = _seed(seed)
    if geometry_quality is not None:
        geometry["quality"] = geometry_quality
    if quad:
        geometry["topology"] = "quad"
    if low_poly:
        geometry["low_poly"] = True
    if parts:
        geometry["parts"] = True
    if image is not None:
        task_input["image"] = _prepared_image(image)
    if views is not None:
        task_input["views"] = {name: _prepared_image(views[name]) for name in VIEW_NAMES if name in views}
    if texture_options:
        task_input["texture"] = texture_options
    if geometry:
        task_input["geometry"] = geometry
    # GLB is the only format this client can verify after download.
    task_input["output"] = {"formats": ["glb"]}
    model, request_id = resolve_model3d(client, model_selector)
    body = {"task_type": MODEL_TASK_TYPE, "model": model, "asset_delivery": "asynx", "input": task_input}
    return body, model, request_id


def body_from_model_args(
    client: Any, args: argparse.Namespace, source: dict[str, str] | None = None
) -> tuple[dict[str, Any], str, str | None]:
    views = {name: getattr(args, name) for name in VIEW_NAMES if getattr(args, name, None) is not None}
    return build_model_task(
        client, prompt=getattr(args, "prompt", None), image=getattr(args, "image", None),
        negative_prompt=getattr(args, "negative_prompt", None), model_selector=getattr(args, "model", None),
        texture=not getattr(args, "no_texture", False), pbr=not getattr(args, "no_pbr", False),
        max_faces=getattr(args, "max_faces", None), seed=getattr(args, "seed", None),
        texture_seed=getattr(args, "texture_seed", None),
        texture_quality=getattr(args, "texture_quality", None),
        geometry_quality=getattr(args, "geometry_quality", None),
        quad=getattr(args, "quad", False), low_poly=getattr(args, "low_poly", False),
        parts=getattr(args, "parts", False), views=views or None, source=source,
    )


def model_file_source(path_text: str, task_type: str) -> dict[str, str]:
    """The source for a local model file: checked by name and size, kept for upload.

    The content is not read for its shape; the service passes it on and the
    provider judges it. The request holds an upload token until it is sent.
    """
    if task_type == "model.retarget":
        raise AsxError(
            "本地模型文件不能直接套用动画：动画只能套用在 Asynx 骨骼绑定任务的结果上。"
            f"请先运行 model rig --file {path_text} 绑定骨骼，完成后再用该任务 ID 运行 "
            "model animate --source <任务 ID> --animation <动画标识>。",
            code="model_file_needs_rig",
            details={"next_action_args": ["model", "rig", "--file", path_text]},
        )
    if task_type in {"model.complete", "model.multiview_edit"}:
        needed = "model segment" if task_type == "model.complete" else "model multiview"
        raise AsxError(
            f"{MODEL_OPERATION_NAMES[task_type]}只接受 Asynx 任务作为来源，不接受本地文件："
            f"请先运行 {needed}，再用该任务 ID 通过 --source 传入。",
            code="model_source_requires_task",
        )
    path = Path(path_text).expanduser()
    extension = path.suffix.lower().removeprefix(".")
    if extension not in MODEL_SOURCE_FORMATS:
        raise AsxError(
            "本地 3D 模型文件须为 GLB、FBX、OBJ 或 STL 格式，按文件扩展名判断；"
            "GLTF 等其他格式请先导出为其中一种。",
            code="unsupported_model_file",
            details={"accepted_formats": list(MODEL_SOURCE_FORMATS)},
        )
    if not path.is_file():
        raise AsxError(f"3D 模型文件不存在，请检查路径：{path}", code="model_file_not_found")
    try:
        # The size is checked before reading, so an oversized file is never loaded.
        _check_model_file_size(path, path.stat().st_size)
        data = path.read_bytes()
    except OSError as exc:
        raise AsxError(f"3D 模型文件读取失败，请检查文件是否可访问：{path}", code="model_file_read_failed") from exc
    _check_model_file_size(path, len(data))
    return {"file_id": uploads.stage(data, extension)}


def _check_model_file_size(path: Path, size: int) -> None:
    if size > MAX_MODEL_SOURCE_BYTES:
        raise AsxError(
            f"3D 模型文件超过 {MAX_MODEL_SOURCE_BYTES // 1_000_000} MB（{MAX_MODEL_SOURCE_BYTES:,} 字节）上限，"
            "请先减面或压缩后再使用。",
            code="model_file_too_large", details={"max_bytes": MAX_MODEL_SOURCE_BYTES},
        )
    if size <= 0:
        raise AsxError(f"3D 模型文件为空，请检查文件：{path}", code="empty_model_file")


def _animations(values: list[str]) -> list[str]:
    """One to five distinct motions, in the order given; each one is charged."""
    for value in values:
        if _ANIMATION_ID.fullmatch(value) is None:
            raise AsxError(
                "动画标识须为 1–128 个英文、数字、冒号、下划线或连字符，并以英文或数字开头，例如 preset:walk。",
                code="invalid_animation",
            )
    if not values or len(values) > MAX_MODEL_ANIMATIONS:
        raise AsxError(
            f"一个动画任务可套用 1–{MAX_MODEL_ANIMATIONS} 个动画，每个用一次 --animation 指定；"
            f"超过 {MAX_MODEL_ANIMATIONS} 个时请分成多个任务提交。",
            code="invalid_animation",
        )
    if len(set(values)) != len(values):
        raise AsxError("同一个动画不能重复指定：重复的动画会多计费一次，结果却只有一份。", code="invalid_animation")
    return list(values)


def _part_names(values: list[str] | None) -> list[str] | None:
    if not values:
        return None
    if len(values) > MAX_PART_NAMES or any(not 1 <= len(value) <= MAX_PART_NAME_CHARACTERS for value in values):
        raise AsxError(
            f"--part 最多指定 {MAX_PART_NAMES} 个部件，每个部件名 1–{MAX_PART_NAME_CHARACTERS} 个字符。",
            code="invalid_part_names",
        )
    return list(values)


def _view_edits(values: list[str]) -> list[dict[str, str]]:
    """One to four edits, at most one per view; each edited view is charged."""
    edits: list[dict[str, str]] = []
    for value in values:
        view, separator, prompt = value.partition("=")
        if not separator or view.strip() not in VIEW_NAMES:
            raise AsxError(
                "--edit 的格式为 视角=修改要求，视角为 front、left、back 或 right，例如 --edit \"front=把帽子改成红色\"。",
                code="invalid_view_edit",
            )
        edits.append({"view": view.strip(), "prompt": _model_text(prompt, label="视角修改要求")})
    if not edits or len(edits) > len(VIEW_NAMES):
        raise AsxError("一个四视图修改任务可修改 1–4 个视角，每个用一次 --edit 指定。", code="invalid_view_edit")
    if len({edit["view"] for edit in edits}) != len(edits):
        raise AsxError(
            "同一个视角不能重复修改：每个视角单独计费，重复的修改只会保留一个。请把要求合并到一条 --edit 中。",
            code="invalid_view_edit",
        )
    return edits


def convert_options(args: argparse.Namespace) -> dict[str, Any] | None:
    """Advanced conversion options; any one of them makes the conversion a priced advanced one."""
    options: dict[str, Any] = {}
    if getattr(args, "max_faces", None) is not None:
        # No upper bound in the contract beyond a positive count.
        options["max_faces"] = _bounded_integer(
            args.max_faces, minimum=1, maximum=2**31 - 1, message="面数上限须为正整数。", code="invalid_max_faces",
        )
    for flag in ("quad", "force_symmetry", "flatten_bottom", "pivot_to_center_bottom"):
        if getattr(args, flag, False):
            options[flag] = True
    if options.get("force_symmetry") and not options.get("quad"):
        raise AsxError("--force-symmetry 须与 --quad 同时使用。", code="conflicting_model_inputs")
    for flag in ("flatten_bottom_threshold", "scale_factor"):
        value = getattr(args, flag, None)
        if value is not None:
            if not value > 0:
                raise AsxError(f"--{flag.replace('_', '-')} 须为大于 0 的数。", code="invalid_convert_option")
            options[flag] = value
    if getattr(args, "texture_size", None) is not None:
        options["texture_size"] = _bounded_integer(
            args.texture_size, minimum=256, maximum=8192,
            message="贴图尺寸须为 256–8192 的整数。", code="invalid_convert_option",
        )
    if getattr(args, "texture_format", None) is not None:
        options["texture_format"] = args.texture_format
    return options or None


def followup_fields(task_type: str, args: argparse.Namespace) -> dict[str, Any]:
    """The task-specific input of a follow-up, beyond its source and output."""
    fields: dict[str, Any] = {}
    parts = _part_names(getattr(args, "part", None))
    if task_type == "model.convert":
        options = convert_options(args)
        if options:
            fields["options"] = options
    elif task_type == "model.texture":
        prompt, image, style = (getattr(args, name, None) for name in ("prompt", "image", "style_image"))
        if prompt is not None and image is not None:
            raise AsxError(
                "--prompt 与 --image 只能选一种：用文字描述新贴图，或用一张图片作为贴图参考。",
                code="conflicting_model_inputs",
            )
        if style is not None and prompt is None:
            raise AsxError("--style-image 只能与 --prompt 同用，作为文字描述贴图的风格参考。", code="conflicting_model_inputs")
        texture: dict[str, Any] = {}
        if prompt is not None:
            texture["prompt"] = _model_text(prompt, label="贴图描述")
        if image is not None:
            texture["image"] = _prepared_image(image)
        if style is not None:
            texture["style_image"] = _prepared_image(style)
        if getattr(args, "texture_quality", None) is not None:
            texture["quality"] = args.texture_quality
        if getattr(args, "no_pbr", False):
            texture["pbr"] = False
        if getattr(args, "seed", None) is not None:
            texture["seed"] = _seed(args.seed)
        if getattr(args, "alignment", None) is not None:
            texture["alignment"] = args.alignment
        if texture:
            fields["texture"] = texture
    elif task_type == "model.retopology":
        geometry: dict[str, Any] = {}
        if getattr(args, "max_faces", None) is not None:
            geometry["max_faces"] = _max_faces(args.max_faces)
        if getattr(args, "quad", False):
            geometry["topology"] = "quad"
        if geometry:
            fields["geometry"] = geometry
        if getattr(args, "smart_uv", False):
            fields["smart_uv"] = True
    elif task_type == "model.segment":
        if getattr(args, "granularity", None) is not None:
            fields["granularity"] = args.granularity
        if getattr(args, "split_by_connectivity", False):
            fields["split_by_connectivity"] = True
        if getattr(args, "reference_image", None) is not None:
            fields["reference_image"] = _prepared_image(args.reference_image)
    elif task_type == "model.complete":
        if getattr(args, "completion", None) is not None:
            fields["completion"] = args.completion
    elif task_type == "model.multiview_edit":
        fields["edits"] = _view_edits(getattr(args, "edit", None) or [])
    if parts is not None and task_type in {"model.texture", "model.retopology", "model.complete"}:
        fields["part_names"] = parts
    return fields


def build_model_followup_task(
    client: Any, task_type: str, *, source: dict[str, str], model_selector: str | None = None,
    rig_type: str | None = None, skeleton: str | None = None, animations: list[str] | None = None,
    output_format: str | None = None, fields: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str, str | None]:
    """A follow-up on an earlier task's result or a local model file.

    ``source`` is ``{"task_id": ...}`` naming the server task, or ``{"file_id": ...}``
    holding the upload token of a local file (see ``model_file_source``); the
    service checks access, status and type, and decides how the upstream receives
    the model. ``fields`` is the rest of the input (see ``followup_fields``).
    """
    task_input: dict[str, Any] = {"source": dict(source), **(fields or {})}
    if task_type == "model.rig":
        if skeleton is not None and rig_type not in (None, "biped"):
            raise AsxError(
                "--skeleton 仅适用于双足（biped）骨骼，请去掉 --skeleton，或将 --rig-type 设为 biped。",
                code="conflicting_model_inputs",
            )
        rig = {key: value for key, value in (("type", rig_type), ("skeleton_profile", skeleton)) if value is not None}
        if rig:
            task_input["rig"] = rig
    if task_type == "model.retarget":
        task_input["animations"] = _animations(animations or [])
    if task_type in {"model.rig", "model.retarget"}:
        task_input["output"] = {"formats": [output_format or "glb"]}
    elif task_type == "model.convert":
        task_input["output"] = {"formats": [output_format]}
    elif task_type in _GLB_OUTPUT_TYPES:
        task_input["output"] = {"formats": ["glb"]}
    model, request_id = resolve_model3d(client, model_selector, task_type)
    return {"task_type": task_type, "model": model, "input": task_input}, model, request_id


def body_from_model_followup_args(
    client: Any, args: argparse.Namespace, task_type: str, source: dict[str, str]
) -> tuple[dict[str, Any], str, str | None]:
    return build_model_followup_task(
        client, task_type, source=source, model_selector=getattr(args, "model", None),
        rig_type=getattr(args, "rig_type", None), skeleton=getattr(args, "skeleton", None),
        animations=getattr(args, "animation", None), output_format=getattr(args, "format", None),
        fields=followup_fields(task_type, args),
    )


def body_from_model_image_args(
    client: Any, args: argparse.Namespace, task_type: str
) -> tuple[dict[str, Any], str, str | None]:
    """Four views or a Gaussian splat from one image."""
    image = getattr(args, "image", None)
    if image is None:
        raise AsxError("请通过 --image 提供一张参考图（本地路径或 HTTP(S) 链接）。", code="missing_model_input")
    task_input: dict[str, Any] = {"image": _prepared_image(image)}
    if task_type == SPLAT_TASK_TYPE and getattr(args, "seed", None) is not None:
        task_input["seed"] = _seed(args.seed)
    model, request_id = resolve_model3d(client, getattr(args, "model", None), task_type)
    return {"task_type": task_type, "model": model, "input": task_input}, model, request_id


def priced_options(task_type: str, task_input: dict[str, Any]) -> list[str]:
    """The priced options a request asks for, as the service names them.

    Mirrors the service's rule so a quote can say which surcharges it includes.
    A completion that names no method is an AI completion: that is the default.
    """
    texture = task_input.get("texture") if isinstance(task_input.get("texture"), dict) else {}
    geometry = task_input.get("geometry") if isinstance(task_input.get("geometry"), dict) else {}
    found = {
        "texture_hd": texture.get("quality") == "detailed",
        "texture_8k": texture.get("quality") == "extreme",
        "geometry_detailed": geometry.get("quality") == "detailed",
        "quad": geometry.get("topology") == "quad",
        "low_poly": geometry.get("low_poly") is True,
        "parts": geometry.get("parts") is True,
        "convert_advanced": isinstance(task_input.get("options"), dict)
        and any(_advanced_conversion(name, value) for name, value in task_input["options"].items()),
        "ai_completion": task_type == "model.complete" and task_input.get("completion", "ai") == "ai",
    }
    return sorted(name for name, requested in found.items() if requested)


# A conversion option at its default keeps the conversion basic; the server
# prices the same way, and its quote stays the authority.
_BASIC_CONVERSION_VALUES: dict[str, Any] = {
    "quad": False,
    "force_symmetry": False,
    "flatten_bottom": False,
    "flatten_bottom_threshold": 0.01,
    "texture_size": 4096,
    "texture_format": "jpeg",
    "pivot_to_center_bottom": False,
    "scale_factor": 1,
}


def _advanced_conversion(name: str, value: Any) -> bool:
    if value is None:
        return False
    if name not in _BASIC_CONVERSION_VALUES:
        return True
    basic = _BASIC_CONVERSION_VALUES[name]
    if isinstance(basic, bool) or isinstance(value, bool):
        return value is not basic
    if isinstance(basic, str):
        return not isinstance(value, str) or value.casefold() != basic
    return not isinstance(value, (int, float)) or value != basic


def request_units(task_input: dict[str, Any]) -> int:
    """How many times the per-request price applies: per motion, per edited view, else once."""
    for key in ("animations", "edits"):
        if isinstance(task_input.get(key), list) and task_input[key]:
            return len(task_input[key])
    return 1


def explain_unpriced(error: AsxError, *, quote: bool = False) -> None:
    """Say how to get past a price the model lacks: an unpriced option or operation.

    ``model_option_not_priced``: another model, or the request without the option.
    ``model_operation_not_priced``: no change to the request helps; the service
    has to price the operation, so the person contacts support instead of retrying.

    A quote never creates a task. A submission does unless the service said it did
    not: while an earlier attempt under the same key is unanswered, this refusal
    settles nothing, so the caller must recover that attempt, not resubmit.
    """
    if error.code not in {"model_option_not_priced", "model_operation_not_priced"}:
        return
    details = error.details if isinstance(error.details, dict) else {}
    if error.code == "model_operation_not_priced":
        operation = details.get("operation")
        name = MODEL_OPERATION_NAMES.get(operation) if isinstance(operation, str) else None
        if not quote and not error.submission_rejected:
            error.message = (
                f"{error.message.rstrip('。')}。此前的同一提交尚未确认，可能已被受理；"
                "请先运行 task recover 确认原提交，不要重新提交。"
            )
            error.details = details
            return
        # The meaning is fixed, so the whole answer is said here instead of appended.
        error.message = (
            f"当前账户的 3D 模型尚未为{name or '这项功能'}开放计费，暂不可用；任务未创建、未扣费。"
            "这是服务配置问题，修改参数、更换选项或重试都无法解决，请联系服务支持开通后再使用。"
        )
        error.details = details
        return
    option = details.get("option")
    flag = PRICED_OPTION_FLAGS.get(option) if isinstance(option, str) else None
    removal = f"去掉 {flag}" if flag else "去掉该选项"
    if not quote and not error.submission_rejected:
        error.message = (
            f"{error.message.rstrip('。')}。此前的同一提交尚未确认，可能已被受理；"
            "请先运行 task recover 确认原提交，确认未创建任务后再修改参数重新提交。"
        )
        if flag:
            details.setdefault("option_flag", flag)
        error.details = details
        return
    error.message = (
        f"{error.message.rstrip('。')}。任务未创建、未扣费。可以{removal}后重新提交，"
        "或运行 models --modality model，选一个为该选项定价的模型（按次计价看 pricing.surcharges，"
        "按操作计价看 pricing.operations.<操作>.surcharges），通过 --model 指定。"
    )
    details.setdefault("next_action_args", _LIST_MODELS_ARGS)
    if flag:
        details.setdefault("option_flag", flag)
    error.details = details


def rig_check_answer(task: dict[str, Any]) -> dict[str, Any] | None:
    """The answer of a finished rig check in one stable shape; "not riggable" is a result, not a failure."""
    if task.get("task_type") != RIG_CHECK_TASK_TYPE or task.get("status") != "succeeded":
        return None
    result = task.get("result")
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(data, dict) or not isinstance(data.get("riggable"), bool):
        return None
    rig_type = data.get("recommended_rig_type")
    return {"riggable": data["riggable"], "recommended_rig_type": rig_type if isinstance(rig_type, str) else None}
