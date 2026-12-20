#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""配置读取 / 环境变量覆盖 / 校验 / 保存 的离线单元测试。

全部在临时目录里操作，运行前清空 GDOU_* 环境变量（结束后恢复），
绝不读取或改写项目里真实的 config.json，也不联网。
用 \`python -m unittest discover -s tests -v\` 或 \`python tests/test_config.py\` 运行。
"""
import copy
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import gdou_login as app  # noqa: E402

INSPECT_KEYS = {"path", "exists", "file_error", "effective", "sources", "env_overrides",
                "env", "missing_env", "missing_fields", "errors", "valid"}
EFFECTIVE_KEYS = {"username", "domain", "portal", "ac_id", "wifi_ssid",
                  "check_interval", "retry_interval", "idle_timeout",
                  "idle_poll_interval", "password_set",
                  "ac_id_candidates", "portal_candidates"}
CREDS = {"username": "20230001", "password": "ExamplePass123"}


class ConfigTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="gdou-config-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

        # 清空（并最终恢复）进程里可能存在的 GDOU_* 环境变量，避免环境污染。
        self._saved_gdou_env = {k: v for k, v in os.environ.items()
                                if k.upper().startswith("GDOU_")}
        for k in list(os.environ):
            if k.upper().startswith("GDOU_"):
                del os.environ[k]
        self.addCleanup(self._restore_env)

        # 有些用例会临时改 CONFIG_PATH；一定还原。
        self._saved_config_path = app.CONFIG_PATH
        self.addCleanup(setattr, app, "CONFIG_PATH", self._saved_config_path)

        self.path = os.path.join(self.tmp, "config.json")

    def _restore_env(self):
        for k in list(os.environ):
            if k.upper().startswith("GDOU_"):
                del os.environ[k]
        os.environ.update(self._saved_gdou_env)

    # -- 小工具 ------------------------------------------------------------
    def set_env(self, mapping):
        for k, v in mapping.items():
            os.environ[k] = v

    def write_text(self, text, path=None, encoding="utf-8"):
        p = path or self.path
        with open(p, "w", encoding=encoding, newline="") as f:
            f.write(text)
        return p

    def write_json(self, data, path=None):
        return self.write_text(json.dumps(data, ensure_ascii=False), path)

    def read_json(self, path=None):
        with open(path or self.path, "r", encoding="utf-8") as f:
            return json.load(f)

    def save_creds(self, **updates):
        data = dict(CREDS)
        data.update(updates)
        return app.save_config(data, path=self.path)

    def assert_invalid(self, insp):
        self.assertIs(insp["valid"], False)
        self.assertTrue(insp["errors"] or insp["missing_fields"])

    def assert_config_error(self, updates, *needles):
        with self.assertRaises(app.ConfigError) as ctx:
            app.save_config(updates, path=self.path)
        msg = str(ctx.exception)
        for needle in needles:
            self.assertIn(needle, msg)
        return msg

    def assert_file_unchanged(self, before):
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(), before)


class TestInspectContract(ConfigTestBase):
    def test_missing_file_is_invalid_with_contract_shape(self):
        insp = app.inspect_config(self.path)
        self.assertEqual(set(insp.keys()), INSPECT_KEYS)
        self.assertEqual(insp["path"], os.path.abspath(self.path))
        self.assertIs(insp["exists"], False)
        self.assertIsNone(insp["file_error"])
        self.assertIs(insp["valid"], False)
        self.assertEqual(insp["missing_fields"], ["username", "password"])
        self.assertEqual(insp["errors"], [])
        self.assertEqual(insp["sources"], {"username": None, "password": None})
        self.assertEqual(insp["env_overrides"], [])
        self.assertEqual(insp["missing_env"], ["GDOU_USERNAME", "GDOU_PASSWORD"])

        eff = insp["effective"]
        self.assertEqual(set(eff.keys()), EFFECTIVE_KEYS)
        self.assertEqual(eff["username"], "")
        self.assertIs(eff["password_set"], False)
        self.assertNotIn("password", eff)
        self.assertEqual(eff["domain"], "")
        self.assertEqual(eff["portal"], "10.129.1.1")
        self.assertEqual(eff["ac_id"], "17")
        self.assertEqual(eff["wifi_ssid"], "GDOU.NET")
        self.assertEqual(eff["check_interval"], 60)
        self.assertEqual(eff["retry_interval"], 15)
        self.assertEqual(eff["idle_timeout"], 1800)
        self.assertEqual(eff["idle_poll_interval"], 5)
        self.assertEqual(eff["ac_id_candidates"], ["17", "1"])
        self.assertEqual(eff["portal_candidates"],
                         ["10.129.1.1", "10.0.0.55", "10.0.1.1"])

    def test_env_descriptors_cover_all_ten_variables(self):
        insp = app.inspect_config(self.path)
        env = insp["env"]
        self.assertIsInstance(env, list)
        self.assertEqual([item["name"] for item in env], list(app.ENV_FIELDS.values()))
        self.assertEqual(len(env), 10)
        required = {item["name"] for item in env if item["required"]}
        self.assertEqual(required, {"GDOU_USERNAME", "GDOU_PASSWORD"})
        for item in env:
            self.assertEqual(set(item.keys()), {"name", "field", "set", "required", "note"})
            self.assertEqual(app.ENV_FIELDS[item["field"]], item["name"])
            self.assertIs(item["set"], False)
            self.assertIsInstance(item["note"], str)
            self.assertTrue(item["note"])

    def test_minimal_file_credentials_are_valid(self):
        self.write_json(dict(CREDS))
        insp = app.inspect_config(self.path)
        self.assertIs(insp["valid"], True)
        self.assertIs(insp["exists"], True)
        self.assertIsNone(insp["file_error"])
        self.assertEqual(insp["missing_fields"], [])
        self.assertEqual(insp["errors"], [])
        self.assertEqual(insp["sources"], {"username": "config", "password": "config"})
        self.assertEqual(insp["env_overrides"], [])
        self.assertIs(insp["effective"]["password_set"], True)
        self.assertEqual(insp["effective"]["username"], "20230001")
        # 即使文件里已填，未设置的必需环境变量仍如实列出（契约要求）。
        self.assertEqual(insp["missing_env"], ["GDOU_USERNAME", "GDOU_PASSWORD"])

    def test_all_file_fields_are_applied(self):
        self.write_json({
            "username": "20230001", "password": "ExamplePass123",
            "domain": "telecom", "portal": "10.0.0.55", "ac_id": "7",
            "ac_id_candidates": ["7", "1"], "portal_candidates": ["10.0.0.55", "10.0.1.1"],
            "wifi_ssid": "GDOU.NET", "check_interval": 45, "retry_interval": 20,
            "idle_timeout": 600, "idle_poll_interval": 3,
            "n": "100", "type": "2", "os": "windows+11", "name": "mypc",
        })
        insp = app.inspect_config(self.path)
        self.assertIs(insp["valid"], True, insp["errors"])
        eff = insp["effective"]
        self.assertEqual(eff["domain"], "telecom")
        self.assertEqual(eff["portal"], "10.0.0.55")
        self.assertEqual(eff["ac_id"], "7")
        self.assertEqual(eff["ac_id_candidates"], ["7", "1"])
        self.assertEqual(eff["portal_candidates"], ["10.0.0.55", "10.0.1.1"])
        self.assertEqual(eff["check_interval"], 45)
        self.assertEqual(eff["retry_interval"], 20)
        self.assertEqual(eff["idle_timeout"], 600)
        self.assertEqual(eff["idle_poll_interval"], 3)

    def test_inspection_never_contains_password(self):
        secret = "UltraSecret-98765"
        app.save_config({"username": "20230001", "password": secret}, path=self.path)
        insp = app.inspect_config(self.path)
        self.assertNotIn(secret, json.dumps(insp, ensure_ascii=False))
        self.assertNotIn("password", insp["effective"])
        self.assertNotIn("password", insp["sources"].keys() - {"password"})
        self.assertIs(insp["effective"]["password_set"], True)

    def test_unknown_keys_in_file_are_ignored(self):
        data = dict(CREDS)
        data.update({"unknown_key": 123, "comment": "hi", "password_hash": "x"})
        self.write_json(data)
        insp = app.inspect_config(self.path)
        self.assertIs(insp["valid"], True)
        self.assertEqual(set(insp["effective"].keys()), EFFECTIVE_KEYS)

    def test_null_fields_fall_back_to_defaults(self):
        self.write_json({"username": "20230001", "password": "ExamplePass123",
                         "check_interval": None, "portal": None,
                         "ac_id_candidates": None})
        insp = app.inspect_config(self.path)
        self.assertIs(insp["valid"], True)
        self.assertEqual(insp["effective"]["check_interval"], 60)
        self.assertEqual(insp["effective"]["portal"], "10.129.1.1")
        self.assertEqual(insp["effective"]["ac_id_candidates"], ["17", "1"])

    def test_utf8_bom_file_is_supported(self):
        raw = json.dumps(dict(CREDS), ensure_ascii=False).encode("utf-8")
        with open(self.path, "wb") as f:
            f.write(b"\xef\xbb\xbf" + raw)
        insp = app.inspect_config(self.path)
        self.assertIs(insp["valid"], True, insp["errors"])
        self.assertEqual(insp["effective"]["username"], "20230001")

    def test_broken_json_reports_file_error_and_missing_fields(self):
        self.write_text("{not valid json")
        insp = app.inspect_config(self.path)
        self.assertIs(insp["valid"], False)
        self.assertIs(insp["exists"], True)
        self.assertIsInstance(insp["file_error"], str)
        self.assertIn("config.json 读取失败", insp["file_error"])
        self.assertEqual(len(insp["errors"]), 1)
        self.assertEqual(insp["errors"][0], insp["file_error"])
        self.assertEqual(insp["missing_fields"], ["username", "password"])
        self.assertEqual(insp["effective"]["username"], "")
        self.assertEqual(insp["effective"]["check_interval"], 60)

    def test_non_object_json_reports_file_error(self):
        for text in ("[]", "123", '"hello"', "null"):
            with self.subTest(text=text):
                self.write_text(text)
                insp = app.inspect_config(self.path)
                self.assertIs(insp["valid"], False)
                self.assertEqual(insp["file_error"], "config.json 顶层必须是一个 JSON 对象")
                self.assertIn("config.json 顶层必须是一个 JSON 对象", insp["errors"])
                self.assertEqual(insp["missing_fields"], ["username", "password"])

    def test_directory_as_config_path_does_not_raise(self):
        insp = app.inspect_config(self.tmp)
        self.assertIs(insp["valid"], False)
        self.assertIs(insp["exists"], True)
        self.assertTrue(insp["file_error"])
        self.assertIn("config.json 读取失败", insp["file_error"])
        self.assertEqual(insp["missing_fields"], ["username", "password"])

    def test_invalid_field_types_are_reported(self):
        self.write_json({"username": ["not", "text"], "password": "ExamplePass123",
                         "check_interval": "abc"})
        insp = app.inspect_config(self.path)
        self.assertIs(insp["valid"], False)
        joined = "\n".join(insp["errors"])
        self.assertIn("username 必须是文本", joined)
        self.assertIn("check_interval 必须是整数", joined)
        # 不合法的字段不覆盖默认值；仍缺 username。
        self.assertEqual(insp["missing_fields"], ["username"])
        self.assertEqual(insp["effective"]["check_interval"], 60)

    def test_path_is_normalized_to_absolute(self):
        self.write_json(dict(CREDS))
        weird = os.path.join(self.tmp, ".", "sub", "..", "config.json")
        insp = app.inspect_config(weird)
        self.assertEqual(insp["path"], os.path.abspath(self.path))
        self.assertIs(insp["valid"], True)

    def test_each_inspection_is_independent(self):
        self.write_json(dict(CREDS))
        first = app.inspect_config(self.path)
        first["effective"]["ac_id_candidates"].append("999")
        first["errors"].append("mutated")
        second = app.inspect_config(self.path)
        self.assertNotIn("999", second["effective"]["ac_id_candidates"])
        self.assertEqual(second["errors"], [])


class TestEnvironmentOverrides(ConfigTestBase):
    def test_env_only_credentials_are_valid(self):
        self.set_env({"GDOU_USERNAME": "env-user", "GDOU_PASSWORD": "env-pass"})
        insp = app.inspect_config(self.path)
        self.assertIs(insp["valid"], True, insp["errors"])
        self.assertIs(insp["exists"], False)
        self.assertEqual(insp["missing_fields"], [])
        self.assertEqual(insp["missing_env"], [])
        self.assertEqual(insp["sources"], {"username": "env", "password": "env"})
        self.assertEqual(insp["effective"]["username"], "env-user")
        self.assertIs(insp["effective"]["password_set"], True)
        self.assertEqual(insp["env_overrides"], [])
        by_name = {item["name"]: item for item in insp["env"]}
        self.assertIs(by_name["GDOU_USERNAME"]["set"], True)
        self.assertIs(by_name["GDOU_PASSWORD"]["set"], True)
        self.assertIs(by_name["GDOU_USERNAME"]["required"], True)

    def test_env_overrides_file_and_names_are_listed_in_order(self):
        self.write_json({"username": "file-user", "password": "file-pass",
                         "check_interval": 60, "wifi_ssid": "OldWiFi"})
        self.set_env({"GDOU_USERNAME": "env-user",
                      "GDOU_CHECK_INTERVAL": "30",
                      "GDOU_WIFI_SSID": "GDOU.NET"})
        insp = app.inspect_config(self.path)
        self.assertIs(insp["valid"], True, insp["errors"])
        self.assertEqual(insp["effective"]["username"], "env-user")
        self.assertEqual(insp["effective"]["check_interval"], 30)
        self.assertEqual(insp["effective"]["wifi_ssid"], "GDOU.NET")
        self.assertEqual(insp["sources"], {"username": "env", "password": "config"})
        self.assertEqual(insp["env_overrides"],
                         ["GDOU_USERNAME", "GDOU_WIFI_SSID", "GDOU_CHECK_INTERVAL"])
        self.assertEqual(insp["missing_env"], ["GDOU_PASSWORD"])

    def test_partial_env_complements_file(self):
        self.write_json({"username": "20230001"})
        self.set_env({"GDOU_PASSWORD": "from-env"})
        insp = app.inspect_config(self.path)
        self.assertIs(insp["valid"], True, insp["errors"])
        self.assertEqual(insp["sources"], {"username": "config", "password": "env"})
        self.assertEqual(insp["missing_fields"], [])
        self.assertEqual(insp["env_overrides"], [])
        self.assertEqual(insp["missing_env"], ["GDOU_USERNAME"])

    def test_blank_env_values_are_treated_as_unset(self):
        self.write_json(dict(CREDS))
        self.set_env({"GDOU_USERNAME": "   ", "GDOU_PASSWORD": ""})
        insp = app.inspect_config(self.path)
        # 文件里的凭据仍然生效，空白 env 不会覆盖。
        self.assertIs(insp["valid"], True)
        self.assertEqual(insp["effective"]["username"], "20230001")
        self.assertEqual(insp["sources"], {"username": "config", "password": "config"})
        self.assertEqual(insp["env_overrides"], [])
        self.assertEqual(insp["missing_env"], ["GDOU_USERNAME", "GDOU_PASSWORD"])
        by_name = {item["name"]: item for item in insp["env"]}
        self.assertIs(by_name["GDOU_USERNAME"]["set"], False)

    def test_missing_env_is_listed_even_when_file_is_valid(self):
        self.write_json(dict(CREDS))
        insp = app.inspect_config(self.path)
        self.assertIs(insp["valid"], True)
        self.assertEqual(insp["missing_env"], ["GDOU_USERNAME", "GDOU_PASSWORD"])

    def test_invalid_env_integer_is_reported_and_not_applied(self):
        self.write_json(dict(CREDS))
        self.set_env({"GDOU_CHECK_INTERVAL": "abc"})
        insp = app.inspect_config(self.path)
        self.assertIs(insp["valid"], False)
        self.assertEqual(len(insp["errors"]), 1)
        self.assertIn("环境变量 GDOU_CHECK_INTERVAL", insp["errors"][0])
        self.assertIn("check_interval 必须是整数", insp["errors"][0])
        self.assertEqual(insp["effective"]["check_interval"], 60)
        self.assertEqual(insp["sources"], {"username": "config", "password": "config"})

    def test_out_of_range_env_integer_is_reported(self):
        self.set_env({"GDOU_USERNAME": "u", "GDOU_PASSWORD": "p",
                      "GDOU_IDLE_TIMEOUT": "-1", "GDOU_IDLE_POLL_INTERVAL": "61"})
        insp = app.inspect_config(self.path)
        self.assertIs(insp["valid"], False)
        joined = "\n".join(insp["errors"])
        self.assertIn("环境变量 GDOU_IDLE_TIMEOUT：idle_timeout 需在 0 到 86400 之间", joined)
        self.assertIn("环境变量 GDOU_IDLE_POLL_INTERVAL：idle_poll_interval 需在 1 到 60 之间", joined)
        self.assertEqual(insp["effective"]["idle_timeout"], 1800)
        self.assertEqual(insp["effective"]["idle_poll_interval"], 5)

    def test_non_ascii_username_from_file_is_rejected(self):
        self.write_json({"username": "张三", "password": "ExamplePass123"})
        insp = app.inspect_config(self.path)
        self.assertIs(insp["valid"], False)
        self.assertEqual(insp["missing_fields"], [])
        self.assertEqual(len(insp["errors"]), 1)
        self.assertIn("username", insp["errors"][0])
        self.assertIn("非 ASCII", insp["errors"][0])

    def test_non_ascii_password_from_env_is_rejected_without_echo(self):
        secret = "SeCrEt-密码-987"
        self.write_json({"username": "20230001"})
        self.set_env({"GDOU_PASSWORD": secret})
        insp = app.inspect_config(self.path)
        self.assertIs(insp["valid"], False)
        joined = "\n".join(insp["errors"])
        self.assertIn("password", joined)
        self.assertIn("非 ASCII", joined)
        self.assertNotIn(secret, json.dumps(insp, ensure_ascii=False))
        self.assertNotIn("密码-987", joined)

    def test_optional_env_fields_are_applied(self):
        self.set_env({
            "GDOU_USERNAME": "20230001", "GDOU_PASSWORD": "ExamplePass123",
            "GDOU_DOMAIN": "telecom", "GDOU_PORTAL": "10.0.0.55", "GDOU_AC_ID": "7",
            "GDOU_WIFI_SSID": "GDOU.NET", "GDOU_CHECK_INTERVAL": "45",
            "GDOU_RETRY_INTERVAL": "20", "GDOU_IDLE_TIMEOUT": "600",
            "GDOU_IDLE_POLL_INTERVAL": "3",
        })
        insp = app.inspect_config(self.path)
        self.assertIs(insp["valid"], True, insp["errors"])
        eff = insp["effective"]
        self.assertEqual(eff["domain"], "telecom")
        self.assertEqual(eff["portal"], "10.0.0.55")
        self.assertEqual(eff["ac_id"], "7")
        self.assertEqual(eff["wifi_ssid"], "GDOU.NET")
        self.assertEqual(eff["check_interval"], 45)
        self.assertEqual(eff["retry_interval"], 20)
        self.assertEqual(eff["idle_timeout"], 600)
        self.assertEqual(eff["idle_poll_interval"], 3)
        self.assertEqual(insp["missing_env"], [])

    def test_unknown_env_variables_are_ignored(self):
        self.set_env({"GDOU_USERNAME": "20230001", "GDOU_PASSWORD": "ExamplePass123",
                      "GDOU_NOT_A_REAL_FIELD": "boom", "GDOU_CHECK_INTERVAL": "30"})
        insp = app.inspect_config(self.path)
        self.assertIs(insp["valid"], True, insp["errors"])
        self.assertEqual(insp["effective"]["check_interval"], 30)


class TestLoadConfig(ConfigTestBase):
    def test_load_returns_full_effective_dict(self):
        self.write_json({"username": "20230001", "password": "ExamplePass123",
                         "check_interval": "45", "ac_id_candidates": "1, 7, 1",
                         "domain": "telecom"})
        cfg = app.load_config(self.path)
        self.assertEqual(set(cfg.keys()), set(app.DEFAULTS.keys()))
        self.assertEqual(cfg["username"], "20230001")
        self.assertEqual(cfg["password"], "ExamplePass123")
        self.assertEqual(cfg["check_interval"], 45)
        self.assertEqual(cfg["ac_id_candidates"], ["1", "7"])
        self.assertEqual(cfg["domain"], "telecom")
        self.assertEqual(cfg["portal"], "10.129.1.1")
        self.assertEqual(cfg["idle_timeout"], 1800)

    def test_load_applies_env_overrides(self):
        self.write_json(dict(CREDS))
        self.set_env({"GDOU_USERNAME": "env-user", "GDOU_CHECK_INTERVAL": "30"})
        cfg = app.load_config(self.path)
        self.assertEqual(cfg["username"], "env-user")
        self.assertEqual(cfg["check_interval"], 30)
        self.assertEqual(cfg["password"], "ExamplePass123")

    def test_load_ignores_env_when_use_env_false(self):
        self.write_json(dict(CREDS))
        self.set_env({"GDOU_USERNAME": "env-user"})
        cfg = app.load_config(self.path, use_env=False)
        self.assertEqual(cfg["username"], "20230001")

    def test_load_without_file_or_env_raises_config_error(self):
        with self.assertRaises(app.ConfigError) as ctx:
            app.load_config(self.path)
        msg = str(ctx.exception)
        self.assertIn("缺少必填项", msg)
        self.assertIn("username", msg)
        self.assertIn("password", msg)
        self.assertIn("GDOU_USERNAME", msg)
        self.assertIn("GDOU_PASSWORD", msg)

    def test_load_without_file_ignores_env_when_use_env_false(self):
        self.set_env({"GDOU_USERNAME": "env-user", "GDOU_PASSWORD": "env-pass"})
        with self.assertRaises(app.ConfigError) as ctx:
            app.load_config(self.path, use_env=False)
        self.assertIn("缺少必填项", str(ctx.exception))

    def test_load_broken_file_raises_config_error_with_file_error(self):
        self.write_text("{bad json")
        with self.assertRaises(app.ConfigError) as ctx:
            app.load_config(self.path)
        msg = str(ctx.exception)
        self.assertIn("config.json 读取失败", msg)
        self.assertIn("缺少必填项", msg)

    def test_load_invalid_env_raises_error_naming_variable(self):
        self.write_json(dict(CREDS))
        self.set_env({"GDOU_CHECK_INTERVAL": "0"})
        with self.assertRaises(app.ConfigError) as ctx:
            app.load_config(self.path)
        msg = str(ctx.exception)
        self.assertIn("环境变量 GDOU_CHECK_INTERVAL", msg)
        self.assertIn("check_interval 需在 1 到 86400 之间", msg)

    def test_load_invalid_field_raises_config_error(self):
        self.write_json({"username": "20230001", "password": "ExamplePass123",
                         "idle_timeout": 999999})
        with self.assertRaises(app.ConfigError) as ctx:
            app.load_config(self.path)
        self.assertIn("config.json 的 idle_timeout", str(ctx.exception))
        self.assertIn("idle_timeout 需在 0 到 86400 之间", str(ctx.exception))

    def test_load_error_does_not_echo_non_ascii_password(self):
        secret = "SeCrEt-密码-987"
        self.write_json({"username": "20230001", "password": secret})
        with self.assertRaises(app.ConfigError) as ctx:
            app.load_config(self.path)
        msg = str(ctx.exception)
        self.assertIn("非 ASCII", msg)
        self.assertNotIn(secret, msg)

    def test_load_returns_independent_copy(self):
        self.write_json(dict(CREDS))
        first = app.load_config(self.path)
        first["ac_id_candidates"].append("999")
        first["check_interval"] = 1
        second = app.load_config(self.path)
        self.assertNotIn("999", second["ac_id_candidates"])
        self.assertEqual(second["check_interval"], 60)
        self.assertNotIn("999", app.DEFAULTS["ac_id_candidates"])
        self.assertEqual(app.DEFAULTS["check_interval"], 60)


class TestSaveConfig(ConfigTestBase):
    def test_save_creates_full_config_file(self):
        insp = app.save_config(dict(CREDS), path=self.path)
        self.assertIs(insp["valid"], True, insp["errors"])
        self.assertEqual(insp["path"], os.path.abspath(self.path))
        self.assertIs(insp["exists"], True)
        self.assertEqual(insp["sources"], {"username": "config", "password": "config"})
        self.assertTrue(os.path.isfile(self.path))
        data = self.read_json()
        self.assertEqual(set(data.keys()), set(app.DEFAULTS.keys()))
        self.assertEqual(data["username"], "20230001")
        self.assertEqual(data["password"], "ExamplePass123")
        self.assertEqual(data["portal"], "10.129.1.1")
        self.assertEqual(data["check_interval"], 60)
        self.assertEqual(data["ac_id_candidates"], ["17", "1"])
        # 有缩进、UTF-8、以换行结尾；目录里没有残留临时文件。
        with open(self.path, "r", encoding="utf-8", newline="") as f:
            text = f.read()
        self.assertTrue(text.endswith("\n"))
        self.assertIn("\n  ", text)
        self.assertEqual(os.listdir(self.tmp), ["config.json"])

    def test_save_returns_same_as_inspect_config(self):
        ret = app.save_config(dict(CREDS), path=self.path)
        self.assertEqual(ret, app.inspect_config(self.path))

    def test_save_creates_parent_directories(self):
        nested = os.path.join(self.tmp, "a", "b", "config.json")
        insp = app.save_config(dict(CREDS), path=nested)
        self.assertIs(insp["valid"], True)
        self.assertTrue(os.path.isfile(nested))
        self.assertEqual(app.load_config(nested)["username"], "20230001")

    def test_save_keeps_old_password_when_blank_or_none(self):
        self.save_creds()
        before = self.read_json()["password"]
        self.assertEqual(before, "ExamplePass123")

        insp = app.save_config({"username": "20230001", "password": ""}, path=self.path)
        self.assertEqual(self.read_json()["password"], before)
        self.assertIs(insp["effective"]["password_set"], True)

        app.save_config({"username": "20230001", "password": None}, path=self.path)
        self.assertEqual(self.read_json()["password"], before)

        # 只改其它字段且完全不带 password 键，也保留旧密码。
        app.save_config({"check_interval": 30}, path=self.path)
        self.assertEqual(self.read_json()["password"], before)
        self.assertEqual(self.read_json()["check_interval"], 30)

    def test_save_new_nonempty_password_replaces_old(self):
        self.save_creds()
        app.save_config({"password": "NewPass-456"}, path=self.path)
        self.assertEqual(self.read_json()["password"], "NewPass-456")
        self.assertEqual(app.load_config(self.path, use_env=False)["password"],
                         "NewPass-456")

    def test_save_partial_update_preserves_other_fields(self):
        self.save_creds(domain="telecom", check_interval=30, idle_timeout=600,
                        portal_candidates=["10.0.0.55"])
        insp = app.save_config({"check_interval": 90, "username": "20230002"},
                               path=self.path)
        self.assertIs(insp["valid"], True, insp["errors"])
        data = self.read_json()
        self.assertEqual(data["username"], "20230002")
        self.assertEqual(data["check_interval"], 90)
        self.assertEqual(data["domain"], "telecom")
        self.assertEqual(data["idle_timeout"], 600)
        self.assertEqual(data["portal_candidates"], ["10.0.0.55"])
        self.assertEqual(data["password"], "ExamplePass123")

    def test_save_ignores_unknown_updates_and_preserves_unknown_file_keys(self):
        self.write_json({"username": "20230001", "password": "ExamplePass123",
                         "comment": {"note": "keep me"}, "custom_list": [1, 2, 3]})
        insp = app.save_config({"check_interval": 45, "evil": "should be dropped",
                                "path": "C:/elsewhere.json"},
                               path=self.path)
        self.assertIs(insp["valid"], True, insp["errors"])
        data = self.read_json()
        self.assertEqual(data["check_interval"], 45)
        self.assertNotIn("evil", data)
        self.assertEqual(data["comment"], {"note": "keep me"})
        self.assertEqual(data["custom_list"], [1, 2, 3])
        self.assertEqual(data["username"], "20230001")

    def test_save_normalizes_int_and_list_inputs(self):
        insp = app.save_config({
            "username": " 20230001 ", "password": "ExamplePass123",
            "check_interval": "45", "retry_interval": 20.0,
            "idle_timeout": " 600 ", "idle_poll_interval": "7",
            "ac_id_candidates": "1, 7，1,  ", "portal_candidates": "10.1.1.1, 10.1.1.2,10.1.1.1",
            "ac_id": 7,
        }, path=self.path)
        self.assertIs(insp["valid"], True, insp["errors"])
        data = self.read_json()
        self.assertEqual(data["username"], "20230001")
        self.assertEqual(data["check_interval"], 45)
        self.assertEqual(data["retry_interval"], 20)
        self.assertEqual(data["idle_timeout"], 600)
        self.assertEqual(data["idle_poll_interval"], 7)
        self.assertEqual(data["ac_id"], "7")
        self.assertEqual(data["ac_id_candidates"], ["1", "7"])
        self.assertEqual(data["portal_candidates"], ["10.1.1.1", "10.1.1.2"])
        self.assertIsInstance(data["check_interval"], int)
        self.assertIsInstance(data["retry_interval"], int)

    def test_save_allows_empty_candidate_lists(self):
        insp = self.save_creds(ac_id_candidates=[], portal_candidates=[])
        self.assertIs(insp["valid"], True)
        self.assertEqual(insp["effective"]["ac_id_candidates"], [])
        self.assertEqual(insp["effective"]["portal_candidates"], [])
        self.assertEqual(self.read_json()["ac_id_candidates"], [])

    def test_save_can_fix_existing_invalid_field_when_overridden(self):
        self.write_json({"username": "u1", "password": "p1", "check_interval": 0})
        insp = app.save_config({"check_interval": 30}, path=self.path)
        self.assertIs(insp["valid"], True, insp["errors"])
        self.assertEqual(insp["effective"]["check_interval"], 30)
        self.assertEqual(self.read_json()["username"], "u1")

    def test_save_default_path_uses_config_path_global(self):
        app.CONFIG_PATH = self.path
        insp = app.save_config(dict(CREDS))
        self.assertTrue(os.path.isfile(self.path))
        self.assertIs(insp["valid"], True)
        self.assertEqual(app.inspect_config()["effective"]["username"], "20230001")
        self.assertEqual(app.load_config()["username"], "20230001")

    def test_save_with_env_only_credentials_is_accepted(self):
        self.set_env({"GDOU_USERNAME": "env-user", "GDOU_PASSWORD": "env-pass"})
        insp = app.save_config({"check_interval": 30}, path=self.path)
        self.assertIs(insp["valid"], True, insp["errors"])
        self.assertEqual(insp["sources"], {"username": "env", "password": "env"})
        self.assertEqual(insp["effective"]["username"], "env-user")
        self.assertEqual(self.read_json()["check_interval"], 30)

    def test_save_does_not_persist_env_overrides(self):
        self.set_env({"GDOU_USERNAME": "env-user", "GDOU_PASSWORD": "env-pass"})
        app.save_config({"username": "file-user", "password": "file-pass"}, path=self.path)
        data = self.read_json()
        self.assertEqual(data["username"], "file-user")
        self.assertEqual(data["password"], "file-pass")


class TestSaveConfigRejectsInvalid(ConfigTestBase):
    def test_non_dict_updates_are_rejected(self):
        for bad in (None, [], ["username"], "username=20230001", 3):
            with self.subTest(bad=bad):
                with self.assertRaises(app.ConfigError) as ctx:
                    app.save_config(bad, path=self.path)
                self.assertIn("提交的配置格式不对", str(ctx.exception))
                self.assertFalse(os.path.exists(self.path))

    def test_missing_credentials_are_rejected_without_creating_file(self):
        msg = self.assert_config_error({"username": "20230001"},
                                       "保存失败", "缺少必填项", "password")
        self.assertIn("GDOU_PASSWORD", msg)
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(os.listdir(self.tmp), [])

    def test_empty_config_is_rejected_and_names_both_env_vars(self):
        msg = self.assert_config_error({}, "保存失败", "username", "password",
                                       "GDOU_USERNAME", "GDOU_PASSWORD")
        self.assertFalse(os.path.exists(self.path))
        self.assertTrue(msg)

    def test_unknown_updates_only_do_not_bypass_validation(self):
        msg = self.assert_config_error({"bogus": 1}, "保存失败", "缺少必填项")
        self.assertIn("username", msg)
        self.assertFalse(os.path.exists(self.path))

    def test_check_interval_invalid_values_are_rejected(self):
        cases = [
            (0, "check_interval 需在 1 到 86400 之间"),
            (86401, "check_interval 需在 1 到 86400 之间"),
            (-1, "check_interval 需在 1 到 86400 之间"),
            ("abc", "check_interval 必须是整数"),
            (1.5, "check_interval 必须是整数"),
            (True, "check_interval 必须是整数"),
            ([10], "check_interval 必须是整数"),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                data = dict(CREDS)
                data["check_interval"] = value
                with self.assertRaises(app.ConfigError) as ctx:
                    app.save_config(data, path=self.path)
                self.assertEqual(str(ctx.exception), expected)
                self.assertFalse(os.path.exists(self.path))

    def test_other_integer_field_ranges(self):
        cases = [
            ("retry_interval", 0, "retry_interval 需在 1 到 3600 之间"),
            ("retry_interval", 3601, "retry_interval 需在 1 到 3600 之间"),
            ("idle_timeout", -1, "idle_timeout 需在 0 到 86400 之间"),
            ("idle_timeout", 86401, "idle_timeout 需在 0 到 86400 之间"),
            ("idle_poll_interval", 0, "idle_poll_interval 需在 1 到 60 之间"),
            ("idle_poll_interval", 61, "idle_poll_interval 需在 1 到 60 之间"),
        ]
        for field, value, expected in cases:
            with self.subTest(field=field, value=value):
                data = dict(CREDS)
                data[field] = value
                with self.assertRaises(app.ConfigError) as ctx:
                    app.save_config(data, path=self.path)
                self.assertEqual(str(ctx.exception), expected)
                self.assertFalse(os.path.exists(self.path))

    def test_boundary_values_are_accepted(self):
        insp = self.save_creds(check_interval=1, retry_interval=3600,
                               idle_timeout=0, idle_poll_interval=60)
        self.assertIs(insp["valid"], True, insp["errors"])
        self.assertEqual(insp["effective"]["idle_timeout"], 0)
        insp = self.save_creds(check_interval=86400, retry_interval=1,
                               idle_timeout=86400, idle_poll_interval=1)
        self.assertIs(insp["valid"], True, insp["errors"])

    def test_invalid_save_does_not_modify_existing_file(self):
        self.save_creds()
        with open(self.path, "rb") as f:
            before = f.read()
        self.assert_config_error({"check_interval": 0}, "check_interval")
        self.assert_file_unchanged(before)
        self.assert_config_error({"username": "someone-else", "password": "x",
                                  "idle_timeout": -5}, "idle_timeout")
        self.assert_file_unchanged(before)

    def test_invalid_existing_config_blocks_unrelated_save(self):
        self.write_json({"username": "u1", "password": "p1", "check_interval": 0})
        with open(self.path, "rb") as f:
            before = f.read()
        with self.assertRaises(app.ConfigError) as ctx:
            app.save_config({"username": "u2"}, path=self.path)
        msg = str(ctx.exception)
        self.assertIn("保存失败", msg)
        self.assertIn("config.json 的 check_interval", msg)
        self.assertIn("check_interval 需在 1 到 86400 之间", msg)
        self.assert_file_unchanged(before)

    def test_broken_existing_file_blocks_save(self):
        self.write_text("{broken")
        with self.assertRaises(app.ConfigError) as ctx:
            app.save_config(dict(CREDS), path=self.path)
        msg = str(ctx.exception)
        self.assertIn("config.json 读取失败", msg)
        self.assertIn("请先修正或删除", msg)
        self.assertEqual(self.read_json.__self__ is None, False) if False else None
        with open(self.path, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "{broken")

    def test_non_ascii_username_is_rejected(self):
        msg = self.assert_config_error({"username": "张三", "password": "ExamplePass123"},
                                       "保存失败", "username", "非 ASCII")
        self.assertNotIn("张三", msg)
        self.assertFalse(os.path.exists(self.path))

    def test_non_ascii_password_is_rejected_without_echo(self):
        secret = "SeCrEt-密码-987"
        msg = self.assert_config_error({"username": "20230001", "password": secret},
                                       "保存失败", "password", "非 ASCII")
        self.assertNotIn(secret, msg)
        self.assertFalse(os.path.exists(self.path))

    def test_invalid_env_blocks_save(self):
        self.set_env({"GDOU_CHECK_INTERVAL": "oops"})
        with self.assertRaises(app.ConfigError) as ctx:
            app.save_config({"username": "20230001", "password": "ExamplePass123",
                             "check_interval": 30}, path=self.path)
        msg = str(ctx.exception)
        self.assertIn("保存失败", msg)
        self.assertIn("环境变量 GDOU_CHECK_INTERVAL", msg)
        self.assertFalse(os.path.exists(self.path))


if __name__ == "__main__":
    unittest.main(verbosity=2)
