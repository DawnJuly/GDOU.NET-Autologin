# -*- coding: utf-8 -*-
"""task-2 补充测试：配置体检/保存、锁与状态、控制端口、守护调度、CLI。

运行：
    python -X utf8 tests/test_daemon.py
    python -X utf8 -m unittest tests.test_daemon -v

全部离线：不访问外网、不调用真实 login_once；配置只写临时目录；
守护/控制端口只监听 127.0.0.1 的临时端口；不读写项目 config.json。
"""
import copy
import http.client
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import gdou_login as g


def clean_gdou_env(**extra):
    """patch.dict 用：保留系统其它环境变量，只清掉/替换 GDOU_*。"""
    d = {k: v for k, v in os.environ.items() if not k.startswith("GDOU_")}
    d.update(extra)
    return mock.patch.dict(os.environ, d, clear=True)


def valid_cfg(**over):
    cfg = {
        "username": "202500000001",
        "password": "ExamplePass123",
        "domain": "",
        "portal": "10.129.1.1",
        "ac_id": "17",
        "ac_id_candidates": ["17", "1"],
        "portal_candidates": ["10.129.1.1", "10.0.0.55"],
        "wifi_ssid": "GDOU.NET",
        "check_interval": 60,
        "retry_interval": 15,
        "idle_timeout": 1800,
        "idle_poll_interval": 5,
        "n": "200",
        "type": "1",
        "os": "windows+10",
        "name": "windows",
    }
    cfg.update(over)
    return cfg


def unused_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def wait_until(pred, timeout=3.0, interval=0.01):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(interval)
    return pred()


def raw_http(port, method, path, headers=None, body=None):
    """直接走 http.client，拿原始状态码和 JSON（_http_json 会把 4xx 吞成 None）。"""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        try:
            parsed = json.loads(data.decode("utf-8"))
        except Exception:
            parsed = None
        return resp.status, parsed
    finally:
        conn.close()


class FakeClock:
    """确定性假时钟：mono/wall 同步推进，idle 默认随真实时间增长，可显式指定。"""

    def __init__(self, mono=1000.0, wall=1700000000.0, idle=10.0):
        self.mono = float(mono)
        self.wall = float(wall)
        self.idle = float(idle)
        self.online = False
        self.login_ok = True
        self.check_calls = []
        self.login_calls = []

    def idle_fn(self):
        return self.idle

    def mono_fn(self):
        return self.mono

    def wall_fn(self):
        return self.wall

    def advance(self, seconds, idle=None):
        self.mono += seconds
        self.wall += seconds
        if idle is not None:
            self.idle = float(idle)
        else:
            self.idle += seconds

    def check(self):
        self.check_calls.append((self.mono, self.wall))
        return self.online

    def login(self, cfg, log):
        self.login_calls.append((self.mono, self.wall))
        if self.login_ok:
            self.online = True
            return True
        return False


class LogSink:
    def __init__(self):
        self.entries = []

    def __call__(self, msg, level="INFO"):
        self.entries.append((level, str(msg)))

    def has(self, needle):
        return any(needle in m for _, m in self.entries)

    def text(self):
        return "\n".join(m for _, m in self.entries)


def make_daemon(clock, startup_grace=0.0, **cfg_over):
    log = LogSink()
    kw = dict(
        idle_fn=clock.idle_fn,
        mono_fn=clock.mono_fn,
        wall_fn=clock.wall_fn,
        check_fn=clock.check,
        login_fn=clock.login,
    )
    if startup_grace is not None:
        kw["startup_grace"] = startup_grace
    return g.Daemon(valid_cfg(**cfg_over), log, **kw), log


