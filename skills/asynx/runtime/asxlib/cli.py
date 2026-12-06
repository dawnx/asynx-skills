from __future__ import annotations

import argparse
import sqlite3
import sys
from typing import Any, NoReturn

from .artifacts import recent_payload
from .batches import execute_batch
from .client import AsynxClient
from .config import (
    config_status,
    configure,
    doctor,
    create_client,
)
from .constants import (
    DEFAULT_BATCH_SUBMISSIONS_PER_POLL,
    DEFAULT_OUTPUT_DIR,
    KNOWN_STATUSES,
    VERSION,
)
from .errors import AsxError
from .local_images import execute_local_image
from .models3d import (
    COMPLETION_MODES,
    CONVERT_FORMATS,
    CONVERT_TEXTURE_FORMATS,
    GEOMETRY_QUALITIES,
    MODEL_COMMAND_TASK_TYPES,
    RIG_TYPES,
    RIGGED_FORMATS,
    SEGMENT_GRANULARITIES,
    SKELETON_PROFILES,
    TEXTURE_ALIGNMENTS,
    TEXTURE_QUALITIES,
)
from .output import emit, log
from .tasks import (
    cancel_local_task,
    history_payload,
    local_asset_payload,
    local_task_status,
    local_tasks_payload,
    models_payload,
    poll_local_tasks,
    recover_tasks,
    refresh_task,
    run_submission,
    task_payload,
    wait_and_download,
    wait_limit,
)


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        if message.startswith("the following arguments are required:"):
            required = message.partition(":")[2].strip()
            description = f"缺少必填参数或命令：{required}。"
        elif message.startswith("argument "):
            argument = message.partition(":")[0].removeprefix("argument ")
            description = f"参数 {argument} 的值无效。"
        else:
            description = "命令参数无法识别或不完整。"
        raise AsxError(description + "请运行对应命令的 --help 查看用法。", code="invalid_arguments")


_OUTPUT_DIR_HELP = "结果保存目录；省略时保存到默认目录（可用配置项 output_dir 或 ASYNX_OUTPUT_DIR 调整）下按日期与描述命名的子目录"
_MAX_WAIT_HELP = "本次命令最多等待的秒数，到时返回仍在运行的任务而不取消；省略时等到任务截止，可用配置项 max_wait_seconds 设定默认值"
_QUOTE_HELP = "只向服务查询本次请求的价格，不提交任务；本地素材仍会先上传"
_EXTRA_HELP = "模型专属参数 JSON 对象，按模型说明传入 input.extra；与继承参数按第一层键合并，显式值优先"


def _add_extended_image_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--mode", help="模型原生模式，如 fast、quality 或 high；先查模型说明，省略时采用服务默认值")
    parser.add_argument("--optimize-prompt-mode", choices=("standard", "fast"), help="提示词优化模式，仅在所选模型说明支持时使用")
    parser.add_argument("--params-file", help="图片高级参数 JSON：mode、size、complexity、background、output_compression、moderation、safety_identifier、markup、frame_count、frame_duration_ms、svg、optimize_prompt_options、extra；显式命令参数优先")
    parser.add_argument("--extra", help=_EXTRA_HELP)
    parser.add_argument("--svg-model", help="SVG 编写模型；省略时由服务选用默认值")
    parser.add_argument("--svg-reasoning-effort", help="SVG 编写模型的推理强度；省略时不指定")
    parser.add_argument("--size", help="明确像素宽x高或 auto；与 --image-size、--aspect-ratio 互斥；1K/2K/4K 用 --image-size，不自行换算")
    for name, description in (
        ("complexity", "规划复杂度，按模型说明传入；省略时不指定"),
        ("background", "背景要求；transparent 须使用支持透明的 PNG/WebP/SVG，并确认模型能力"),
        ("moderation", "内容审核参数，按模型说明传入"),
        ("safety-identifier", "服务支持的安全标识，不填写凭据"),
        ("markup", "编辑标注：与原图等大的透明通道 PNG，本地路径或 Data URL；与 --mask 互斥，原始及处理后最多 10 MiB"),
    ):
        parser.add_argument("--" + name, help=description)
    for name, description in (
        ("output-compression", "JPEG/WebP 压缩参数，0–100"),
        ("frame-count", "GIF 帧数，客户端边界 2–64；实际支持范围查询模型说明"),
        ("frame-duration-ms", "GIF 每帧毫秒数，客户端边界 20–2000；实际支持范围查询模型说明"),
    ):
        parser.add_argument("--" + name, type=int, help=description)


def _add_image_options(parser: argparse.ArgumentParser) -> None:
    _add_extended_image_options(parser)
    parser.add_argument("--prompt", required=True, help="生成或修改的内容描述")
    parser.add_argument("--model", help="模型名称或名称中唯一的片段；省略时由服务选用默认模型")
    parser.add_argument("--image-size", help="尺寸档位，例如 1K、2K、4K；未指定时省略，由服务端采用默认设置")
    parser.add_argument("--aspect-ratio", help="画幅比例，例如 1:1、16:9")
    parser.add_argument("--quality", help="生成质量；省略时由服务按所用模型采用默认值")
    parser.add_argument("--count", type=int, default=1, help="单任务请求输出数，默认 1，客户端边界 1–10；以模型能力为准，独立任务数用 batch --total")
    parser.add_argument("--output-format", choices=("png", "jpeg", "webp", "svg", "gif"), help="输出文件格式")
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR, help=_OUTPUT_DIR_HELP)
    parser.add_argument("--idempotency-key", help="自定义请求标识，用于重复提交时去重")
    parser.add_argument("--detach", action="store_true", help="提交后立即返回，之后通过 wait 等待结果")
    parser.add_argument("--max-wait", type=float, help=_MAX_WAIT_HELP)
    parser.add_argument("--quote", action="store_true", help=_QUOTE_HELP)
    parser.add_argument(
        "--keep-reference-original",
        action="store_true",
        help="参考图不重新编码；文件仍需满足上传限制",
    )


