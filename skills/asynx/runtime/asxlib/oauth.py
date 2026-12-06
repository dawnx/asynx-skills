"""Browser sign-in for the local runtime; credentials never enter task state or output."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import secrets
import socketserver
import time
import webbrowser
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Iterator, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .config import _write_config, config_path, read_config, validate_base_url
from .constants import DEFAULT_BASE_URL
from .errors import AsxError
from .oauth_page import callback_page
from .output import log


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def login_required() -> AsxError:
    return AsxError(
        "请登录 Asynx，在浏览器确认授权后继续；已提交的任务请按原任务 ID 恢复。",
        code="login_required", next_step="fix_account", details={"next_action_args": ["login"]},
    )


@contextmanager
def credential_lock() -> Iterator[None]:
    """OS locks are released even when the process dies; serialize refresh rotation."""
    path = config_path().with_suffix(".lock")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+b") as handle:
        if os.name != "nt":
            os.chmod(path, 0o600)
        if os.fstat(handle.fileno()).st_size == 0:
            handle.write(b"0")
            handle.flush()
        deadline = time.monotonic() + 35
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise AsxError("另一个 Asynx 命令正在更新登录状态，请稍后继续。", code="login_busy") from None
                time.sleep(0.1)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class _LoopbackServer(HTTPServer):
    def server_bind(self) -> None:
        # HTTPServer.server_bind resolves the bound address back to a host name,
        # which can stall login for tens of seconds where reverse lookup is slow.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def oauth_request(base_url: str, path: str, values: dict[str, Any], *, form: bool = False) -> dict[str, Any]:
    """One request only: replaying a rotated refresh token revokes the grant."""
    encoded = urlencode(values).encode() if form else json.dumps(values).encode()
    request = Request(base_url + path, data=encoded, method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded" if form else "application/json",
        "Accept": "application/json",
    })
    try:
        with build_opener(NoRedirect()).open(request, timeout=25) as response:
            raw = response.read(64 * 1024 + 1)
        if len(raw) > 64 * 1024:
            raise ValueError("oversized response")
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("not an object")
        return payload
    except HTTPError as exc:
        # No response bodies, URLs, codes or tokens are relayed into agent output.
        status = exc.code
        exc.close()
        if path == "/oauth/token" and status in {400, 401, 403}:
            raise login_required() from None
        raise AsxError("暂时无法连接登录服务，请稍后重新登录。", code="login_unavailable") from None
    except (URLError, OSError, ValueError):
        raise AsxError("登录未完成，请检查网络后重新登录。", code="login_unavailable") from None


def _tokens(payload: dict[str, Any]) -> dict[str, Any]:
    access, refresh, scope = (payload.get(name) for name in ("access_token", "refresh_token", "credential_scope"))
    duration = payload.get("expires_in")
    if (not isinstance(access, str) or not access.startswith("aat_") or any(c.isspace() for c in access)
        or not isinstance(refresh, str) or not refresh.startswith("art_") or any(c.isspace() for c in refresh)
        or not isinstance(scope, str) or len(scope) != 64 or any(c not in "0123456789abcdef" for c in scope)
        or type(duration) not in {int, float} or not math.isfinite(duration) or not 0 < duration <= 3600
        or str(payload.get("token_type", "")).lower() != "bearer"):
        raise AsxError("登录服务返回的凭据无效，请重新登录。", code="invalid_login_response")
    return {"access_token": access, "refresh_token": refresh, "credential_scope": scope,
            "expires_at": time.time() + duration}


def valid_saved(saved: Any, base_url: str, *, allow_pending: bool = False) -> bool:
    if not isinstance(saved, dict):
        return False
    expires = saved.get("expires_at")
    if (type(expires) not in {int, float} or not math.isfinite(expires)
        or not isinstance(saved.get("session_id"), str) or not saved["session_id"]
        or not isinstance(saved.get("client_id"), str) or not saved["client_id"].startswith("acl_")
        or saved.get("base_url") != base_url or saved.get("resource") != base_url + "/v1"):
        return False
    try:
        _tokens({**saved, "expires_in": 3600, "token_type": "Bearer"})
    except AsxError:
        return False
    return allow_pending or not saved.get("refresh_pending")


def login(*, base_url: str | None = None, timeout: float = 300, open_browser: bool = True) -> dict[str, Any]:
    if not math.isfinite(timeout) or not 1 <= timeout <= 600:
        raise AsxError("登录等待时间须为 1–600 秒。", code="invalid_arguments")
    if os.environ.get("ASYNX_API_KEY"):
        raise AsxError("当前使用环境变量 API Key。请先移除 ASYNX_API_KEY，再使用浏览器登录。", code="credential_override")
    initial = read_config()
    base = validate_base_url(base_url or os.environ.get("ASYNX_BASE_URL") or initial.get("base_url") or DEFAULT_BASE_URL)
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    callback_path = "/callback/" + secrets.token_urlsafe(24)
    outcome: dict[str, str] = {}

    class Callback(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(2)

        def log_message(self, *args: Any) -> None:
            pass  # The request contains a single-use authorization code.

        def reply_page(self, status: Literal["confirmed", "denied", "invalid"], code: int = 200) -> None:
            body, nonce = callback_page(status)
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", (
                f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; "
                "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
            ))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            query = parse_qs(parsed.query, keep_blank_values=True)
            valid = (self.headers.get("Host") == authority and parsed.path == callback_path
                     and all(len(values) == 1 for values in query.values())
                     and hmac.compare_digest(query.get("state", [""])[0], state)
                     and query.get("iss") == [base])
            if not valid:
                self.reply_page("invalid", 400)
                return
            if "error" in query:
                outcome["error"] = "denied"
            elif query.get("code", [""])[0] and len(query["code"][0]) <= 256:
                outcome["code"] = query["code"][0]
            else:
                self.reply_page("invalid", 400)
                return
            # Acknowledgement only: token exchange and saving happen after this response.
            self.reply_page("denied" if "error" in outcome else "confirmed")

    with _LoopbackServer(("127.0.0.1", 0), Callback) as server:
        server.timeout = 1
        authority = f"127.0.0.1:{server.server_port}"
        redirect = f"http://{authority}{callback_path}"
        registered = oauth_request(base, "/oauth/register", {
            "client_name": "Asynx Skill", "redirect_uris": [redirect], "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            "scope": "tasks:read tasks:write",
        })
        client_id = registered.get("client_id")
        if not isinstance(client_id, str) or not client_id.startswith("acl_"):
            raise AsxError("登录服务返回无效，请重新登录。", code="invalid_login_response")
        url = base + "/oauth/authorize?" + urlencode({
            "client_id": client_id, "redirect_uri": redirect, "response_type": "code",
            "code_challenge": challenge, "code_challenge_method": "S256", "state": state,
            "resource": base + "/v1", "scope": "tasks:read tasks:write",
        })
        log("请在浏览器登录 Asynx 并确认授权。若未自动打开，请在运行此命令的电脑上打开：\n" + url)
        if open_browser:
            try:
                webbrowser.open(url)
            except webbrowser.Error:
                pass
        deadline = time.monotonic() + timeout
        while not outcome and time.monotonic() < deadline:
            server.handle_request()
        if not outcome:
            raise AsxError("等待登录超时，未更改原有登录状态；请重新运行 login。", code="login_timeout")
        if "error" in outcome:
            raise AsxError("已取消授权，未更改原有登录状态。", code="login_denied")
    tokens = _tokens(oauth_request(base, "/oauth/token", {
        "grant_type": "authorization_code", "client_id": client_id, "code": outcome["code"],
        "redirect_uri": redirect, "code_verifier": verifier, "resource": base + "/v1",
    }, form=True))
    with credential_lock():
        current = read_config()
        if any(current.get(k) != initial.get(k) for k in ("api_key", "oauth", "base_url", "auth_revision")):
            # A second login or logout won; never overwrite a newer account selection.
            try:
                oauth_request(base, "/oauth/revoke", {"client_id": client_id, "token": tokens["refresh_token"]}, form=True)
            except AsxError:
                pass
            raise AsxError("登录期间账户已改变，请重新登录。", code="account_changed")
        current.pop("api_key", None)
        current.update(base_url=base, auth_revision=secrets.token_hex(16), oauth={**tokens, "client_id": client_id, "base_url": base,
                                          "resource": base + "/v1", "session_id": secrets.token_hex(16)})
        _write_config(current, config_path())
    return {"ok": True, "configured": True, "credential_source": "browser_login", "base_url": base,
            "message": "已登录 Asynx，可以返回原任务继续。"}


class OAuthCredential:
    def __init__(self, base_url: str, saved: dict[str, Any]) -> None:
        self.base_url = base_url
        self.session_id = saved.get("session_id")
        self.cache_scope = saved.get("credential_scope")
        if not valid_saved(saved, base_url, allow_pending=True):
            raise login_required()

    def token(self) -> str:
        with credential_lock():
            config = read_config()
            saved = config.get("oauth")
            if (not valid_saved(saved, self.base_url) or saved.get("session_id") != self.session_id
                or saved.get("credential_scope") != self.cache_scope or config.get("api_key")
                or config.get("base_url") != self.base_url
                or os.environ.get("ASYNX_API_KEY")
                or (os.environ.get("ASYNX_BASE_URL") and validate_base_url(os.environ["ASYNX_BASE_URL"]) != self.base_url)):
                raise login_required()
            if saved.get("expires_at", 0) > time.time() + 60:
                return str(saved["access_token"])
            # Persist before sending: if delivery/save is uncertain, require login;
            # never replay a refresh token that the server may already have rotated.
            saved["refresh_pending"] = True
            _write_config(config, config_path())
            tokens = _tokens(oauth_request(self.base_url, "/oauth/token", {
                "grant_type": "refresh_token", "client_id": saved["client_id"],
                "refresh_token": saved["refresh_token"], "resource": saved["resource"],
            }, form=True))
            if tokens["credential_scope"] != self.cache_scope:
                raise login_required()
            saved.update(tokens)
            saved.pop("refresh_pending", None)
            _write_config(config, config_path())
            return str(saved["access_token"])


def logout() -> dict[str, Any]:
    with credential_lock():
        config = read_config()
        saved = config.pop("oauth", None)
        config["auth_revision"] = secrets.token_hex(16)
        _write_config(config, config_path())
        revoked = not saved
        if isinstance(saved, dict):
            try:
                oauth_request(validate_base_url(saved["base_url"]), "/oauth/revoke", {
                    "client_id": saved["client_id"], "token": saved["refresh_token"],
                }, form=True)
                revoked = True
            except (AsxError, KeyError):
                revoked = False
    return {"ok": True, "logged_out": True, "revoked": revoked,
            "message": "已退出浏览器登录，任务与文件保留。" if revoked else
            "本机已退出；服务端撤销未确认，可在网站的 Asynx 连接页面撤销。"}