# ============================================================================
# 配置体检 inspect_config
# ============================================================================
class ConfigInspectTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="gdou-cfg-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name
        self.cfg_path = os.path.join(self.tmp, "config.json")
        p = mock.patch.object(g, "CONFIG_PATH", self.cfg_path)
        p.start()
        self.addCleanup(p.stop)
        e = clean_gdou_env()
        e.start()
        self.addCleanup(e.stop)

    def _write(self, data):
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)

    def test_missing_file_defaults_and_contract_keys(self):
        insp = g.inspect_config()
        self.assertEqual(set(insp), {
            "path", "exists", "file_error", "effective", "sources", "env_overrides",
            "env", "missing_env", "missing_fields", "errors", "valid"})
        self.assertEqual(insp["path"], os.path.abspath(self.cfg_path))
        self.assertFalse(insp["valid"])
        self.assertFalse(insp["exists"])
        self.assertIsNone(insp["file_error"])
        self.assertEqual(insp["missing_fields"], ["username", "password"])
        self.assertEqual(insp["missing_env"], ["GDOU_USERNAME", "GDOU_PASSWORD"])
        self.assertEqual(insp["errors"], [])
        self.assertEqual(insp["sources"], {"username": None, "password": None})
        self.assertEqual(insp["env_overrides"], [])
        eff = insp["effective"]
        self.assertEqual(set(eff), {
            "username", "password_set", "domain", "portal", "ac_id", "wifi_ssid",
            "check_interval", "retry_interval", "idle_timeout", "idle_poll_interval",
            "ac_id_candidates", "portal_candidates"})
        self.assertEqual(eff["portal"], "10.129.1.1")
        self.assertEqual(eff["ac_id"], "17")
        self.assertEqual(eff["wifi_ssid"], "GDOU.NET")
        self.assertEqual(eff["check_interval"], 60)
        self.assertEqual(eff["retry_interval"], 15)
        self.assertEqual(eff["idle_timeout"], 1800)
        self.assertEqual(eff["idle_poll_interval"], 5)
        self.assertEqual(eff["ac_id_candidates"], ["17", "1"])
        self.assertFalse(eff["password_set"])
        self.assertNotIn("password", eff)
        self.assertEqual(len(insp["env"]), 10)
        for item in insp["env"]:
            self.assertEqual(set(item), {"name", "field", "set", "required", "note"})
            self.assertFalse(item["set"])
        self.assertEqual(sorted(i["name"] for i in insp["env"] if i["required"]),
                         ["GDOU_PASSWORD", "GDOU_USERNAME"])

    def test_valid_file_sources_and_no_password_leak(self):
        self._write(valid_cfg(domain="cmcc", wifi_ssid="GDOU.NET"))
        insp = g.inspect_config()
        self.assertTrue(insp["valid"])
        self.assertTrue(insp["exists"])
        self.assertIsNone(insp["file_error"])
        self.assertEqual(insp["errors"], [])
        self.assertEqual(insp["missing_fields"], [])
        self.assertEqual(insp["sources"], {"username": "config", "password": "config"})
        self.assertEqual(insp["env_overrides"], [])
        # 必需 env 未设置时 missing_env 仍然列出（即使 config 里已有账号密码）
        self.assertEqual(insp["missing_env"], ["GDOU_USERNAME", "GDOU_PASSWORD"])
        eff = insp["effective"]
        self.assertEqual(eff["username"], "202500000001")
        self.assertEqual(eff["domain"], "cmcc")
        self.assertEqual(eff["portal"], "10.129.1.1")
        self.assertEqual(eff["ac_id"], "17")
        self.assertTrue(eff["password_set"])
        text = json.dumps(insp, ensure_ascii=False)
        self.assertNotIn("ExamplePass123", text)

    def test_env_overrides_every_field(self):
        self._write(valid_cfg(domain="cmcc"))
        env = {
            "GDOU_USERNAME": "envuser",
            "GDOU_PASSWORD": "EnvPass123",
            "GDOU_DOMAIN": "telecom",
            "GDOU_PORTAL": "10.0.0.55",
            "GDOU_AC_ID": "99",
            "GDOU_WIFI_SSID": "OtherWiFi",
            "GDOU_CHECK_INTERVAL": "30",
            "GDOU_RETRY_INTERVAL": "20",
            "GDOU_IDLE_TIMEOUT": "0",
            "GDOU_IDLE_POLL_INTERVAL": "3",
        }
        with clean_gdou_env(**env):
            insp = g.inspect_config()
        self.assertTrue(insp["valid"])
        self.assertEqual(insp["errors"], [])
        self.assertEqual(insp["missing_env"], [])
        self.assertEqual(insp["missing_fields"], [])
        self.assertEqual(insp["sources"], {"username": "env", "password": "env"})
        self.assertEqual(insp["env_overrides"], list(g.ENV_FIELDS.values()))
        eff = insp["effective"]
        self.assertEqual(eff["username"], "envuser")
        self.assertEqual(eff["domain"], "telecom")
        self.assertEqual(eff["portal"], "10.0.0.55")
        self.assertEqual(eff["ac_id"], "99")
        self.assertEqual(eff["wifi_ssid"], "OtherWiFi")
        self.assertEqual(eff["check_interval"], 30)
        self.assertEqual(eff["retry_interval"], 20)
        self.assertEqual(eff["idle_timeout"], 0)
        self.assertEqual(eff["idle_poll_interval"], 3)
        self.assertIsInstance(eff["check_interval"], int)
        self.assertIsInstance(eff["idle_timeout"], int)
        self.assertTrue(eff["password_set"])
        self.assertTrue(all(i["set"] for i in insp["env"]))
        self.assertNotIn("EnvPass123", json.dumps(insp, ensure_ascii=False))

    def test_env_only_config_valid_without_file(self):
        with clean_gdou_env(GDOU_USERNAME="envuser", GDOU_PASSWORD="EnvPass123",
                            GDOU_CHECK_INTERVAL=" 25 "):
            insp = g.inspect_config()
        self.assertTrue(insp["valid"])
        self.assertFalse(insp["exists"])
        self.assertEqual(insp["missing_fields"], [])
        self.assertEqual(insp["missing_env"], [])
        self.assertEqual(insp["sources"], {"username": "env", "password": "env"})
        self.assertEqual(insp["env_overrides"], [])  # 文件里没有对应字段，不算“覆盖”
        self.assertEqual(insp["effective"]["username"], "envuser")
        self.assertEqual(insp["effective"]["check_interval"], 25)
        self.assertTrue(insp["effective"]["password_set"])

    def test_blank_env_treated_as_unset(self):
        self._write(valid_cfg(username="fileuser"))
        with clean_gdou_env(GDOU_USERNAME="   ", GDOU_PASSWORD="", GDOU_CHECK_INTERVAL=" 45 "):
            insp = g.inspect_config()
        self.assertTrue(insp["valid"])
        self.assertEqual(insp["effective"]["username"], "fileuser")
        self.assertEqual(insp["effective"]["check_interval"], 45)
        self.assertEqual(insp["sources"], {"username": "config", "password": "config"})
        self.assertEqual(insp["env_overrides"], ["GDOU_CHECK_INTERVAL"])
        self.assertEqual(insp["missing_env"], ["GDOU_USERNAME", "GDOU_PASSWORD"])
        by_name = {i["name"]: i for i in insp["env"]}
        self.assertFalse(by_name["GDOU_USERNAME"]["set"])
        self.assertFalse(by_name["GDOU_PASSWORD"]["set"])
        self.assertTrue(by_name["GDOU_CHECK_INTERVAL"]["set"])

    def test_invalid_file_values_reported_without_crash(self):
        self._write(valid_cfg(check_interval="abc", retry_interval=0, idle_timeout=-1,
                              idle_poll_interval=True, ac_id_candidates=123))
        insp = g.inspect_config()
        self.assertFalse(insp["valid"])
        self.assertTrue(insp["exists"])
        self.assertIsNone(insp["file_error"])
        expected = [
            "config.json 的 ac_id_candidates：ac_id_candidates 必须是列表或逗号分隔的文本",
            "config.json 的 check_interval：check_interval 必须是整数",
            "config.json 的 retry_interval：retry_interval 需在 1 到 3600 之间",
            "config.json 的 idle_timeout：idle_timeout 需在 0 到 86400 之间",
            "config.json 的 idle_poll_interval：idle_poll_interval 必须是整数",
        ]
        for e in expected:
            self.assertIn(e, insp["errors"])
        self.assertEqual(len(insp["errors"]), 5)
        self.assertEqual(insp["missing_fields"], [])
        eff = insp["effective"]
        # 非法文件值回退到默认值
        self.assertEqual(eff["check_interval"], 60)
        self.assertEqual(eff["retry_interval"], 15)
        self.assertEqual(eff["idle_timeout"], 1800)
        self.assertEqual(eff["idle_poll_interval"], 5)
        self.assertEqual(eff["ac_id_candidates"], ["17", "1"])

    def test_non_ascii_credentials_and_text_type_errors(self):
        self._write(valid_cfg(username="张三", password="密码123"))
        insp = g.inspect_config()
        self.assertFalse(insp["valid"])
        self.assertEqual(len(insp["errors"]), 2)
        self.assertTrue(any("username 含有中文或其它非 ASCII 字符" in e for e in insp["errors"]))
        self.assertTrue(any("password 含有中文或其它非 ASCII 字符" in e for e in insp["errors"]))
        self.assertEqual(insp["missing_fields"], [])  # 非空但非法：不是缺字段
        self.assertTrue(insp["effective"]["password_set"])

        self._write(valid_cfg(username=["x"], password={"a": 1}))
        insp = g.inspect_config()
        self.assertFalse(insp["valid"])
        self.assertIn("config.json 的 username：username 必须是文本", insp["errors"])
        self.assertIn("config.json 的 password：password 必须是文本", insp["errors"])
        self.assertEqual(insp["missing_fields"], ["username", "password"])
        self.assertFalse(insp["effective"]["password_set"])

    def test_invalid_env_values_do_not_crash(self):
        self._write(valid_cfg())
        env = {
            "GDOU_USERNAME": " envuser ",
            "GDOU_PASSWORD": "EnvPass123",
            "GDOU_CHECK_INTERVAL": "abc",
            "GDOU_RETRY_INTERVAL": "1.5",
            "GDOU_IDLE_POLL_INTERVAL": "0",
            "GDOU_IDLE_TIMEOUT": "0",
        }
        with clean_gdou_env(**env):
            insp = g.inspect_config()
        self.assertFalse(insp["valid"])
        for e in (
            "环境变量 GDOU_CHECK_INTERVAL：check_interval 必须是整数",
            "环境变量 GDOU_RETRY_INTERVAL：retry_interval 必须是整数",
            "环境变量 GDOU_IDLE_POLL_INTERVAL：idle_poll_interval 需在 1 到 60 之间",
        ):
            self.assertIn(e, insp["errors"])
        self.assertEqual(len(insp["errors"]), 3)
        eff = insp["effective"]
        # 非法 env 不覆盖文件/默认值
        self.assertEqual(eff["check_interval"], 60)
        self.assertEqual(eff["retry_interval"], 15)
        self.assertEqual(eff["idle_poll_interval"], 5)
        self.assertEqual(eff["username"], "envuser")
        self.assertEqual(eff["idle_timeout"], 0)
        self.assertEqual(insp["env_overrides"], ["GDOU_USERNAME", "GDOU_PASSWORD", "GDOU_IDLE_TIMEOUT"])
        self.assertEqual(insp["sources"], {"username": "env", "password": "env"})
        self.assertEqual(insp["missing_env"], [])
        by_name = {i["name"]: i for i in insp["env"]}
        self.assertTrue(by_name["GDOU_CHECK_INTERVAL"]["set"])

    def test_file_error_bad_json_and_non_dict(self):
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            f.write("{ not json")
        insp = g.inspect_config()
        self.assertFalse(insp["valid"])
        self.assertTrue(insp["exists"])
        self.assertIn("config.json 读取失败：", insp["file_error"])
        self.assertEqual(insp["errors"], [insp["file_error"]])
        self.assertEqual(insp["missing_fields"], ["username", "password"])

        with open(self.cfg_path, "w", encoding="utf-8") as f:
            f.write("[]")
        insp = g.inspect_config()
        self.assertFalse(insp["valid"])
        self.assertEqual(insp["file_error"], "config.json 顶层必须是一个 JSON 对象")
        self.assertEqual(insp["errors"], ["config.json 顶层必须是一个 JSON 对象"])

    def test_string_numbers_in_file_are_normalized_for_display(self):
        self._write(valid_cfg(check_interval="30", retry_interval=" 20 ", idle_timeout="0",
                              ac_id_candidates="17，1, 17"))
        insp = g.inspect_config()
        self.assertTrue(insp["valid"])
        self.assertEqual(insp["effective"]["check_interval"], 30)
        self.assertEqual(insp["effective"]["retry_interval"], 20)
        self.assertEqual(insp["effective"]["idle_timeout"], 0)
        self.assertEqual(insp["effective"]["ac_id_candidates"], ["17", "1"])
        self.assertEqual(insp["effective"]["portal_candidates"], ["10.129.1.1", "10.0.0.55"])

    def test_inspect_never_raises_on_unexpected_error(self):
        with mock.patch.object(g, "_evaluate", side_effect=RuntimeError("boom")):
            insp = g.inspect_config()
        self.assertFalse(insp["valid"])
        self.assertEqual(insp["errors"], ["读取配置时出现意外错误：boom"])
        self.assertEqual(insp["missing_fields"], ["username", "password"])
        self.assertEqual(len(insp["env"]), 10)
        self.assertEqual(set(insp["effective"]) >= {"username", "password_set", "check_interval"}, True)
        self.assertEqual(insp["path"], os.path.abspath(self.cfg_path))

    def test_load_config_and_chinese_errors(self):
        self._write(valid_cfg(max_attempts_hint="ignored") if False else valid_cfg())
        cfg = g.load_config()
        self.assertEqual(cfg["username"], "202500000001")
        self.assertEqual(cfg["password"], "ExamplePass123")
        self.assertEqual(cfg["check_interval"], 60)
        self.assertEqual(cfg["ac_id_candidates"], ["17", "1"])
        self.assertEqual(cfg["idle_timeout"], 1800)
        self.assertEqual(g.load_config(self.cfg_path)["username"], "202500000001")

        with clean_gdou_env(GDOU_CHECK_INTERVAL="12"):
            self.assertEqual(g.load_config()["check_interval"], 12)
            self.assertEqual(g.load_config(use_env=False)["check_interval"], 60)

        missing = os.path.join(self.tmp, "missing.json")
        with clean_gdou_env():
            with self.assertRaises(g.ConfigError) as cm:
                g.load_config(missing)
        msg = str(cm.exception)
        self.assertIn("缺少必填项：username、password", msg)
        self.assertIn("打开控制台.bat", msg)
        self.assertIn("GDOU_USERNAME、GDOU_PASSWORD", msg)

        # 只靠环境变量（文件不存在）也能加载；use_env=False 则失败
        with clean_gdou_env(GDOU_USERNAME="envuser", GDOU_PASSWORD="EnvPass123"):
            cfg = g.load_config(missing)
            self.assertEqual(cfg["username"], "envuser")
            self.assertEqual(cfg["password"], "EnvPass123")
            with self.assertRaises(g.ConfigError):
                g.load_config(missing, use_env=False)

        with open(self.cfg_path, "w", encoding="utf-8") as f:
            f.write("{ broken")
        with self.assertRaises(g.ConfigError) as cm:
            g.load_config()
        self.assertIn("config.json 读取失败：", str(cm.exception))

        self._write(valid_cfg(check_interval="abc"))
        with self.assertRaises(g.ConfigError) as cm:
            g.load_config()
        msg = str(cm.exception)
        self.assertIn("config.json 的 check_interval：check_interval 必须是整数", msg)
        self.assertNotIn("保存失败", msg)


