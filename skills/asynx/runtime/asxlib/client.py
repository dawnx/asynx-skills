from __future__ import annotations

import hashlib
import ipaddress
import json
import random
import re
import secrets
import socket
import time
from http.client import IncompleteRead
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import (
    HTTPHandler,
    HTTPRedirectHandler,
    HTTPSHandler,
    OpenerDirector,
    Request,
    build_opener,
)

from .config import validate_base_url
from .constants import (
    DOWNLOAD_TIMEOUT_SECONDS,
    MAX_API_RESPONSE_BYTES,
    MAX_ASSET_RESPONSE_BYTES,
    MAX_HTTP_ATTEMPTS,
    MAX_REDIRECTS,
    MIN_UPLOAD_BYTES_PER_SECOND,
    REQUEST_TIMEOUT_SECONDS,
    TRANSIENT_HTTP_STATUSES,
    VERSION,
)
from .errors import AsxError, display_text, known_next_step, transport_message


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(
        self,
        req: Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


def _decode_json(raw: bytes, *, context: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AsxError("服务返回的内容无法识别，请稍后查询原任务；若持续出现，请联系服务支持。", code="invalid_api_response") from exc
    if not isinstance(payload, dict):
        raise AsxError("服务返回的内容格式不正确，请稍后查询原任务；若持续出现，请联系服务支持。", code="invalid_api_response")
    return payload


def _read_limited(response: Any, *, limit: int, context: str) -> bytes:
    """Read a response without allowing an untrusted peer to exhaust memory."""
    content_length = response.headers.get("Content-Length")
    if content_length is not None:
        try:
            declared_length = int(content_length)
        except (TypeError, ValueError):
            declared_length = None
        if declared_length is not None and declared_length > limit:
            raise AsxError(
                "服务返回的内容过大，无法接收。请保留任务 ID 并联系服务支持。",
                code="response_too_large",
            )

    chunks = bytearray()
    while len(chunks) <= limit:
        chunk = response.read(min(64 * 1024, limit + 1 - len(chunks)))
        if not chunk:
            return bytes(chunks)
        chunks.extend(chunk)
        if len(chunks) > limit:
            raise AsxError(
                "服务返回的内容过大，无法接收。请保留任务 ID 并联系服务支持。",
                code="response_too_large",
            )
    raise AssertionError("unreachable")


_FILE_ID = re.compile(r"file_[0-9A-HJKMNP-TV-Z]{26}")

# Sent with every request: the service explains errors in the caller's language.
_CLIENT_HEADERS = {"User-Agent": f"asx-skill/{VERSION}", "Accept-Language": "zh-CN"}


def _api_error(status: int, raw: bytes, headers: Any) -> AsxError:
    """An error answer, carrying the service's own guidance when it gave any."""
    request_id = headers.get("X-Request-ID") if headers is not None else None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        payload = None
    code = f"http_{status}"
    data: dict[str, Any] = {}
    if isinstance(payload, dict):
        # JSON routes answer with the envelope; file transfers nest the same
        # fields under "error". Anything else did not come from the service.
        nested = payload.get("error")
        body = nested if isinstance(nested, dict) else payload
        if isinstance(body.get("code"), str) and body["code"]:
            code = body["code"]
        request_id = body.get("request_id") or request_id
        data = body["data"] if isinstance(body.get("data"), dict) else body
    task_id = data.get("task_id")
    created = data.get("task_created")
    if code == "login_required":
        from .oauth import login_required
        error = login_required()
        error.http_status = status
        error.task_created = created if isinstance(created, bool) else None
        return error
    return AsxError(
        display_text(data.get("user_message")) or transport_message(status),
        code=code,
        exit_code=3,
        http_status=status,
        request_id=request_id if isinstance(request_id, str) else None,
        task_id=task_id if isinstance(task_id, str) else None,
        details=data.get("details"),
        task_created=created if isinstance(created, bool) else None,
        next_step=known_next_step(data.get("next_step")),
    )


def _repeatable(error: AsxError) -> bool:
    """Whether sending the same request again might get a different answer.

    A submission the service refused is settled for this attempt, and a rate
    limit it explained is the caller's to wait out. A 5xx, or an answer that
    did not come from the service, is worth repeating under the same key.
    """
    status = error.http_status or 0
    if error.task_created is False or status not in TRANSIENT_HTTP_STATUSES:
        return False
    return status >= 500 or error.next_step is None


def _retry_after(headers: Any, attempt: int) -> float:
    value = headers.get("Retry-After") if headers is not None else None
    if value:
        try:
            return min(max(float(value), 0.0), 60.0)
        except ValueError:
            pass
    base = min(2**attempt, 8)
    return float(base) + random.uniform(0.0, float(base) * 0.2)


def _origin(value: str) -> tuple[str, str, int | None]:
    parts = urlsplit(value)
    return parts.scheme.lower(), (parts.hostname or "").lower(), parts.port


def _validate_asset_url(value: str, *, redirect: bool = False) -> str:
    """The address's form; where it leads is checked when connecting."""
    code = "invalid_asset_redirect" if redirect else "invalid_asset_url"
    message = "结果文件的跳转地址无效，请查询原任务后重新下载。" if redirect else "结果文件的下载地址无效，请查询原任务后重新下载。"
    if value != value.strip() or any(char.isspace() for char in value):
        raise AsxError(message, code=code)
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError as exc:
        raise AsxError(message, code=code) from exc
    if (
        parts.scheme.lower() not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.fragment
    ):
        raise AsxError(message, code=code)
    return value


# Proxy tools in fake-IP mode (Clash, mihomo, Surge, sing-box) answer every DNS
# lookup from this benchmarking range and carry the connection themselves.
_FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _serves_locally(base_url: str) -> bool:
    """A service on this machine hands out download addresses on this machine."""
    return urlsplit(base_url).hostname in _LOCAL_HOSTS


def _public_address(value: str) -> bool:
    address = ipaddress.ip_address(value.split("%", 1)[0])
    if isinstance(address, ipaddress.IPv6Address):
        embedded = address.ipv4_mapped or address.sixtofour or (address.teredo or (None, None))[1]
        if embedded is not None:
            address = embedded
    if isinstance(address, ipaddress.IPv4Address) and address in _FAKE_IP_NETWORK:
        return True
    return address.is_global and not address.is_multicast


def _blocked_address() -> AsxError:
    return AsxError(
        "结果下载地址指向本地或内网，已停止下载。请检查服务配置，或联系服务支持。",
        code="asset_address_blocked",
        next_step="contact_support",
    )


def _resolve(host: str, port: int) -> list[tuple[Any, ...]]:
    return socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)


def _connect_public(
    address: tuple[str, int], timeout: Any = None, source_address: Any = None
) -> socket.socket:
    """Connect only to the public addresses this lookup returned, never resolving twice.

    Checking the name and then letting the socket resolve it again would let a
    DNS answer change between the two lookups and reach the local network.
    """
    host, port = address
    candidates = [info for info in _resolve(host, port) if _public_address(str(info[4][0]))]
    if not candidates:
        raise _blocked_address()
    last_error: OSError | None = None
    for family, socktype, proto, _name, sockaddr in candidates:
        sock = socket.socket(family, socktype, proto)
        try:
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:  # type: ignore[attr-defined]
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            sock.close()
            last_error = exc
    assert last_error is not None
    raise last_error


def _check_proxied_target(host: str, port: int) -> None:
    """A proxy resolves the name itself; refuse names that point inward from here.

    A name this machine cannot resolve is left to the proxy, which may be the
    only route to it.
    """
    try:
        infos = _resolve(host, port)
    except (OSError, UnicodeError):
        return
    if not all(_public_address(str(info[4][0])) for info in infos):
        raise _blocked_address()


def _public_only(http_class: Callable[..., Any], request: Request) -> Callable[..., Any]:
    target = urlsplit(request.full_url)
    host = target.hostname or ""
    port = target.port or (443 if target.scheme.lower() == "https" else 80)
    # urllib marks a plain HTTP proxy through the selector and HTTPS through a tunnel.
    proxied = request.has_proxy() or bool(getattr(request, "_tunnel_host", None))

    def connection(*args: Any, **kwargs: Any) -> Any:
        if proxied:
            _check_proxied_target(host, port)
            return http_class(*args, **kwargs)
        conn = http_class(*args, **kwargs)
        conn._create_connection = _connect_public
        return conn

    return connection


class _PublicHTTPHandler(HTTPHandler):
    def do_open(self, http_class: Any, req: Request, **kwargs: Any) -> Any:  # type: ignore[override]
        return super().do_open(_public_only(http_class, req), req, **kwargs)


class _PublicHTTPSHandler(HTTPSHandler):
    def do_open(self, http_class: Any, req: Request, **kwargs: Any) -> Any:  # type: ignore[override]
        return super().do_open(_public_only(http_class, req), req, **kwargs)


def _asset_opener(base_url: str) -> OpenerDirector:
    """Download addresses come from the service and storage it does not run."""
    if _serves_locally(base_url):
        return build_opener(_NoRedirect())
    return build_opener(_NoRedirect(), _PublicHTTPHandler(), _PublicHTTPSHandler())


def _validate_api_redirect(value: str, *, base_url: str) -> str:
    """Validate and constrain API redirects to the configured origin."""
    message = "服务返回的跳转地址无效，请检查服务地址，或联系服务支持。"
    if value != value.strip() or any(char.isspace() for char in value):
        raise AsxError(message, code="invalid_api_redirect")
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError as exc:
        raise AsxError(message, code="invalid_api_redirect") from exc
    if (
        parts.scheme.lower() not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.fragment
    ):
        raise AsxError(message, code="invalid_api_redirect")
    if _origin(value) != _origin(base_url):
        raise AsxError(
            "服务要求跳转到其他站点，为保护密钥已停止请求。请检查服务地址，或联系服务支持。",
            code="invalid_api_redirect",
        )
    return value


class AsynxClient:
    def __init__(self, base_url: str, api_key: Any) -> None:
        self.base_url = validate_base_url(base_url)
        self._credential = api_key
        self._submission_scope: str | None = None

    @property
    def api_key(self) -> str:
        return self._credential if isinstance(self._credential, str) else self._credential.token()

    @property
    def cache_scope(self) -> str:
        if not isinstance(self._credential, str):
            return str(self._credential.cache_scope)
        return hashlib.sha256(self._credential.encode("utf-8")).hexdigest()

    @property
    def submission_scope(self) -> str:
        """Server identity shared by direct keys and OAuth grants for that same key."""
        if not isinstance(self._credential, str):
            self._credential.token()  # Reject an account switch before using the saved identity.
            return str(self._credential.cache_scope)
        if self._submission_scope is None:
            self.models()
        if self._submission_scope is None:
            raise AsxError(
                "服务未返回任务所属身份，暂时无法安全提交或恢复任务。请更新 Asynx 服务后重试。",
                code="submission_identity_unavailable", next_step="contact_support",
            )
        return self._submission_scope

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def request_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        retry_safe: bool = False,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> tuple[dict[str, Any], str | None]:
        encoded = (
            json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if body is not None
            else None
        )
        headers: dict[str, str] = {}
        if encoded is not None:
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        raw, status, response_headers = self._exchange(
            method, path, encoded, headers, retry_safe=retry_safe, timeout=timeout
        )
        payload = _decode_json(raw, context="Asynx API")
        request_id = payload.get("request_id") or response_headers.get("X-Request-ID")
        if payload.get("code") != "ok":
            raise _api_error(status, raw, response_headers)
        data = payload.get("data")
        if not isinstance(data, dict):
            raise AsxError("服务返回的内容不完整，请稍后查询原任务；若持续出现，请联系服务支持。", code="invalid_api_response")
        return data, request_id if isinstance(request_id, str) else None

    def _exchange(
        self,
        method: str,
        path: str,
        encoded: bytes | None,
        extra_headers: dict[str, str],
        *,
        retry_safe: bool,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> tuple[bytes, int, Any]:
        """Send one API request and return the raw success answer, its status and headers."""
        headers = {
            **_CLIENT_HEADERS,
            "Accept": "application/json",
            "Authorization": f"Bearer {self.api_key}",
            **extra_headers,
        }
        url = self._url(path)
        opener = build_opener(_NoRedirect())
        unanswered = False
        for _redirect in range(MAX_REDIRECTS + 1):
            redirected = False
            for attempt in range(MAX_HTTP_ATTEMPTS):
                headers["Authorization"] = f"Bearer {self.api_key}"
                request = Request(url, data=encoded, headers=headers, method=method)
                try:
                    with opener.open(request, timeout=timeout) as response:
                        raw = _read_limited(
                            response, limit=MAX_API_RESPONSE_BYTES, context="Asynx API"
                        )
                        response_headers = response.headers
                        status = response.status
                except HTTPError as exc:
                    if exc.code in {301, 302, 303, 307, 308}:
                        location = exc.headers.get("Location")
                        if not location:
                            raise AsxError(
                                "服务未提供有效的跳转地址，请检查服务地址，或联系服务支持。",
                                code="invalid_api_redirect",
                            ) from exc
                        url = _validate_api_redirect(
                            urljoin(url, location), base_url=self.base_url
                        )
                        redirected = True
                        break
                    raw = _read_limited(
                        exc, limit=MAX_API_RESPONSE_BYTES, context="Asynx API error"
                    )
                    error = _api_error(exc.code, raw, exc.headers)
                    if retry_safe and _repeatable(error) and attempt + 1 < MAX_HTTP_ATTEMPTS:
                        unanswered = True
                        time.sleep(_retry_after(exc.headers, attempt))
                        continue
                    # An earlier attempt that got no answer may have been accepted.
                    error.replayed = unanswered
                    raise error from exc
                except (URLError, TimeoutError, OSError) as exc:
                    if retry_safe and attempt + 1 < MAX_HTTP_ATTEMPTS:
                        unanswered = True
                        time.sleep(_retry_after(None, attempt))
                        continue
                    raise AsxError(
                        "暂时无法连接 Asynx，请检查网络和服务地址。若任务已提交，请先查询原任务，避免重复生成。",
                        code="network_error",
                        exit_code=3,
                    ) from exc

                return raw, status, response_headers
            if redirected:
                continue
            raise AssertionError("unreachable")
        raise AsxError("服务反复重定向，已停止请求。请检查服务地址，或联系服务支持。", code="invalid_api_redirect")

    def models(self) -> tuple[list[dict[str, Any]], str | None]:
        data, request_id = self.request_json("GET", "/v1/tasks/models", retry_safe=True)
        scope = data.get("credential_scope")
        if scope is not None:
            if not isinstance(scope, str) or len(scope) != 64 or any(c not in "0123456789abcdef" for c in scope):
                raise AsxError("服务返回的任务身份无效，请联系服务支持。", code="invalid_api_response")
            self._submission_scope = scope
        items = data.get("items")
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise AsxError("暂时无法获取可用模型列表，请稍后重试；若持续出现，请联系服务支持。", code="invalid_model_catalog")
        media_models = [item for item in items if item.get("modality") in {"image", "video", "model", "audio"}]
        return media_models, request_id

    def audio_voices(self, *, model: str | None = None, search: str | None = None, page_token: str | None = None) -> tuple[dict[str, Any], str | None]:
        query = "&".join(f"{key}={quote(value, safe='')}" for key, value in (
            ("model", model), ("search", search), ("next_page_token", page_token),
        ) if value is not None)
        payload, request_id = self.request_json("GET", "/v1/audio/voices" + ("?" + query if query else ""), retry_safe=True)
        voices = payload.get("voices")
        if not isinstance(voices, list) or any(
            not isinstance(voice, dict) or not isinstance(voice.get("voice_id"), str)
            or not isinstance(voice.get("name"), str) or not isinstance(voice.get("labels", {}), dict)
            for voice in voices
        ) or not isinstance(payload.get("has_more"), bool) or (
            payload.get("next_page_token") is not None and not isinstance(payload["next_page_token"], str)
        ):
            raise AsxError("音色列表格式无效，请稍后重试。", code="invalid_voices_response")
        return {"ok": True, "voices": [{key: voice[key] for key in ("voice_id", "name", "labels") if key in voice} for voice in voices],
                "has_more": payload["has_more"], "next_page_token": payload.get("next_page_token")}, request_id

    def model_guide(self, model: str, *, examples: bool = False) -> tuple[dict[str, Any], str | None]:
        if not model.strip():
            raise AsxError("请指定要查询说明的模型名称。", code="invalid_model")
        path = f"/v1/tasks/models/{quote(model, safe='')}/guide"
        if examples:
            path += "?examples=true"
        data, request_id = self.request_json("GET", path, retry_safe=True)
        fields = ("model", "revision", "status", "content")
        if (
            not all(isinstance(data.get(field), str) for field in fields)
            or data["status"] not in {"documented", "unconfirmed"}
        ):
            raise AsxError("模型说明格式不完整，请稍后重试或联系服务支持。", code="invalid_model_guide")
        return {field: data[field] for field in fields}, request_id

    def upload_file(
        self, data: bytes, content_type: str, filename: str, *, purpose: str = "vision"
    ) -> tuple[dict[str, Any], str | None]:
        """Upload one still image (``vision``) or 3D model (``model``) and return the file created for it.

        The service types a model by its filename's extension. Repeating an upload
        only leaves a spare file behind, so it is retried freely.
        """
        label = "3D 模型文件" if purpose == "model" else "参考图"
        boundary = f"asx-{secrets.token_hex(16)}"
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename) or "image"
        encoded = b"".join((
            f"--{boundary}\r\n".encode("ascii"),
            f'Content-Disposition: form-data; name="purpose"\r\n\r\n{purpose}\r\n'.encode("ascii"),
            f"--{boundary}\r\n".encode("ascii"),
            f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'.encode("ascii"),
            f"Content-Type: {content_type}\r\n\r\n".encode("ascii"),
            data,
            f"\r\n--{boundary}--\r\n".encode("ascii"),
        ))
        try:
            raw, _status, response_headers = self._exchange(
                "POST",
                "/v1/files",
                encoded,
                {"Content-Type": f"multipart/form-data; boundary={boundary}"},
                retry_safe=True,
                # The whole body is sent within one timeout: give a large model time to travel.
                timeout=max(REQUEST_TIMEOUT_SECONDS, len(encoded) / MIN_UPLOAD_BYTES_PER_SECOND),
            )
        except AsxError as exc:
            if exc.code != "network_error":
                raise
            raise AsxError(
                f"暂时无法连接 Asynx，{label}未能上传，任务尚未提交。请检查网络和服务地址后重试。",
                code="network_error",
                exit_code=3,
            ) from exc
        payload = _decode_json(raw, context="Asynx API")
        file_id = payload.get("id")
        expires_at = payload.get("expires_at")
        if (
            not isinstance(file_id, str) or _FILE_ID.fullmatch(file_id) is None
            or type(expires_at) is not int
        ):
            raise AsxError(
                f"{label}上传后服务返回的内容不完整，请稍后重试；若持续出现，请联系服务支持。",
                code="invalid_upload_response",
            )
        request_id = response_headers.get("X-Request-ID")
        return payload, request_id if isinstance(request_id, str) else None

    def submit(
        self, body: dict[str, Any], idempotency_key: str
    ) -> tuple[dict[str, Any], str | None]:
        return self.request_json(
            "POST",
            "/v1/tasks",
            body=body,
            idempotency_key=idempotency_key,
            retry_safe=True,
        )

    def find_submission(
        self, idempotency_key: str
    ) -> tuple[dict[str, Any] | None, str | None]:
        """The task an earlier submission under this key created, or None. Creates nothing."""
        data, request_id = self.request_json(
            "GET",
            f"/v1/tasks?idempotency_key={quote(idempotency_key, safe='')}&limit=2",
            retry_safe=True,
        )
        items = data.get("items")
        if not isinstance(items, list):
            raise AsxError("暂时无法确认原提交，请稍后重试；若持续出现，请联系服务支持。", code="invalid_api_response")
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                task, request_id = self.task(item["id"])
                # A service that ignores the filter would hand back someone else's
                # latest task; never bind a submission to a task it did not create.
                if task.get("idempotency_key") != idempotency_key:
                    raise AsxError(
                        "服务未按请求标识返回任务，无法确认原提交。请升级 Asynx 服务后重试，不要重新生成。",
                        code="idempotency_lookup_unsupported",
                    )
                return task, request_id
        return None, request_id

    def quote(self, body: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        """Price a request with the service's own planner; creates and charges nothing."""
        return self.request_json("POST", "/v1/tasks/quote", body=body, retry_safe=True)

    def task(self, task_id: str, *, wait: int = 0) -> tuple[dict[str, Any], str | None]:
        """Read one task. With ``wait``, the service holds the answer for up to that
        many seconds, answering as soon as the task ends or its status changes.
        """
        path = f"/v1/tasks/{quote(task_id, safe='')}"
        if wait <= 0:
            return self.request_json("GET", path, retry_safe=True)
        # The answer is expected to take the whole wait: allow for it on the socket.
        return self.request_json(
            "GET", f"{path}?wait={wait}", retry_safe=True, timeout=wait + REQUEST_TIMEOUT_SECONDS
        )

    def cancel(self, task_id: str) -> tuple[dict[str, Any], str | None]:
        return self.request_json("POST", f"/v1/tasks/{quote(task_id, safe='')}/cancel")

    def list_tasks(
        self,
        *,
        status: str | None = None,
        model: str | None = None,
        limit: int = 20,
    ) -> tuple[dict[str, Any], str | None]:
        query: list[str] = [f"limit={max(1, min(limit, 100))}"]
        if status:
            query.append(f"status={quote(status, safe='')}")
        if model:
            query.append(f"model={quote(model, safe='')}")
        return self.request_json("GET", "/v1/tasks?" + "&".join(query), retry_safe=True)

    def asset(
        self,
        task_id: str,
        index: int,
        download_url: str | None = None,
        *,
        metrics: dict[str, Any] | None = None,
    ) -> tuple[bytes, str | None]:
        url = (
            self._url(f"/v1/tasks/{quote(task_id, safe='')}/assets/{index}")
            if download_url is None
            else _validate_asset_url(download_url)
        )
        if metrics is not None:
            metrics.update(
                {
                    "source": "download_url" if download_url is not None else "asset_endpoint",
                    "download_url": download_url,
                }
            )
        headers = dict(_CLIENT_HEADERS)
        if _origin(url) == _origin(self.base_url):
            headers["Authorization"] = f"Bearer {self.api_key}"
        opener = _asset_opener(self.base_url)
        for _redirect in range(MAX_REDIRECTS + 1):
            for attempt in range(MAX_HTTP_ATTEMPTS):
                request = Request(url, headers=headers, method="GET")
                request_started = time.perf_counter()
                try:
                    with opener.open(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
                        response_started = time.perf_counter()
                        raw = _read_limited(
                            response, limit=MAX_ASSET_RESPONSE_BYTES, context="Asset"
                        )
                        if metrics is not None:
                            metrics.update(
                                {
                                    "ttfb_seconds": response_started - request_started,
                                    "transfer_seconds": time.perf_counter() - response_started,
                                    "bytes": len(raw),
                                }
                            )
                        return raw, response.headers.get("Content-Type")
                except HTTPError as exc:
                    if exc.code in {301, 302, 303, 307, 308}:
                        location = exc.headers.get("Location")
                        if not location:
                            raise AsxError(
                                "结果文件缺少有效的下载地址，请查询原任务后重新下载。",
                                code="invalid_asset_redirect",
                            ) from exc
                        next_url = urljoin(url, location)
                        next_url = _validate_asset_url(next_url, redirect=True)
                        headers = dict(_CLIENT_HEADERS)
                        if _origin(next_url) == _origin(self.base_url):
                            headers["Authorization"] = f"Bearer {self.api_key}"
                        url = next_url
                        break
                    try:
                        raw = _read_limited(exc, limit=MAX_API_RESPONSE_BYTES, context="Asset error")
                    finally:
                        exc.close()
                    if (
                        exc.code in TRANSIENT_HTTP_STATUSES
                        and attempt + 1 < MAX_HTTP_ATTEMPTS
                    ):
                        time.sleep(_retry_after(exc.headers, attempt))
                        continue
                    raise _api_error(exc.code, raw, exc.headers) from exc
                except (URLError, TimeoutError, OSError) as exc:
                    if attempt + 1 < MAX_HTTP_ATTEMPTS:
                        time.sleep(_retry_after(None, attempt))
                        continue
                    raise AsxError(
                        "结果文件暂时无法下载，请检查网络后继续下载原任务，无需重新生成。",
                        code="asset_download_failed",
                        exit_code=3,
                        task_id=task_id,
                    ) from exc
            else:
                raise AssertionError("unreachable")
            continue
        raise AsxError("结果下载地址反复跳转，已停止下载。请查询原任务后重新下载，或联系服务支持。", code="asset_redirect_limit")

    def asset_to_file(
        self,
        task_id: str,
        index: int,
        destination: Path,
        download_url: str | None = None,
        *,
        metrics: dict[str, Any] | None = None,
        max_bytes: int = 512 * 1024 * 1024,
        model_content_type: str | None = None,
    ) -> str | None:
        """Stream into a caller-owned temporary file; publication is the caller's job.

        ``model_content_type`` is the type the service declared for a 3D result,
        which most 3D formats need to be recognized at all.
        """
        from .media_results import media_file_info

        if max_bytes <= 0:
            raise AsxError("下载大小上限必须为正数。", code="invalid_download_limit")
        url = (
            self._url(f"/v1/tasks/{quote(task_id, safe='')}/assets/{index}")
            if download_url is None
            else _validate_asset_url(download_url)
        )
        if metrics is not None:
            metrics.update(source="download_url" if download_url else "asset_endpoint", download_url=download_url)
        opener = _asset_opener(self.base_url)
        complete = False
        try:
            for _redirect in range(MAX_REDIRECTS + 1):
                headers = dict(_CLIENT_HEADERS)
                if _origin(url) == _origin(self.base_url):
                    headers["Authorization"] = f"Bearer {self.api_key}"
                for attempt in range(MAX_HTTP_ATTEMPTS):
                    request_started = time.perf_counter()
                    try:
                        with opener.open(Request(url, headers=headers, method="GET"), timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
                            response_started = time.perf_counter()
                            declared: int | None = None
                            raw_length = response.headers.get("Content-Length")
                            if raw_length is not None:
                                try:
                                    declared = int(raw_length)
                                except ValueError as exc:
                                    raise AsxError("下载服务返回的文件大小无效，请查询原任务后重新下载。", code="invalid_asset_response") from exc
                                if declared < 0:
                                    raise AsxError("下载服务返回的文件大小无效，请查询原任务后重新下载。", code="invalid_asset_response")
                                if declared > max_bytes:
                                    raise AsxError("结果文件超过本地下载大小上限，请联系服务支持获取文件。", code="response_too_large")
                            total = 0
                            # A retry starts from byte zero, never appends a partial response.
                            with destination.open("wb") as target:
                                while True:
                                    chunk = response.read(min(64 * 1024, max_bytes + 1 - total))
                                    if not chunk:
                                        break
                                    total += len(chunk)
                                    if total > max_bytes:
                                        raise AsxError("结果文件超过本地下载大小上限，请联系服务支持获取文件。", code="response_too_large")
                                    target.write(chunk)
                            if declared is not None and total != declared:
                                raise OSError("下载响应提前结束，文件未完整传输。")
                            media_file_info(destination, model_content_type_hint=model_content_type)
                            if metrics is not None:
                                metrics.update(
                                    ttfb_seconds=response_started - request_started,
                                    transfer_seconds=time.perf_counter() - response_started,
                                    bytes=total,
                                )
                            complete = True
                            content_type = response.headers.get("Content-Type")
                            return content_type if isinstance(content_type, str) else None
                    except HTTPError as exc:
                        if exc.code in {301, 302, 303, 307, 308}:
                            location = exc.headers.get("Location")
                            exc.close()
                            if not location:
                                raise AsxError("结果文件缺少有效的下载地址，请查询原任务后重新下载。", code="invalid_asset_redirect") from exc
                            url = _validate_asset_url(urljoin(url, location), redirect=True)
                            break
                        try:
                            raw = _read_limited(exc, limit=MAX_API_RESPONSE_BYTES, context="Asset error")
                        finally:
                            exc.close()
                        if exc.code in TRANSIENT_HTTP_STATUSES and attempt + 1 < MAX_HTTP_ATTEMPTS:
                            time.sleep(_retry_after(exc.headers, attempt))
                            continue
                        raise _api_error(exc.code, raw, exc.headers) from exc
                    except (URLError, TimeoutError, OSError, IncompleteRead) as exc:
                        if attempt + 1 < MAX_HTTP_ATTEMPTS:
                            time.sleep(_retry_after(None, attempt))
                            continue
                        raise AsxError(
                            "结果文件下载未完成，请检查网络后继续下载原任务，无需重新生成。", code="asset_download_failed", exit_code=3, task_id=task_id,
                        ) from exc
                else:
                    raise AssertionError("unreachable")
            raise AsxError("结果下载地址反复跳转，已停止下载。请查询原任务后重新下载，或联系服务支持。", code="asset_redirect_limit")
        finally:
            if not complete:
                destination.unlink(missing_ok=True)
