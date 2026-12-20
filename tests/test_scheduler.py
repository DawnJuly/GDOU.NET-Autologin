#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""守护调度器 Daemon 的离线单元测试。

全部使用假时钟与桩函数（不联网、不读配置、不写日志），只验证 step()/run()/snapshot()
的调度行为：启动宽限、空闲暂停、失败退避、睡眠唤醒、手动检查、配置重载。
用 `python -m unittest discover -s tests -v` 或 `python tests/test_scheduler.py` 运行。
"""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import gdou_login as app  # noqa: E402


class FakeClock:
    """可控的单调时钟/墙上时钟/空闲秒数。advance 默认让空闲秒数跟着流逝。"""

    def __init__(self, mono=1000.0, wall=1700000000.0, idle=0.0):
        self.mono = float(mono)
        self.wall = float(wall)
        self.idle = float(idle)

    def advance(self, seconds, idle=None):
        self.mono += seconds
        self.wall += seconds
        if idle is None:
            self.idle += seconds
        else:
            self.idle = float(idle)
        return self

    def idle_fn(self):
        return self.idle

    def mono_fn(self):
        return self.mono

    def wall_fn(self):
        return self.wall


class Scripted:
    """按脚本返回结果的桩；结果可以是异常实例（会被抛出）。

    脚本耗尽且没给 default 时记 overrun 并返回 False：不能抛 AssertionError，
    因为 Daemon._perform_check 会把 check_fn/login_fn 抛出的异常吞掉记日志。
    """

    def __init__(self, results=None, default=None):
        self.results = list(results or [])
        self.default = default
        self.calls = 0
        self.overrun = 0

    def __call__(self, *args):
        self.calls += 1
        if self.results:
            value = self.results.pop(0)
            if isinstance(value, BaseException):
                raise value
            return value
        if self.default is not None:
            return self.default
        self.overrun += 1
        return False


def make_cfg(**overrides):
    """一份完整、合法的测试配置（假凭据）。"""
    cfg = dict(app.DEFAULTS)
    cfg.update(username="student01", password="S3cret-Example")
    cfg.update(overrides)
    return cfg


class Harness:
    """把 FakeClock + 桩 + 日志 接到 Daemon 上的小夹具。"""

    def __init__(self, cfg=None, *, clock=None, check_results=None, login_results=None,
                 check_default=True, login_default=False, startup_grace=0.0,
                 wake_grace=None, gap_tolerance=None, **extra):
        self.clock = clock if clock is not None else FakeClock()
        self.logs = []
        self.check = Scripted(check_results, check_default)
        self.login = Scripted(login_results, login_default)
        self.login_cfgs = []
        self.cfg = dict(app.DEFAULTS) if cfg is None else dict(cfg)
        kwargs = dict(
            idle_fn=self.clock.idle_fn,
            mono_fn=self.clock.mono_fn,
            wall_fn=self.clock.wall_fn,
            check_fn=self.check,
            login_fn=self.login_calls,
        )
        if startup_grace is not None:
            kwargs["startup_grace"] = startup_grace
        if wake_grace is not None:
            kwargs["wake_grace"] = wake_grace
        if gap_tolerance is not None:
            kwargs["gap_tolerance"] = gap_tolerance
        kwargs.update(extra)
        self.d = app.Daemon(self.cfg, self.log, **kwargs)
        self.steps = []

    def log(self, message, level="INFO"):
        self.logs.append((level, message))

    def login_calls(self, cfg, log):
        self.login_cfgs.append(dict(cfg))
        return self.login(cfg, log)

    def step(self):
        wait = self.d.step()
        self.steps.append(wait)
        return wait

    def advance(self, seconds, idle=None):
        self.clock.advance(seconds, idle=idle)

    def messages(self, level=None):
        return [m for (lv, m) in self.logs if level is None or lv == level]

    def has_log(self, needle, level=None):
        return any(needle in m for m in self.messages(level))

    def count_log(self, needle, level=None):
        return sum(1 for m in self.messages(level) if needle in m)


SNAPSHOT_KEYS = {
    "pid", "started_at", "config_loaded_at", "mode", "paused", "online",
    "phase", "user_active", "idle_seconds", "idle_timeout", "check_interval",
    "last_check_at", "last_check_result", "last_message", "consecutive_failures",
    "next_check_at", "username", "wifi_ssid",
}


class DaemonConstantsTests(unittest.TestCase):
    def test_time_constants(self):
        self.assertEqual(app.STARTUP_GRACE, 180.0)
        self.assertEqual(app.WAKE_GRACE, 120.0)
        self.assertEqual(app.GAP_TOLERANCE, 30.0)
        self.assertEqual(app.MAX_BACKOFF, 300.0)

    def test_default_grace_used_when_not_passed(self):
        h = Harness(make_cfg(), startup_grace=None)
        self.assertEqual(h.d.startup_grace, app.STARTUP_GRACE)
        self.assertEqual(h.d.wake_grace, app.WAKE_GRACE)
        self.assertEqual(h.d.gap_tolerance, app.GAP_TOLERANCE)


class SnapshotTests(unittest.TestCase):
    def test_initial_snapshot_fields_and_values(self):
        h = Harness(make_cfg(), startup_grace=0.0)
        snap = h.d.snapshot()
        self.assertEqual(set(snap), SNAPSHOT_KEYS)
        self.assertEqual(snap["pid"], os.getpid())
        self.assertEqual(snap["started_at"], 1700000000.0)
        self.assertEqual(snap["config_loaded_at"], 1700000000.0)
        self.assertEqual(snap["mode"], "active")
        self.assertIs(snap["paused"], False)
        self.assertIs(snap["user_active"], True)
        self.assertIsNone(snap["online"])
        self.assertEqual(snap["phase"], "starting")
        self.assertIsNone(snap["idle_seconds"])
        self.assertEqual(snap["idle_timeout"], 1800)
        self.assertEqual(snap["check_interval"], 60)
        self.assertIsNone(snap["last_check_at"])
        self.assertIsNone(snap["last_check_result"])
        self.assertEqual(snap["last_message"], "守护进程已启动，等待首次检测")
        self.assertEqual(snap["consecutive_failures"], 0)
        self.assertEqual(snap["next_check_at"], 1700000000.0)
        self.assertEqual(snap["username"], "student01")
        self.assertEqual(snap["wifi_ssid"], "GDOU.NET")
        self.assertNotIn("password", snap)
        self.assertNotIn("S3cret-Example", json.dumps(snap, ensure_ascii=False))

    def test_snapshot_after_successful_check(self):
        h = Harness(make_cfg(), startup_grace=0.0)
        self.assertEqual(h.step(), 60.0)
        snap = h.d.snapshot()
        self.assertEqual(set(snap), SNAPSHOT_KEYS)
        self.assertIs(snap["online"], True)
        self.assertEqual(snap["phase"], "online")
        self.assertIs(snap["paused"], False)
        self.assertIs(snap["user_active"], True)
        self.assertEqual(snap["idle_seconds"], 0.0)
        self.assertEqual(snap["last_check_at"], 1700000000.0)
        self.assertEqual(snap["last_check_result"], "online")
        self.assertEqual(snap["last_message"], "已联网，连接正常")
        self.assertEqual(snap["consecutive_failures"], 0)
        self.assertEqual(snap["next_check_at"], 1700000060.0)
        self.assertEqual(snap["check_interval"], 60)
        self.assertEqual(snap["idle_timeout"], 1800)
        self.assertNotIn("S3cret-Example", json.dumps(snap, ensure_ascii=False))

    def test_snapshot_after_failed_login(self):
        h = Harness(make_cfg(), startup_grace=0.0, check_default=False, login_default=False)
        self.assertEqual(h.step(), 15.0)
        snap = h.d.snapshot()
        self.assertIs(snap["online"], False)
        self.assertEqual(snap["phase"], "offline")
        self.assertEqual(snap["last_check_result"], "login_failed")
        self.assertEqual(snap["last_message"], "未联网，认证未成功，稍后重试")
        self.assertEqual(snap["consecutive_failures"], 1)
        self.assertEqual(snap["last_check_at"], 1700000000.0)
        self.assertEqual(snap["next_check_at"], 1700000015.0)

    def test_snapshot_when_idle(self):
        h = Harness(make_cfg(check_interval=60), startup_grace=0.0)
        h.clock.idle = 5000.0
        self.assertEqual(h.step(), 5.0)
        h.advance(5, idle=5000)
        self.assertEqual(h.step(), 5.0)
        snap = h.d.snapshot()
        self.assertEqual(snap["mode"], "idle")
        self.assertIs(snap["paused"], True)
        self.assertIs(snap["user_active"], False)
        self.assertEqual(snap["phase"], "idle")
        self.assertIsNone(snap["next_check_at"])
        self.assertEqual(snap["idle_seconds"], 5000.0)
        self.assertEqual(snap["idle_timeout"], 1800)
        self.assertEqual(snap["check_interval"], 60)
        self.assertIn("暂停网络检测", snap["last_message"])


class StartupAndIntervalTests(unittest.TestCase):
    def test_first_step_checks_then_waits_check_interval(self):
        h = Harness(make_cfg(check_interval=60), startup_grace=0.0)
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 1)
        self.assertEqual(h.login.calls, 0)
        self.assertEqual(h.d.snapshot()["phase"], "online")
        h.advance(30)
        self.assertEqual(h.step(), 30.0)
        self.assertEqual(h.check.calls, 1)
        h.advance(29)
        self.assertEqual(h.step(), 1.0)
        self.assertEqual(h.check.calls, 1)
        h.advance(1)
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 2)
        snap = h.d.snapshot()
        self.assertEqual(snap["last_check_at"], 1700000060.0)
        self.assertEqual(snap["next_check_at"], 1700000120.0)

    def test_custom_check_interval_respected(self):
        h = Harness(make_cfg(check_interval=25), startup_grace=0.0)
        self.assertEqual(h.step(), 25.0)
        h.advance(25)
        self.assertEqual(h.step(), 25.0)
        self.assertEqual(h.check.calls, 2)

    def test_startup_grace_checks_while_user_still_idle(self):
        # 不显式传 startup_grace -> 使用默认 180 秒宽限期
        h = Harness(make_cfg(check_interval=60), startup_grace=None)
        h.clock.idle = 5000.0
        self.assertEqual(h.d.startup_grace, 180.0)
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 1)
        h.advance(60, idle=5000)
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 2)
        h.advance(60, idle=5000)
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 3)
        self.assertEqual(h.d.snapshot()["mode"], "active")
        h.advance(60, idle=5000)
        self.assertEqual(h.step(), 5.0)
        self.assertEqual(h.check.calls, 3)
        snap = h.d.snapshot()
        self.assertEqual(snap["mode"], "idle")
        self.assertEqual(snap["phase"], "idle")
        self.assertIs(snap["paused"], True)
        self.assertIsNone(snap["next_check_at"])
        self.assertTrue(h.has_log("已连续 30 分钟没有键鼠操作，暂停网络检测（把校园网让给其他设备）"))
        # 空闲每 5 秒轮询一次，不检测
        h.advance(5, idle=5000)
        self.assertEqual(h.step(), 5.0)
        self.assertEqual(h.check.calls, 3)
        self.assertEqual(h.count_log("暂停网络检测"), 1)

    def test_startup_grace_zero_idle_user_gets_single_forced_check(self):
        h = Harness(make_cfg(check_interval=60), startup_grace=0.0)
        h.clock.idle = 5000.0
        self.assertEqual(h.step(), 5.0)
        self.assertEqual(h.check.calls, 1)
        self.assertEqual(h.d.snapshot()["mode"], "active")
        h.advance(5, idle=5000)
        self.assertEqual(h.step(), 5.0)
        self.assertEqual(h.check.calls, 1)
        self.assertEqual(h.d.snapshot()["mode"], "idle")
        h.advance(5, idle=5000)
        self.assertEqual(h.step(), 5.0)
        self.assertEqual(h.check.calls, 1)

    def test_healthy_loop_goes_idle_at_timeout_and_user_activity_resumes(self):
        h = Harness(make_cfg(check_interval=60, idle_timeout=1800), startup_grace=0.0)
        for _ in range(30):
            self.assertEqual(h.step(), 60.0)
            h.advance(60)
        self.assertEqual(h.check.calls, 30)
        self.assertEqual(h.login.calls, 0)
        # t=1800: idle == timeout -> 进入空闲，不检测
        self.assertEqual(h.step(), 5.0)
        self.assertEqual(h.check.calls, 30)
        snap = h.d.snapshot()
        self.assertEqual(snap["mode"], "idle")
        self.assertEqual(snap["idle_seconds"], 1800.0)
        self.assertEqual(snap["last_check_result"], "online")
        self.assertIsNone(snap["next_check_at"])
        self.assertTrue(h.has_log("已连续 30 分钟没有键鼠操作，暂停网络检测（把校园网让给其他设备）"))
        # 持续空闲 60 秒（12 次轮询），不检测、不重复打日志
        for _ in range(12):
            h.advance(5)
            self.assertEqual(h.step(), 5.0)
        self.assertEqual(h.check.calls, 30)
        self.assertEqual(h.count_log("暂停网络检测"), 1)
        # 用户回来：idle 归零 -> 立即恢复检测
        h.clock.idle = 0.0
        h.advance(5)
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 31)
        snap = h.d.snapshot()
        self.assertEqual(snap["mode"], "active")
        self.assertEqual(snap["phase"], "online")
        self.assertIs(snap["paused"], False)
        self.assertIs(snap["user_active"], True)
        self.assertTrue(h.has_log("检测到键鼠操作，恢复网络检测"))
        self.assertEqual(h.count_log("检测到键鼠操作，恢复网络检测"), 1)

    def test_idle_approaching_timeout_shortens_wait(self):
        h = Harness(make_cfg(check_interval=60, idle_timeout=100), startup_grace=0.0)
        self.assertEqual(h.step(), 60.0)
        h.advance(60)
        self.assertEqual(h.step(), 40.0)
        self.assertEqual(h.check.calls, 2)
        h.advance(40)
        self.assertEqual(h.step(), 5.0)
        self.assertEqual(h.check.calls, 2)
        snap = h.d.snapshot()
        self.assertEqual(snap["mode"], "idle")
        self.assertEqual(snap["idle_seconds"], 100.0)
        self.assertTrue(h.has_log("已连续 2 分钟没有键鼠操作，暂停网络检测"))
        h.advance(5)
        self.assertEqual(h.step(), 5.0)
        self.assertEqual(h.check.calls, 2)
        # 回来后立即检测并恢复每 60 秒一次的节奏
        h.clock.idle = 0.0
        h.advance(5)
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 3)
        self.assertEqual(h.d.snapshot()["mode"], "active")
        self.assertTrue(h.has_log("检测到键鼠操作，恢复网络检测"))

    def test_idle_timeout_zero_never_pauses(self):
        h = Harness(make_cfg(check_interval=60, idle_timeout=0), startup_grace=0.0)
        h.clock.idle = 999999.0
        self.assertEqual(h.step(), 60.0)
        for _ in range(3):
            h.advance(60, idle=999999.0)
            self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 4)
        self.assertEqual(h.d.snapshot()["mode"], "active")
        self.assertFalse(h.has_log("暂停网络检测"))

    def test_idle_fn_none_counts_as_active(self):
        h = Harness(make_cfg(check_interval=60, idle_timeout=100), startup_grace=0.0,
                    idle_fn=lambda: None)
        self.assertEqual(h.step(), 60.0)
        h.advance(60)
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 2)
        snap = h.d.snapshot()
        self.assertEqual(snap["mode"], "active")
        self.assertIsNone(snap["idle_seconds"])

    def test_online_message_logged_only_on_transition(self):
        h = Harness(make_cfg(check_interval=60), startup_grace=0.0)
        h.step()
        self.assertEqual(h.count_log("当前已联网 ✓"), 1)
        h.advance(60, idle=0)
        h.step()
        self.assertEqual(h.check.calls, 2)
        self.assertEqual(h.count_log("当前已联网 ✓"), 1)


class FailureBackoffTests(unittest.TestCase):
    def test_failure_backoff_grows_and_caps_at_300(self):
        h = Harness(make_cfg(check_interval=60, retry_interval=15), startup_grace=0.0,
                    check_default=False, login_default=False)
        for i in range(1, 23):
            expected = min(15.0 * i, 300.0)
            self.assertEqual(h.step(), expected, "第 %d 次失败后的等待" % i)
            self.assertEqual(h.check.calls, i)
            self.assertEqual(h.login.calls, i)
            self.assertEqual(h.d.snapshot()["consecutive_failures"], i)
            h.advance(expected, idle=0)
        self.assertEqual(h.steps[:4], [15.0, 30.0, 45.0, 60.0])
        self.assertEqual(h.steps[19:], [300.0, 300.0, 300.0])
        self.assertTrue(h.has_log("认证未成功，15 秒后重试（连续第 1 次）", "WARN"))
        self.assertTrue(h.has_log("认证未成功，300 秒后重试（连续第 20 次）", "WARN"))
        self.assertTrue(h.has_log("认证未成功，300 秒后重试（连续第 22 次）", "WARN"))
        snap = h.d.snapshot()
        self.assertIs(snap["online"], False)
        self.assertEqual(snap["phase"], "offline")
        self.assertEqual(snap["last_check_result"], "login_failed")
        self.assertEqual(snap["consecutive_failures"], 22)
        # 每次登录都拿到当前配置（含密码，供登录函数使用）
        self.assertEqual(len(h.login_cfgs), 22)
        self.assertEqual(h.login_cfgs[0]["username"], "student01")
        self.assertEqual(h.login_cfgs[0]["password"], "S3cret-Example")
        # 恢复联网：失败计数清零、回到 check_interval
        h.check.results.append(True)
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 23)
        self.assertEqual(h.login.calls, 22)
        snap = h.d.snapshot()
        self.assertIs(snap["online"], True)
        self.assertEqual(snap["phase"], "online")
        self.assertEqual(snap["last_check_result"], "online")
        self.assertEqual(snap["consecutive_failures"], 0)

    def test_custom_retry_interval_backoff(self):
        h = Harness(make_cfg(check_interval=60, retry_interval=100), startup_grace=0.0,
                    check_default=False, login_default=False)
        self.assertEqual(h.step(), 100.0)
        for expected in (200.0, 300.0, 300.0, 300.0):
            h.advance(h.steps[-1], idle=0)
            self.assertEqual(h.step(), expected)
        self.assertEqual(h.steps, [100.0, 200.0, 300.0, 300.0, 300.0])
        self.assertEqual(h.login.calls, 5)

    def test_login_success_follows_failed_check(self):
        h = Harness(make_cfg(check_interval=60), startup_grace=0.0,
                    check_results=[False], login_results=[True])
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 1)
        self.assertEqual(h.login.calls, 1)
        self.assertEqual(len(h.login_cfgs), 1)
        self.assertEqual(h.login_cfgs[0], h.cfg)
        self.assertTrue(h.has_log("检测到未联网，尝试认证……"))
        snap = h.d.snapshot()
        self.assertIs(snap["online"], True)
        self.assertEqual(snap["phase"], "online")
        self.assertEqual(snap["last_check_result"], "login_ok")
        self.assertEqual(snap["last_message"], "认证成功，已联网")
        self.assertEqual(snap["consecutive_failures"], 0)
        self.assertEqual(snap["last_check_at"], 1700000000.0)
        self.assertEqual(snap["next_check_at"], 1700000060.0)
        h.advance(60, idle=0)
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 2)
        self.assertEqual(h.login.calls, 1)
        self.assertEqual(h.d.snapshot()["last_check_result"], "online")

    def test_check_exception_is_logged_and_login_still_attempted(self):
        h = Harness(make_cfg(check_interval=60), startup_grace=0.0,
                    check_results=[RuntimeError("probe boom")], login_results=[True])
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 1)
        self.assertEqual(h.login.calls, 1)
        self.assertTrue(h.has_log("网络检测出错：probe boom", "ERROR"))
        self.assertTrue(h.has_log("检测到未联网，尝试认证……"))
        snap = h.d.snapshot()
        self.assertIs(snap["online"], True)
        self.assertEqual(snap["last_check_result"], "login_ok")

    def test_login_exception_counts_as_failure(self):
        h = Harness(make_cfg(check_interval=60, retry_interval=15), startup_grace=0.0,
                    check_results=[False], login_results=[RuntimeError("login boom")])
        self.assertEqual(h.step(), 15.0)
        self.assertTrue(h.has_log("登录过程出错：login boom", "ERROR"))
        snap = h.d.snapshot()
        self.assertIs(snap["online"], False)
        self.assertEqual(snap["phase"], "offline")
        self.assertEqual(snap["last_check_result"], "login_failed")
        self.assertEqual(snap["consecutive_failures"], 1)
        self.assertTrue(h.has_log("认证未成功，15 秒后重试（连续第 1 次）", "WARN"))


class SleepWakeTests(unittest.TestCase):
    def test_sleep_gap_when_active_triggers_immediate_check_and_wake_grace(self):
        h = Harness(make_cfg(check_interval=60, idle_timeout=1800), startup_grace=0.0)
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 1)
        # 系统睡了 600 秒后唤醒，用户已在操作（idle=5）
        h.advance(600, idle=5)
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 2)
        self.assertTrue(h.has_log("检测到系统睡眠后恢复（间隔约 600 秒），立即重新检测"))
        snap = h.d.snapshot()
        self.assertEqual(snap["last_check_at"], 1700000600.0)
        self.assertEqual(snap["next_check_at"], 1700000660.0)
        self.assertEqual(snap["mode"], "active")
        # 唤醒宽限期内（至 nowm=1720）即使 idle 已到 5000 仍按活跃处理：再检测一次
        h.advance(60, idle=5000)
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 3)
        self.assertEqual(h.d.snapshot()["mode"], "active")
        self.assertEqual(h.d.snapshot()["idle_seconds"], 5000.0)
        self.assertEqual(h.count_log("检测到系统睡眠后恢复"), 1)
        # 宽限期结束 + 仍空闲 -> 进入空闲
        h.advance(60, idle=5000)
        self.assertEqual(h.step(), 5.0)
        self.assertEqual(h.check.calls, 3)
        snap = h.d.snapshot()
        self.assertEqual(snap["mode"], "idle")
        self.assertEqual(snap["phase"], "idle")
        self.assertIsNone(snap["next_check_at"])

    def test_sleep_gap_while_idle_does_not_trigger_check(self):
        h = Harness(make_cfg(check_interval=60), startup_grace=0.0)
        h.clock.idle = 5000.0
        self.assertEqual(h.step(), 5.0)
        self.assertEqual(h.check.calls, 1)
        h.advance(5, idle=5000)
        self.assertEqual(h.step(), 5.0)
        self.assertEqual(h.d.snapshot()["mode"], "idle")
        # 空闲状态下睡了一小时（idle 依旧很大）：不能抢网，不检测也不打睡眠日志
        h.advance(3600, idle=5000)
        self.assertEqual(h.step(), 5.0)
        self.assertEqual(h.check.calls, 1)
        self.assertFalse(h.has_log("系统睡眠后恢复"))
        self.assertEqual(h.d.snapshot()["mode"], "idle")
        # 用户回来时（idle=0，且跨了 3600 秒）才认定为睡眠唤醒 -> 立即检测
        h.advance(3600, idle=0)
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 2)
        self.assertTrue(h.has_log("检测到系统睡眠后恢复（间隔约 3600 秒），立即重新检测"))
        self.assertEqual(h.d.snapshot()["mode"], "active")

    def test_long_sleep_while_previously_active_checks_once_then_returns_idle(self):
        # 真实 Windows 的空闲时间会把睡眠时长算进去：活跃状态下睡 3 小时，
        # 醒来时 idle 已大于 idle_timeout，但上一次观测还是活跃 → 应补检一次，
        # 随后若仍无人操作就回 idle（不能因为睡了一觉就一直抢网）。
        h = Harness(make_cfg(check_interval=60, idle_timeout=1800), startup_grace=0.0)
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 1)
        h.advance(10800, idle=10810)
        self.assertEqual(h.step(), 5.0)
        self.assertEqual(h.check.calls, 2)
        self.assertTrue(h.has_log("检测到系统睡眠后恢复"))
        self.assertEqual(h.d.snapshot()["mode"], "active")  # 仅本次补检
        h.advance(5, idle=10815)
        self.assertEqual(h.step(), 5.0)
        self.assertEqual(h.check.calls, 2)
        self.assertEqual(h.d.snapshot()["mode"], "idle")
        h.advance(5, idle=0)
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 3)
        self.assertEqual(h.d.snapshot()["mode"], "active")

    def test_gap_tolerance_boundary(self):
        # gap == last_wait + gap_tolerance (60+30) 不算睡眠
        h = Harness(make_cfg(check_interval=60), startup_grace=0.0)
        self.assertEqual(h.step(), 60.0)
        h.advance(90, idle=0)
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 2)
        self.assertFalse(h.has_log("系统睡眠后恢复"))
        # gap 多 1 秒 -> 判定为睡眠并立即补检
        h2 = Harness(make_cfg(check_interval=60), startup_grace=0.0)
        self.assertEqual(h2.step(), 60.0)
        h2.advance(91, idle=0)
        self.assertEqual(h2.step(), 60.0)
        self.assertEqual(h2.check.calls, 2)
        self.assertTrue(h2.has_log("检测到系统睡眠后恢复（间隔约 91 秒），立即重新检测"))


class RequestCheckTests(unittest.TestCase):
    def test_request_check_when_active_forces_immediate_check_once(self):
        h = Harness(make_cfg(check_interval=60), startup_grace=0.0)
        self.assertEqual(h.step(), 60.0)
        h.advance(10)
        h.d.request_check()
        self.assertTrue(h.d.wake_event.is_set())
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 2)
        self.assertEqual(h.d.snapshot()["last_check_at"], 1700000010.0)
        self.assertEqual(h.d.snapshot()["next_check_at"], 1700000070.0)
        # 没到点也不该再强制检查
        h.advance(5)
        self.assertEqual(h.step(), 55.0)
        self.assertEqual(h.check.calls, 2)
        # 再次手动检查 -> 立即检查，之后恢复普通节奏
        h.d.request_check()
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 3)
        h.advance(1)
        self.assertEqual(h.step(), 59.0)
        self.assertEqual(h.check.calls, 3)

    def test_request_check_when_idle_forces_exactly_one_check_then_idle(self):
        h = Harness(make_cfg(check_interval=60), startup_grace=0.0)
        h.clock.idle = 5000.0
        self.assertEqual(h.step(), 5.0)
        self.assertEqual(h.check.calls, 1)
        h.advance(5, idle=5000)
        self.assertEqual(h.step(), 5.0)
        self.assertEqual(h.d.snapshot()["mode"], "idle")
        # 空闲时从控制台点“立即检测”：只强制检查一次，之后回到 idle
        h.d.request_check()
        self.assertTrue(h.d.wake_event.is_set())
        h.advance(5, idle=5000)
        self.assertEqual(h.step(), 5.0)
        self.assertEqual(h.check.calls, 2)
        snap = h.d.snapshot()
        self.assertEqual(snap["mode"], "active")
        self.assertEqual(snap["phase"], "online")
        self.assertEqual(snap["next_check_at"], 1700000070.0)
        # 当前实现：idle + 强制检查 走的是 prev_mode=="idle" 的恢复分支
        self.assertTrue(h.has_log("检测到键鼠操作，恢复网络检测"))
        self.assertEqual(h.count_log("检测到键鼠操作，恢复网络检测"), 1)
        # 下一次轮询发现仍空闲 -> 回到 idle，且不会再次强制检查
        h.advance(5, idle=5000)
        self.assertEqual(h.step(), 5.0)
        self.assertEqual(h.check.calls, 2)
        self.assertEqual(h.d.snapshot()["mode"], "idle")
        for _ in range(12):
            h.advance(5, idle=5000)
            self.assertEqual(h.step(), 5.0)
        self.assertEqual(h.check.calls, 2)
        self.assertEqual(h.count_log("检测到键鼠操作，恢复网络检测"), 1)
        # 用户真的回来（idle=0）：立即检测并回到正常节奏
        h.clock.idle = 0.0
        h.advance(5)
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 3)
        self.assertEqual(h.d.snapshot()["mode"], "active")
        self.assertEqual(h.count_log("检测到键鼠操作，恢复网络检测"), 2)


class ConfigureAndReloadTests(unittest.TestCase):
    def test_configure_resets_failures_and_forces_immediate_check(self):
        h = Harness(make_cfg(check_interval=60, retry_interval=15), startup_grace=0.0,
                    check_results=[False], login_results=[False])
        self.assertEqual(h.step(), 15.0)
        self.assertEqual(h.d.snapshot()["consecutive_failures"], 1)
        h.advance(5)
        new_cfg = make_cfg(check_interval=30, retry_interval=15, username="student02")
        h.d.configure(new_cfg)
        snap = h.d.snapshot()
        self.assertEqual(snap["consecutive_failures"], 0)
        self.assertIsNone(snap["online"])
        self.assertEqual(snap["config_loaded_at"], 1700000005.0)
        self.assertEqual(snap["last_message"], "配置已更新，立即重新检测")
        self.assertEqual(snap["check_interval"], 30)
        self.assertEqual(snap["username"], "student02")
        # 即使原定 15 秒后才重试，configure 后下一步立即检测
        self.assertEqual(h.step(), 30.0)
        self.assertEqual(h.check.calls, 2)
        self.assertEqual(h.d.snapshot()["online"], True)
        self.assertEqual(h.d.snapshot()["next_check_at"], 1700000035.0)
        self.assertEqual(h.d.snapshot()["config_loaded_at"], 1700000005.0)

    def test_reload_flag_consume_and_stop_events(self):
        h = Harness(make_cfg(), startup_grace=0.0)
        self.assertFalse(h.d.consume_reload_request())
        h.d.request_reload()
        self.assertTrue(h.d.wake_event.is_set())
        self.assertTrue(h.d.consume_reload_request())
        self.assertFalse(h.d.consume_reload_request())
        self.assertFalse(h.d.stop_event.is_set())
        h.d.request_stop()
        self.assertTrue(h.d.stop_event.is_set())
        self.assertTrue(h.d.wake_event.is_set())

    def test_run_reloads_config_and_checks_immediately(self):
        h = Harness(make_cfg(check_interval=60), startup_grace=0.0)
        self.assertEqual(h.step(), 60.0)
        self.assertEqual(h.check.calls, 1)
        h.advance(10)
        new_cfg = make_cfg(check_interval=30, retry_interval=15)
        calls = []

        def reload_fn():
            calls.append(1)
            h.d.request_stop()
            return new_cfg

        h.d.request_reload()
        h.d.run(reload_fn)
        self.assertEqual(calls, [1])
        self.assertEqual(h.check.calls, 2)
        self.assertEqual(h.d.cfg["check_interval"], 30)
        snap = h.d.snapshot()
        self.assertEqual(snap["config_loaded_at"], 1700000010.0)
        self.assertEqual(snap["check_interval"], 30)
        self.assertEqual(snap["last_check_at"], 1700000010.0)
        self.assertEqual(snap["next_check_at"], 1700000040.0)
        self.assertIs(snap["online"], True)
        self.assertTrue(h.has_log("配置已重新加载，立即重新检测"))

    def test_run_reload_failure_keeps_old_config(self):
        h = Harness(make_cfg(check_interval=60), startup_grace=0.0)
        self.assertEqual(h.step(), 60.0)
        h.advance(10)

        def bad_reload():
            h.d.request_stop()
            raise RuntimeError("bad config")

        h.d.request_reload()
        h.d.run(bad_reload)
        self.assertEqual(h.check.calls, 1)
        self.assertEqual(h.d.cfg["check_interval"], 60)
        self.assertTrue(h.has_log("重新加载配置失败，继续使用当前配置：bad config", "ERROR"))
        self.assertFalse(h.has_log("配置已重新加载"))

    def test_run_returns_immediately_when_already_stopped(self):
        h = Harness(make_cfg(), startup_grace=0.0)
        h.d.request_stop()
        h.d.run()
        self.assertEqual(h.check.calls, 0)
        self.assertEqual(h.steps, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