def _add_batch_creation_options(parser: argparse.ArgumentParser) -> None:
    _add_extended_image_options(parser)
    _add_audio_batch_options(parser)
    parser.add_argument(
        "--operation", choices=("generate", "edit", "video.generate", "audio.speech", "audio.sound_effect"), default="generate", help="批次类型"
    )
    parser.add_argument("--prompt", help="提示词或编辑指令；所有任务使用同一描述时填写，与 --items-file 二选一")
    parser.add_argument(
        "--items-file",
        help="每项一条描述的清单：JSON Lines（每行一个字符串或含 prompt 的对象）或 JSON 数组；"
        "对象可覆盖图片/视频参数；语音对象使用 text，音效使用 prompt，并可覆盖对应音频参数",
    )
    parser.add_argument("--quote", action="store_true", help="只查询整个批次的预计费用，不创建批次、不提交任务")
    parser.add_argument("--model", help="模型名称或唯一片段")
    parser.add_argument("--image-size", help="尺寸档位，例如 1K、2K、4K；未指定时省略，由服务端采用默认设置")
    parser.add_argument("--aspect-ratio", help="画幅比例，例如 1:1、16:9")
    parser.add_argument("--quality", help="生成质量；省略时由服务按所用模型采用默认值")
    parser.add_argument("--count", type=int, default=1, help="每个图片任务的输出数量")
    parser.add_argument(
        "--output-format",
        help="图片格式，或音频原生格式 mp3_<采样率>_<比特率> / wav_<采样率>",
    )
    parser.add_argument("--total", type=int, default=1, help="批次中的任务数量；使用 --items-file 时由清单决定")
    parser.add_argument("--output-dir", help="结果保存目录，默认在默认保存目录下为批次创建子目录")
    parser.add_argument("--name", help="批次名称")
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_BATCH_SUBMISSIONS_PER_POLL,
        help="本次最多提交的任务数",
    )
    parser.add_argument("--reference", action="append", default=[], help="参考图路径或 URL，可重复传入")
    parser.add_argument("--image", action="append", default=[], help="待修改的图片路径或 URL，可重复传入")
    parser.add_argument("--mask", help="编辑蒙版（Mask）图片")
    _add_video_input_options(parser)
    parser.add_argument(
        "--keep-reference-original",
        action="store_true",
        help="保留参考图原始格式；文件仍需满足上传限制",
    )


def _add_batch_add_options(parser: argparse.ArgumentParser) -> None:
    _add_extended_image_options(parser)
    _add_audio_batch_options(parser)
    parser.add_argument("batch_id", nargs="?", help="批次 ID，省略时使用最近的活动批次")
    parser.add_argument("--total", type=int, default=1, help="追加的任务数量")
    parser.add_argument("--prompt", help="新的提示词，省略时沿用批次设置")
    parser.add_argument("--model", help=argparse.SUPPRESS)
    parser.add_argument("--image-size", help="覆盖图片尺寸档位，例如 1K、2K、4K；省略时沿用原批次")
    parser.add_argument("--aspect-ratio", help="覆盖画幅比例")
    parser.add_argument("--quality", help="覆盖质量参数")
    parser.add_argument("--count", type=int, help="覆盖每个图片任务的输出数量")
    parser.add_argument(
        "--output-format", help="覆盖输出格式"
    )
    parser.add_argument("--reference", action="append", help="新的参考图，可重复传入")
    parser.add_argument("--image", action="append", help="新的输入图片，可重复传入")
    parser.add_argument("--mask", help="覆盖编辑蒙版（Mask）图片")
    _add_video_input_options(parser)
    parser.add_argument(
        "--keep-reference-original",
        action="store_true",
        help="保留新传入且符合限制的参考图原始编码",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_BATCH_SUBMISSIONS_PER_POLL,
        help="本次最多提交的任务数",
    )


def _add_audio_batch_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--text", help="语音文本，原样传入；与 --prompt / --items-file 二选一")
    parser.add_argument("--voice-id", help="语音音色 ID，通过 audio voices 查询")
    parser.add_argument("--language-code", help="指定语音语言代码")
    parser.add_argument("--voice-settings", help="音色参数 JSON 对象：stability、similarity_boost、style（0–1）、speed（大于 0）、use_speaker_boost")
    parser.add_argument("--seed", type=int, help="语音随机种子")
    parser.add_argument("--loop", action=argparse.BooleanOptionalAction, default=None, help="音效是否循环，省略时不指定")
    parser.add_argument("--prompt-influence", type=float, help="音效提示词影响程度（0–1）")


