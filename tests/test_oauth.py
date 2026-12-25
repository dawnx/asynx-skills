"""Browser callbacks, refresh rotation and credential isolation using real local HTTP."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen

RUNTIME = Path(__file__).resolve().parents[1] / "skills/asynx/runtime"
sys.path.insert(0, str(RUNTIME))
from asxlib import cli, config, oauth, state, tasks
from asxlib.errors import AsxError
from local_http import LocalHTTPServer


class OAuthTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = {k: v for k, v in os.environ.items() if not k.startswith("ASYNX_")}
        env.update(ASYNX_CONFIG_PATH=str(self.root / "config.json"), ASYNX_STATE_PATH=str(self.root / "state.db"))
        isolated = patch.dict(os.environ, env, clear=True)
        isolated.start()
        self.addCleanup(isolated.stop)
        self.requests = []
        self.tokens = {"access_token": "aat_access_secret", "refresh_token": "art_refresh_secret",
                       "credential_scope": "a" * 64, "token_type": "Bearer", "expires_in": 3600}
        self.token_status = 200
        self.token_redirect = None
        self.server_error = None
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                data = json.loads(raw) if "json" in self.headers["Content-Type"] else {
                    k: v[0] for k, v in parse_qs(raw.decode()).items()}
                owner.requests.append((self.path, data, self.headers.get("Authorization")))
                if self.path == "/oauth/register":
                    owner.registration = data
                    self.reply(201, {"client_id": "acl_local_client"})
                elif self.path == "/oauth/token":
                    if data["grant_type"] == "authorization_code":
                        challenge = base64.urlsafe_b64encode(hashlib.sha256(data["code_verifier"].encode()).digest()).decode().rstrip("=")
                        if (challenge != owner.authorize["code_challenge"] or data["resource"] != owner.base + "/v1"
                            or data["redirect_uri"] != owner.registration["redirect_uris"][0]):
                            owner.server_error = "PKCE or resource mismatch"
                    if owner.token_redirect:
                        self.send_response(307)
                        self.send_header("Location", owner.token_redirect)
                        self.end_headers()
                    else:
                        self.reply(owner.token_status, owner.tokens)
                elif self.path == "/v1/tasks":
                    self.reply(401, {"code": "login_required", "data": {"task_created": False}})
                else:
                    self.reply(200, {})

            def do_GET(self):
                owner.requests.append((self.path, None, self.headers.get("Authorization")))
                data = {"items": []}
                if self.path == "/v1/tasks/models":
                    data["credential_scope"] = "a" * 64
                self.reply(200, {"code": "ok", "data": data})

            def reply(self, code, payload):
                data = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = LocalHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def saved(self, **changes):
        saved = {**oauth._tokens(self.tokens), "client_id": "acl_local_client", "base_url": self.base,
                 "resource": self.base + "/v1", "session_id": "original-session", **changes}
        config._write_config({"base_url": self.base, "oauth": saved}, config.config_path())
        return saved

    def browser(self, *, denied=False, before=None):
        def opened(url):
            self.authorize = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
            self.callback_errors = []
            self.callback_checks = []
            self.callback_pages = []
            def finish():
                try:
                    if before:
                        before()
                    correct = {"state": self.authorize["state"], "iss": self.base,
                               **({"error": "access_denied"} if denied else {"code": "one-use-code"})}
                    for override in ({"state": "wrong"}, {"iss": "https://wrong.example"}, {}):
                        try:
                            with urlopen(self.authorize["redirect_uri"] + "?" + urlencode({**correct, **override}), timeout=5) as response:
                                self.callback_checks.append(response.status)
                                self.callback_pages.append((response.headers, response.read().decode()))
                        except HTTPError as error:
                            self.callback_checks.append(error.code)
                            self.callback_pages.append((error.headers, error.read().decode()))
                            error.close()
                except Exception as error:
                    self.callback_errors.append(error)
            self.browser_thread = threading.Thread(target=finish, daemon=True)
            self.browser_thread.start()
            return True
        return opened

    def test_browser_login_validates_callback_pkce_and_stores_secrets_only_in_user_config(self):
        output = io.StringIO()
        # The callback listener must not resolve its own host name: a slow
        # reverse lookup would hold the login back before the browser opens.
        with patch.object(oauth.webbrowser, "open", self.browser()), redirect_stderr(output), \
                patch("socket.getfqdn", side_effect=AssertionError("host name lookup during login")):
            result = oauth.login(base_url=self.base, timeout=5)
        self.browser_thread.join(5)
        self.assertEqual(self.callback_checks, [400, 400, 200])
        self.assert_callback_pages()
        self.assertIn("授权已确认", self.callback_pages[-1][1])
        self.assertFalse(self.callback_errors)
        self.assertIsNone(self.server_error)
        self.assertEqual(result["credential_source"], "browser_login")
        saved = config.read_config()["oauth"]
        self.assertEqual(saved["resource"], self.base + "/v1")
        if os.name != "nt":
            self.assertEqual(config.config_path().stat().st_mode & 0o777, 0o600)
        rendered = json.dumps([result, config.config_status(), config.doctor()]) + output.getvalue()
        for secret in (self.tokens["access_token"], self.tokens["refresh_token"], "one-use-code"):
            self.assertNotIn(secret, rendered)
        self.assertFalse((self.root / "state.db").exists())
        client = config.create_client()
        client.models()
        self.assertEqual(self.requests[-1][2], "Bearer " + self.tokens["access_token"])

    def test_old_official_grant_requires_new_login_without_replaying_tokens(self):
        old = "https://asynx.llmapi.site/api"
        new = "https://asynx.llmapi.io/api"
        with patch.object(self, "base", old):
            saved = self.saved()
        with patch.object(oauth, "oauth_request", return_value={}) as request:
            # Login can be the first command after upgrading. A failed login must leave the file alone.
            before = config.config_path().read_bytes()
            with self.assertRaises(AsxError):
                oauth.login(open_browser=False)
            self.assertEqual(request.call_args.args[:2], (new, "/oauth/register"))
            self.assertEqual(config.config_path().read_bytes(), before)
            request.reset_mock()
            status = config.config_status()
            self.assertEqual(status["base_url"], new)
            self.assertFalse(status["configured"])
            self.assertEqual(config.read_config()["oauth"], saved)
            with self.assertRaises(AsxError) as failure:
                config.create_client()
            self.assertEqual(failure.exception.code, "login_required")
            request.assert_not_called()

    def test_denial_keeps_previous_login_and_does_not_exchange_code(self):
        self.saved()
        before = config.config_path().read_bytes()
        with patch.object(oauth.webbrowser, "open", self.browser(denied=True)), redirect_stderr(io.StringIO()), self.assertRaises(AsxError) as failure:
            oauth.login(timeout=5)
        self.browser_thread.join(5)
        self.assertEqual(failure.exception.code, "login_denied")
        self.assert_callback_pages()
        self.assertIn("已取消连接", self.callback_pages[-1][1])
        self.assertEqual(config.config_path().read_bytes(), before)
        self.assertFalse(any(path == "/oauth/token" for path, _, _ in self.requests))

    def assert_callback_pages(self):
        for headers, document in self.callback_pages:
            self.assertEqual(headers.get_content_type(), "text/html")
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(headers["Referrer-Policy"], "no-referrer")
            self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
            nonce = document.split('nonce="', 1)[1].split('"', 1)[0]
            self.assertIn(f"script-src 'nonce-{nonce}'", headers["Content-Security-Policy"])
            self.assertIn("history.replaceState", document)
            for secret in ("one-use-code", self.authorize["state"], self.tokens["access_token"], self.tokens["refresh_token"]):
                self.assertNotIn(secret, document)
            self.assertNotIn("连接成功", document)

    def test_callback_acknowledgement_does_not_claim_success_when_token_exchange_fails(self):
        self.token_status = 503
        with patch.object(oauth.webbrowser, "open", self.browser()), redirect_stderr(io.StringIO()), self.assertRaises(AsxError):
            oauth.login(base_url=self.base, timeout=5)
        self.browser_thread.join(5)
        self.assertFalse(self.callback_errors)
        self.assert_callback_pages()
        self.assertIn("授权已确认", self.callback_pages[-1][1])
        self.assertNotIn("oauth", config.read_config())

    def test_logout_while_browser_is_open_prevents_late_login_from_replacing_account(self):
        self.saved()
        with patch.object(oauth.webbrowser, "open", self.browser(before=oauth.logout)), redirect_stderr(io.StringIO()), self.assertRaises(AsxError) as failure:
            oauth.login(timeout=5)
        self.browser_thread.join(5)
        self.assertEqual(failure.exception.code, "account_changed")
        self.assertNotIn("oauth", config.read_config())
        self.assertEqual(sum(path == "/oauth/revoke" for path, _, _ in self.requests), 2)

    def test_concurrent_processes_resume_after_long_absence_with_one_refresh(self):
        self.saved(expires_at=time.time() - 45 * 86400)
        self.tokens.update(access_token="aat_rotated", refresh_token="art_rotated")
        program = "from asxlib.config import create_client; c=create_client(); print(c.cache_scope)"
        def run():
            return subprocess.run([sys.executable, "-c", program], env={**os.environ, "PYTHONPATH": str(RUNTIME)},
                                  capture_output=True, text=True, timeout=15, check=True).stdout.strip()
        with ThreadPoolExecutor(max_workers=3) as pool:
            self.assertEqual(list(pool.map(lambda _: run(), range(3))), ["a" * 64] * 3)
        refreshes = [data for path, data, _ in self.requests if path == "/oauth/token"]
        self.assertEqual(len(refreshes), 1)
        self.assertEqual(refreshes[0]["refresh_token"], "art_refresh_secret")
        self.assertEqual(config.read_config()["oauth"]["refresh_token"], "art_rotated")
        config.create_client().models()
        self.assertEqual(self.requests[-1][2], "Bearer aat_rotated")
        self.assertEqual([path for path, _, _ in self.requests], ["/oauth/token", "/v1/tasks/models"])

    def test_expired_or_revoked_grant_requires_login_before_submission(self):
        saved = self.saved(expires_at=time.time() - 45 * 86400)
        self.token_status = 400
        self.tokens = {"error": "invalid_grant", "detail": saved["refresh_token"]}
        args = cli.parser().parse_args(["generate", "--prompt", "one image", "--detach"])
        with self.assertRaises(AsxError) as failure:
            cli.execute(args)
        self.assertEqual(failure.exception.code, "login_required")
        self.assertEqual(failure.exception.details["next_action_args"], ["login"])
        self.assertFalse((self.root / "state.db").exists())
        self.assertEqual([path for path, _, _ in self.requests], ["/oauth/token"])
        rendered = str(failure.exception) + json.dumps(failure.exception.details)
        for secret in (saved["access_token"], saved["refresh_token"]):
            self.assertNotIn(secret, rendered)

    def test_uncertain_refresh_is_not_replayed_after_process_restart(self):
        saved = self.saved(expires_at=0)
        self.token_status = 503
        with self.assertRaises(AsxError):
            oauth.OAuthCredential(self.base, saved).token()
        with self.assertRaises(AsxError) as failure:
            config.create_client()
        self.assertEqual(failure.exception.code, "login_required")
        self.assertTrue(config.read_config()["oauth"]["refresh_pending"])
        self.assertEqual(sum(path == "/oauth/token" for path, _, _ in self.requests), 1)
        self.assertFalse(config.config_status()["configured"])

    def test_missing_login_stops_before_creating_a_submission_journal(self):
        self.saved(refresh_pending=True)
        args = cli.parser().parse_args(["generate", "--prompt", "one image", "--detach"])
        with self.assertRaises(AsxError) as failure:
            cli.execute(args)
        self.assertEqual(failure.exception.details["next_action_args"], ["login"])
        self.assertFalse((self.root / "state.db").exists())
        self.assertEqual(self.requests, [])

    def test_revoked_login_never_replays_a_paid_request_and_preserves_refusal(self):
        self.saved()
        client = config.create_client()
        with self.assertRaises(AsxError) as failure:
            client.submit({"task_type": "image.generate", "input": {"prompt": "one image"}}, "intent-once")
        self.assertEqual(failure.exception.code, "login_required")
        self.assertEqual(failure.exception.details["next_action_args"], ["login"])
        self.assertIs(failure.exception.task_created, False)
        self.assertEqual([path for path, _, _ in self.requests], ["/v1/tasks"])

    def test_oauth_redirect_cannot_forward_refresh_token(self):
        saved = self.saved(expires_at=0)
        self.token_redirect = self.base + "/capture-secret"
        with self.assertRaises(AsxError):
            oauth.OAuthCredential(self.base, saved).token()
        self.assertEqual([path for path, _, _ in self.requests], ["/oauth/token"])

    def test_logout_revokes_and_invalidates_existing_client_without_removing_task_files(self):
        saved = self.saved()
        client = config.create_client()
        marker = self.root / "state.db"
        marker.write_bytes(b"keep my existing tasks")
        result = oauth.logout()
        self.assertTrue(result["revoked"])
        self.assertEqual(marker.read_bytes(), b"keep my existing tasks")
        self.assertEqual(self.requests[-1][1]["token"], saved["refresh_token"])
        with self.assertRaises(AsxError) as failure:
            client.models()
        self.assertEqual(failure.exception.code, "login_required")
        self.assertFalse(any(path.startswith("/v1") for path, _, _ in self.requests))

    def test_account_switch_and_base_override_never_reuse_old_client_credentials(self):
        self.saved()
        client = config.create_client()
        self.saved(session_id="different-login", credential_scope="b" * 64)
        with self.assertRaises(AsxError):
            client.models()
        with patch.dict(os.environ, {"ASYNX_BASE_URL": "https://other.example"}), self.assertRaises(AsxError):
            config.create_client()
        self.assertEqual(self.requests, [])

    def test_corrupt_saved_credentials_request_login_without_secret_errors(self):
        for changes in ({"expires_at": "bad"}, {"access_token": None}, {"credential_scope": "wrong"}, {"resource": self.base + "/mcp"}):
            with self.subTest(changes=changes):
                self.saved(**changes)
                with self.assertRaises(AsxError) as failure:
                    config.create_client()
                self.assertEqual(failure.exception.code, "login_required")
                self.assertFalse(config.config_status()["configured"])

    def test_environment_key_requires_explicit_mode_switch_before_browser_login(self):
        with patch.dict(os.environ, {"ASYNX_API_KEY": "manual-secret"}), self.assertRaises(AsxError) as failure:
            oauth.login(base_url=self.base)
        self.assertEqual(failure.exception.code, "credential_override")
        self.assertNotIn("manual-secret", str(failure.exception))
        self.assertEqual(self.requests, [])

    def test_same_key_can_recover_across_manual_login_and_oauth_rotation(self):
        from asxlib.client import AsynxClient
        direct = AsynxClient(self.base, "sk-fixture")
        row, _ = tasks._persist_task_intent(
            direct, {"task_type": "image.generate", "input": {"prompt": "fixture"}},
            operation="generate", model="fixture", idempotency_key="same-key-order", output_dir=str(self.root),
        )
        self.assertEqual(row["credential_scope"], "a" * 64)
        self.saved(expires_at=0)
        self.tokens.update(access_token="aat_rotated", refresh_token="art_rotated")
        browser = config.create_client()
        self.assertNotEqual(direct.cache_scope, browser.cache_scope)
        self.assertEqual(direct.submission_scope, browser.submission_scope)
        with patch.object(tasks, "SUBMISSION_SETTLE_SECONDS", 0):
            self.assertIsNone(tasks.confirm_submission(browser, row))
        self.assertTrue(any(path.startswith("/v1/tasks?") and header == "Bearer aat_rotated"
                            for path, _, header in self.requests))
        with state.connect_db() as connection:
            self.assertEqual(state.get_task(connection, local_task_id=row["local_id"])["error"]["code"],
                             "submission_not_created")
        rendered = json.dumps(row)
        for secret in ("sk-fixture", "aat_rotated", "art_rotated"):
            self.assertNotIn(secret, rendered)


if __name__ == "__main__":
    unittest.main()