# ============================================================================
# 保存配置 save_config
# ============================================================================
class SaveConfigTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="gdou-save-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name
        self.cfg_path = os.path.join(self.tmp, "config.json")
        p = mock.patch.object(g, "CONFIG_PATH", self.cfg_path)
        p.start()
        self.addCleanup(p.stop)
        e = clean_gdou_env()
        e.start()
        self.addCleanup(e.stop)

    def _write(self, data):
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)

    def _read(self):
        with open(self.cfg_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def _tmp_files(self):
        return [n for n in os.listdir(self.tmp) if n.startswith(".config-") or n.endswith(".tmp")]

    def test_save_creates_valid_file_and_returns_inspection(self):
        insp = g.save_config({"username": "202500000001", "password": "ExamplePass123"})
        self.assertTrue(insp["valid"])
        self.assertEqual(insp["path"], os.path.abspath(self.cfg_path))
        self.assertTrue(insp["exists"])
        self.assertEqual(insp["errors"], [])
        self.assertEqual(insp["effective"]["username"], "202500000001")
        self.assertTrue(insp["effective"]["password_set"])
        self.assertEqual(insp["sources"], {"username": "config", "password": "config"})
        self.assertEqual(insp["env_overrides"], [])
        self.assertEqual(insp["missing_env"], ["GDOU_USERNAME", "GDOU_PASSWORD"])
        data = self._read()
        self.assertEqual(set(data), set(g.DEFAULTS))
        self.assertEqual(data["password"], "ExamplePass123")
        self.assertEqual(data["check_interval"], 60)
        self.assertIsInstance(data["check_interval"], int)
        self.assertIsInstance(data["idle_timeout"], int)
        self.assertEqual(data["ac_id_candidates"], ["17", "1"])
        self.assertFalse(any(k.startswith("GDOU_") for k in data))
        with open(self.cfg_path, "rb") as f:
            raw = f.read()
        self.assertTrue(raw.endswith(b"\n"))
        json.loads(raw.decode("utf-8"))
        self.assertEqual(self._tmp_files(), [])

    def test_save_blank_password_keeps_old(self):
        g.save_config({"username": "u1", "password": "OldPass123"})
        insp = g.save_config({"password": "", "check_interval": 30})
        self.assertTrue(insp["valid"])
        self.assertEqual(self._read()["password"], "OldPass123")
        self.assertEqual(self._read()["check_interval"], 30)
        insp = g.save_config({"password": None, "check_interval": 45})
        self.assertTrue(insp["valid"])
        self.assertEqual(self._read()["password"], "OldPass123")
        self.assertEqual(self._read()["check_interval"], 45)
        self.assertTrue(insp["effective"]["password_set"])
        g.save_config({"username": "u2", "password": "NewPass456"})
        self.assertEqual(self._read()["password"], "NewPass456")
        self.assertEqual(self._read()["username"], "u2")

    def test_save_new_file_without_password_fails(self):
        with self.assertRaises(g.ConfigError) as cm:
            g.save_config({"username": "onlyuser"})
        msg = str(cm.exception)
        self.assertIn("保存失败：缺少必填项：password", msg)
        self.assertFalse(os.path.exists(self.cfg_path))
        self.assertEqual(self._tmp_files(), [])

    def test_save_type_validation_messages_and_file_untouched(self):
        g.save_config({"username": "u1", "password": "OldPass123"})
        with open(self.cfg_path, "rb") as f:
            before = f.read()
        cases = [
            ({"check_interval": "abc"}, "check_interval 必须是整数"),
            ({"check_interval": 0}, "check_interval 需在 1 到 86400 之间"),
            ({"retry_interval": 1.5}, "retry_interval 必须是整数"),
            ({"idle_poll_interval": 61}, "idle_poll_interval 需在 1 到 60 之间"),
            ({"idle_timeout": True}, "idle_timeout 必须是整数"),
            ({"ac_id_candidates": 5}, "ac_id_candidates 必须是列表或逗号分隔的文本"),
            ({"username": ["a"]}, "username 必须是文本"),
        ]
        for updates, expected in cases:
            with self.subTest(updates=updates):
                with self.assertRaises(g.ConfigError) as cm:
                    g.save_config(updates)
                self.assertEqual(str(cm.exception), expected)
                with open(self.cfg_path, "rb") as f:
                    self.assertEqual(f.read(), before)
                self.assertEqual(self._tmp_files(), [])

    def test_save_non_ascii_and_unknown_fields_on_new_file(self):
        with self.assertRaises(g.ConfigError) as cm:
            g.save_config({"username": "张三", "password": "Pass123"})
        self.assertIn("保存失败：", str(cm.exception))
        self.assertIn("username 含有中文或其它非 ASCII 字符", str(cm.exception))
        self.assertFalse(os.path.exists(self.cfg_path))
        with self.assertRaises(g.ConfigError) as cm:
            g.save_config({"username": "u1", "password": "密码123"})
        self.assertIn("password 含有中文或其它非 ASCII 字符", str(cm.exception))
        self.assertFalse(os.path.exists(self.cfg_path))

        insp = g.save_config({"username": "u1", "password": "Pass123",
                              "unknown_update": "x", "evil": 1})
        self.assertTrue(insp["valid"])
        out = self._read()
        self.assertNotIn("unknown_update", out)
        self.assertNotIn("evil", out)
        self.assertEqual(set(out), set(g.DEFAULTS))

    def test_save_normalizes_string_and_float_updates(self):
        insp = g.save_config({
            "username": "u1",
            "password": "Pass123",
            "check_interval": " 75 ",
            "retry_interval": "20",
            "idle_timeout": 1800.0,
            "idle_poll_interval": " 3 ",
            "ac_id_candidates": "17，1, 17",
            "portal_candidates": ["10.0.0.55", " ", "10.0.0.56", "10.0.0.55"],
            "domain": " cmcc ",
            "portal": " 10.0.0.55 ",
            "ac_id": " 99 ",
        })
        self.assertTrue(insp["valid"])
        out = self._read()
        self.assertEqual(out["check_interval"], 75)
        self.assertIsInstance(out["check_interval"], int)
        self.assertEqual(out["retry_interval"], 20)
        self.assertIsInstance(out["retry_interval"], int)
        self.assertEqual(out["idle_timeout"], 1800)
        self.assertEqual(out["idle_poll_interval"], 3)
        self.assertEqual(out["ac_id_candidates"], ["17", "1"])
        self.assertEqual(out["portal_candidates"], ["10.0.0.55", "10.0.0.56"])
        self.assertEqual(out["domain"], "cmcc")
        self.assertEqual(out["portal"], "10.0.0.55")
        self.assertEqual(out["ac_id"], "99")
        self.assertEqual(out["password"], "Pass123")

    def test_save_preserves_unknown_top_level_keys(self):
        data = valid_cfg()
        data["custom_note"] = {"a": 1, "b": [1, 2]}
        data["legacy_flag"] = True
        self._write(data)
        insp = g.save_config({"check_interval": 75, "unknown_update": "x"})
        self.assertTrue(insp["valid"])
        out = self._read()
        self.assertEqual(out["custom_note"], {"a": 1, "b": [1, 2]})
        self.assertIs(out["legacy_flag"], True)
        self.assertEqual(out["check_interval"], 75)
        self.assertNotIn("unknown_update", out)
        self.assertEqual(set(out) - set(g.DEFAULTS), {"custom_note", "legacy_flag"})

    def test_save_normalizes_legacy_raw_values(self):
        # 旧版/手写文件里的字符串数字、浮点整数、逗号候选列表：保存时应规范成正确类型
        self._write(valid_cfg(
            domain=" cmcc ", portal=" 10.0.0.55 ", ac_id=" 17 ",
            ac_id_candidates="17, 1,17",
            portal_candidates="10.0.0.55， 10.0.0.55, 10.0.0.56",
            check_interval="30", retry_interval=15.0,
            idle_timeout="1800", idle_poll_interval="5",
        ))
        insp = g.save_config({"password": ""})  # 只提交空密码也应重写并规范化
        self.assertTrue(insp["valid"])
        out = self._read()
        self.assertEqual(out["check_interval"], 30)
        self.assertIsInstance(out["check_interval"], int)
        self.assertEqual(out["retry_interval"], 15)
        self.assertIsInstance(out["retry_interval"], int)
        self.assertEqual(out["idle_timeout"], 1800)
        self.assertIsInstance(out["idle_timeout"], int)
        self.assertEqual(out["idle_poll_interval"], 5)
        self.assertIsInstance(out["idle_poll_interval"], int)
        self.assertEqual(out["domain"], "cmcc")
        self.assertEqual(out["portal"], "10.0.0.55")
        self.assertEqual(out["ac_id"], "17")
        self.assertEqual(out["ac_id_candidates"], ["17", "1"])
        self.assertEqual(out["portal_candidates"], ["10.0.0.55", "10.0.0.56"])
        self.assertEqual(out["password"], "ExamplePass123")

    def test_save_rejects_invalid_existing_raw_unless_overridden(self):
        self._write(valid_cfg(check_interval="abc"))
        with open(self.cfg_path, "rb") as f:
            before = f.read()
        with self.assertRaises(g.ConfigError) as cm:
            g.save_config({"retry_interval": 20})
        msg = str(cm.exception)
        self.assertIn("保存失败：", msg)
        self.assertIn("config.json 的 check_interval：check_interval 必须是整数", msg)
        with open(self.cfg_path, "rb") as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(self._tmp_files(), [])
        # 本次直接覆盖坏字段即可修好
        insp = g.save_config({"check_interval": 30})
        self.assertTrue(insp["valid"])
        out = self._read()
        self.assertEqual(out["check_interval"], 30)
        self.assertIsInstance(out["check_interval"], int)

    def test_save_bad_json_and_non_dict_updates(self):
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            f.write("{ broken")
        with self.assertRaises(g.ConfigError) as cm:
            g.save_config({"check_interval": 30})
        msg = str(cm.exception)
        self.assertIn("config.json 读取失败：", msg)
        self.assertIn("请先修正或删除该文件再保存", msg)
        with open(self.cfg_path, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "{ broken")
        self.assertEqual(self._tmp_files(), [])

        self._write(valid_cfg())
        for bad in ([], None, "x", 5):
            with self.assertRaises(g.ConfigError) as cm:
                g.save_config(bad)
            self.assertEqual(str(cm.exception), "提交的配置格式不对（应为 JSON 对象）")

    def test_save_atomic_write_failure_leaves_old_file_and_no_temp(self):
        g.save_config({"username": "u1", "password": "OldPass123"})
        with open(self.cfg_path, "rb") as f:
            before = f.read()

        def boom(src, dst):
            raise OSError("disk full")

        with mock.patch.object(g.os, "replace", side_effect=boom):
            with self.assertRaises(g.ConfigError) as cm:
                g.save_config({"check_interval": 99})
        msg = str(cm.exception)
        self.assertIn("写入 config.json 失败：", msg)
        self.assertIn("disk full", msg)
        with open(self.cfg_path, "rb") as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(self._tmp_files(), [])
        json.loads(before.decode("utf-8"))
        # 失败后仍能正常保存
        insp = g.save_config({"check_interval": 99})
        self.assertTrue(insp["valid"])
        self.assertEqual(self._read()["check_interval"], 99)
        self.assertEqual(self._tmp_files(), [])

    def test_save_explicit_path_creates_directories(self):
        other = os.path.join(self.tmp, "nested", "dir", "cfg.json")
        insp = g.save_config({"username": "u1", "password": "Pass123"}, path=other)
        self.assertTrue(insp["valid"])
        self.assertEqual(insp["path"], os.path.abspath(other))
        self.assertTrue(os.path.exists(other))
        self.assertFalse(os.path.exists(self.cfg_path))
        with open(other, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f)["username"], "u1")

    def test_save_respects_env_for_validation_but_never_persists_env(self):
        self._write(valid_cfg())
        with clean_gdou_env(GDOU_CHECK_INTERVAL="99", GDOU_USERNAME="envuser",
                            GDOU_PASSWORD="EnvPass123"):
            insp = g.save_config({"check_interval": 30})
            self.assertTrue(insp["valid"])
            self.assertEqual(insp["effective"]["check_interval"], 99)
            self.assertEqual(insp["effective"]["username"], "envuser")
            self.assertEqual(insp["sources"], {"username": "env", "password": "env"})
            self.assertEqual(insp["env_overrides"],
                             ["GDOU_USERNAME", "GDOU_PASSWORD", "GDOU_CHECK_INTERVAL"])
        out = self._read()
        self.assertEqual(out["check_interval"], 30)
        self.assertEqual(out["username"], "202500000001")
        self.assertEqual(out["password"], "ExamplePass123")
        self.assertFalse(any(k.startswith("GDOU_") for k in out))

        # 环境变量里的非法值会让“保存后配置”仍无效：保存被拒绝，旧文件不动
        with clean_gdou_env(GDOU_CHECK_INTERVAL="bad"):
            with self.assertRaises(g.ConfigError) as cm:
                g.save_config({"check_interval": 35})
            self.assertIn("保存失败：环境变量 GDOU_CHECK_INTERVAL：check_interval 必须是整数",
                          str(cm.exception))
        self.assertEqual(self._read()["check_interval"], 30)


