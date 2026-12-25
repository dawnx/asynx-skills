from __future__ import annotations

import getpass
import importlib
import json
import math
import os
import shlex
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .constants import DEFAULT_BASE_URL, LEGACY_BASE_URL, VERSION
from .errors import AsxError
from .output import log


def config_path() -> Path:
    """Return the stable, user-level configuration path."""
    override = os.environ.get("ASYNX_CONFIG_PATH")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        app_data = os.environ.get("APPDATA")
        root = Path(app_data).expanduser() if app_data else Path.home() / "AppData" / "Roaming"
        return root / "Asynx" / "config.json"
    return Path.home() / ".config" / "asynx" / "config.json"


def state_path() -> Path:
    override = os.environ.get("ASYNX_STATE_PATH")
    if override:
        return Path(override).expanduser()
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "Asynx" / "state.db"
    state_home = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return state_home / "asx" / "state.db"


def cache_path() -> Path:
    override = os.environ.get("ASYNX_CACHE_PATH")
    if override:
        return Path(override).expanduser()
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "Asynx" / "cache" / "models.json"
    cache_home = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return cache_home / "asx" / "models.json"


def _read_config_file(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AsxError(
            f"配置文件读取失败，请检查文件权限与 JSON 格式：{path}",
            code="invalid_config",
            details={"config_path": str(path)},
        ) from exc
    if not isinstance(value, dict):
        raise AsxError(
            f"配置文件格式不正确，应为 JSON 对象：{path}",
            code="invalid_config",
            details={"config_path": str(path)},
        )
    return value


def read_config() -> dict[str, Any]:
    path = config_path()
    return _read_config_file(path) if path.exists() else {}


def _legacy_service(config: dict[str, Any]) -> bool:
    value = config.get("base_url")
    return isinstance(value, str) and value.strip().rstrip("/") == LEGACY_BASE_URL


def read_service_config() -> dict[str, Any]:
    """Move only the saved official endpoint. OAuth grants stay bound to their issuer."""
    config = read_config()
    if os.environ.get("ASYNX_BASE_URL") or not _legacy_service(config):
        return config
    from .oauth import credential_lock

    with credential_lock():
        config = read_config()  # A concurrent login or configure may already have won.
        if _legacy_service(config):
            config["base_url"] = DEFAULT_BASE_URL
            _write_config(config, config_path())
        return config


def setup_base_url(config: dict[str, Any], override: str | None) -> str:
    # Interactive commands persist the change only after a successful login or key entry.
    saved = config.get("base_url")
    return validate_base_url(
        override or os.environ.get("ASYNX_BASE_URL")
        or (DEFAULT_BASE_URL if _legacy_service(config) else saved) or DEFAULT_BASE_URL
    )


def max_wait_seconds() -> float:
    """Upper bound for one command's wait; 0 waits until the task's own deadline."""
    raw = os.environ.get("ASYNX_MAX_WAIT_SECONDS")
    value = raw if raw is not None else read_config().get("max_wait_seconds", 0)
    try:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise TypeError
        limit = float(value)
        if not math.isfinite(limit) or not 0 <= limit <= 86_400:
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise AsxError(
            "单次等待上限须为 0–86400 之间的秒数（0 表示等到任务截止），请检查 max_wait_seconds "
            "或环境变量 ASYNX_MAX_WAIT_SECONDS。",
            code="invalid_max_wait",
        ) from exc
    return limit


def default_output_root(fallback: str) -> str:
    """Where results go when a command names no directory: environment, then config."""
    value = os.environ.get("ASYNX_OUTPUT_DIR") or read_config().get("output_dir")
    if value is None or value == "":
        return fallback
    if not isinstance(value, str) or not value.strip():
        raise AsxError(
            "默认保存目录须为目录路径，请检查 output_dir 或环境变量 ASYNX_OUTPUT_DIR。",
            code="invalid_output_dir",
        )
    return str(Path(value.strip()).expanduser())


def validate_base_url(value: str) -> str:
    if not isinstance(value, str):
        raise AsxError("服务地址格式不正确，请使用完整的 HTTP(S) 地址。", code="invalid_base_url")
    candidate = value.strip().rstrip("/")
    parts = urlsplit(candidate)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise AsxError("服务地址格式不正确，请使用完整的 HTTP(S) 地址，不可包含密钥、查询参数或 # 片段。", code="invalid_base_url")
    local_hosts = {"localhost", "127.0.0.1", "::1"}
    if parts.scheme != "https" and parts.hostname not in local_hosts:
        raise AsxError(
            "服务地址必须使用 HTTPS，仅本机调试地址可使用 HTTP。请检查服务地址配置。",
            code="insecure_base_url",
        )
    return candidate


def runtime_command(action: str) -> str:
    script = Path(__file__).resolve().parents[2] / "scripts" / "asynx.py"
    if script.is_file():
        if os.name == "nt":
            return f'py "{script}" {action}'
        return f"python3 {shlex.quote(str(script))} {action}"
    if os.name == "nt":
        return f'"{sys.executable}" -m asxlib {action}'
    return f"{shlex.quote(sys.executable)} -m asxlib {action}"


def configure_command() -> str:
    return runtime_command("configure")


def create_client():
    from .client import AsynxClient
    from .oauth import OAuthCredential, login_required

    config = read_service_config()
    base = validate_base_url(os.environ.get("ASYNX_BASE_URL") or config.get("base_url") or DEFAULT_BASE_URL)
    key = os.environ.get("ASYNX_API_KEY") or config.get("api_key")
    if key:
        return AsynxClient(base, validate_api_key(key))
    saved = config.get("oauth")
    if isinstance(saved, dict):
        credential = OAuthCredential(base, saved)
        credential.token()  # Resolve login before a paid submission gets a local journal entry.
        return AsynxClient(base, credential)
    raise login_required()


def validate_api_key(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        canonical = config_path()
        command = configure_command()
        raise AsxError(
            f"尚未配置可用的 LLMAPI API Key。配置文件：{canonical}。"
            f"请在自己的终端运行以下命令输入密钥（请勿发送至对话）：{command}",
            code="missing_api_key",
            details={
                "config_path": str(canonical),
                "configure_command": command,
                "credential_source": "none",
            },
        )
    if any(char.isspace() for char in value):
        raise AsxError("API Key 包含空格或换行，请复制完整密钥后重试。", code="invalid_api_key")
    return value


def load_credentials() -> tuple[str, str]:
    config = read_service_config()
    api_key = os.environ.get("ASYNX_API_KEY") or config.get("api_key")
    base_url = os.environ.get("ASYNX_BASE_URL") or config.get("base_url") or DEFAULT_BASE_URL
    if not isinstance(base_url, str):
        raise AsxError("服务地址格式不正确，请将 base_url 设置为完整网址。", code="invalid_base_url")
    return validate_api_key(api_key), validate_base_url(base_url)


def _write_config(payload: dict[str, Any], path: Path) -> Path:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    encoded = json.dumps(payload, indent=2) + "\n"
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix="config-",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = handle.name
            handle.write(encoded)
        os.chmod(temporary, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(temporary, path)
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError as exc:
        if temporary:
            try:
                os.unlink(temporary)
            except OSError:
                pass
        raise AsxError(
            f"配置保存失败，请检查目录写入权限与剩余磁盘空间：{path}",
            code="config_write_failed",
            details={"config_path": str(path)},
        ) from exc
    return path


def save_config(api_key: str, base_url: str) -> Path:
    import secrets
    from .oauth import credential_lock

    with credential_lock():
        payload = read_config()
        payload.pop("oauth", None)
        payload.update({"api_key": api_key, "base_url": base_url, "auth_revision": secrets.token_hex(16)})
        return _write_config(payload, config_path())


def _masked_key(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip() or any(char.isspace() for char in value):
        return None
    normalized = value.strip()
    if len(normalized) <= 8:
        return "<redacted>"
    return f"{normalized[:4]}...{normalized[-4:]}"


def config_status() -> dict[str, Any]:
    from .oauth import valid_saved
    config = read_service_config()
    env_key = os.environ.get("ASYNX_API_KEY")
    stored_key = config.get("api_key")
    key = env_key or stored_key
    credential_source = "environment" if env_key else "config_file" if stored_key else "none"
    base_url = os.environ.get("ASYNX_BASE_URL") or config.get("base_url") or DEFAULT_BASE_URL
    normalized_base_url: str | None = None
    base_url_valid = False
    if isinstance(base_url, str):
        try:
            normalized_base_url = validate_base_url(base_url)
            base_url_valid = True
        except AsxError:
            normalized_base_url = "<invalid>"
    overrides = [
        name
        for name in (
            "ASYNX_API_KEY", "ASYNX_BASE_URL", "ASYNX_CONFIG_PATH",
            "ASYNX_OUTPUT_DIR", "ASYNX_MAX_WAIT_SECONDS",
        )
        if os.environ.get(name)
    ]
    saved = config.get("oauth")
    browser_login = not key and isinstance(saved, dict)
    browser_valid = bool(browser_login and base_url_valid and valid_saved(saved, normalized_base_url))
    if browser_login:
        credential_source = "browser_login"
    canonical = config_path()
    return {
        "ok": True,
        "configured": browser_valid or (isinstance(key, str) and bool(key.strip())),
        "credential_source": credential_source,
        "config_path": str(canonical),
        "loaded_config_path": str(canonical) if canonical.exists() else None,
        "config_exists": canonical.exists(),
        "api_key_prefix": _masked_key(key),
        "key_valid": browser_valid or (isinstance(key, str) and bool(key.strip()) and not any(char.isspace() for char in key)),
        "base_url": normalized_base_url,
        "base_url_valid": base_url_valid,
        "skill_version": VERSION,
        "environment_overrides": overrides,
    }


def _permission_check(path: Path | None) -> tuple[bool, str]:
    if path is None or not path.exists():
        return True, "当前未加载配置文件。"
    if os.name == "nt":
        return True, "Windows 不适用此权限检查。"
    mode = stat.S_IMODE(path.stat().st_mode)
    secure = mode & (stat.S_IRWXG | stat.S_IRWXO) == 0
    return secure, (
        "配置文件权限正常。"
        if secure
        else f"配置文件对其他系统用户可读，请限制为仅当前用户可读写：{path}"
    )


def doctor(*, verify: bool = False) -> dict[str, Any]:
    status = config_status()
    source_value = status["loaded_config_path"]
    source = Path(source_value) if isinstance(source_value, str) else None
    permission_ok, permission_message = _permission_check(source)
    from .dependencies import pillow_version

    pillow = pillow_version()
    checks: list[dict[str, Any]] = [
        {
            "name": "credentials",
            "ok": status["configured"] and status["key_valid"],
            "message": {
                "environment": "正在使用环境变量里的 API Key。",
                "config_file": "正在使用已保存的 API Key。",
                "browser_login": "正在使用浏览器登录授权。" if status["configured"] else "请重新登录 Asynx。",
                "none": "尚未登录 Asynx。",
            }[status["credential_source"]],
        },
        {"name": "config_permissions", "ok": permission_ok, "message": permission_message},
        {
            "name": "base_url",
            "ok": status["base_url_valid"],
            "message": "服务地址格式正常。"
            if status["base_url_valid"]
            else "服务地址格式不正确，请检查地址配置。",
        },
        {
            "name": "pillow",
            "ok": pillow is not None,
            "message": "图片处理依赖 Pillow 可用。"
            if pillow is not None
            else "缺少图片处理依赖 Pillow，请运行 setup 命令安装。",
        },
    ]
    issues: list[dict[str, str]] = []
    if not status["configured"]:
        issues.append(
            {
                "level": "error",
                "code": "login_required",
                "message": f"请运行 {runtime_command('login')}，在浏览器确认授权。",
            }
        )
    elif not status["key_valid"]:
        issues.append(
            {
                "level": "error",
                "code": "invalid_api_key",
                "message": "API Key 为空或包含空格、换行，请在自己的终端重新输入完整密钥。",
            }
        )
    if not status["base_url_valid"]:
        issues.append(
            {
                "level": "error",
                "code": "invalid_base_url",
                "message": "服务地址格式不正确，请检查 base_url 或环境变量 ASYNX_BASE_URL。",
            }
        )
    if not permission_ok:
        issues.append(
            {
                "level": "warning",
                "code": "insecure_config_permissions",
                "message": permission_message,
            }
        )
    if pillow is None:
        issues.append(
            {
                "level": "warning",
                "code": "pillow_not_installed",
                "message": "缺少图片处理依赖 Pillow，本地图片处理与参考图压缩不可用，请运行 setup 命令安装。",
            }
        )

    result: dict[str, Any] = {
        "ok": not any(issue["level"] == "error" for issue in issues),
        "skill_version": VERSION,
        "skill_path": str(Path(__file__).resolve().parents[2]) if (Path(__file__).resolve().parents[2] / "SKILL.md").is_file() else None,
        "runtime_path": str(Path(__file__).resolve().parent),
        "python_executable": sys.executable,
        "home": str(Path.home()),
        "pillow": {"available": pillow is not None, "version": pillow},
        "config": status,
        "checks": checks,
        "issues": issues,
    }
    if verify:
        try:
            models, request_id = create_client().models()
            capable = [
                model
                for model in models
                if {"image.generate", "image.edit", "video.generate", "model.generate"}.intersection(model.get("task_types", []))
            ]
            if not capable:
                raise AsxError(
                    "连接正常，但当前没有可用的图片、视频或 3D 模型。请稍后重试或联系服务支持。",
                    code="no_media_models",
                    exit_code=3,
                )
            verification: dict[str, Any] = {
                "ok": True,
                "image_model_count": sum(bool({"image.generate", "image.edit"}.intersection(model.get("task_types", []))) for model in capable),
                "video_model_count": sum("video.generate" in model.get("task_types", []) for model in capable),
                "model3d_model_count": sum("model.generate" in model.get("task_types", []) for model in capable),
                "request_id": request_id,
            }
        except AsxError as exc:
            verification = {"ok": False, "error": exc.payload()["error"]}
            result["ok"] = False
            issues.append(
                {
                    "level": "error",
                    "code": "api_verification_failed",
                    "message": exc.message,
                }
            )
        result["verification"] = verification
        checks.append(
            {
                "name": "api_verification",
                "ok": verification["ok"],
                "message": "连接检查通过，已获取可用的图片、视频或 3D 模型；本次未提交生成任务。"
                if verification["ok"]
                else "连接检查未通过，请按下列提示处理。",
            }
        )
    return result


def _interactive_terminal() -> bool:
    """Whether a person can type the key into this process's standard input."""
    try:
        if not sys.stdin.isatty():
            return False
    except (AttributeError, ValueError):
        return False
    if os.name != "nt":
        return True
    # On Windows the null device is a character device too, so isatty() is true
    # for it and the key prompt would wait forever. Only a console has a mode.
    try:
        descriptor = sys.stdin.fileno()
    except (AttributeError, OSError, ValueError):
        return True
    try:
        ctypes: Any = importlib.import_module("ctypes")
        msvcrt: Any = importlib.import_module("msvcrt")
        mode = ctypes.c_ulong()
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(descriptor))
        return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))
    except (AttributeError, ImportError, OSError, ValueError):
        return False


def configure(base_url_override: str | None = None) -> dict[str, Any]:
    if not _interactive_terminal():
        raise AsxError(
            "请在自己的终端运行配置命令并输入 API Key，请勿发送至对话。",
            code="interactive_terminal_required",
        )
    current = read_config()
    base_url = setup_base_url(current, base_url_override)
    log(f"配置文件：{config_path()}")
    if base_url != DEFAULT_BASE_URL:
        log(f"服务地址：{base_url}")
    log("请输入你已有的 API Key，无需网页登录。")
    log("输入时不会显示字符，属于正常现象。")
    existing_key = current.get("api_key") if isinstance(current.get("api_key"), str) else ""
    label = "请输入 API Key（直接回车沿用已保存的密钥）：" if existing_key else "请输入 API Key："
    try:
        entered_key = getpass.getpass(label).strip()
    except (EOFError, KeyboardInterrupt):
        raise AsxError("已取消输入，未保存新密钥。", code="interrupted", exit_code=130) from None
    api_key = validate_api_key(entered_key or existing_key)
    path = save_config(api_key, base_url)
    log("API Key 已保存，尚未验证连接。")
    if os.environ.get("ASYNX_API_KEY"):
        log("注意：当前已设置 ASYNX_API_KEY 环境变量，运行时将优先使用它；如需改用刚保存的密钥，请先移除或更新该环境变量。")
    log("可返回 Agent 对话继续使用 Asynx，无需再次发送密钥。")
    return {
        "ok": True,
        "configured": True,
        "base_url": base_url,
        "config_path": str(path.resolve()),
    }
