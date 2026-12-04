"""Self-contained browser acknowledgements for the temporary login callback."""
from __future__ import annotations

import secrets
from typing import Literal


def callback_page(status: Literal["confirmed", "denied", "invalid"]) -> tuple[bytes, str]:
    """Render fixed copy only; callback codes, tokens and URLs never enter HTML."""
    title, message, icon = {
        "confirmed": (
            "授权已确认",
            "请回到 AI 助手查看连接结果，继续原来的任务。",
            '<path d="m6 12 4 4 8-8"/>',
        ),
        "denied": (
            "已取消连接",
            "未授予新的权限。如需连接，请回到 AI 助手重新发起。",
            '<path d="M6 12h12"/>',
        ),
        "invalid": (
            "无法确认这次连接",
            "请回到 AI 助手重新发起登录，再打开新的授权链接。",
            '<path d="M12 5v8m0 5v.01"/>',
        ),
    }[status]
    nonce = secrets.token_urlsafe(24)
    document = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="light dark">
  <title>__TITLE__ · Asynx</title>
  <style nonce="__NONCE__">
    * { box-sizing: border-box; }
    body { margin: 0; min-height: 100vh; min-height: 100svh; display: grid;
      place-items: center; padding: 24px; background: #faf9f6; color: #20201e;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }
    main { width: 100%; max-width: 440px; padding: 40px 32px; text-align: center;
      background: #fff; border: 1px solid #e7e4de; border-radius: 16px; }
    .brand { margin: 0 0 28px; color: #76746f; font-size: 12px;
      font-weight: 600; letter-spacing: .12em; }
    .icon { width: 48px; height: 48px; display: grid; place-items: center;
      margin: 0 auto 20px; border-radius: 50%; background: #242421; color: #fff; }
    svg { width: 24px; height: 24px; }
    h1 { margin: 0; font-size: 24px; font-weight: 600; line-height: 1.4; }
    .message { margin: 14px 0 0; color: #66645f; font-size: 15px; line-height: 1.8; }
    .hint { margin: 28px 0 0; color: #76746f; font-size: 13px; line-height: 1.6; }
    @media (max-width: 480px) { main { padding: 32px 24px; } h1 { font-size: 22px; } }
    @media (prefers-color-scheme: dark) {
      body { background: #171716; color: #f4f3ef; }
      main { background: #20201e; border-color: #363632; }
      .icon { background: #eeede7; color: #20201e; }
      .message { color: #c4c2bb; } .brand, .hint { color: #aaa79f; }
    }
  </style>
  <script nonce="__NONCE__">
    try { window.history.replaceState(null, "", window.location.pathname); } catch (_) {}
  </script>
</head>
<body>
  <main aria-labelledby="title">
    <p class="brand">ASYNX</p>
    <div class="icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none"
      stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">__ICON__</svg></div>
    <h1 id="title">__TITLE__</h1>
    <p class="message">__MESSAGE__</p>
    <p class="hint">此页面可以关闭</p>
  </main>
</body>
</html>
"""
    for placeholder, value in (("__TITLE__", title), ("__MESSAGE__", message),
                               ("__ICON__", icon), ("__NONCE__", nonce)):
        document = document.replace(placeholder, value)
    return document.encode("utf-8"), nonce