def _add_audio_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    audio = commands.add_parser("audio", help="生成语音、音效或查询音色")
    actions = audio.add_subparsers(dest="audio_command", required=True)
    voices = actions.add_parser("voices", help="查询可用音色，不生成音频")
    voices.add_argument("--model", help="语音模型名称，省略时使用服务默认模型")
    voices.add_argument("--search", help="搜索音色")
    voices.add_argument("--next-page-token", dest="page_token", help="继续查询返回的下一页")
    speech = actions.add_parser("speech", help="将文本生成语音并下载")
    speech.add_argument("--text", required=True, help="朗读文本，保留原文和空白")
    speech.add_argument("--voice-id", required=True, help="音色 ID，通过 audio voices 查询")
    speech.add_argument("--language-code", help="语言代码，省略时不指定")
    speech.add_argument("--voice-settings", help="音色参数 JSON 对象：stability、similarity_boost、style（0–1）、speed（大于 0）、use_speaker_boost")
    speech.add_argument("--seed", type=int, help="随机种子，省略时不指定")
    effect = actions.add_parser("sound-effect", help="由文字生成音效并下载")
    effect.add_argument("--prompt", required=True, help="音效描述")
    effect.add_argument("--duration", type=float, help="音效时长（秒），省略时由服务决定")
    effect.add_argument("--loop", action=argparse.BooleanOptionalAction, default=None, help="是否循环，省略时不指定")
    effect.add_argument("--prompt-influence", type=float, help="提示词影响程度（0–1）")
    for action in (speech, effect):
        action.add_argument("--model", help="音频模型，省略时由服务选择")
        action.add_argument("--extra", help=_EXTRA_HELP)
        action.add_argument("--output-format", help="原生格式 mp3_<采样率>_<比特率> 或 wav_<采样率>")
        action.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR, help=_OUTPUT_DIR_HELP)
        action.add_argument("--idempotency-key", help="请求标识，重复使用时恢复原任务")
        action.add_argument("--detach", action="store_true", help="提交后立即返回")
        action.add_argument("--max-wait", type=float, help=_MAX_WAIT_HELP)
        action.add_argument("--quote", action="store_true", help=_QUOTE_HELP)


def _add_video_input_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--duration", type=float, help="视频或音效时长（秒）；视频省略时 5 秒，音效省略时由服务决定")
    parser.add_argument("--resolution", help="视频分辨率：720p、1080p 或 2K，默认 720p")
    parser.add_argument("--first-frame", help="首帧图片路径或 URL")
    parser.add_argument("--last-frame", help="尾帧图片路径或 URL，需同时提供首帧")
    parser.add_argument("--reference-video", action="append", help="参考视频的 HTTP(S) 链接，可重复传入")
    parser.add_argument("--reference-audio", action="append", help="参考音频的 HTTP(S) 链接，可重复传入")


def _add_model_task_options(parser: argparse.ArgumentParser, *, operation: str) -> None:
    parser.add_argument("--model", help=f"3D 模型名称；账户仅有一个可用于{operation}的 3D 模型时可省略")
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR, help=_OUTPUT_DIR_HELP)
    parser.add_argument("--idempotency-key", help="自定义请求标识，用于重复提交时去重")
    parser.add_argument("--detach", action="store_true", help="提交后立即返回，之后通过 wait 等待结果")
    parser.add_argument("--max-wait", type=float, help=_MAX_WAIT_HELP)
    parser.add_argument("--quote", action="store_true", help=_QUOTE_HELP)


def _add_local_output_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--output", required=True, help="输出文件路径")
    parser.add_argument("--format", choices=("png", "jpeg", "jpg", "webp"), help="输出格式，默认按输出文件名后缀推断")


def _add_local_image_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    image = commands.add_parser("image", help="在本机处理图片，不需要 API Key")
    image_commands = image.add_subparsers(dest="image_command", required=True)

    info = image_commands.add_parser("info", help="查看本机图片信息")
    info.add_argument("input", help="图片文件路径")

    convert = image_commands.add_parser("convert", help="转换图片格式")
    convert.add_argument("input")
    _add_local_output_options(convert)

    resize = image_commands.add_parser("resize", help="按宽度或高度缩放图片")
    resize.add_argument("input")
    _add_local_output_options(resize)
    resize.add_argument("--width", type=int, help="目标宽度（像素）")
    resize.add_argument("--height", type=int, help="目标高度（像素）")

    crop = image_commands.add_parser("crop", help="按坐标裁剪图片")
    crop.add_argument("input")
    _add_local_output_options(crop)
    crop.add_argument("--box", required=True, help="left,top,right,bottom")

    slice_command = image_commands.add_parser("slice", help="按行列网格切图")
    slice_command.add_argument("input")
    slice_command.add_argument("--output-dir", required=True, help="切片保存目录")
    slice_command.add_argument("--rows", type=int, required=True, help="切分行数")
    slice_command.add_argument("--columns", type=int, required=True, help="切分列数")
    slice_command.add_argument("--prefix", default="tile", help="切片文件名前缀")
    slice_command.add_argument("--format", choices=("png", "jpeg", "jpg", "webp"))

    sheet = image_commands.add_parser("contact-sheet", help="将多张图片拼接为预览图")
    sheet.add_argument("inputs", nargs="+")
    _add_local_output_options(sheet)
    sheet.add_argument("--columns", type=int, default=4, help="每行排列的图片数量")
    sheet.add_argument("--cell-width", type=int, default=320, help="每格宽度（像素）")
    sheet.add_argument("--cell-height", type=int, default=320, help="每格高度（像素）")
    sheet.add_argument("--background", default="#ffffff", help="背景色，例如 #ffffff")

    mask = image_commands.add_parser("apply-mask", help="按蒙版将指定区域置为透明")
    mask.add_argument("input")
    mask.add_argument("--mask", required=True)
    _add_local_output_options(mask)

    batch_convert = image_commands.add_parser("batch-convert", help="批量转换目录中的图片")
    batch_convert.add_argument("--input-dir", required=True, help="待转换图片所在目录")
    batch_convert.add_argument("--output-dir", required=True, help="转换后的保存目录")
    batch_convert.add_argument("--format", choices=("png", "jpeg", "jpg", "webp"), required=True)
    batch_convert.add_argument("--recursive", action="store_true", help="同时处理子目录")


