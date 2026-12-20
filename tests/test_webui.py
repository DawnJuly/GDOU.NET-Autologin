# -*- coding: utf-8 -*-
"""tests/test_webui.py - gdou_webui.py 的 HTTP / 进程级自动化测试。

运行方式（项目根目录 D:/AI/DSH-File/GDOU.NET-Autologin）：
    python -m unittest tests.test_webui -v
    python tests/test_webui.py -v
    python -m pytest tests/test_webui.py -q

覆盖范围：
  * 真实 HTTP（http.client 连 127.0.0.1 临时端口）：静态页每次重读、安全响应头、Host 校验、
    token 鉴权（hmac 恒定时间比较后的 403）、方法限制 405、Content-Type 415 / JSON 400 /
    413、404、overview 结构、activate 的 400/200/409、check、open-portal、uninstall-autostart、
    shutdown 优雅退出线程。
  * 外部动作（spawn_daemon / send_command / run_autostart / run_open_portal / startup_vbs_path）
    在测试里一律 monkeypatch 成假实现；gdou_login 的 CONFIG_PATH / LOCK_PATH / LOG_DIR /
    LOG_PATH 指向 tempfile 临时目录，GDOU_* 环境变量在测试期间清空，绝不读写真实配置。
  * 一个不 mock 的真实子进程集成测试：把 gdou_webui.py + gdou_login.py 复制到临时目录，
    用 --port 0 --no-browser 启动，解析打印出的 URL/token，真实访问并 POST /api/shutdown。
  * 真实子进程调用 run_open_portal（成功 / 非零退出 / 超时 / 脚本缺失）。
"""

import contextlib
import http.client
import io
import json
import os
import platform
import queue
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import gdou_login  # noqa: E402
import gdou_webui as webui  # noqa: E402

CSP_EXPECTED = (
    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
    "img-src data:; connect-src 'self'; base-uri 'none'; form-action 'none'; "
    "frame-ancestors 'none'"
)

STEP_LABELS = [
    ("save", "保存配置"),
    ("autostart", "开机自启"),
    ("daemon", "守护进程"),
    ("check", "立即检测"),
]

# 基类 setUp 会把 run_open_portal 换成“被调用即报错”的假钩子；这里保留真实实现给
# TestOpenPortalHelper（它专门用临时小脚本真实调用 run_open_portal）。
REAL_RUN_OPEN_PORTAL = webui.run_open_portal


def http_call(port, method, path, *, token=None, host=None, body=None,
              content_type=None, headers=None, timeout=15):
    """发一个 HTTP/1.1 请求到 127.0.0.1:port，返回 (status, 小写头字典, 原始字节)。"""
    hdrs = {}
    if token is not None:
        hdrs["X-GDOU-Token"] = token
    if host is not None:
        hdrs["Host"] = host
    if content_type is not None:
        hdrs["Content-Type"] = content_type
    if headers:
        hdrs.update(headers)
    data = body
    if isinstance(data, str):
        data = data.encode("utf-8")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, body=data, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, raw
    finally:
        conn.close()


def json_of(raw):
    return json.loads(raw.decode("utf-8"))