# ============================================================================
# 锁文件 / daemon_status
# ============================================================================
class LockAndStatusTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="gdou-lock-")
        self.addCleanup(self._tmp.cleanup)
        self.lock_path = os.path.join(self._tmp.name, "daemon.lock")
        p = mock.patch.object(g, "LOCK_PATH", self.lock_path)
        p.start()
        self.addCleanup(p.stop)

    def _write(self, text):
        with open(self.lock_path, "w", encoding="utf-8") as f:
            f.write(text)

    def test_no_lock_is_not_running_not_stale(self):
        self.assertEqual(g.daemon_status(), {"running": False, "stale": False})
        self.assertIsNone(g.send_daemon_command("check"))
        with self.assertRaises(ValueError) as cm:
            g.send_daemon_command("bogus")
        self.assertEqual(str(cm.exception), "unknown command: bogus")

    def test_corrupt_lock_is_stale(self):
        for text in ("not-json", "", "   ", "{}", "[1, 2]", '{"pid": 123}',
                     '{"port": "abc"}', "null"):
            with self.subTest(text=text):
                self._write(text)
                self.assertEqual(g.daemon_status(), {"running": False, "stale": True})
                self.assertIsNone(g.send_daemon_command("check"))
                self.assertIsNone(g.send_daemon_command("stop"))

    def test_json_lock_with_dead_port_is_stale(self):
        info = {"pid": 999999, "port": unused_port(), "token": "tok", "started": 1.0}
        self._write(json.dumps(info))
        self.assertEqual(g.daemon_status(), {"running": False, "stale": True})
        self.assertIsNone(g.send_daemon_command("check"))

    def test_legacy_port_lock(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)
        port = srv.getsockname()[1]
        self._write(str(port))
        try:
            self.assertEqual(g._read_lock(),
                             {"port": port, "token": "", "legacy": True, "pid": None, "started": None})
            self.assertEqual(g.daemon_status(), {"running": False, "stale": False})
            self.assertIsNone(g.send_daemon_command("check"))
            self.assertIsNone(g.send_daemon_command("reload"))
        finally:
            srv.close()
        self._write(str(port))
        self.assertEqual(g.daemon_status(), {"running": False, "stale": True})

    def test_read_lock_variants(self):
        info = {"pid": os.getpid(), "port": 43210, "token": "t", "started": 1.0}
        self._write(json.dumps(info))
        self.assertEqual(g._read_lock(), info)
        self._write("43210\n")
        self.assertEqual(g._read_lock(),
                         {"port": 43210, "token": "", "legacy": True, "pid": None, "started": None})
        self._write("junk")
        self.assertIsNone(g._read_lock())
        os.remove(self.lock_path)
        self.assertIsNone(g._read_lock())

    def test_acquire_replaces_corrupt_or_empty_stale_lock(self):
        info = {"pid": os.getpid(), "port": 5, "token": "tok", "started": 1.0}
        for text in ("", "not-json", "{}", '{"pid": 1}'):
            with self.subTest(text=text):
                self._write(text)
                self.assertTrue(g._acquire_lock(info))
                self.assertEqual(g._read_lock(), info)
                g._release_lock(info)
                self.assertFalse(os.path.exists(self.lock_path))

    def test_acquire_replaces_stale_lock_and_respects_live_owner(self):
        old = {"pid": 999999, "port": unused_port(), "token": "old", "started": 0.0}
        self._write(json.dumps(old))
        info = {"pid": os.getpid(), "port": 5, "token": "tok", "started": 1.0}
        self.assertTrue(g._acquire_lock(info))
        self.assertEqual(g._read_lock(), info)
        # owner 还活着：不抢锁、不删锁
        with mock.patch.object(g, "_lock_owner_alive", return_value=True):
            self.assertFalse(g._acquire_lock({"pid": 1, "port": 6, "token": "t2", "started": 2.0}))
        self.assertEqual(g._read_lock(), info)
        # 别人的信息 / legacy 锁：不能删
        g._release_lock({"pid": 1, "port": 6, "token": "t2", "started": 2.0})
        self.assertTrue(os.path.exists(self.lock_path))
        self._write("5555")
        g._release_lock(info)
        self.assertTrue(os.path.exists(self.lock_path))
        self.assertEqual(g._read_lock()["legacy"], True)
        # 自己的锁：能删
        self._write(json.dumps(info))
        g._release_lock(info)
        self.assertFalse(os.path.exists(self.lock_path))
        # 没有锁时释放是安全的
        g._release_lock(info)