def parser(*, prog: str | None = None) -> argparse.ArgumentParser:
    result: argparse.ArgumentParser = _ArgumentParser(prog=prog, description="通过 Asynx 生成图片、视频、语音、音效和 3D 模型")
    result.add_argument("--version", action="version", version=VERSION)
    commands = result.add_subparsers(dest="command", required=True)
    _add_local_image_commands(commands)
    _add_audio_commands(commands)

    login_command = commands.add_parser("login", help="打开浏览器登录 Asynx，无需复制 API Key")
    login_command.add_argument("--base-url", help="仅用于自托管服务")
    login_command.add_argument("--timeout", type=float, default=300, help="最多等待授权的秒数（1–600）")
    login_command.add_argument("--no-browser", action="store_true", help="输出登录链接，由用户在同一台电脑打开")
    commands.add_parser("logout", help="退出浏览器登录并撤销授权，保留任务和文件")
    configure_command = commands.add_parser(
        "configure", help="在本机配置 API Key"
    )
    configure_command.add_argument(
        "--base-url",
        help="自托管 Asynx 服务地址；使用公共服务时无需设置",
    )
    commands.add_parser(
        "setup", help="安装图片处理依赖并检查登录状态"
    )
    config = commands.add_parser("config", help="查看本机 Asynx 配置")
    config_commands = config.add_subparsers(dest="config_command", required=True)
    config_commands.add_parser("status", help="查看配置状态，不会显示完整 API Key")

    doctor_command = commands.add_parser("doctor", help="检查配置、依赖和 Skill 位置")
    doctor_command.add_argument(
        "--verify",
        action="store_true",
        help="验证密钥并读取模型列表，不提交生成任务",
    )
    models = commands.add_parser("models", help="列出可用模型，默认仅列出图片模型")
    models.add_argument("--operation", choices=("all", "generate", "edit", "speech", "sound_effect"), default="all", help="按用途筛选")
    models.add_argument("--modality", choices=("image", "video", "model", "audio", "all"), default="image", help="图片、视频、3D、音频模型或全部")
    model_commands = models.add_subparsers(dest="models_command")
    describe = model_commands.add_parser("describe", help="读取当前账户可用的模型说明")
    describe.add_argument("--model", required=True, help="模型名称或别名")
    describe.add_argument("--examples", action="store_true", help="附带服务生成的调用示例，默认仅返回能力与使用说明")

    generate = commands.add_parser("generate", help="生成一张或多张新图片")
    _add_image_options(generate)
    generate.add_argument("--reference", action="append", default=[], help="参考图路径或 URL，可重复传入")

    edit = commands.add_parser("edit", help="修改已有图片")
    _add_image_options(edit)
    edit.add_argument("--image", action="append", default=[], help="待修改的图片路径或 URL，可重复传入")
    edit.add_argument("--from-task", help="使用该任务全部本地图片；只编辑一张时用 --image 指定原图")
    edit.add_argument("--mask", help="编辑蒙版路径或 URL；本地须为不透明黑白/灰度 PNG，或含全透明和全不透明区域的 PNG，最多 10 MiB；区域语义与精确尺寸按模型说明，比例须匹配且不大于处理后原图；不自动缩放或转换，与 --markup 互斥")

    video = commands.add_parser("video", help="生成视频")
    video_commands = video.add_subparsers(dest="video_command", required=True)
    video_generate = video_commands.add_parser("generate", help="生成并下载视频")
    _add_video_input_options(video_generate)
    video_generate.add_argument("--prompt", required=True)
    video_generate.add_argument("--model", help="视频模型名称；省略时由服务选用默认模型")
    video_generate.add_argument("--aspect-ratio", help="画幅比例，默认 16:9")
    video_generate.add_argument("--reference", action="append", default=[], help="参考图路径或 URL，可重复传入")
    video_generate.add_argument("--from-task", help="将该任务唯一一张本地图片用作首帧")
    video_generate.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR, help=_OUTPUT_DIR_HELP)
    video_generate.add_argument("--idempotency-key", help="自定义请求标识，用于重复提交时去重")
    video_generate.add_argument("--detach", action="store_true", help="提交后立即返回，之后通过 wait 等待结果")
    video_generate.add_argument("--max-wait", type=float, help=_MAX_WAIT_HELP)
    video_generate.add_argument("--quote", action="store_true", help=_QUOTE_HELP)

    model = commands.add_parser(
        "model", help="生成 3D 模型、四视图与高斯泼溅，并对模型做贴图、重拓扑、UV、分割、补全、绑定、动画与格式转换",
    )
    model_commands_3d = model.add_subparsers(dest="model_command", required=True)
    model_generate = model_commands_3d.add_parser("generate", help="生成并下载 GLB 3D 模型")
    model_generate.add_argument("--prompt", help="文字生成的模型描述，最多 1024 个字符；与 --image 二选一")
    model_generate.add_argument("--image", help="图片生成的参考图，本地路径或 HTTP(S) 链接，仅一张；与 --prompt 二选一")
    model_generate.add_argument("--from-task", help="将该任务唯一一张本地图片用作参考图")
    model_generate.add_argument("--negative-prompt", help="不希望出现的内容，仅文字生成可用，最多 255 个字符")
    model_generate.add_argument("--no-texture", action="store_true", help="不生成贴图，仅输出几何体")
    model_generate.add_argument("--no-pbr", action="store_true", help="不生成 PBR 材质")
    model_generate.add_argument("--max-faces", type=int, help="面数上限（1–2000000），实际面数可能更少")
    model_generate.add_argument("--seed", type=int, help="几何随机种子")
    model_generate.add_argument("--texture-seed", type=int, help="贴图随机种子")
    model_generate.add_argument(
        "--texture-quality", choices=TEXTURE_QUALITIES,
        help="贴图质量；detailed（高清）与 extreme（8K）在模型定价了该选项时另行加价",
    )
    model_generate.add_argument(
        "--geometry-quality", choices=GEOMETRY_QUALITIES, help="几何质量；detailed 在模型定价了该选项时另行加价",
    )
    model_generate.add_argument("--quad", action="store_true", help="输出四边面拓扑（可能加价）")
    model_generate.add_argument("--low-poly", action="store_true", help="智能低多边形（可能加价）")
    model_generate.add_argument("--parts", action="store_true", help="按部件分开生成，须同时加 --no-texture（可能加价）")
    for view, label in (("front", "正面"), ("left", "左侧"), ("back", "背面"), ("right", "右侧")):
        model_generate.add_argument(
            f"--{view}", help=f"多视图生成的{label}图，本地路径或 HTTP(S) 链接；须有 --front 且至少两张视角图",
        )
    model_generate.add_argument(
        "--source", help="多视图生成：已成功完成的四视图或四视图修改任务 ID；与 --front 等视角图二选一",
    )
    _add_model_task_options(model_generate, operation="生成")

    source_help = "来源任务的本地或服务端任务 ID，须为已成功完成的{}任务；--from-task 与之相同"
    file_help = (
        "本地 3D 模型文件路径（GLB、FBX、OBJ 或 STL，按扩展名判断，最大 150 MB），"
        "会先上传再提交；与 --from-task 二选一"
    )
    rig_check = model_commands_3d.add_parser("rig-check", help="检查 3D 模型能否绑定骨骼，只返回结论，不交付文件")
    rig_check.add_argument("--source", "--from-task", dest="from_task", help=source_help.format(" 3D 模型生成、重新贴图、重拓扑或 UV 展开") + "；与 --file 二选一")
    rig_check.add_argument("--file", help=file_help)
    _add_model_task_options(rig_check, operation="绑定检查")

    rig = model_commands_3d.add_parser("rig", help="为 3D 模型绑定骨骼并下载结果")
    rig.add_argument("--source", "--from-task", dest="from_task", help=source_help.format(" 3D 模型生成、重新贴图、重拓扑或 UV 展开") + "；与 --file 二选一")
    rig.add_argument("--file", help=file_help)
    rig.add_argument("--rig-type", choices=RIG_TYPES, help="骨骼类型；省略时由服务决定")
    rig.add_argument("--skeleton", choices=SKELETON_PROFILES, help="骨骼命名规范，仅用于双足（biped）骨骼；省略时由服务决定")
    rig.add_argument("--format", choices=RIGGED_FORMATS, help="输出格式，默认 glb")
    _add_model_task_options(rig, operation="骨骼绑定")

    animate = model_commands_3d.add_parser("animate", help="为已绑定骨骼的 3D 模型套用 1–5 个动画并下载结果")
    animate.add_argument("--source", "--from-task", dest="from_task", help=source_help.format("骨骼绑定"))
    animate.add_argument(
        "--file", help="不支持：本地模型须先通过 model rig --file 绑定骨骼，再用该任务 ID 套用动画",
    )
    animate.add_argument(
        "--animation", action="append", required=True,
        help="动画标识，例如 preset:walk；可重复指定，一个任务最多 5 个，合在同一个结果文件里、按个数计费",
    )
    animate.add_argument("--format", choices=RIGGED_FORMATS, help="输出格式，默认 glb")
    _add_model_task_options(animate, operation="动画")

    convert = model_commands_3d.add_parser("convert", help="将 3D 模型转换为其他文件格式并下载结果")
    convert.add_argument(
        "--source", "--from-task", dest="from_task", help=source_help.format(" 3D 模型生成、后处理、骨骼绑定或动画") + "；与 --file 二选一",
    )
    convert.add_argument("--file", help=file_help)
    convert.add_argument("--format", required=True, choices=CONVERT_FORMATS, help="目标格式")
    advanced = "高级转换参数，设为非默认值即为高级转换（模型定价了 convert_advanced 时另行加价）"
    convert.add_argument("--max-faces", type=int, help=f"面数上限；{advanced}")
    convert.add_argument("--quad", action="store_true", help=f"转为四边面；{advanced}")
    convert.add_argument("--force-symmetry", action="store_true", help=f"强制对称，须与 --quad 同用；{advanced}")
    convert.add_argument("--flatten-bottom", action="store_true", help=f"压平底部；{advanced}")
    convert.add_argument("--flatten-bottom-threshold", type=float, help=f"压平底部的阈值，大于 0；{advanced}")
    convert.add_argument("--texture-size", type=int, help=f"贴图尺寸 256–8192；{advanced}")
    convert.add_argument("--texture-format", choices=CONVERT_TEXTURE_FORMATS, help=f"贴图格式；{advanced}")
    convert.add_argument("--pivot-to-center-bottom", action="store_true", help=f"轴心移到底部中心；{advanced}")
    convert.add_argument("--scale-factor", type=float, help=f"缩放倍数，大于 0；{advanced}")
    _add_model_task_options(convert, operation="格式转换")

    editable = " 3D 模型生成、重新贴图、重拓扑、UV 展开、部件分割或部件补全"
    part_help = "只处理指定部件（部件分割结果中的部件名），可重复，最多 64 个"
    texture = model_commands_3d.add_parser("texture", help="为 3D 模型重新生成贴图并下载 GLB")
    texture.add_argument("--source", "--from-task", dest="from_task", help=source_help.format(editable) + "；与 --file 二选一")
    texture.add_argument("--file", help=file_help)
    texture.add_argument("--prompt", help="新贴图的文字描述，1–1024 个字符；与 --image 二选一")
    texture.add_argument("--image", help="贴图参考图，本地路径或 HTTP(S) 链接；与 --prompt 二选一")
    texture.add_argument("--style-image", help="风格参考图，只能与 --prompt 同用")
    texture.add_argument("--texture-quality", choices=TEXTURE_QUALITIES, help="贴图质量；detailed 与 extreme 可能加价")
    texture.add_argument("--no-pbr", action="store_true", help="不生成 PBR 材质")
    texture.add_argument("--seed", type=int, help="贴图随机种子")
    texture.add_argument("--alignment", choices=TEXTURE_ALIGNMENTS, help="贴图对齐参考图（original_image）或几何（geometry）")
    texture.add_argument("--part", action="append", help=part_help)
    _add_model_task_options(texture, operation="重新贴图")

    retopology = model_commands_3d.add_parser("retopology", help="对 3D 模型重拓扑或减面并下载 GLB")
    retopology.add_argument("--source", "--from-task", dest="from_task", help=source_help.format(editable) + "；与 --file 二选一")
    retopology.add_argument("--file", help=file_help)
    retopology.add_argument("--max-faces", type=int, help="目标面数上限（1–2000000）")
    retopology.add_argument("--quad", action="store_true", help="输出四边面（可能加价）")
    retopology.add_argument("--smart-uv", action="store_true", help="同时智能展开 UV")
    retopology.add_argument("--part", action="append", help=part_help)
    _add_model_task_options(retopology, operation="重拓扑")

    uv = model_commands_3d.add_parser("uv", help="为 3D 模型智能展开 UV 并下载 GLB")
    uv.add_argument("--source", "--from-task", dest="from_task", help=source_help.format(editable) + "；与 --file 二选一")
    uv.add_argument("--file", help=file_help)
    _add_model_task_options(uv, operation="UV 展开")

    segment = model_commands_3d.add_parser("segment", help="将 3D 模型分割为部件并下载 GLB")
    segment.add_argument("--source", "--from-task", dest="from_task", help=source_help.format(editable) + "；与 --file 二选一")
    segment.add_argument("--file", help=file_help)
    segment.add_argument("--granularity", choices=SEGMENT_GRANULARITIES, help="分割粒度")
    segment.add_argument("--split-by-connectivity", action="store_true", help="按网格连通性拆分")
    segment.add_argument("--reference-image", help="分割参考图，本地路径或 HTTP(S) 链接")
    _add_model_task_options(segment, operation="部件分割")

    complete = model_commands_3d.add_parser("complete", help="补全部件分割后的残缺部件并下载 GLB")
    complete.add_argument("--source", "--from-task", dest="from_task", help=source_help.format("部件分割") + "；不接受本地文件")
    complete.add_argument("--file", help="不支持：部件补全只接受 Asynx 部件分割任务")
    complete.add_argument(
        "--completion", choices=COMPLETION_MODES,
        help="补全方式：ai（默认，模型定价了 ai_completion 时另行加价）或 quick_cap（快速封口）",
    )
    complete.add_argument("--part", action="append", help=part_help)
    _add_model_task_options(complete, operation="部件补全")

    multiview = model_commands_3d.add_parser("multiview", help="由一张图生成前、左、后、右四张视图并下载")
    multiview.add_argument("--image", required=True, help="参考图，本地路径或 HTTP(S) 链接，仅一张")
    _add_model_task_options(multiview, operation="四视图")

    multiview_edit = model_commands_3d.add_parser("multiview-edit", help="按视角用文字修改四视图并下载四张视图")
    multiview_edit.add_argument(
        "--source", "--from-task", dest="from_task", help=source_help.format("四视图生成") + "；不接受本地文件",
    )
    multiview_edit.add_argument("--file", help="不支持：四视图修改只接受 Asynx 四视图任务")
    multiview_edit.add_argument(
        "--edit", action="append", required=True,
        help="视角=修改要求，例如 front=把帽子改成红色；视角为 front/left/back/right，可重复、每个视角最多一次，按修改的视角数计费",
    )
    _add_model_task_options(multiview_edit, operation="四视图修改")

    splat = model_commands_3d.add_parser("splat", help="由一张图生成高斯泼溅（.splat）文件并下载")
    splat.add_argument("--image", required=True, help="参考图，本地路径或 HTTP(S) 链接，仅一张")
    splat.add_argument("--seed", type=int, help="随机种子")
    _add_model_task_options(splat, operation="高斯泼溅")

    status = commands.add_parser("status", help="查询任务在服务端的最新状态")
    status.add_argument("task_id", help="服务端任务 ID")

    wait = commands.add_parser("wait", help="等待任务完成并下载结果")
    wait.add_argument("task_id", help="本地任务 ID 或服务端任务 ID")
    wait.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR, help="结果保存目录；省略时沿用该任务提交时的目录")
    wait.add_argument("--max-wait", type=float, help=_MAX_WAIT_HELP)

    history = commands.add_parser("history", help="查询服务端历史任务")
    history.add_argument("--status", choices=tuple(sorted(KNOWN_STATUSES)), help="按状态筛选")
    history.add_argument("--model", help="按模型筛选")
    history.add_argument("--limit", type=int, default=20, help="返回条数")

    recent = commands.add_parser("recent", help="查看本机已下载的生成结果")
    recent.add_argument("--query", help="按任务 ID、提示词、模型或文件名筛选")
    recent.add_argument("--limit", type=int, default=20, help="返回条数")
    recent.add_argument("--latest", action="store_true", help="仅返回最近一个结果")
    recent.add_argument("--modality", choices=("image", "video", "model", "audio"), help="仅返回指定类型的媒体")

    task = commands.add_parser("task", help="管理本机任务记录")
    task_commands = task.add_subparsers(dest="task_command", required=True)
    task_submit = task_commands.add_parser("submit", help="提交公开 Task JSON；输入素材使用已上传 file_id 或 URL")
    task_submit.add_argument("--request-file", required=True, help="公开 Task 请求 JSON 文件")
    task_submit.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR, help=_OUTPUT_DIR_HELP)
    task_submit.add_argument("--idempotency-key", help="原请求标识；重复使用会恢复原任务")
    task_submit.add_argument("--quote", action="store_true", help=_QUOTE_HELP)
    task_submit.add_argument("--detach", action="store_true", help="受理后返回任务 ID")
    task_submit.add_argument("--max-wait", type=float, help=_MAX_WAIT_HELP)
    task_list = task_commands.add_parser("list", help="列出本机任务")
    task_list.add_argument("--status", help="按本机记录的状态筛选")
    task_list.add_argument("--limit", type=int, default=50, help="返回条数")
    task_status = task_commands.add_parser("status", help="查看本机保存的任务状态")
    task_status.add_argument("task_id")
    task_status.add_argument("--refresh", action="store_true", help="查询最新进度并下载已完成的结果，不提交任务")
    task_poll = task_commands.add_parser("poll", help="刷新一个或全部本机任务")
    task_poll.add_argument("task_id", nargs="?", help="仅刷新指定任务；省略时按 --limit 刷新多个")
    task_poll.add_argument("--limit", type=int, default=50, help="最多刷新的任务数")
    task_recover = task_commands.add_parser(
        "recover", help="向服务确认提交中断的原任务是否已创建；只查询，不会重新提交"
    )
    task_recover.add_argument("task_id", nargs="?", help="仅确认指定任务；省略时检查所有尚未确认的记录")
    task_recover.add_argument("--limit", type=int, default=50, help="未指定 ID 时最多检查的任务数")
    task_cancel = task_commands.add_parser("cancel", help="请求取消服务端的任务")
    task_cancel.add_argument("task_id")

    prune = commands.add_parser("prune", help="清理本机暂存的参考图与任务记录，不删除任何结果文件")
    prune.add_argument(
        "--older-than-days", type=int,
        help="同时删除这些天之前已结束的任务与批次记录；省略时只清理不再需要的参考图暂存文件与过期的上传记录",
    )
    prune.add_argument("--dry-run", action="store_true", help="只统计将清理的内容，不做任何修改")

    file_command = commands.add_parser("file", help="上传本地输入素材，供公开 Task 请求引用")
    file_commands = file_command.add_subparsers(dest="file_command", required=True)
    file_upload = file_commands.add_parser("upload", help="上传图片或 3D 模型，返回 file_id，不生成任务")
    file_upload.add_argument("path", help="本地文件路径")
    file_upload.add_argument("--purpose", choices=("vision", "model"), default="vision")
    file_upload.add_argument("--keep-original", action="store_true", help="图片超限时报错，不自动缩小或编码")
    contract = commands.add_parser("contract", help="查看运行时固定的 API 契约版本")
    contract.add_subparsers(dest="contract_command", required=True).add_parser("status")

    asset = commands.add_parser("asset", help="查看本机结果文件")
    asset_commands = asset.add_subparsers(dest="asset_command", required=True)
    asset_list = asset_commands.add_parser("list", help="列出指定任务的结果文件")
    asset_list.add_argument("task_id")

    batch = commands.add_parser("batch", help="管理可分次推进的批次")
    batch_commands = batch.add_subparsers(dest="batch_command", required=True)
    create = batch_commands.add_parser("create", help="创建批次并开始提交任务")
    _add_batch_creation_options(create)
    add = batch_commands.add_parser("add", help="向批次追加任务")
    _add_batch_add_options(add)

    poll = batch_commands.add_parser("poll", help="刷新进度并提交尚未提交的项目")
    poll.add_argument("batch_id", nargs="?", help="批次 ID，省略时使用最近的活动批次")
    poll.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_BATCH_SUBMISSIONS_PER_POLL,
        help="本次最多提交的任务数",
    )

    batch_wait = batch_commands.add_parser("wait", help="继续提交剩余项目并等待结果")
    batch_wait.add_argument("batch_id", nargs="?", help="批次 ID，省略时使用最近的活动批次")
    batch_wait.add_argument("--interval", type=float, default=10, help="轮询间隔秒数")
    batch_wait.add_argument("--max-wait", type=float, help="最长等待秒数，0 表示不限时；省略时使用配置项 max_wait_seconds（默认不限时）")

    batch_status = batch_commands.add_parser("status", help="查看批次进度")
    batch_status.add_argument("batch_id", nargs="?", help="批次 ID，省略时使用最近的活动批次")
    batch_status.add_argument("--refresh", action="store_true", help="刷新已提交任务并下载结果，不提交新任务")
    batch_status.add_argument("--items", action="store_true", help="列出每个任务的明细")
    batch_commands.add_parser("list", help="列出本机批次")

    pause = batch_commands.add_parser("pause", help="暂停提交新任务，已提交任务继续执行")
    pause.add_argument("batch_id", nargs="?", help="批次 ID，省略时使用最近的活动批次")
    resume = batch_commands.add_parser("resume", help="恢复批次提交")
    resume.add_argument("batch_id", nargs="?", help="批次 ID，省略时使用最近的活动批次")
    cancel = batch_commands.add_parser("cancel", help="请求取消批次任务，已开始的任务可能产生费用")
    cancel.add_argument("batch_id", nargs="?", help="批次 ID，省略时使用最近的活动批次")
    return result