class WebUITestBase(unittest.TestCase):
    """每个用例独立的 tempfile 配置/锁/日志 + 假外部钩子 + 真实 HTTP 服务。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gdou-webui-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.config_path = os.path.join(self.tmp, "config.json")
        self.lock_path = os.path.join(self.tmp, "gdou_login.lock")
        self.log_dir = os.path.join(self.tmp, "logs")
        self.log_path = os.path.join(self.log_dir, "gdou_login.log")
        self.html_path = os.path.join(self.tmp, "webui.html")
        self.vbs_path = os.path.join(self.tmp, "Startup", "GDOU-AutoLogin.vbs")
        self.token = "test-token-" + secrets.token_hex(12)
        self.server = None
        self.thread = None
        self.port = None
        self._write_html("<html><body>console-v1-原始页面</body></html>")

        # 清空 GDOU_* 环境变量，避免真实环境变量泄露进配置读取。
        self._saved_env = dict(os.environ)
        for key in list(os.environ):
            if key.upper().startswith("GDOU_"):
                os.environ.pop(key, None)
        self.addCleanup(self._restore_env)

        # 隔离 gdou_login 的路径常量（save_config / inspect_config / daemon_status / 日志都读它们）。
        for name, value in (
            ("CONFIG_PATH", self.config_path),
            ("LOCK_PATH", self.lock_path),
            ("LOG_DIR", self.log_dir),
            ("LOG_PATH", self.log_path),
        ):
            self._patch(gdou_login, name, value)

        # 默认的外部动作钩子：一旦被调用就报错，确保任何用例都不会真的装自启 / 启守护 / 连网。
        self._patch(webui, "startup_vbs_path", lambda: self.vbs_path)
        self._patch(gdou_login, "daemon_status", lambda: {"running": False, "stale": False})

        def unexpected_spawn(*args, **kwargs):
            raise AssertionError("测试不应真的启动守护进程（spawn_daemon 未 mock）")

        def unexpected_send(*args, **kwargs):
            raise AssertionError("测试不应真的给守护进程发指令（send_command 未 mock）")

        def unexpected_autostart(*args, **kwargs):
            raise AssertionError("测试不应真的运行 install.ps1（run_autostart 未 mock）")

        def unexpected_portal(*args, **kwargs):
            raise AssertionError("测试不应真的打开认证页（run_open_portal 未 mock）")

        self._patch(webui, "spawn_daemon", unexpected_spawn)
        self._patch(webui, "send_command", unexpected_send)
        self._patch(webui, "run_autostart", unexpected_autostart)
        self._patch(webui, "run_open_portal", unexpected_portal)

    def _restore_env(self):
        os.environ.clear()
        os.environ.update(self._saved_env)

    def _patch(self, target, name, value):
        p = mock.patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)
        return p

    def _write_html(self, text):
        with open(self.html_path, "w", encoding="utf-8", newline="") as f:
            f.write(text)

    def start_server(self):
        self.server = webui.create_server(port=0, token=self.token, html_path=self.html_path)
        self.port = self.server.server_address[1]
        self.assertNotEqual(self.port, 0)
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="gdou-webui-test-server",
            daemon=True,
        )
        self.thread.start()
        self.addCleanup(self._stop_server)
        return self.server

    def _stop_server(self):
        srv, th = self.server, self.thread
        if srv is None:
            return
        if th is not None and th.is_alive():
            try:
                srv.shutdown()
            except Exception:
                pass
            th.join(timeout=8)
        try:
            srv.server_close()
        except Exception:
            pass
        self.server = None
        self.thread = None

    def request(self, method, path, *, token="default", **kwargs):
        if token == "default":
            token = self.token
        return http_call(self.port, method, path, token=token, **kwargs)

    def post_json(self, path, payload=None, *, token="default", **kwargs):
        if payload is None:
            return self.request("POST", path, token=token, **kwargs)
        return self.request(
            "POST", path, token=token, body=json.dumps(payload, ensure_ascii=False),
            content_type="application/json", **kwargs,
        )

    # -- 断言辅助 ----------------------------------------------------------

    def assert_security_headers(self, headers):
        self.assertEqual(headers.get("cache-control"), "no-store")
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(headers.get("referrer-policy"), "no-referrer")
        self.assertEqual(headers.get("x-frame-options"), "DENY")
        self.assertEqual(headers.get("content-security-policy"), CSP_EXPECTED)

    def assert_error_json(self, status, headers, raw, expected_status, contains=None):
        self.assertEqual(status, expected_status, "响应体: %r" % (raw[:400],))
        self.assert_security_headers(headers)
        data = json_of(raw)
        self.assertIsInstance(data, dict)
        self.assertIs(data.get("ok"), False)
        self.assertIsInstance(data.get("error"), str)
        self.assertTrue(data.get("error"))
        if contains is not None:
            self.assertIn(contains, data["error"])
        return data

    def save_valid_config(self, username="20230001", password="pw-123456"):
        gdou_login.save_config({"username": username, "password": password})
        return gdou_login.inspect_config()


class TestServerFactory(WebUITestBase):
    def test_binds_loopback_and_generates_strong_distinct_tokens(self):
        s1 = webui.create_server(port=0, html_path=self.html_path)
        self.addCleanup(s1.server_close)
        s2 = webui.create_server(port=0, html_path=self.html_path)
        self.addCleanup(s2.server_close)
        self.assertEqual(s1.server_address[0], "127.0.0.1")
        self.assertEqual(s2.server_address[0], "127.0.0.1")
        self.assertNotEqual(s1.server_address[1], 0)
        self.assertGreaterEqual(len(s1.token), 40)
        self.assertGreaterEqual(len(s2.token), 40)
        self.assertNotEqual(s1.token, s2.token)
        self.assertEqual(webui.build_console_url(s1), "http://127.0.0.1:%d/?t=%s" % (s1.server_address[1], s1.token))

    def test_csp_matches_contract_exactly(self):
        self.assertEqual(webui.CSP, CSP_EXPECTED)

    def test_host_allowed_helper(self):
        for good in ("127.0.0.1", "127.0.0.1:8765", "localhost", "localhost:1", "LOCALHOST:65535", " 127.0.0.1:80 "):
            self.assertTrue(webui.host_allowed(good), good)
        for bad in ("", "evil.com", "evil.com:80", "127.0.0.1.evil.com", "localhost.evil.com",
                    "127.0.0.1@evil.com", "127.0.0.1:abc", "127.0.0.1:0", "127.0.0.1:65536",
                    "127.0.0.1:80:90", "[::1]:8765", "127.0.0.1:8765.evil.com"):
            self.assertFalse(webui.host_allowed(bad), bad)


class TestMainArguments(WebUITestBase):
    def test_invalid_port_returns_2_without_starting_server(self):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            rc = webui.main(["--port", "70000", "--no-browser"])
        self.assertEqual(rc, 2)
        self.assertIn("端口不合法", buf.getvalue())

        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            rc = webui.main(["--port", "-1", "--no-browser"])
        self.assertEqual(rc, 2)

    def test_port_in_use_returns_1_and_does_not_open_browser(self):
        opener = mock.Mock()
        self._patch(webui.webbrowser, "open", opener)
        buf = io.StringIO()
        with mock.patch.object(webui, "create_server", side_effect=OSError("address in use")):
            with contextlib.redirect_stderr(buf):
                rc = webui.main(["--port", "8765", "--no-browser"])
        self.assertEqual(rc, 1)
        err = buf.getvalue()
        self.assertIn("启动本地控制台失败", err)
        self.assertIn("8765", err)
        opener.assert_not_called()


class TestIndexAndRouting(WebUITestBase):
    def test_index_served_and_reread_every_request(self):
        self.start_server()
        status, headers, raw = self.request("GET", "/", token=None)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-type"), "text/html; charset=utf-8")
        self.assert_security_headers(headers)
        self.assertEqual(raw.decode("utf-8"), "<html><body>console-v1-原始页面</body></html>")
        self.assertNotIn(self.token.encode("utf-8"), raw)

        # /index.html 也提供同一文件；查询串被忽略，不需要 token。
        status2, headers2, raw2 = self.request("GET", "/index.html?t=whatever&x=1", token=None)
        self.assertEqual(status2, 200)
        self.assertEqual(raw2, raw)
        self.assert_security_headers(headers2)

        # 页面文件被改后，下一次请求立即看到新内容（每次请求重新读盘，不缓存）。
        self._write_html("<html><body>console-v2-新版</body></html>")
        status3, headers3, raw3 = self.request("GET", "/", token=None)
        self.assertEqual(status3, 200)
        self.assertEqual(raw3.decode("utf-8"), "<html><body>console-v2-新版</body></html>")
        self.assert_security_headers(headers3)

    def test_index_missing_returns_500_html_without_leaking_token(self):
        self.start_server()
        os.remove(self.html_path)
        status, headers, raw = self.request("GET", "/", token=None)
        self.assertEqual(status, 500)
        self.assertEqual(headers.get("content-type"), "text/html; charset=utf-8")
        self.assert_security_headers(headers)
        text = raw.decode("utf-8")
        self.assertIn("webui.html", text)
        self.assertNotIn(self.token, text)

    def test_healthz_and_unknown_paths(self):
        self.start_server()
        status, headers, raw = self.request("GET", "/healthz", token=None)
        self.assertEqual(status, 200)
        self.assertEqual(json_of(raw), {"ok": True})
        self.assert_security_headers(headers)

        for path in ("/nope", "/favicon.ico", "/index.htm", "/api", "/api/", "/api/unknown"):
            status, headers, raw = self.request("GET", path)
            self.assertEqual(status, 404, path)
            self.assert_security_headers(headers)
            data = json_of(raw)
            self.assertIs(data.get("ok"), False)
            self.assertIsInstance(data.get("error"), str)

        # POST 到非 /api 路径（静态资源）也是 404。
        status, headers, raw = self.request(
            "POST", "/", body=json.dumps({"a": 1}), content_type="application/json")
        self.assertEqual(status, 404)
        self.assertEqual(json_of(raw).get("ok"), False)
        self.assert_security_headers(headers)


class TestAuthAndHost(WebUITestBase):
    def test_api_requires_token_and_never_echoes_it(self):
        self.start_server()
        for path in ("/api/overview", "/api/check", "/api/nope"):
            for token in (None, "", "wrong-token", self.token + "x", self.token[:-1]):
                status, headers, raw = self.request("GET", path, token=token)
                self.assertEqual(status, 403, (path, token))
                data = self.assert_error_json(status, headers, raw, 403)
                self.assertNotIn(self.token, data["error"])

        # 仅放在查询串里的 token 不算数（必须走 X-GDOU-Token 头）。
        status, headers, raw = self.request("GET", "/api/overview?t=" + self.token, token=None)
        self.assertEqual(status, 403)
        self.assert_error_json(status, headers, raw, 403, "X-GDOU-Token")

        # POST /api/check 没有 token 时也是 403，不会真的去查守护进程。
        status, headers, raw = self.post_json("/api/check", token=None)
        self.assertEqual(status, 403)
        self.assert_error_json(status, headers, raw, 403)

        # 未授权的 /api/shutdown 不得关掉服务。
        status, headers, raw = self.post_json("/api/shutdown", token=None)
        self.assertEqual(status, 403)
        self.assertTrue(self.thread.is_alive())
        status, _, _ = self.request("GET", "/healthz", token=None)
        self.assertEqual(status, 200)

    def test_host_header_whitelist(self):
        self.start_server()
        port = self.port
        good_hosts = ["127.0.0.1:%d" % port, "127.0.0.1", "localhost", "localhost:%d" % port,
                      "LOCALHOST:%d" % port]
        for host in good_hosts:
            status, headers, raw = self.request("GET", "/api/overview", host=host)
            self.assertEqual(status, 200, host)
            self.assert_security_headers(headers)
            self.assertIs(json_of(raw).get("ok"), True)

        bad_hosts = ["evil.example", "evil.example:%d" % port, "127.0.0.1.evil.com",
                     "localhost.evil.com", "127.0.0.1@evil.com", "127.0.0.1:abc",
                     "127.0.0.1:99999", "127.0.0.1:0", "[::1]:%d" % port, "evil.example:80:80", ""]
        for host in bad_hosts:
            status, headers, raw = self.request("GET", "/api/overview", host=host)
            self.assertEqual(status, 403, host)
            self.assert_error_json(status, headers, raw, 403, "Host")

        # Host 校验先于路由 / token：坏 Host 访问静态页、未知路径、甚至错误 token 都是 403 Host 文案。
        status, headers, raw = self.request("GET", "/", token=None, host="evil.example")
        self.assertEqual(status, 403)
        self.assert_error_json(status, headers, raw, 403, "Host")
        status, headers, raw = self.request("GET", "/api/overview", host="evil.example", token="bad")
        self.assertEqual(status, 403)
        self.assertIn("Host", json_of(raw)["error"])


class TestMethodsAndBodyValidation(WebUITestBase):
    def test_non_get_post_methods_return_405(self):
        self.start_server()
        cases = [
            ("PUT", "/api/overview"), ("DELETE", "/api/overview"), ("PATCH", "/api/overview"),
            ("OPTIONS", "/api/overview"), ("TRACE", "/api/overview"),
            ("PUT", "/"), ("DELETE", "/"), ("PATCH", "/api/check"),
            ("PUT", "/api/activate"), ("DELETE", "/api/shutdown"),
        ]
        for method, path in cases:
            status, headers, raw = self.request(method, path, body=b"{}", content_type="application/json")
            self.assertEqual(status, 405, (method, path))
            self.assertEqual(headers.get("allow"), "GET, POST", (method, path))
            self.assert_security_headers(headers)
            data = json_of(raw)
            self.assertIs(data.get("ok"), False)
            self.assertIsInstance(data.get("error"), str)

        # HEAD 也是 405，并且不发送响应体。
        status, headers, raw = http_call(self.port, "HEAD", "/", token=self.token)
        self.assertEqual(status, 405)
        self.assertEqual(raw, b"")
        self.assert_security_headers(headers)

        # 已知 /api 路径用错方法：405 + 精确的 Allow。
        for path, allow in (("/api/overview", "GET"), ("/api/activate", "POST"), ("/api/check", "POST"),
                            ("/api/open-portal", "POST"), ("/api/shutdown", "POST"),
                            ("/api/uninstall-autostart", "POST")):
            method = "POST" if allow == "GET" else "GET"
            status, headers, raw = self.request(method, path)
            self.assertEqual(status, 405, (method, path))
            self.assertEqual(headers.get("allow"), allow, (method, path))
            self.assert_security_headers(headers)
            self.assertIs(json_of(raw).get("ok"), False)

        # 方法限制先于 body 解析：PUT 带非 JSON body 也是 405，不是 415。
        status, _, _ = self.request("PUT", "/api/overview", body="x", content_type="text/plain")
        self.assertEqual(status, 405)

    def test_post_body_requires_json_content_type(self):
        self.start_server()
        # 有 body 但 Content-Type 不是 application/json -> 415
        for ctype in ("text/plain", "application/x-www-form-urlencoded", "application/jsonx", None):
            kwargs = {"body": "{}"}
            if ctype is not None:
                kwargs["content_type"] = ctype
            status, headers, raw = self.request("POST", "/api/check", **kwargs)
            self.assertEqual(status, 415, ctype)
            self.assert_error_json(status, headers, raw, 415, "application/json")

        # 带 charset 参数的 application/json 允许通过内容类型校验（随后因守护未运行返回 400）。
        status, headers, raw = self.post_json("/api/check", {})
        self.assertEqual(status, 400)
        self.assert_error_json(status, headers, raw, 400, "守护进程未运行")

        # 空 body：不要求 Content-Type；不带 Content-Type 或带 text/plain 都按空对象处理。
        status, _, raw = self.request("POST", "/api/check")
        self.assertEqual(status, 400)
        self.assertIn("守护进程未运行", json_of(raw)["error"])
        status, _, raw = self.request("POST", "/api/check", body=b"", content_type="text/plain")
        self.assertEqual(status, 400)
        self.assertIn("守护进程未运行", json_of(raw)["error"])
        status, _, raw = self.request("POST", "/api/check", body="{}", content_type="application/json; charset=utf-8")
        self.assertEqual(status, 400)

    def test_malformed_or_non_object_json_returns_400(self):
        self.start_server()
        cases = [
            ("{bad", "请求体不是合法的 JSON"),
            ("", None),
            ("[1, 2, 3]", "JSON 对象"),
            ("123", "JSON 对象"),
            ("\"text\"", "JSON 对象"),
            ("null", "JSON 对象"),
            ("true", "JSON 对象"),
        ]
        for body, expected in cases:
            if body == "":
                continue
            status, headers, raw = self.request("POST", "/api/check", body=body, content_type="application/json")
            self.assertEqual(status, 400, body)
            self.assert_error_json(status, headers, raw, 400, expected)

        # 非法 JSON 的 activate 不会占用 activate 锁，也不会触发任何外部动作。
        status, headers, raw = self.request("POST", "/api/activate", body="{bad", content_type="application/json")
        self.assertEqual(status, 400)
        self.assert_error_json(status, headers, raw, 400, "JSON")
        self.assertFalse(self.server.activate_lock.locked())

    def test_content_length_limits_and_invalid_values(self):
        self.start_server()
        # 声明超过上限的 Content-Length -> 413，不读取 body。
        big = str(webui.MAX_BODY_BYTES + 1)
        status, headers, raw = self.request(
            "POST", "/api/check", body=b"{}", content_type="application/json",
            headers={"Content-Length": big},
        )
        self.assertEqual(status, 413)
        self.assert_error_json(status, headers, raw, 413)

        # Content-Length 不是整数 / 为负 -> 400。
        for bad in ("abc", "-5"):
            status, headers, raw = self.request(
                "POST", "/api/check", body=b"{}", content_type="application/json",
                headers={"Content-Length": bad},
            )
            self.assertEqual(status, 400, bad)
            self.assert_error_json(status, headers, raw, 400, "Content-Length")


class TestOverview(WebUITestBase):
    def test_overview_contract_with_config_logs_and_autostart(self):
        # 先写 120 行日志和一份有效配置（全部在 tempfile 里）。
        os.makedirs(self.log_dir, exist_ok=True)
        with open(self.log_path, "w", encoding="utf-8") as f:
            f.write("\n".join("log line %03d" % i for i in range(1, 121)) + "\n")
        self.save_valid_config("20230001", "S3cret-Pass!")

        self.start_server()
        before = time.time()
        status, headers, raw = self.request("GET", "/api/overview")
        after = time.time()
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-type"), "application/json; charset=utf-8")
        self.assert_security_headers(headers)
        data = json_of(raw)
        self.assertEqual(set(data.keys()),
                         {"ok", "now", "python", "base_dir", "config", "daemon", "autostart", "logs"})
        self.assertIs(data["ok"], True)
        self.assertGreaterEqual(data["now"], before)
        self.assertLessEqual(data["now"], after)
        self.assertEqual(data["python"], {"version": platform.python_version(), "executable": sys.executable})
        self.assertEqual(os.path.normcase(data["base_dir"]), os.path.normcase(gdou_login.BASE_DIR))

        # config 就是 inspect_config() 的结果；不得出现明文密码。
        self.assertEqual(data["config"], gdou_login.inspect_config())
        self.assertIs(data["config"]["valid"], True)
        self.assertEqual(data["config"]["effective"]["username"], "20230001")
        self.assertIs(data["config"]["effective"]["password_set"], True)
        self.assertNotIn("password", data["config"]["effective"])
        self.assertNotIn(b"S3cret-Pass!", raw)

        # 守护未运行时的 daemon 透传。
        self.assertEqual(data["daemon"], {"running": False, "stale": False})

        # autostart：VBS 不存在 -> installed False。
        self.assertEqual(set(data["autostart"].keys()), {"installed", "startup_vbs", "detail"})
        self.assertIs(data["autostart"]["installed"], False)
        self.assertEqual(data["autostart"]["startup_vbs"], self.vbs_path)
        self.assertIsInstance(data["autostart"]["detail"], str)
        self.assertIn("GDOU-AutoLogin.vbs", data["autostart"]["detail"])

        # logs：最后 80 行，50..120。
        self.assertEqual(data["logs"]["path"], self.log_path)
        self.assertEqual(len(data["logs"]["lines"]), 80)
        self.assertEqual(data["logs"]["lines"][0], "log line 041")
        self.assertEqual(data["logs"]["lines"][-1], "log line 120")

        # 创建启动文件夹 VBS -> installed True；删日志 -> lines 为空列表。
        os.makedirs(os.path.dirname(self.vbs_path), exist_ok=True)
        with open(self.vbs_path, "w", encoding="utf-8") as f:
            f.write("' fake vbs\n")
        os.remove(self.log_path)
        status, headers, raw = self.request("GET", "/api/overview")
        self.assertEqual(status, 200)
        data = json_of(raw)
        self.assertIs(data["autostart"]["installed"], True)
        self.assertTrue(data["autostart"]["detail"])
        self.assertEqual(data["logs"]["lines"], [])

    def test_overview_passes_daemon_status_through_and_tolerates_log_errors(self):
        custom = {"running": True, "pid": 4242, "phase": "online", "online": True}
        self._patch(gdou_login, "daemon_status", lambda: dict(custom))
        self.start_server()
        status, _, raw = self.request("GET", "/api/overview")
        self.assertEqual(status, 200)
        data = json_of(raw)
        self.assertEqual(data["daemon"], custom)
        self.assertEqual(data["logs"]["lines"], [])
        self.assertIs(data["autostart"]["installed"], False)


class TestActivateValidation(WebUITestBase):
    """配置缺失 / 非法：400 + 点名 env 变量，不调用任何外部动作（默认钩子会 AssertionError）。"""

    def test_missing_password_names_username_env_and_form_hint(self):
        self.start_server()
        status, headers, raw = self.post_json("/api/activate", {
            "config": {"password": "only-a-password"}, "install_autostart": True})
        self.assertEqual(status, 400)
        data = self.assert_error_json(status, headers, raw, 400)
        err = data["error"]
        self.assertIn("GDOU_USERNAME", err)
        self.assertIn("GDOU_PASSWORD", err)
        self.assertIn("username", err)
        self.assertIn("表单", err)
        self.assertIn("环境变量", err)
        self.assertNotIn("steps", data)
        self.assertFalse(os.path.exists(self.config_path))
        self.assertFalse(self.server.activate_lock.locked())

    def test_missing_username_names_password_env(self):
        self.start_server()
        status, headers, raw = self.post_json("/api/activate", {
            "config": {"username": "20230001"}, "install_autostart": True})
        self.assertEqual(status, 400)
        data = self.assert_error_json(status, headers, raw, 400)
        err = data["error"]
        self.assertIn("GDOU_PASSWORD", err)
        self.assertIn("password", err)
        self.assertIn("表单", err)
        self.assertNotIn("steps", data)
        self.assertFalse(os.path.exists(self.config_path))

    def test_empty_strings_and_no_config_both_name_both_env_vars(self):
        self.start_server()
        for payload in (
            {"config": {"username": "", "password": ""}, "install_autostart": True},
            {"config": {}, "install_autostart": True},
            {"install_autostart": False},
            {},
        ):
            status, headers, raw = self.post_json("/api/activate", payload)
            self.assertEqual(status, 400, payload)
            data = self.assert_error_json(status, headers, raw, 400)
            self.assertIn("GDOU_USERNAME", data["error"], payload)
            self.assertIn("GDOU_PASSWORD", data["error"], payload)
            self.assertIn("表单", data["error"], payload)
            self.assertNotIn("steps", data)
            self.assertFalse(os.path.exists(self.config_path), payload)
            self.assertFalse(self.server.activate_lock.locked())

    def test_invalid_check_interval_returns_400_with_field_error(self):
        self.start_server()
        status, headers, raw = self.post_json("/api/activate", {
            "config": {"username": "20230001", "password": "pw-123456", "check_interval": 0},
            "install_autostart": False,
        })
        self.assertEqual(status, 400)
        data = self.assert_error_json(status, headers, raw, 400, "check_interval")
        self.assertNotIn("steps", data)
        self.assertFalse(os.path.exists(self.config_path))
        self.assertFalse(self.server.activate_lock.locked())

    def test_partial_config_does_not_overwrite_existing_valid_config(self):
        self.start_server()
        self.save_valid_config("20230001", "pw-123456")
        before = gdou_login.inspect_config()
        status, headers, raw = self.post_json("/api/activate", {
            "config": {"username": "", "password": ""}, "install_autostart": False})
        self.assertEqual(status, 400)
        self.assert_error_json(status, headers, raw, 400)
        after = gdou_login.inspect_config()
        self.assertEqual(after["effective"]["username"], "20230001")
        self.assertIs(after["effective"]["password_set"], True)
        self.assertEqual(after["effective"]["check_interval"], before["effective"]["check_interval"])


class TestActivateFlow(WebUITestBase):
    def test_spawn_new_daemon_installs_autostart_and_checks(self):
        self.start_server()
        state = {"running": False, "pid": None, "config_loaded_at": None}
        spawn_calls = []
        commands = []
        autostart_calls = []

        def fake_status():
            if state["running"]:
                return {"running": True, "pid": state["pid"],
                        "config_loaded_at": state["config_loaded_at"], "phase": "online"}
            return {"running": False, "stale": False}

        def fake_spawn(*args, **kwargs):
            spawn_calls.append(1)
            state.update(running=True, pid=4321, config_loaded_at=1000.0)

        def fake_send(command, *args, **kwargs):
            commands.append(command)
            return {"ok": True}

        def fake_autostart(install=True, *args, **kwargs):
            autostart_calls.append(install)
            os.makedirs(os.path.dirname(self.vbs_path), exist_ok=True)
            with open(self.vbs_path, "w", encoding="utf-8") as f:
                f.write("' fake vbs\n")
            return True, "ok"

        self._patch(gdou_login, "daemon_status", fake_status)
        self._patch(webui, "spawn_daemon", fake_spawn)
        self._patch(webui, "send_command", fake_send)
        self._patch(webui, "run_autostart", fake_autostart)

        status, headers, raw = self.post_json("/api/activate", {
            "config": {"username": "20230001", "password": "pw-123456", "check_interval": 30},
            "install_autostart": True,
        })
        self.assertEqual(status, 200, raw[:500])
        self.assert_security_headers(headers)
        self.assertEqual(headers.get("content-type"), "application/json; charset=utf-8")
        data = json_of(raw)
        self.assertEqual(set(data.keys()), {"ok", "steps", "daemon"})
        self.assertIs(data["ok"], True)
        self.assertNotIn("error", data)
        self.assertNotIn(b"pw-123456", raw)
        self.assertNotIn(self.token.encode("utf-8"), raw)

        steps = data["steps"]
        self.assertEqual(len(steps), 4)
        self.assertEqual([(s["key"], s["label"]) for s in steps], STEP_LABELS)
        for step in steps:
            self.assertEqual(set(step.keys()), {"key", "label", "ok", "detail"})
            self.assertIs(step["ok"], True, step)
            self.assertIsInstance(step["detail"], str)
            self.assertTrue(step["detail"])
        self.assertIn("配置已保存", steps[0]["detail"])
        self.assertIn("开机自启已安装", steps[1]["detail"])
        self.assertIn("已启动", steps[2]["detail"])
        self.assertIn("4321", steps[2]["detail"])
        self.assertIn("立即检测", steps[3]["detail"])

        self.assertEqual(data["daemon"]["running"], True)
        self.assertEqual(data["daemon"]["pid"], 4321)
        self.assertEqual(spawn_calls, [1])
        self.assertEqual(commands, [])  # 新启动的守护进程首步即检测，不再重复发 check
        self.assertEqual(autostart_calls, [True])
        self.assertTrue(os.path.isfile(self.vbs_path))

        # 配置真的落盘到 tempfile 的 config.json。
        insp = gdou_login.inspect_config()
        self.assertIs(insp["valid"], True)
        self.assertEqual(insp["effective"]["username"], "20230001")
        self.assertIs(insp["effective"]["password_set"], True)
        self.assertEqual(insp["effective"]["check_interval"], 30)
        self.assertEqual(os.path.normcase(insp["path"]), os.path.normcase(self.config_path))
        with open(self.config_path, "r", encoding="utf-8") as f:
            self.assertIn("20230001", f.read())

    def test_running_daemon_is_reloaded_not_spawned(self):
        self.start_server()
        self.save_valid_config("20230001", "pw-123456")
        os.makedirs(os.path.dirname(self.vbs_path), exist_ok=True)
        with open(self.vbs_path, "w", encoding="utf-8") as f:
            f.write("' existing vbs\n")
        state = {"running": True, "pid": 111, "config_loaded_at": 100.0}
        commands = []
        autostart_calls = []

        def fake_status():
            return {"running": state["running"], "pid": state["pid"],
                    "config_loaded_at": state["config_loaded_at"]}

        def fake_send(command, *args, **kwargs):
            commands.append(command)
            if command == "reload":
                state["config_loaded_at"] = 200.0
            return {"ok": True}

        def fake_autostart(*args, **kwargs):
            autostart_calls.append(args)
            raise AssertionError("已安装自启时不应再次运行 install.ps1")

        self._patch(gdou_login, "daemon_status", fake_status)
        self._patch(webui, "send_command", fake_send)
        self._patch(webui, "run_autostart", fake_autostart)
        # spawn_daemon 保持默认：被调用即 AssertionError。

        status, headers, raw = self.post_json("/api/activate", {
            "config": {"username": "20230001", "password": "", "check_interval": 60},
            "install_autostart": True,
        })
        self.assertEqual(status, 200, raw[:500])
        data = json_of(raw)
        self.assertIs(data["ok"], True)
        self.assertNotIn("error", data)
        steps = data["steps"]
        self.assertEqual([(s["key"], s["label"]) for s in steps], STEP_LABELS)
        for step in steps:
            self.assertIs(step["ok"], True, step)
        self.assertIn("密码未修改", steps[0]["detail"])
        self.assertIn("已安装", steps[1]["detail"])
        self.assertIn("重载", steps[2]["detail"])
        self.assertIn("111", steps[2]["detail"])
        self.assertEqual(commands, ["reload"])  # reload 后 configure 会立即触发检测，不再重复发 check
        self.assertEqual(autostart_calls, [])
        self.assertEqual(data["daemon"]["config_loaded_at"], 200.0)

        insp = gdou_login.inspect_config()
        self.assertEqual(insp["effective"]["check_interval"], 60)
        # 密码留空 = 保留旧值（password_set 仍为 True）。
        self.assertIs(insp["effective"]["password_set"], True)

    def test_reload_timeout_keeps_running_daemon_ok_but_step_fails(self):
        self.start_server()
        self.save_valid_config("20230001", "pw-123456")
        state = {"running": True, "pid": 222, "config_loaded_at": 100.0}
        commands = []

        def fake_status():
            return {"running": True, "pid": 222, "config_loaded_at": state["config_loaded_at"]}

        def fake_send(command, *args, **kwargs):
            commands.append(command)
            return {"ok": True}  # reload 有回应，但 config_loaded_at 始终不变

        self._patch(gdou_login, "daemon_status", fake_status)
        self._patch(webui, "send_command", fake_send)
        self._patch(webui, "RELOAD_WAIT_SECONDS", 0.25)
        self._patch(webui, "POLL_INTERVAL", 0.03)

        status, headers, raw = self.post_json("/api/activate", {"install_autostart": False})
        self.assertEqual(status, 200, raw[:500])
        data = json_of(raw)
        self.assertIs(data["ok"], True)
        self.assertNotIn("error", data)
        steps = data["steps"]
        self.assertEqual([(s["key"], s["label"]) for s in steps], STEP_LABELS)
        self.assertTrue(steps[0]["ok"])
        self.assertIn("沿用现有配置", steps[0]["detail"])
        self.assertTrue(steps[1]["ok"])
        self.assertIn("跳过", steps[1]["detail"])
        self.assertIs(steps[2]["ok"], False)
        self.assertIn("未确认重载配置", steps[2]["detail"])
        self.assertTrue(steps[3]["ok"])
        self.assertEqual(commands, ["reload", "check"])
        self.assertEqual(data["daemon"]["running"], True)

    def test_spawn_timeout_returns_ok_false_with_all_four_steps(self):
        self.start_server()
        self.save_valid_config("20230001", "pw-123456")
        spawn_calls = []

        def fake_spawn(*args, **kwargs):
            spawn_calls.append(1)  # 记录了启动，但守护始终没就绪

        self._patch(webui, "spawn_daemon", fake_spawn)
        self._patch(webui, "SPAWN_WAIT_SECONDS", 0.25)
        self._patch(webui, "POLL_INTERVAL", 0.03)

        status, headers, raw = self.post_json("/api/activate", {"install_autostart": False})
        self.assertEqual(status, 200, raw[:500])
        self.assert_security_headers(headers)
        data = json_of(raw)
        self.assertIs(data["ok"], False)
        self.assertIsInstance(data.get("error"), str)
        self.assertIn("守护进程未能启动", data["error"])
        steps = data["steps"]
        self.assertEqual([(s["key"], s["label"]) for s in steps], STEP_LABELS)
        self.assertTrue(steps[0]["ok"])
        self.assertTrue(steps[1]["ok"])
        self.assertIs(steps[2]["ok"], False)
        self.assertIn("启动超时", steps[2]["detail"])
        self.assertIs(steps[3]["ok"], False)
        self.assertIn("未运行", steps[3]["detail"])
        self.assertEqual(spawn_calls, [1])
        self.assertEqual(data["daemon"]["running"], False)
        self.assertFalse(self.server.activate_lock.locked())

    def test_spawn_exception_is_reported_in_daemon_step(self):
        self.start_server()
        self.save_valid_config("20230001", "pw-123456")

        def fake_spawn(*args, **kwargs):
            raise OSError("spawn boom-123")

        self._patch(webui, "spawn_daemon", fake_spawn)

        status, headers, raw = self.post_json("/api/activate", {"install_autostart": False})
        self.assertEqual(status, 200, raw[:500])
        data = json_of(raw)
        self.assertIs(data["ok"], False)
        self.assertIn("守护进程未能启动", data["error"])
        steps = data["steps"]
        self.assertEqual(len(steps), 4)
        self.assertIs(steps[2]["ok"], False)
        self.assertIn("启动守护进程失败", steps[2]["detail"])
        self.assertIn("spawn boom-123", steps[2]["detail"])
        self.assertIs(steps[3]["ok"], False)
        self.assertEqual(data["daemon"]["running"], False)

    def test_reload_no_response_when_daemon_stays_running_fails_step(self):
        self.start_server()
        self.save_valid_config("20230001", "pw-123456")
        state = {"running": True}

        def fake_send(command, *args, **kwargs):
            return None  # 模拟守护不回应

        self._patch(gdou_login, "daemon_status",
                    lambda: {"running": True, "pid": 333, "config_loaded_at": 10.0})
        self._patch(webui, "send_command", fake_send)

        status, headers, raw = self.post_json("/api/activate", {"install_autostart": False})
        self.assertEqual(status, 200)
        data = json_of(raw)
        self.assertIs(data["ok"], True)  # 仍在运行 => 整体 ok
        steps = data["steps"]
        self.assertIs(steps[2]["ok"], False)
        self.assertIn("重载配置", steps[2]["detail"])
        self.assertIn("没有响应", steps[2]["detail"])
        self.assertIs(steps[3]["ok"], False)
        self.assertIn("未响应", steps[3]["detail"])

    def test_autostart_failure_is_non_fatal_when_daemon_runs(self):
        self.start_server()
        state = {"running": False}
        autostart_calls = []

        def fake_status():
            if state["running"]:
                return {"running": True, "pid": 777, "config_loaded_at": 5.0}
            return {"running": False, "stale": False}

        def fake_spawn(*args, **kwargs):
            state["running"] = True

        def fake_autostart(install=True, *args, **kwargs):
            autostart_calls.append(install)
            return False, "模拟安装失败 detail-abc"

        self._patch(gdou_login, "daemon_status", fake_status)
        self._patch(webui, "spawn_daemon", fake_spawn)
        self._patch(webui, "run_autostart", fake_autostart)
        self._patch(webui, "send_command", lambda command, *a, **k: {"ok": True})

        status, headers, raw = self.post_json("/api/activate", {
            "config": {"username": "20230001", "password": "pw-123456"},
            "install_autostart": True,
        })
        self.assertEqual(status, 200, raw[:500])
        data = json_of(raw)
        self.assertIs(data["ok"], True)
        self.assertNotIn("error", data)
        steps = data["steps"]
        self.assertEqual([s["key"] for s in steps], ["save", "autostart", "daemon", "check"])
        self.assertTrue(steps[0]["ok"])
        self.assertIs(steps[1]["ok"], False)
        self.assertIn("安装开机自启失败", steps[1]["detail"])
        self.assertIn("detail-abc", steps[1]["detail"])
        self.assertTrue(steps[2]["ok"])
        self.assertIn("已启动", steps[2]["detail"])
        self.assertTrue(steps[3]["ok"])
        self.assertEqual(autostart_calls, [True])
        self.assertFalse(os.path.exists(self.vbs_path))
        self.assertEqual(data["daemon"]["running"], True)

    def test_autostart_script_ok_but_vbs_missing_marks_step_failed(self):
        self.start_server()
        state = {"running": False}

        def fake_status():
            return {"running": state["running"], "pid": 555 if state["running"] else None,
                    "config_loaded_at": 1.0 if state["running"] else None}

        def fake_spawn(*args, **kwargs):
            state["running"] = True

        def fake_autostart(install=True, *args, **kwargs):
            return True, "脚本说安装成功但没有写 VBS"

        self._patch(gdou_login, "daemon_status", fake_status)
        self._patch(webui, "spawn_daemon", fake_spawn)
        self._patch(webui, "run_autostart", fake_autostart)
        self._patch(webui, "send_command", lambda command, *a, **k: {"ok": True})

        status, headers, raw = self.post_json("/api/activate", {
            "config": {"username": "20230001", "password": "pw-123456"},
            "install_autostart": True,
        })
        self.assertEqual(status, 200)
        data = json_of(raw)
        self.assertIs(data["ok"], True)
        steps = data["steps"]
        self.assertIs(steps[1]["ok"], False)
        self.assertIn("没有找到启动项", steps[1]["detail"])
        self.assertIn("GDOU-AutoLogin.vbs", steps[1]["detail"])
        self.assertTrue(steps[2]["ok"])

    def test_install_autostart_false_skips_autostart_and_uses_existing_config(self):
        self.start_server()
        self.save_valid_config("20230001", "pw-123456")
        state = {"running": False}
        commands = []

        def fake_status():
            return {"running": state["running"], "pid": 888 if state["running"] else None,
                    "config_loaded_at": 50.0 if state["running"] else None}

        def fake_spawn(*args, **kwargs):
            state["running"] = True

        def fake_send(command, *args, **kwargs):
            commands.append(command)
            return {"ok": True}

        self._patch(gdou_login, "daemon_status", fake_status)
        self._patch(webui, "spawn_daemon", fake_spawn)
        self._patch(webui, "send_command", fake_send)

        status, headers, raw = self.post_json("/api/activate", {"install_autostart": False})
        self.assertEqual(status, 200, raw[:500])
        data = json_of(raw)
        self.assertIs(data["ok"], True)
        steps = data["steps"]
        self.assertTrue(steps[0]["ok"])
        self.assertIn("沿用现有配置", steps[0]["detail"])
        self.assertTrue(steps[1]["ok"])
        self.assertIn("跳过", steps[1]["detail"])
        self.assertEqual(steps[3]["key"], "check")
        self.assertTrue(steps[3]["ok"])
        self.assertEqual(commands, [])  # 新启动的守护进程首步即检测，不再重复发 check
        self.assertFalse(os.path.exists(self.vbs_path))  # run_autostart 默认钩子没被调用

    def test_concurrent_activate_returns_409_then_lock_released(self):
        self.start_server()
        entered = threading.Event()
        release = threading.Event()
        calls = []

        def fake_perform(updates=None, install_autostart=True):
            calls.append((updates, install_autostart))
            entered.set()
            release.wait(10)
            return 200, {"ok": True, "steps": [], "daemon": {"running": True, "pid": 1}}

        self._patch(webui, "perform_activate", fake_perform)
        results = {}

        def first():
            try:
                results["first"] = self.post_json("/api/activate", {"install_autostart": False})
            except Exception as exc:  # pragma: no cover - 失败时给出原因
                results["first_exc"] = exc

        t = threading.Thread(target=first, daemon=True)
        t.start()
        self.assertTrue(entered.wait(5), "第一个 activate 请求没有进入 perform_activate")

        # 第二个 activate：409，且不阻塞、不进入 perform_activate。
        t0 = time.monotonic()
        status, headers, raw = self.post_json("/api/activate", {"install_autostart": False})
        elapsed = time.monotonic() - t0
        self.assertEqual(status, 409)
        self.assert_error_json(status, headers, raw, 409)
        self.assertIn("正在进行", json_of(raw)["error"])
        self.assertLess(elapsed, 5)
        self.assertEqual(len(calls), 1)

        # 其他接口不受 activate 锁影响。
        status, _, _ = self.request("GET", "/api/overview")
        self.assertEqual(status, 200)

        release.set()
        t.join(timeout=8)
        self.assertFalse(t.is_alive())
        self.assertNotIn("first_exc", results)
        status, headers, raw = results["first"]
        self.assertEqual(status, 200)
        self.assertEqual(json_of(raw)["ok"], True)
        self.assertEqual(len(calls), 1)
        self.assertFalse(self.server.activate_lock.locked())

        # 锁释放后第三个请求可以马上成功。
        status, _, raw = self.post_json("/api/activate", {"install_autostart": False})
        self.assertEqual(status, 200)
        self.assertEqual(len(calls), 2)


class TestCheckOpenPortalUninstall(WebUITestBase):
    def test_check_returns_400_when_daemon_not_running(self):
        self.start_server()
        for kwargs in ({}, {"body": json.dumps({}), "content_type": "application/json"}):
            status, headers, raw = self.request("POST", "/api/check", **kwargs)
            self.assertEqual(status, 400)
            self.assert_error_json(status, headers, raw, 400, "守护进程未运行")

    def test_check_running_daemon_ok_and_no_response_502(self):
        self.start_server()
        commands = []
        reply = {"value": {"ok": True}}

        def fake_status():
            return {"running": True, "pid": 909, "phase": "online"}

        def fake_send(command, *args, **kwargs):
            commands.append(command)
            return reply["value"]

        self._patch(gdou_login, "daemon_status", fake_status)
        self._patch(webui, "send_command", fake_send)

        status, headers, raw = self.post_json("/api/check", {"reason": "manual"})
        self.assertEqual(status, 200)
        self.assert_security_headers(headers)
        self.assertEqual(json_of(raw), {"ok": True})
        self.assertEqual(commands, ["check"])

        reply["value"] = None
        status, headers, raw = self.post_json("/api/check", {})
        self.assertEqual(status, 502)
        self.assert_error_json(status, headers, raw, 502, "未响应")
        self.assertEqual(commands, ["check", "check"])

    def test_open_portal_success_false_and_exception(self):
        self.start_server()
        calls = []

        def fake_portal(*args, **kwargs):
            calls.append((args, kwargs))
            return True, "认证页地址：http://portal.invalid/"

        self._patch(webui, "run_open_portal", fake_portal)
        status, headers, raw = self.request("POST", "/api/open-portal")
        self.assertEqual(status, 200)
        self.assert_security_headers(headers)
        self.assertEqual(json_of(raw), {"ok": True, "message": "认证页地址：http://portal.invalid/"})
        self.assertEqual(calls, [((), {})])

        self._patch(webui, "run_open_portal", lambda *a, **k: (False, "没找到认证页"))
        status, headers, raw = self.post_json("/api/open-portal", {})
        self.assertEqual(status, 200)
        self.assertEqual(json_of(raw), {"ok": False, "message": "没找到认证页"})

        def boom_portal(*args, **kwargs):
            raise RuntimeError("portal boom-xyz")

        self._patch(webui, "run_open_portal", boom_portal)
        status, headers, raw = self.post_json("/api/open-portal", {})
        self.assertEqual(status, 200)
        self.assert_security_headers(headers)
        data = json_of(raw)
        self.assertEqual(set(data.keys()), {"ok", "message"})
        self.assertIs(data["ok"], False)
        self.assertIn("portal boom-xyz", data["message"])

    def test_uninstall_autostart_success(self):
        self.start_server()
        os.makedirs(os.path.dirname(self.vbs_path), exist_ok=True)
        with open(self.vbs_path, "w", encoding="utf-8") as f:
            f.write("' fake vbs\n")
        calls = []

        def fake_autostart(install=True, *args, **kwargs):
            calls.append(install)
            if not install and os.path.exists(self.vbs_path):
                os.remove(self.vbs_path)
            return True, "uninstalled"

        self._patch(webui, "run_autostart", fake_autostart)
        status, headers, raw = self.post_json("/api/uninstall-autostart", {})
        self.assertEqual(status, 200)
        self.assert_security_headers(headers)
        self.assertEqual(json_of(raw), {"ok": True, "message": "开机自启已卸载"})
        self.assertEqual(calls, [False])
        self.assertFalse(os.path.exists(self.vbs_path))

    def test_uninstall_autostart_failure_and_still_present(self):
        self.start_server()
        os.makedirs(os.path.dirname(self.vbs_path), exist_ok=True)
        with open(self.vbs_path, "w", encoding="utf-8") as f:
            f.write("' fake vbs\n")

        self._patch(webui, "run_autostart", lambda *a, **k: (False, "卸载模拟失败 detail-555"))
        status, headers, raw = self.post_json("/api/uninstall-autostart", {})
        self.assertEqual(status, 200)
        data = json_of(raw)
        self.assertEqual(set(data.keys()), {"ok", "message"})
        self.assertIs(data["ok"], False)
        self.assertIn("卸载开机自启失败", data["message"])
        self.assertIn("detail-555", data["message"])
        self.assertTrue(os.path.exists(self.vbs_path))

        # 脚本返回成功但 VBS 仍在 => ok False + 明确说明仍然存在。
        self._patch(webui, "run_autostart", lambda *a, **k: (True, "done"))
        status, headers, raw = self.post_json("/api/uninstall-autostart", {})
        self.assertEqual(status, 200)
        data = json_of(raw)
        self.assertIs(data["ok"], False)
        self.assertIn("仍然存在", data["message"])
        self.assertTrue(os.path.exists(self.vbs_path))


class TestShutdown(WebUITestBase):
    def test_shutdown_responds_then_stops_server_thread_and_releases_port(self):
        self.start_server()
        self.assertTrue(self.thread.is_alive())
        status, headers, raw = self.post_json("/api/shutdown", {})
        self.assertEqual(status, 200)
        self.assert_security_headers(headers)
        self.assertEqual(json_of(raw), {"ok": True})

        self.thread.join(timeout=8)
        self.assertFalse(self.thread.is_alive(), "shutdown 后 serve_forever 线程仍在运行")
        self.assertIsNotNone(self.server.shutdown_requested_at)

        # 端口已释放：新连接应被拒绝。
        try:
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=1.0)
        except OSError:
            pass
        else:
            sock.close()
            self.fail("shutdown 后端口仍然可以连接")

    def test_shutdown_with_wrong_token_does_not_stop_server(self):
        self.start_server()
        for token in (None, "wrong"):
            status, headers, raw = self.post_json("/api/shutdown", token=token)
            self.assertEqual(status, 403)
        self.assertTrue(self.thread.is_alive())
        status, _, _ = self.request("GET", "/healthz", token=None)
        self.assertEqual(status, 200)
        self.assertIsNone(self.server.shutdown_requested_at)


class TestOpenPortalHelper(WebUITestBase):
    """不 mock 的真实子进程：只运行临时目录里的小脚本，不联网、不碰真实配置。"""

    def setUp(self):
        super().setUp()
        # 基类为所有用例把外部动作换成“被调用即报错”的钩子；这里恢复真实实现。
        self._patch(webui, "run_open_portal", REAL_RUN_OPEN_PORTAL)

    def _write_script(self, name, source):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(source)
        return path

    def test_success_decodes_utf8_output(self):
        script = self._write_script("portal_ok.py", "print('认证页地址：http://portal.invalid/')")
        ok, message = webui.run_open_portal(timeout=15, script=script)
        self.assertIs(ok, True)
        self.assertEqual(message, "认证页地址：http://portal.invalid/")

    def test_nonzero_exit_returns_false_with_output(self):
        script = self._write_script(
            "portal_bad.py", "import sys; print('PORTAL-FAIL detail-xyz'); sys.exit(3)")
        ok, message = webui.run_open_portal(timeout=15, script=script)
        self.assertIs(ok, False)
        self.assertIn("PORTAL-FAIL detail-xyz", message)

    def test_timeout_returns_false_promptly(self):
        script = self._write_script("portal_slow.py", "import time; time.sleep(10)")
        t0 = time.monotonic()
        ok, message = webui.run_open_portal(timeout=0.6, script=script)
        elapsed = time.monotonic() - t0
        self.assertIs(ok, False)
        self.assertIn("超时", message)
        self.assertLess(elapsed, 8)

    def test_missing_script_returns_false(self):
        ok, message = webui.run_open_portal(timeout=5, script=os.path.join(self.tmp, "no_such_script_xyz.py"))
        self.assertIs(ok, False)
        self.assertIn("找不到", message)


class TestCLISubprocess(unittest.TestCase):
    """真实子进程集成测试：不 mock 任何钩子，--port 0 自动选端口 + 打印 URL/token + 真实 HTTP。"""

    def test_cli_prints_url_serves_and_shuts_down_cleanly(self):
        cli_dir = tempfile.mkdtemp(prefix="gdou-webui-cli-")
        self.addCleanup(shutil.rmtree, cli_dir, True)
        for name in ("gdou_webui.py", "gdou_login.py"):
            shutil.copyfile(os.path.join(ROOT, name), os.path.join(cli_dir, name))
        html_path = os.path.join(cli_dir, "webui.html")
        with open(html_path, "w", encoding="utf-8") as f:
            f.write("<html><body>cli-html-页面</body></html>")

        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GDOU_")}
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.Popen(
            [sys.executable, "-u", os.path.join(cli_dir, "gdou_webui.py"), "--port", "0", "--no-browser"],
            cwd=cli_dir, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
        )
        lines = []
        q = queue.Queue()

        def reader():
            try:
                for line in proc.stdout:
                    q.put(line)
            except Exception:
                pass
            finally:
                q.put(None)

        rt = threading.Thread(target=reader, daemon=True)
        rt.start()
        cli_port = None
        tok = None
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                try:
                    line = q.get(timeout=0.5)
                except queue.Empty:
                    if proc.poll() is not None and q.empty():
                        break
                    continue
                if line is None:
                    break
                lines.append(line.rstrip())
                s = line.strip()
                if s.startswith("http://127.0.0.1:") and "/?t=" in s:
                    rest = s[len("http://127.0.0.1:"):]
                    port_text, _, tok = rest.partition("/?t=")
                    if port_text.isdigit():
                        cli_port = int(port_text)
                    break
            self.assertIsNotNone(cli_port, "CLI 未打印控制台地址；已读输出：" + " | ".join(lines))
            self.assertNotEqual(cli_port, 0)
            self.assertIsNotNone(tok)
            self.assertGreaterEqual(len(tok), 32)
            self.assertTrue(any("GDOU.NET" in ln for ln in lines), lines)

            # 1) 打印出来的 URL 路径（/?t=token）可直接拿到页面；token 不参与静态页鉴权。
            status, headers, raw = http_call(cli_port, "GET", "/?t=" + tok)
            self.assertEqual(status, 200, raw[:200])
            self.assertEqual(headers.get("content-type"), "text/html; charset=utf-8")
            self.assertEqual(headers.get("cache-control"), "no-store")
            self.assertEqual(raw.decode("utf-8"), "<html><body>cli-html-页面</body></html>")

            # 2) 未授权 403，正确 token 的 overview 使用临时目录里的配置（不碰真实配置）。
            status, _, _ = http_call(cli_port, "GET", "/api/overview")
            self.assertEqual(status, 403)
            status, headers, raw = http_call(cli_port, "GET", "/api/overview", token=tok)
            self.assertEqual(status, 200, raw[:400])
            data = json_of(raw)
            self.assertIs(data["ok"], True)
            self.assertEqual(os.path.normcase(data["base_dir"]), os.path.normcase(cli_dir))
            self.assertEqual(os.path.normcase(data["config"]["path"]),
                             os.path.normcase(os.path.join(cli_dir, "config.json")))
            self.assertIs(data["config"]["exists"], False)
            self.assertIs(data["config"]["valid"], False)
            self.assertIn("username", data["config"]["missing_fields"])
            self.assertIn("password", data["config"]["missing_fields"])
            self.assertEqual(data["logs"]["lines"], [])
            self.assertEqual(set(data["autostart"].keys()), {"installed", "startup_vbs", "detail"})
            self.assertIs(data["daemon"]["running"], False)

            # 3) 缺凭据的 activate 是 400，不启动守护进程。
            status, headers, raw = http_call(
                cli_port, "POST", "/api/activate", token=tok,
                body=json.dumps({"config": {"username": "20230001"}}), content_type="application/json")
            self.assertEqual(status, 400, raw[:400])
            self.assertIn("GDOU_PASSWORD", json_of(raw)["error"])

            # 4) shutdown：先回 {ok:true}，随后进程自行退出（退出码 0）。
            status, headers, raw = http_call(cli_port, "POST", "/api/shutdown", token=tok,
                                             body=json.dumps({}), content_type="application/json")
            self.assertEqual(status, 200, raw[:400])
            self.assertEqual(json_of(raw), {"ok": True})
            rc = proc.wait(timeout=15)
            self.assertEqual(rc, 0, "CLI 进程退出码异常；输出：" + " | ".join(lines))
            rt.join(timeout=5)
            self.assertFalse(rt.is_alive())
            while True:
                try:
                    extra = q.get_nowait()
                except queue.Empty:
                    break
                if extra is not None:
                    lines.append(extra.rstrip())
            self.assertFalse(any("Traceback" in ln for ln in lines), "子进程输出含 Traceback：" + " | ".join(lines))

            # 5) 进程退出后端口不可再连接。
            try:
                sock = socket.create_connection(("127.0.0.1", cli_port), timeout=1.0)
            except OSError:
                pass
            else:
                sock.close()
                self.fail("CLI 进程退出后端口仍然可以连接")
        finally:
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
            try:
                rt.join(timeout=3)
            except Exception:
                pass
            try:
                proc.stdout.close()
            except Exception:
                pass

    def test_cli_invalid_port_exits_2(self):
        cli_dir = tempfile.mkdtemp(prefix="gdou-webui-cli2-")
        self.addCleanup(shutil.rmtree, cli_dir, True)
        for name in ("gdou_webui.py", "gdou_login.py"):
            shutil.copyfile(os.path.join(ROOT, name), os.path.join(cli_dir, name))
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GDOU_")}
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.run(
            [sys.executable, os.path.join(cli_dir, "gdou_webui.py"), "--port", "70000", "--no-browser"],
            cwd=cli_dir, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("端口不合法", proc.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