# ============================================================================
# 控制端口 + send_daemon_command
# ============================================================================
class ControlServerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="gdou-ctl-")
        self.addCleanup(self._tmp.cleanup)
        self.lock_path = os.path.join(self._tmp.name, "daemon.lock")
        p = mock.patch.object(g, "LOCK_PATH", self.lock_path)
        p.start()
        self.addCleanup(p.stop)
        self.clock = FakeClock(mono=1000.0, wall=1700000000.0, idle=10.0)
        self.log = LogSink()
        self.cfg = valid_cfg()
        self.daemon = g.Daemon(
            self.cfg, self.log,
            idle_fn=self.clock.idle_fn, mono_fn=self.clock.mono_fn,
            wall_fn=self.clock.wall_fn, check_fn=self.clock.check,
            login_fn=self.clock.login, startup_grace=0.0)
        self.token = "test-token-0123456789abcdef"
        self.server = g._ControlServer(("127.0.0.1", 0),
                                       g._make_control_handler(self.daemon, self.token))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.05},
                                       name="test-gdou-control", daemon=True)
        self.thread.start()

        def stop_server():
            self.daemon.request_stop()
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(3.0)

        self.addCleanup(stop_server)
        self.info = {"pid": os.getpid(), "port": self.port, "token": self.token,
                     "started": self.daemon.started_at}
        self._write_lock(self.info)

    def _write_lock(self, info):
        with open(self.lock_path, "w", encoding="utf-8") as f:
            json.dump(info, f)

    def test_status_running_has_all_contract_fields(self):
        st = g.daemon_status()
        self.assertTrue(st["running"])
        self.assertNotIn("ok", st)
        self.assertEqual(set(st), {
            "running", "pid", "started_at", "config_loaded_at", "mode", "paused", "online", "phase",
            "user_active", "idle_seconds", "idle_timeout", "check_interval", "last_check_at",
            "last_check_result", "last_message", "consecutive_failures", "next_check_at",
            "username", "wifi_ssid"})
        self.assertEqual(st["pid"], os.getpid())
        self.assertEqual(st["started_at"], 1700000000.0)
        self.assertEqual(st["config_loaded_at"], 1700000000.0)
        self.assertEqual(st["mode"], "active")
        self.assertIs(st["paused"], False)
        self.assertIsNone(st["online"])
        self.assertEqual(st["phase"], "starting")
        self.assertIs(st["user_active"], True)
        self.assertIsNone(st["idle_seconds"])
        self.assertEqual(st["idle_timeout"], 1800)
        self.assertEqual(st["check_interval"], 60)
        self.assertIsNone(st["last_check_at"])
        self.assertIsNone(st["last_check_result"])
        self.assertIsInstance(st["last_message"], str)
        self.assertEqual(st["consecutive_failures"], 0)
        self.assertEqual(st["next_check_at"], 1700000000.0)
        self.assertEqual(st["username"], "202500000001")
        self.assertEqual(st["wifi_ssid"], "GDOU.NET")

    def test_http_status_and_unknown_path(self):
        st, body = raw_http(self.port, "GET", "/status", {"X-GDOU-Token": self.token})
        self.assertEqual(st, 200)
        self.assertIs(body["ok"], True)
        self.assertIs(body["running"], True)
        self.assertEqual(body["pid"], os.getpid())
        self.assertEqual(body["mode"], "active")
        st, body = raw_http(self.port, "GET", "/nope", {"X-GDOU-Token": self.token})
        self.assertEqual((st, body), (404, {"ok": False, "error": "not found"}))

    def test_send_daemon_command_reload_check_stop(self):
        r = g.send_daemon_command("reload")
        self.assertEqual(r, {"ok": True, "message": "已请求重新加载配置"})
        self.assertTrue(self.daemon.consume_reload_request())
        self.assertFalse(self.daemon.consume_reload_request())

        r = g.send_daemon_command("check", timeout=3.0)
        self.assertEqual(r, {"ok": True, "message": "已请求立即检测"})
        self.assertTrue(self.daemon.wake_event.is_set())
        self.assertTrue(self.daemon._force_due)
        self.assertLessEqual(self.daemon._next_check_mono, 1000.0)
        self.clock.advance(1, idle=11)  # t=1001
        w = self.daemon.step()
        self.assertEqual(len(self.clock.check_calls), 1)
        self.assertEqual(self.clock.check_calls[0][0], 1001.0)
        self.assertEqual(w, 60.0)
        self.assertEqual(self.daemon.snapshot()["next_check_at"], self.clock.wall + 60.0)

        r = g.send_daemon_command("stop")
        self.assertEqual(r, {"ok": True, "message": "已请求停止守护进程"})
        self.assertTrue(self.daemon.stop_event.is_set())
        self.assertTrue(self.daemon.wake_event.is_set())

    def test_wrong_or_missing_token_rejected(self):
        self.daemon._force_due = False
        st, body = raw_http(self.port, "GET", "/status", {"X-GDOU-Token": "wrong"})
        self.assertEqual(st, 403)
        self.assertEqual(body, {"ok": False, "error": "forbidden"})
        st, body = raw_http(self.port, "POST", "/cmd",
                            {"X-GDOU-Token": "wrong", "Content-Type": "application/json"},
                            json.dumps({"command": "stop"}))
        self.assertEqual(st, 403)
        self.assertEqual(body, {"ok": False, "error": "forbidden"})
        st, body = raw_http(self.port, "GET", "/status")
        self.assertEqual(st, 403)
        self.assertFalse(self.daemon.stop_event.is_set())
        self.assertFalse(self.daemon._reload_requested)
        self.assertFalse(self.daemon.wake_event.is_set())
        # _http_json 把 4xx 吞成 None；锁里写错 token 时 send_daemon_command 也失败且不改状态
        self.assertIsNone(g._http_json({"port": self.port, "token": "wrong"}, "GET", "/status"))
        self._write_lock(dict(self.info, token="wrong-token"))
        self.assertIsNone(g.send_daemon_command("check"))
        self.assertIsNone(g.send_daemon_command("stop"))
        self.assertFalse(self.daemon.stop_event.is_set())
        self.assertFalse(self.daemon._force_due)

    def test_non_loopback_host_header_rejected(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            conn.putrequest("GET", "/status", skip_host=True)
            conn.putheader("Host", "evil.example")
            conn.putheader("X-GDOU-Token", self.token)
            conn.endheaders()
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()
        self.assertEqual(resp.status, 403)
        self.assertEqual(data, {"ok": False, "error": "forbidden"})

    def test_unknown_or_malformed_command_and_path_forms(self):
        self.daemon._force_due = False
        st, body = raw_http(self.port, "POST", "/cmd",
                            {"X-GDOU-Token": self.token, "Content-Type": "application/json"},
                            json.dumps({"command": "reboot"}))
        self.assertEqual((st, body), (400, {"ok": False, "error": "unknown command"}))
        st, body = raw_http(self.port, "POST", "/cmd",
                            {"X-GDOU-Token": self.token, "Content-Type": "application/json"},
                            b"not json")
        self.assertEqual((st, body), (400, {"ok": False, "error": "unknown command"}))
        st, body = raw_http(self.port, "POST", "/cmd",
                            {"X-GDOU-Token": self.token, "Content-Type": "application/json"},
                            json.dumps({}))
        self.assertEqual((st, body), (400, {"ok": False, "error": "unknown command"}))
        self.assertFalse(self.daemon._reload_requested)
        self.assertFalse(self.daemon._force_due)
        self.assertFalse(self.daemon.stop_event.is_set())

        # 兼容直接 POST /reload /check /stop
        st, body = raw_http(self.port, "POST", "/reload", {"X-GDOU-Token": self.token}, b"")
        self.assertEqual((st, body), (200, {"ok": True, "message": "已请求重新加载配置"}))
        self.assertTrue(self.daemon._reload_requested)
        st, body = raw_http(self.port, "POST", "/check", {"X-GDOU-Token": self.token}, b"")
        self.assertEqual((st, body), (200, {"ok": True, "message": "已请求立即检测"}))
        st, body = raw_http(self.port, "POST", "/stop", {"X-GDOU-Token": self.token}, b"")
        self.assertEqual((st, body), (200, {"ok": True, "message": "已请求停止守护进程"}))
        self.assertTrue(self.daemon.stop_event.is_set())

    def test_acquire_lock_refuses_while_real_owner_is_alive(self):
        self.assertTrue(g.daemon_status()["running"])
        intruder = {"pid": os.getpid() + 1, "port": self.port, "token": "other", "started": 0.0}
        self.assertFalse(g._acquire_lock(intruder))
        self.assertEqual(g._read_lock(), self.info)

    def test_control_roundtrip_check_then_stop_running_loop(self):
        self.clock.idle = 10.0
        t = threading.Thread(target=self.daemon.run, kwargs={"reload_fn": None},
                             name="test-gdou-run", daemon=True)
        t.start()
        self.assertTrue(wait_until(lambda: len(self.clock.check_calls) >= 1),
                        "run 循环没有执行首次检测")
        time.sleep(0.05)
        self.assertEqual(len(self.clock.check_calls), 1)

        r = g.send_daemon_command("check", timeout=3.0)
        self.assertEqual(r, {"ok": True, "message": "已请求立即检测"})
        self.assertTrue(wait_until(lambda: len(self.clock.check_calls) >= 2),
                        "控制命令 check 未触发立即检测")
        self.assertEqual(len(self.clock.check_calls), 2)

        r = g.send_daemon_command("stop", timeout=3.0)
        self.assertEqual(r, {"ok": True, "message": "已请求停止守护进程"})
        t.join(3.0)
        self.assertFalse(t.is_alive(), "stop 控制命令未能结束 run 循环")
        self.assertEqual(len(self.clock.check_calls), 2)
        self.assertTrue(self.daemon.stop_event.is_set())


# ============================================================================
# 守护调度 Daemon.step（假时钟，无网络）
# ============================================================================
class DaemonStepTests(unittest.TestCase):
    def test_constants_and_default_grace(self):
        self.assertEqual((g.STARTUP_GRACE, g.WAKE_GRACE, g.GAP_TOLERANCE, g.MAX_BACKOFF),
                         (180.0, 120.0, 30.0, 300.0))
        clock = FakeClock(mono=1000.0, wall=1700000000.0, idle=10.0)
        d, log = make_daemon(clock, startup_grace=None)
        self.assertEqual(d.startup_grace, 180.0)
        self.assertEqual(d._active_until, 1180.0)
        snap = d.snapshot()
        self.assertEqual(set(snap), {
            "pid", "started_at", "config_loaded_at", "mode", "paused", "online", "phase",
            "user_active", "idle_seconds", "idle_timeout", "check_interval", "last_check_at",
            "last_check_result", "last_message", "consecutive_failures", "next_check_at",
            "username", "wifi_ssid"})
        self.assertEqual(snap["pid"], os.getpid())
        self.assertEqual(snap["started_at"], 1700000000.0)
        self.assertEqual(snap["config_loaded_at"], 1700000000.0)
        self.assertEqual(snap["mode"], "active")
        self.assertIs(snap["paused"], False)
        self.assertIs(snap["user_active"], True)
        self.assertIsNone(snap["online"])
        self.assertEqual(snap["phase"], "starting")
        self.assertIsNone(snap["idle_seconds"])
        self.assertIsNone(snap["last_check_at"])
        self.assertIsNone(snap["last_check_result"])
        self.assertEqual(snap["last_message"], "守护进程已启动，等待首次检测")
        self.assertEqual(snap["consecutive_failures"], 0)
        self.assertEqual(snap["idle_timeout"], 1800)
        self.assertEqual(snap["check_interval"], 60)
        self.assertEqual(snap["next_check_at"], 1700000000.0)
        self.assertEqual(snap["username"], "202500000001")
        self.assertEqual(snap["wifi_ssid"], "GDOU.NET")
        self.assertEqual(clock.check_calls, [])
        self.assertEqual(clock.login_calls, [])

    def test_startup_grace_active_even_when_idle_then_pauses_after_grace(self):
        # 老 smoke step3 场景的正确版本：t=0 就 idle=5000（远超 1800），但 180s 启动宽限内仍检测
        clock = FakeClock(mono=1000.0, wall=1700000000.0, idle=5000.0)
        d, log = make_daemon(clock, startup_grace=None)  # 默认 180s
        w = d.step()
        self.assertEqual(w, 60.0)  # 下一次检查 1060 早于宽限结束 1180
        self.assertEqual(len(clock.check_calls), 1)
        self.assertEqual(len(clock.login_calls), 1)
        snap = d.snapshot()
        self.assertEqual(snap["mode"], "active")
        self.assertIs(snap["paused"], False)
        self.assertEqual(snap["phase"], "online")
        self.assertIs(snap["online"], True)
        self.assertEqual(snap["last_check_result"], "login_ok")
        self.assertEqual(snap["next_check_at"], 1700000060.0)
        self.assertEqual(snap["idle_seconds"], 5000.0)

        clock.advance(60, idle=5060)  # t=1060
        self.assertEqual(d.step(), 60.0)
        self.assertEqual(len(clock.check_calls), 2)
        self.assertEqual(d.snapshot()["last_check_result"], "online")

        clock.advance(60, idle=5120)  # t=1120
        self.assertEqual(d.step(), 60.0)  # 下一次 1180 恰在宽限结束
        self.assertEqual(len(clock.check_calls), 3)
        snap = d.snapshot()
        self.assertEqual(snap["mode"], "active")
        self.assertEqual(snap["next_check_at"], 1700000180.0)

        clock.advance(60, idle=5180)  # t=1180：宽限结束且 idle>=1800 → idle
        self.assertEqual(d.step(), 5.0)  # idle_poll_interval
        self.assertEqual(len(clock.check_calls), 3)
        self.assertEqual(len(clock.login_calls), 1)
        snap = d.snapshot()
        self.assertEqual(snap["mode"], "idle")
        self.assertEqual(snap["phase"], "idle")
        self.assertIs(snap["paused"], True)
        self.assertIs(snap["user_active"], False)
        self.assertIsNone(snap["next_check_at"])
        self.assertEqual(snap["idle_seconds"], 5180.0)
        self.assertEqual(snap["idle_timeout"], 1800)
        self.assertIn("暂停网络检测", snap["last_message"])
        self.assertTrue(log.has("暂停网络检测"))

        # idle 期间不再调用 check_fn/login_fn
        for i in range(20):
            clock.advance(5, idle=5185 + 5 * i)
            self.assertEqual(d.step(), 5.0)
        self.assertEqual(len(clock.check_calls), 3)
        self.assertEqual(len(clock.login_calls), 1)
        self.assertEqual(d.snapshot()["mode"], "idle")
        self.assertEqual([t for t, _ in clock.check_calls], [1000.0, 1060.0, 1120.0])

    def test_idle_to_active_resumes_and_checks_immediately(self):
        clock = FakeClock(mono=1000.0, wall=1700000000.0, idle=3600.0)
        d, log = make_daemon(clock, startup_grace=0.0)
        # 首次 step 由构造函数 _force_due 驱动，做完一次检测后因 idle 立刻转入 idle 轮询
        self.assertEqual(d.step(), 5.0)
        self.assertEqual(len(clock.check_calls), 1)
        self.assertEqual(len(clock.login_calls), 1)
        self.assertEqual(d.snapshot()["mode"], "active")  # forced 路径当步仍标 active

        clock.advance(5, idle=3605)  # t=1005
        self.assertEqual(d.step(), 5.0)
        self.assertEqual(len(clock.check_calls), 1)
        snap = d.snapshot()
        self.assertEqual(snap["mode"], "idle")
        self.assertIs(snap["paused"], True)
        self.assertEqual(snap["phase"], "idle")
        self.assertIsNone(snap["next_check_at"])
        self.assertIn("暂停网络检测", snap["last_message"])

        for i in range(10):
            clock.advance(5, idle=3610 + 5 * i)
            self.assertEqual(d.step(), 5.0)
        self.assertEqual(len(clock.check_calls), 1)
        self.assertEqual(len(clock.login_calls), 1)
        self.assertEqual(d.snapshot()["mode"], "idle")

        # 键鼠回来（idle=0），只过了 1 秒（不是睡眠 gap）：立即 due 并检测
        clock.advance(1, idle=0)  # t=1066? 1005+50=1055, +1=1056
        t_resume = clock.mono
        w = d.step()
        self.assertEqual(w, 60.0)
        self.assertEqual(len(clock.check_calls), 2)
        self.assertEqual(clock.check_calls[-1][0], t_resume)
        self.assertEqual(len(clock.login_calls), 1)  # 已在线，只探测不重复登录
        snap = d.snapshot()
        self.assertEqual(snap["mode"], "active")
        self.assertIs(snap["paused"], False)
        self.assertIs(snap["user_active"], True)
        self.assertEqual(snap["phase"], "online")
        self.assertEqual(snap["last_check_result"], "online")
        self.assertEqual(snap["last_check_at"], clock.wall)
        self.assertEqual(snap["next_check_at"], clock.wall + 60.0)
        self.assertEqual(snap["idle_seconds"], 0.0)
        self.assertTrue(log.has("检测到键鼠操作，恢复网络检测"))
        self.assertTrue(log.has("已恢复操作，立即重新检测"))

        # 恢复后按 check_interval 正常检查
        clock.advance(60, idle=60)  # t_resume+60
        self.assertEqual(d.step(), 60.0)
        self.assertEqual(len(clock.check_calls), 3)
        self.assertEqual(clock.check_calls[-1][0], t_resume + 60)

    def test_idle_timeout_zero_never_pauses(self):
        clock = FakeClock(mono=1000.0, wall=1700000000.0, idle=99999.0)
        d, log = make_daemon(clock, startup_grace=0.0, idle_timeout=0)
        self.assertEqual(d.step(), 60.0)
        self.assertEqual(len(clock.check_calls), 1)
        clock.advance(60, idle=100059)
        self.assertEqual(d.step(), 60.0)
        self.assertEqual(len(clock.check_calls), 2)
        snap = d.snapshot()
        self.assertEqual(snap["mode"], "active")
        self.assertIs(snap["paused"], False)
        self.assertIsNotNone(snap["next_check_at"])
        self.assertEqual(snap["idle_timeout"], 0)
        clock.advance(1, idle=100060)
        self.assertEqual(d.step(), 59.0)
        self.assertEqual(len(clock.check_calls), 2)

    def test_failure_backoff_grows_and_caps_at_300_then_success_resets(self):
        clock = FakeClock(mono=1000.0, wall=1700000000.0, idle=10.0)
        clock.online = False
        clock.login_ok = False
        d, log = make_daemon(clock, startup_grace=0.0, retry_interval=15, check_interval=60)
        waits = []
        for i in range(1, 26):
            w = d.step()
            waits.append(w)
            self.assertEqual(w, float(min(15 * i, 300)), "第 %d 次失败后的等待" % i)
            self.assertEqual(len(clock.check_calls), i)
            self.assertEqual(len(clock.login_calls), i)
            snap = d.snapshot()
            self.assertEqual(snap["consecutive_failures"], i)
            self.assertEqual(snap["last_check_result"], "login_failed")
            self.assertEqual(snap["phase"], "offline")
            self.assertIs(snap["online"], False)
            self.assertEqual(snap["next_check_at"], clock.wall + w)
            self.assertEqual(snap["mode"], "active")
            clock.advance(w, idle=10)
        self.assertEqual(waits[:7], [15.0, 30.0, 45.0, 60.0, 75.0, 90.0, 105.0])
        self.assertEqual(waits[19], 300.0)   # 15*20=300
        self.assertEqual(waits[20:], [300.0] * 5)  # 15*21 起封顶 300
        self.assertTrue(log.has("认证未成功，15 秒后重试（连续第 1 次）"))
        self.assertTrue(log.has("认证未成功，300 秒后重试（连续第 25 次）"))
        self.assertEqual(d.snapshot()["next_check_at"], clock.wall)

        # 成功一次：清零失败计数，next = now + check_interval
        clock.online = True
        clock.advance(300, idle=10)
        w = d.step()
        self.assertEqual(w, 60.0)
        self.assertEqual(len(clock.check_calls), 26)
        self.assertEqual(len(clock.login_calls), 25)  # 在线时只探测，不登录
        snap = d.snapshot()
        self.assertEqual(snap["consecutive_failures"], 0)
        self.assertEqual(snap["last_check_result"], "online")
        self.assertEqual(snap["phase"], "online")
        self.assertIs(snap["online"], True)
        self.assertEqual(snap["next_check_at"], clock.wall + 60.0)
        clock.advance(60, idle=10)
        self.assertEqual(d.step(), 60.0)
        self.assertEqual(d.snapshot()["consecutive_failures"], 0)

    def test_success_and_login_timing(self):
        clock = FakeClock(mono=1000.0, wall=1700000000.0, idle=10.0)
        clock.online = False
        clock.login_ok = True
        d, log = make_daemon(clock, startup_grace=0.0, check_interval=45, retry_interval=20)
        w = d.step()
        self.assertEqual(w, 45.0)
        self.assertEqual(len(clock.check_calls), 1)
        self.assertEqual(len(clock.login_calls), 1)
        snap = d.snapshot()
        self.assertEqual(snap["last_check_result"], "login_ok")
        self.assertEqual(snap["phase"], "online")
        self.assertIs(snap["online"], True)
        self.assertEqual(snap["last_check_at"], 1700000000.0)
        self.assertEqual(snap["next_check_at"], 1700000045.0)
        self.assertEqual(snap["consecutive_failures"], 0)
        self.assertIn("认证成功", snap["last_message"])

        clock.advance(45, idle=55)  # t=1045，已在线：只 check，不再 login
        w = d.step()
        self.assertEqual(w, 45.0)
        self.assertEqual(len(clock.check_calls), 2)
        self.assertEqual(len(clock.login_calls), 1)
        snap = d.snapshot()
        self.assertEqual(snap["last_check_result"], "online")
        self.assertEqual(snap["last_check_at"], 1700000045.0)
        self.assertEqual(snap["next_check_at"], 1700000090.0)
        self.assertEqual(snap["phase"], "online")

        clock.advance(45, idle=100)  # t=1090，掉线后重新认证成功
        clock.online = False
        clock.login_ok = True
        w = d.step()
        self.assertEqual(w, 45.0)
        self.assertEqual(len(clock.check_calls), 3)
        self.assertEqual(len(clock.login_calls), 2)
        snap = d.snapshot()
        self.assertEqual(snap["last_check_result"], "login_ok")
        self.assertEqual(snap["last_check_at"], 1700000090.0)
        self.assertEqual(snap["next_check_at"], 1700000135.0)
        self.assertEqual(snap["consecutive_failures"], 0)

    def test_sleep_gap_when_active_triggers_immediate_check_and_wake_grace(self):
        clock = FakeClock(mono=1000.0, wall=1700000000.0, idle=10.0)
        d, log = make_daemon(clock, startup_grace=0.0, idle_timeout=1800)
        self.assertEqual(d.step(), 60.0)  # t=1000, check 1
        self.assertEqual(len(clock.check_calls), 1)

        # 模拟合盖睡眠 1 小时：mono/wall 跳过 3600s，键鼠 idle 仍是 10s（刚醒来就动了鼠标）
        clock.mono += 3600
        clock.wall += 3600
        w = d.step()  # t=4600，gap=3600 > last_wait(60)+30 → 睡眠恢复
        self.assertEqual(w, 60.0)
        self.assertEqual(len(clock.check_calls), 2)
        self.assertEqual(clock.check_calls[-1][0], 4600.0)
        self.assertEqual(len(clock.login_calls), 1)
        self.assertTrue(log.has("检测到系统睡眠后恢复"))
        snap = d.snapshot()
        self.assertEqual(snap["mode"], "active")
        self.assertEqual(snap["last_check_result"], "online")
        self.assertEqual(snap["last_check_at"], 1700003600.0)
        self.assertEqual(snap["next_check_at"], 1700003660.0)

        # 醒来后 10 秒又走开（idle=5000）：wake grace 120s 内保持 active，不立刻暂停
        clock.advance(10, idle=5000)  # t=4610
        w = d.step()
        self.assertEqual(w, 50.0)  # 到 next_check=4660；且 active_until=4720 还剩 110s，取 50
        self.assertEqual(len(clock.check_calls), 2)
        snap = d.snapshot()
        self.assertEqual(snap["mode"], "active")
        self.assertIs(snap["paused"], False)
        self.assertIs(snap["user_active"], True)
        self.assertEqual(snap["idle_seconds"], 5000.0)
        self.assertEqual(snap["next_check_at"], 1700003660.0)

        clock.advance(50, idle=5050)  # t=4660，仍在 wake grace 内 → 照常检查
        w = d.step()
        self.assertEqual(w, 60.0)
        self.assertEqual(len(clock.check_calls), 3)
        self.assertEqual(clock.check_calls[-1][0], 4660.0)
        self.assertEqual(d.snapshot()["mode"], "active")

        clock.advance(60, idle=5110)  # t=4720 = 4600+120，wake grace 结束且仍 idle → 暂停
        w = d.step()
        self.assertEqual(w, 5.0)
        self.assertEqual(len(clock.check_calls), 3)
        snap = d.snapshot()
        self.assertEqual(snap["mode"], "idle")
        self.assertIs(snap["paused"], True)
        self.assertIsNone(snap["next_check_at"])
        self.assertIn("暂停网络检测", snap["last_message"])
        self.assertEqual([t for t, _ in clock.check_calls], [1000.0, 4600.0, 4660.0])

    def test_sleep_while_idle_no_checks_then_user_return_checks_immediately(self):
        clock = FakeClock(mono=1000.0, wall=1700000000.0, idle=3600.0)
        d, log = make_daemon(clock, startup_grace=0.0)
        self.assertEqual(d.step(), 5.0)  # 首次 forced：check 1 → 立刻 idle 轮询
        clock.advance(5, idle=3605)  # t=1005
        self.assertEqual(d.step(), 5.0)
        self.assertEqual(d.snapshot()["mode"], "idle")
        self.assertEqual(len(clock.check_calls), 1)

        # 人在离开状态（idle 很久）下合盖睡了 1 小时：醒来仍没人动键鼠 → 不检测
        clock.advance(3600, idle=7205)  # t=4605
        self.assertEqual(d.step(), 5.0)
        self.assertEqual(d.snapshot()["mode"], "idle")
        self.assertEqual(len(clock.check_calls), 1)
        self.assertEqual(len(clock.login_calls), 1)

        # 用户回来动了一下鼠标：立即检测（不等到下一个 check_interval）
        clock.advance(1, idle=0)  # t=4606
        w = d.step()
        self.assertEqual(w, 60.0)
        self.assertEqual(len(clock.check_calls), 2)
        self.assertEqual(clock.check_calls[-1][0], 4606.0)
        self.assertEqual(len(clock.login_calls), 1)
        snap = d.snapshot()
        self.assertEqual(snap["mode"], "active")
        self.assertIs(snap["paused"], False)
        self.assertEqual(snap["last_check_result"], "online")
        self.assertEqual(snap["last_check_at"], 1700003606.0)
        self.assertEqual(snap["next_check_at"], 1700003666.0)
        self.assertTrue(log.has("检测到键鼠操作，恢复网络检测"))

    def test_request_check_when_idle_forces_exactly_one_check(self):
        clock = FakeClock(mono=1000.0, wall=1700000000.0, idle=5000.0)
        d, log = make_daemon(clock, startup_grace=0.0)
        self.assertEqual(d.step(), 5.0)  # 初始 forced check → t=1000
        clock.advance(5, idle=5005)  # t=1005
        self.assertEqual(d.step(), 5.0)
        self.assertEqual(len(clock.check_calls), 1)
        self.assertEqual(d.snapshot()["mode"], "idle")
        self.assertFalse(d.wake_event.is_set())

        clock.advance(5, idle=5010)  # t=1010
        d.request_check()
        self.assertTrue(d.wake_event.is_set())
        self.assertIsNone(d.snapshot()["next_check_at"])  # 请求本身不改状态

        clock.advance(5, idle=5015)  # t=1015
        w = d.step()
        self.assertEqual(w, 5.0)
        self.assertEqual(len(clock.check_calls), 2)
        self.assertEqual(clock.check_calls[-1][0], 1015.0)
        self.assertEqual(len(clock.login_calls), 1)

        # 只强制这一次；没有键鼠输入的话，下一步回到 idle，不再重复检测
        clock.advance(5, idle=5020)  # t=1020
        self.assertEqual(d.step(), 5.0)
        self.assertEqual(len(clock.check_calls), 2)
        snap = d.snapshot()
        self.assertEqual(snap["mode"], "idle")
        self.assertIs(snap["paused"], True)
        self.assertIsNone(snap["next_check_at"])
        for i in range(10):
            clock.advance(5, idle=5025 + 5 * i)
            self.assertEqual(d.step(), 5.0)
        self.assertEqual(len(clock.check_calls), 2)
        self.assertEqual(d.snapshot()["mode"], "idle")
        self.assertEqual([t for t, _ in clock.check_calls], [1000.0, 1015.0])

    def test_request_check_when_active_runs_now_and_recomputes_next(self):
        clock = FakeClock(mono=1000.0, wall=1700000000.0, idle=10.0)
        d, log = make_daemon(clock, startup_grace=0.0, check_interval=60)
        self.assertEqual(d.step(), 60.0)  # t=1000 → next=1060
        clock.advance(10, idle=20)  # t=1010
        d.request_check()
        self.assertTrue(d.wake_event.is_set())
        w = d.step()
        self.assertEqual(w, 60.0)
        self.assertEqual(len(clock.check_calls), 2)
        self.assertEqual(clock.check_calls[-1][0], 1010.0)
        snap = d.snapshot()
        self.assertEqual(snap["last_check_at"], 1700000010.0)
        self.assertEqual(snap["next_check_at"], 1700000070.0)
        clock.advance(5, idle=25)  # t=1015：还没到 1070
        self.assertEqual(d.step(), 55.0)
        self.assertEqual(len(clock.check_calls), 2)
        # 再来一次：立刻检测
        clock.advance(1, idle=26)  # t=1016
        d.request_check()
        self.assertEqual(d.step(), 60.0)
        self.assertEqual(len(clock.check_calls), 3)
        self.assertEqual(clock.check_calls[-1][0], 1016.0)
        self.assertEqual(d.snapshot()["next_check_at"], 1700000076.0)

    def test_configure_reloads_cfg_and_clears_failures(self):
        clock = FakeClock(mono=1000.0, wall=1700000000.0, idle=10.0)
        d, log = make_daemon(clock, startup_grace=0.0, check_interval=60, retry_interval=15)
        # t=1000 成功登录
        self.assertEqual(d.step(), 60.0)

        # t=1060 失败一次（fails=1, next wait=15）
        clock.advance(60, idle=70)
        clock.online = False
        clock.login_ok = False
        self.assertEqual(d.step(), 15.0)
        snap = d.snapshot()
        self.assertEqual(snap["consecutive_failures"], 1)
        self.assertEqual(snap["last_check_result"], "login_failed")
        self.assertEqual(snap["config_loaded_at"], 1700000000.0)
        self.assertEqual(snap["username"], "202500000001")

        # 模拟 run 循环收到 reload 请求 → consume → configure(新配置)
        clock.advance(5, idle=75)  # t=1065, wall=1700000005
        d.request_reload()
        self.assertTrue(d.wake_event.is_set())
        self.assertTrue(d.consume_reload_request())
        self.assertFalse(d.consume_reload_request())

        new_cfg = valid_cfg(username="newuser", check_interval=30, retry_interval=7,
                            idle_timeout=900, idle_poll_interval=2)
        d.configure(new_cfg)
        snap = d.snapshot()
        self.assertEqual(snap["config_loaded_at"], 1700000065.0)
        self.assertEqual(snap["username"], "newuser")
        self.assertEqual(snap["check_interval"], 30)
        self.assertEqual(snap["idle_timeout"], 900)
        self.assertEqual(snap["consecutive_failures"], 0)
        self.assertIsNone(snap["online"])
        self.assertEqual(snap["last_message"], "配置已更新，立即重新检测")

        # 下一步立刻检测；仍失败，退避按新 retry_interval=7：7, 14, 21（不是旧 15 的倍数）
        self.assertEqual(d.step(), 7.0)  # t=1065, 第 1 次失败
        self.assertEqual(clock.check_calls[-1][0], 1065.0)
        self.assertEqual(d.snapshot()["next_check_at"], 1700000072.0)
        self.assertEqual(d.snapshot()["consecutive_failures"], 1)
        clock.advance(7, idle=82)  # t=1072
        self.assertEqual(d.step(), 14.0)
        clock.advance(14, idle=96)  # t=1086
        self.assertEqual(d.step(), 21.0)
        snap = d.snapshot()
        self.assertEqual(snap["consecutive_failures"], 3)
        self.assertEqual(snap["check_interval"], 30)
        self.assertEqual(snap["next_check_at"], 1700000107.0)
        self.assertEqual(len(clock.check_calls), 5)

        # 新的 idle_timeout=900 与 idle_poll_interval=2 生效（旧值是 1800/5）
        clock.advance(21, idle=1000)  # t=1107
        w = d.step()
        self.assertEqual(w, 2.0)
        self.assertEqual(len(clock.check_calls), 5)  # 已 idle：不检测
        snap = d.snapshot()
        self.assertEqual(snap["mode"], "idle")
        self.assertIs(snap["paused"], True)
        self.assertIsNone(snap["next_check_at"])
        self.assertEqual(snap["idle_timeout"], 900)
        self.assertEqual(snap["check_interval"], 30)


# ============================================================================
# run 循环与 stop / reload
# ============================================================================
class DaemonRunLoopTests(unittest.TestCase):
    def _start(self, d, **run_kw):
        t = threading.Thread(target=lambda: d.run(**run_kw), name="test-gdou-run", daemon=True)
        t.start()

        def finish():
            d.request_stop()
            t.join(3.0)

        self.addCleanup(finish)
        return t

    def test_run_checks_once_then_waits_and_stops(self):
        clock = FakeClock(mono=1000.0, wall=1700000000.0, idle=10.0)
        d, log = make_daemon(clock, startup_grace=0.0)
        t = self._start(d)
        self.assertTrue(wait_until(lambda: len(clock.check_calls) >= 1), "run 未执行首次检测")
        time.sleep(0.05)
        self.assertEqual(len(clock.check_calls), 1)  # 下次要等 60s，不会立刻重复
        self.assertTrue(t.is_alive())
        d.request_stop()
        t.join(3.0)
        self.assertFalse(t.is_alive())
        self.assertTrue(d.stop_event.is_set())
        self.assertEqual(len(clock.check_calls), 1)

    def test_run_returns_immediately_if_stop_already_requested(self):
        clock = FakeClock()
        d, log = make_daemon(clock, startup_grace=0.0)
        d.request_stop()
        started = time.monotonic()
        d.run()
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(clock.check_calls, [])
        self.assertEqual(clock.login_calls, [])

    def test_run_reloads_new_config_and_checks_immediately(self):
        clock = FakeClock(mono=1000.0, wall=1700000000.0, idle=10.0)
        d, log = make_daemon(clock, startup_grace=0.0, check_interval=60, username="olduser")
        new_cfg = valid_cfg(username="newuser", check_interval=30, idle_timeout=900,
                            idle_poll_interval=2)
        calls = {"reload": 0}

        def reload_fn():
            calls["reload"] += 1
            return new_cfg

        t = self._start(d, reload_fn=reload_fn)
        self.assertTrue(wait_until(lambda: len(clock.check_calls) >= 1))
        time.sleep(0.05)
        self.assertEqual(d.snapshot()["username"], "olduser")

        clock.advance(5, idle=20)  # t=1005, wall=1700000005
        d.request_reload()
        self.assertTrue(wait_until(
            lambda: len(clock.check_calls) >= 2 and d.snapshot()["next_check_at"] == 1700000035.0),
            "reload 后没有立即按新配置检测并排下一次")
        snap = d.snapshot()
        self.assertEqual(calls["reload"], 1)
        self.assertEqual(snap["username"], "newuser")
        self.assertEqual(snap["config_loaded_at"], 1700000005.0)
        self.assertEqual(snap["check_interval"], 30)
        self.assertEqual(snap["idle_timeout"], 900)
        self.assertEqual(snap["last_check_result"], "online")
        self.assertEqual(snap["last_check_at"], 1700000005.0)
        self.assertEqual(snap["next_check_at"], 1700000035.0)
        self.assertEqual([c[0] for c in clock.check_calls], [1000.0, 1005.0])
        self.assertTrue(log.has("配置已重新加载，立即重新检测"))
        time.sleep(0.05)
        self.assertEqual(len(clock.check_calls), 2)  # 只补检一次
        d.request_stop()
        t.join(3.0)
        self.assertFalse(t.is_alive())

    def test_run_reload_failure_keeps_old_config_and_loop_continues(self):
        clock = FakeClock(mono=1000.0, wall=1700000000.0, idle=10.0)
        d, log = make_daemon(clock, startup_grace=0.0, check_interval=60, username="olduser")
        calls = {"reload": 0}

        def bad_reload():
            calls["reload"] += 1
            raise g.ConfigError("缺少必填项：username")

        t = self._start(d, reload_fn=bad_reload)
        self.assertTrue(wait_until(lambda: len(clock.check_calls) >= 1))
        time.sleep(0.05)
        clock.advance(5, idle=20)  # t=1005
        d.request_reload()
        self.assertTrue(wait_until(lambda: log.has("重新加载配置失败")))
        self.assertTrue(wait_until(lambda: d.snapshot()["next_check_at"] == 1700000060.0),
                        "reload 失败后应继续按旧节奏等待（下一次 1060）")
        snap = d.snapshot()
        self.assertEqual(calls["reload"], 1)  # 失败不自动重试
        self.assertEqual(snap["username"], "olduser")
        self.assertEqual(snap["check_interval"], 60)
        self.assertEqual(snap["config_loaded_at"], 1700000000.0)
        self.assertEqual(snap["mode"], "active")
        self.assertEqual(snap["phase"], "online")
        self.assertEqual(len(clock.check_calls), 1)
        self.assertTrue(log.has("重新加载配置失败，继续使用当前配置：缺少必填项：username"))
        self.assertTrue(log.has("配置已重新加载，立即重新检测") is False)
        self.assertTrue(t.is_alive())

        # 循环还活着：手动强制检测能立刻执行，并按旧 check_interval 排下一次
        d.request_check()
        self.assertTrue(wait_until(
            lambda: len(clock.check_calls) >= 2 and d.snapshot()["next_check_at"] == 1700000065.0),
            "reload 失败后 run 循环没有继续响应 request_check")
        self.assertEqual(calls["reload"], 1)
        self.assertEqual(d.snapshot()["username"], "olduser")
        d.request_stop()
        t.join(3.0)
        self.assertFalse(t.is_alive())

    def test_run_logs_step_exception_and_keeps_running(self):
        clock = FakeClock(mono=1000.0, wall=1700000000.0, idle=10.0)
        d, log = make_daemon(clock, startup_grace=0.0)
        orig_step = d.step
        state = {"failed": False}

        def flaky():
            if not state["failed"]:
                state["failed"] = True
                raise RuntimeError("模拟调度异常")
            return orig_step()

        d.step = flaky
        t = self._start(d)
        self.assertTrue(wait_until(lambda: log.has("调度循环出错")), "step 异常没有被记录")
        self.assertTrue(log.has("RuntimeError: 模拟调度异常"))
        self.assertTrue(t.is_alive(), "step 异常后 run 循环不应退出")
        time.sleep(0.05)
        self.assertEqual(len(clock.check_calls), 0)  # 异常后等待 10s，未丢循环
        d.request_check()  # 唤醒后继续正常调度
        self.assertTrue(wait_until(lambda: len(clock.check_calls) >= 1))
        self.assertTrue(t.is_alive())
        d.request_stop()
        t.join(3.0)
        self.assertFalse(t.is_alive())


# ============================================================================
# 真实 get_idle_seconds / CLI 冒烟（不联网）
# ============================================================================
class MiscAndCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="gdou-cli-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name
        self.cfg_path = os.path.join(self.tmp, "config.json")
        self.lock_path = os.path.join(self.tmp, "daemon.lock")
        self.log_dir = os.path.join(self.tmp, "logs")
        self.log_path = os.path.join(self.log_dir, "gdou_login.log")
        for name in ("CONFIG_PATH", "LOCK_PATH", "LOG_DIR", "LOG_PATH"):
            p = mock.patch.object(g, name, getattr(self, {"CONFIG_PATH": "cfg_path", "LOCK_PATH": "lock_path", "LOG_DIR": "log_dir", "LOG_PATH": "log_path"}[name]))
            p.start()
            self.addCleanup(p.stop)
        e = clean_gdou_env()
        e.start()
        self.addCleanup(e.stop)

    def _write_cfg(self):
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            json.dump(valid_cfg(), f, ensure_ascii=False)

    def test_get_idle_seconds_real_call_on_windows(self):
        v = g.get_idle_seconds()  # 真机调用一次 Win32 GetLastInputInfo
        if os.name == "nt":
            self.assertIsInstance(v, (int, float))
            self.assertGreaterEqual(v, 0.0)
            self.assertLess(v, 86400.0 * 7)
        else:
            self.assertIsNone(v)

    def test_cli_help_in_process_exits_zero_without_side_effects(self):
        buf = io.StringIO()
        with mock.patch.object(g, "Log", side_effect=AssertionError("--help 不应创建日志")), \
                mock.patch.object(g, "load_config", side_effect=AssertionError("--help 不应读配置")):
            with redirect_stdout(buf):
                with self.assertRaises(SystemExit) as cm:
                    g.main(["--help"])
        self.assertEqual(cm.exception.code, 0)
        out = buf.getvalue()
        for flag in ("--daemon", "--once", "--force", "--probe", "--status", "--wifi",
                     "--logout", "--open-portal", "--no-echo"):
            self.assertIn(flag, out)

    def test_cli_help_subprocess(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GDOU_")}
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", os.path.join(ROOT, "gdou_login.py"), "--help"],
            cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--daemon", proc.stdout)
        self.assertIn("--status", proc.stdout)
        self.assertIn("--no-echo", proc.stdout)
        self.assertIn("--open-portal", proc.stdout)

    def test_main_invalid_config_returns_2_without_network(self):
        buf = io.StringIO()
        with mock.patch.object(g, "internet_ok", side_effect=AssertionError("不应联网")), \
                mock.patch.object(g, "login_once", side_effect=AssertionError("不应登录")), \
                mock.patch.object(g, "run_daemon", side_effect=AssertionError("不应进入守护")):
            with redirect_stdout(buf):
                rc = g.main([])
        out = buf.getvalue()
        self.assertEqual(rc, 2)
        self.assertIn("配置无效：缺少必填项：username、password", out)
        self.assertIn("打开控制台.bat", out)
        self.assertTrue(os.path.exists(self.log_path))
        with open(self.log_path, "r", encoding="utf-8") as f:
            text = f.read()
        self.assertIn("[ERROR] 配置无效：缺少必填项：username、password", text)

    def test_main_once_online_skips_login(self):
        self._write_cfg()
        buf = io.StringIO()
        with mock.patch.object(g, "internet_ok", return_value=True), \
                mock.patch.object(g, "login_once", side_effect=AssertionError("已联网不应登录")):
            with redirect_stdout(buf):
                rc = g.main(["--once"])
        self.assertEqual(rc, 0)
        self.assertIn("当前已联网，无需认证", buf.getvalue())

    def test_main_once_offline_calls_login_and_maps_result(self):
        self._write_cfg()
        calls = []

        def fake_login(cfg, log, verbose=False):
            calls.append((cfg["username"], verbose))
            return True

        with mock.patch.object(g, "internet_ok", return_value=False), \
                mock.patch.object(g, "login_once", side_effect=fake_login):
            with redirect_stdout(io.StringIO()):
                rc = g.main(["--once"])
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [("202500000001", True)])

        calls.clear()

        def fake_login_fail(cfg, log, verbose=False):
            calls.append((cfg["username"], verbose))
            return False

        with mock.patch.object(g, "internet_ok", return_value=False), \
                mock.patch.object(g, "login_once", side_effect=fake_login_fail):
            with redirect_stdout(io.StringIO()):
                rc = g.main(["--once"])
        self.assertEqual(rc, 1)
        self.assertEqual(calls, [("202500000001", True)])

    def test_main_once_force_skips_online_precheck(self):
        self._write_cfg()
        with mock.patch.object(g, "internet_ok", side_effect=AssertionError("--force 不应预检外网")), \
                mock.patch.object(g, "login_once", return_value=False) as login_mock:
            with redirect_stdout(io.StringIO()):
                rc = g.main(["--once", "--force"])
        self.assertEqual(rc, 1)
        login_mock.assert_called_once()
        self.assertTrue(login_mock.call_args.kwargs.get("verbose"))

    def test_main_status_offline_and_stale_lock_note(self):
        buf = io.StringIO()
        with mock.patch.object(g, "internet_ok", return_value=False):
            with redirect_stdout(buf):
                rc = g.main(["--status"])
        self.assertEqual(rc, 1)
        out = buf.getvalue()
        self.assertIn("未联网（需要认证）", out)
        self.assertIn("守护进程：未运行", out)
        self.assertNotIn("失效的锁文件", out)

        with open(self.lock_path, "w", encoding="utf-8") as f:
            f.write("corrupt-lock")
        buf = io.StringIO()
        with mock.patch.object(g, "internet_ok", return_value=False):
            with redirect_stdout(buf):
                rc = g.main(["--status"])
        self.assertEqual(rc, 1)
        out = buf.getvalue()
        self.assertIn("守护进程：未运行（发现失效的锁文件，可忽略）", out)

        buf = io.StringIO()
        with mock.patch.object(g, "internet_ok", return_value=True):
            with redirect_stdout(buf):
                rc = g.main(["--status"])
        self.assertEqual(rc, 0)
        self.assertIn("已联网（无需认证）", buf.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