def _client() -> AsynxClient:
    return create_client()


def execute(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if args.command == "login":
        from .oauth import login
        return login(base_url=args.base_url, timeout=args.timeout, open_browser=not args.no_browser), 0
    if args.command == "logout":
        from .oauth import logout
        return logout(), 0
    if args.command == "setup":
        from .dependencies import setup

        return setup(), 0
    if args.command == "image":
        return execute_local_image(args)
    if args.command == "configure":
        return configure(args.base_url), 0
    if args.command == "config" and args.config_command == "status":
        return config_status(), 0
    if args.command == "doctor":
        payload = doctor(verify=args.verify)
        return payload, 0 if payload["ok"] else 2
    if args.command == "recent":
        return recent_payload(args.query, args.limit, latest=args.latest, modality=args.modality), 0
    if args.command == "prune":
        from .maintenance import prune_state

        return prune_state(older_than_days=args.older_than_days, dry_run=args.dry_run), 0
    if args.command == "contract":
        from .contracts import contract_status
        return contract_status(), 0
    if args.command == "file":
        from .requests import upload_file
        return upload_file(_client(), args), 0
    if args.command == "task":
        if args.task_command == "submit":
            from .requests import submit_request
            return submit_request(_client(), args)
        if args.task_command == "list":
            return local_tasks_payload(status=args.status, limit=args.limit), 0
        if args.task_command == "status":
            if args.refresh:
                result, code = refresh_task(_client(), args.task_id)
                return {"ok": result["ok"], "schema_version": 1, "task": result}, code
            return local_task_status(args.task_id), 0
        client = _client()
        if args.task_command == "poll":
            return poll_local_tasks(client, args.task_id, limit=args.limit), 0
        if args.task_command == "recover":
            result = recover_tasks(client, args.task_id, limit=args.limit)
            return result, 0 if result["ok"] else 4
        if args.task_command == "cancel":
            return cancel_local_task(client, args.task_id)
    if args.command == "asset" and args.asset_command == "list":
        return local_asset_payload(args.task_id), 0
    if (
        args.command == "batch"
        and args.batch_command in {"list", "status"}
        and not getattr(args, "refresh", False)
    ):
        return execute_batch(None, args)
    client = _client()
    if args.command == "models":
        if args.models_command == "describe":
            guide, request_id = client.model_guide(args.model, examples=args.examples)
            payload = {"ok": True, **guide}
            if request_id:
                payload["request_id"] = request_id
            return payload, 0
        return models_payload(client, args.operation, modality=args.modality), 0
    if args.command == "audio":
        if args.audio_command == "voices":
            payload, request_id = client.audio_voices(model=args.model, search=args.search, page_token=args.page_token)
            if request_id:
                payload["request_id"] = request_id
            return payload, 0
        return run_submission(client, args, "audio." + args.audio_command.replace("-", "_"))
    if args.command == "video":
        return run_submission(client, args, "video.generate")
    if args.command == "model":
        return run_submission(client, args, MODEL_COMMAND_TASK_TYPES[args.model_command])
    if args.command == "generate":
        return run_submission(client, args, "image.generate")
    if args.command == "edit":
        return run_submission(client, args, "image.edit")
    if args.command == "status":
        task, request_id = client.task(args.task_id)
        return task_payload(task, request_id), 0
    if args.command == "wait":
        return wait_and_download(client, args.task_id, args.output_dir, max_wait=wait_limit(args))
    if args.command == "history":
        return history_payload(client, status=args.status, model=args.model, limit=args.limit), 0
    if args.command == "batch":
        return execute_batch(client, args)
    raise AssertionError("unreachable")


def main() -> NoReturn:
    args: argparse.Namespace | None = None
    try:
        args = parser().parse_args()
        payload, exit_code = execute(args)
    except AsxError as exc:
        payload, exit_code = exc.payload(), exc.exit_code
    except KeyboardInterrupt:
        payload, exit_code = {
            "ok": False,
            "error": {"code": "interrupted", "message": "操作已中断，已提交的任务不会因此取消。请查询或恢复原任务，避免重复生成。"},
        }, 130
    except (OSError, sqlite3.Error):
        payload, exit_code = AsxError(
            "本地文件或任务记录读写失败，请检查目录权限和剩余空间；若任务已提交，请先确认原任务状态。",
            code="state_io_error",
            exit_code=2,
        ).payload(), 2
    except Exception:  # noqa: BLE001 - CLI must always emit one JSON object
        payload, exit_code = AsxError(
            "操作未能完成。请保留任务 ID 并检查 Skill 版本，必要时联系服务支持；若任务已提交，请勿直接重复生成。", code="unexpected_error", exit_code=2
        ).payload(), 2
    if args is not None and args.command == "configure" and sys.stdout.isatty():
        # Advanced API-key entry is performed by the user in their terminal.
        # Keep redirected stdout JSON for callers that consume its existing contract.
        if not payload.get("ok"):
            log(payload["error"]["message"])
    else:
        emit(payload)
    raise SystemExit(exit_code)
