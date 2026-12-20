#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GDOU.NET 自动登录 —— 本地网页控制台后端（仅标准库 + 同目录 gdou_login）。

用法：
    python gdou_webui.py [--port N] [--no-browser]

安全设计：
  * 只监听 127.0.0.1，不对局域网/外网开放；
  * 启动时生成随机 token，控制台地址为 http://127.0.0.1:<port>/?t=<TOKEN>；
  * 所有 /api/* 必须带请求头 X-GDOU-Token（恒定时间比较），否则 403；
  * Host 头只允许 127.0.0.1 或 localhost（可带端口），防 DNS rebinding；
  * 只允许 GET/POST；POST 带 body 时必须是 application/json；
  * 所有响应带 no-store / nosniff / no-referrer / DENY / CSP。

外部动作（启动守护进程、发指令、跑 install.ps1、打开认证页）都放在模块级函数里，
测试可以 monkeypatch，不会真的安装自启或访问网络。
"""
import argparse
import hmac
import html as html_lib
import json
import os
import platform
import secrets
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import gdou_login  # noqa: E402  （同目录模块，运行时按 gdou_login 的模块常量取路径）

HOST = "127.0.0.1"
HTML_PATH = os.path.join(HERE, "webui.html")
INSTALL_SCRIPT = os.path.join(HERE, "install.ps1")
STARTUP_VBS_NAME = "GDOU-AutoLogin.vbs"

LOG_TAIL_LINES = 80
MAX_BODY_BYTES = 256 * 1024

AUTOSTART_TIMEOUT = 90.0
OPEN_PORTAL_TIMEOUT = 40.0
COMMAND_TIMEOUT = 3.0
SPAWN_WAIT_SECONDS = 8.0
RELOAD_WAIT_SECONDS = 60.0
POLL_INTERVAL = 0.15

CSP = ("default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
       "img-src data:; connect-src 'self'; base-uri 'none'; form-action 'none'; "
       "frame-ancestors 'none'")

NO_WINDOW = 0
DETACHED_FLAGS = 0
if os.name == "nt":
    NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    DETACHED_FLAGS = (NO_WINDOW
                      | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                      | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200))


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _decode_output(raw):
    """把子进程输出（bytes/str/None）解码成文本，兼容 UTF-8、GBK、系统编码。"""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    for enc in ("utf-8", "gbk", "mbcs"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _tail_text(text, limit=500):
    text = (text or "").strip()
    if limit and len(text) > limit:
        text = text[-int(limit):]
    return text


def _safe_daemon_status():
    try:
        st = gdou_login.daemon_status()
        if isinstance(st, dict):
            return st
    except Exception:
        pass
    return {"running": False, "stale": False}


# ---------------------------------------------------------------------------
# 开机自启 / 日志 / 状态
# ---------------------------------------------------------------------------

def startup_vbs_path():
    """install.ps1 把自启脚本写入当前用户「启动」文件夹：%APPDATA%\\...\\Startup\\GDOU-AutoLogin.vbs。"""
    appdata = os.environ.get("APPDATA")
    if appdata:
        base = os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup")
    else:
        base = os.path.join(os.path.expanduser("~"), "AppData", "Roaming",
                            "Microsoft", "Windows", "Start Menu", "Programs", "Startup")
    return os.path.join(base, STARTUP_VBS_NAME)


def autostart_info():
    """检查启动文件夹里的 VBS 是否存在。返回 {installed, startup_vbs, detail}。"""
    path = startup_vbs_path()
    try:
        installed = os.path.isfile(path)
    except Exception:
        installed = False
    if installed:
        detail = "已安装：登录 Windows 后会自动在后台启动守护进程"
    else:
        detail = "未安装：启动文件夹中没有 " + STARTUP_VBS_NAME
    return {"installed": bool(installed), "startup_vbs": path, "detail": detail}


def read_log_lines(limit=LOG_TAIL_LINES):
    """读取运行日志最后 limit 行；日志不存在或读取失败时返回 []。"""
    path = getattr(gdou_login, "LOG_PATH", os.path.join(HERE, "logs", "gdou_login.log"))
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except Exception:
        return []
    lines = text.splitlines()
    if limit and limit > 0:
        lines = lines[-int(limit):]
    return lines


def overview_payload():
    """GET /api/overview 的响应体（不含 token）。"""
    try:
        config = gdou_login.inspect_config()
    except Exception as exc:
        config = {
            "valid": False,
            "path": "",
            "exists": False,
            "errors": ["读取配置失败：%s" % exc],
            "missing_fields": ["username", "password"],
            "missing_env": [],
            "effective": {},
        }
    try:
        daemon = gdou_login.daemon_status()
    except Exception:
        daemon = {"running": False, "stale": False}
    try:
        autostart = autostart_info()
    except Exception as exc:
        autostart = {"installed": False, "startup_vbs": "", "detail": "检查开机自启失败：%s" % exc}
    log_path = getattr(gdou_login, "LOG_PATH", os.path.join(HERE, "logs", "gdou_login.log"))
    return {
        "ok": True,
        "now": time.time(),
        "python": {"version": platform.python_version(), "executable": sys.executable},
        "base_dir": getattr(gdou_login, "BASE_DIR", HERE),
        "config": config,
        "daemon": daemon,
        "autostart": autostart,
        "logs": {"path": log_path, "lines": read_log_lines()},
    }


# ---------------------------------------------------------------------------
# 外部动作（模块级钩子；测试用 monkeypatch 替换）
# ---------------------------------------------------------------------------

def spawn_daemon():
    """在后台启动守护进程（脱离控制台，关闭控制台后继续运行）。返回 Popen。"""
    base = getattr(gdou_login, "BASE_DIR", HERE)
    script = os.path.join(base, "gdou_login.py")
    kwargs = {
        "cwd": base,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = DETACHED_FLAGS
    return subprocess.Popen([sys.executable, script, "--daemon", "--no-echo"], **kwargs)


def send_command(command, timeout=COMMAND_TIMEOUT):
    """给正在运行的守护进程发控制指令（reload/check/stop）。失败返回 None。"""
    try:
        return gdou_login.send_daemon_command(command, timeout=timeout)
    except Exception:
        return None


def run_autostart(install=True, timeout=AUTOSTART_TIMEOUT):
    """运行 install.ps1 安装/卸载开机自启。返回 (ok, 输出文本或失败说明)。"""
    script = INSTALL_SCRIPT
    if not os.path.isfile(script):
        return False, "找不到安装脚本 " + script
    args = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script]
    if not install:
        args.append("-Uninstall")
    env = dict(os.environ)
    # 让 install.ps1 的 Find-Python 优先使用当前控制台所用的解释器，
    # 避免机器上装了多个 Python 时自启项指向另一个（甚至缺 pythonw 的）版本。
    env["GDOU_PYTHON"] = sys.executable
    kwargs = {
        "cwd": HERE,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "timeout": timeout,
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = NO_WINDOW
    try:
        proc = subprocess.run(args, **kwargs)
    except subprocess.TimeoutExpired:
        return False, "安装脚本运行超时（%s 秒）" % int(timeout)
    except OSError as exc:
        return False, "无法运行 PowerShell 安装脚本：%s" % exc
    output = _decode_output(proc.stdout).strip()
    if proc.returncode == 0:
        return True, output
    return False, output or ("安装脚本退出码 %s" % proc.returncode)


def run_open_portal(timeout=OPEN_PORTAL_TIMEOUT, script=None):
    """运行 gdou_login.py --open-portal（探测并打开认证页）。返回 (ok, 消息)。"""
    target = script or os.path.join(getattr(gdou_login, "BASE_DIR", HERE), "gdou_login.py")
    if not os.path.isfile(target):
        return False, "找不到 gdou_login.py：" + target
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    kwargs = {
        "cwd": os.path.dirname(os.path.abspath(target)) or HERE,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "timeout": timeout,
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = NO_WINDOW
    try:
        proc = subprocess.run([sys.executable, target, "--open-portal"], **kwargs)
    except subprocess.TimeoutExpired:
        return False, "打开认证页超时（%s 秒）；请稍后重试，或在浏览器中手动访问认证页" % int(timeout)
    except OSError as exc:
        return False, "无法运行 gdou_login.py：%s" % exc
    output = _decode_output(proc.stdout).strip()
    if proc.returncode == 0:
        return True, output or "已在默认浏览器中打开认证页"
    return False, output or ("打开认证页失败（退出码 %s）" % proc.returncode)


# ---------------------------------------------------------------------------
# 配置错误文案
# ---------------------------------------------------------------------------

def _config_problem_text(insp):
    """根据 inspect_config() 的 missing_fields / missing_env / errors 组装中文提示。"""
    insp = insp if isinstance(insp, dict) else {}
    labels = {"username": "学号（username）", "password": "密码（password）"}
    missing_fields = [f for f in (insp.get("missing_fields") or []) if f]
    errors = [str(e) for e in (insp.get("errors") or []) if e]
    parts = []
    if missing_fields:
        parts.append("缺少必填项：" + "、".join(labels.get(f, str(f)) for f in missing_fields))
    parts.extend(errors)
    if not parts:
        parts.append("配置尚未填写完整或存在错误")
    text = "；".join(parts) + "。"
    if missing_fields:
        env_fields = getattr(gdou_login, "ENV_FIELDS", None) or {}
        env_names = []
        for f in missing_fields:
            n = env_fields.get(f)
            if n and n not in env_names:
                env_names.append(n)
        for n in insp.get("missing_env") or []:
            if n not in env_names:
                env_names.append(n)
        text += "请在网页表单中填写学号/密码后点击「保存并激活」，或设置环境变量 "
        text += "、".join(env_names) + " 后重试。"
        missing_env = [str(n) for n in (insp.get("missing_env") or []) if n]
        if missing_env:
            text += "当前未设置的必需环境变量：" + "、".join(missing_env) + "。"
    else:
        text += "请修正后重试。"
    return text


def _save_error_message(exc):
    """save_config 抛 ConfigError 时生成 400 文案：缺凭据时确保点名 GDOU_USERNAME / GDOU_PASSWORD。"""
    msg = str(exc)
    try:
        insp = gdou_login.inspect_config()
    except Exception:
        return msg
    missing_fields = [f for f in (insp.get("missing_fields") or []) if f]
    if not missing_fields:
        return msg
    markers = ("缺少必填项", "缺少", "请填写", "填写账号密码")
    if not any(m in msg for m in markers):
        return msg
    env_fields = getattr(gdou_login, "ENV_FIELDS", None) or {}
    env_names = []
    for f in missing_fields:
        n = env_fields.get(f)
        if n and n not in env_names:
            env_names.append(n)
    for n in insp.get("missing_env") or []:
        if n not in env_names:
            env_names.append(n)
    add = [n for n in env_names if n not in msg]
    if add:
        msg = msg.rstrip("。") + "。当前未设置的必需环境变量：" + "、".join(add) + "。"
    if "表单" not in msg:
        msg += "请在网页表单中填写学号/密码后点击「保存并激活」，或设置环境变量 "
        msg += "、".join(env_names) + " 后重试。"
    return msg


# ---------------------------------------------------------------------------
# /api/activate 流程
# ---------------------------------------------------------------------------

def perform_activate(updates=None, install_autostart=True):
    """执行「保存并激活」：保存配置 → 开机自启 → 守护进程 → 立即检测。

    返回 (http_status, payload)。
      * 配置保存失败 / 配置无效：400 {ok:false, error}（无 steps）。
      * 配置有效：200 {ok, steps, daemon, [error]}；ok 为 True 当且仅当守护进程在跑。
    步骤：save/autostart/daemon/check，label 分别为 保存配置/开机自启/守护进程/立即检测。
    """
    steps = []

    # 1) 保存配置
    if updates is not None:
        try:
            gdou_login.save_config(updates)
        except gdou_login.ConfigError as exc:
            return 400, {"ok": False, "error": _save_error_message(exc)}
        except Exception as exc:
            return 500, {"ok": False, "error": "保存配置失败：%s" % exc}
        pw = updates.get("password") if isinstance(updates, dict) else None
        password_given = pw is not None and str(pw) != ""
        steps.append({
            "key": "save",
            "label": "保存配置",
            "ok": True,
            "detail": "配置已保存到 config.json" + ("" if password_given else "（密码未修改）"),
        })
    else:
        steps.append({"key": "save", "label": "保存配置", "ok": True, "detail": "未提交新配置，沿用现有配置"})

    # 2) 校验当前配置
    try:
        insp = gdou_login.inspect_config()
    except Exception as exc:
        return 500, {"ok": False, "error": "读取配置失败：%s" % exc}
    if not isinstance(insp, dict) or not insp.get("valid"):
        return 400, {"ok": False, "error": _config_problem_text(insp)}

    # 3) 开机自启
    install_flag = True if install_autostart is None else bool(install_autostart)
    try:
        auto_before = autostart_info()
    except Exception:
        auto_before = {"installed": False}
    if not install_flag:
        steps.append({"key": "autostart", "label": "开机自启", "ok": True,
                      "detail": "未要求安装开机自启（已跳过）"})
    elif auto_before.get("installed"):
        steps.append({"key": "autostart", "label": "开机自启", "ok": True,
                      "detail": "开机自启已安装，无需重复安装：" + str(auto_before.get("startup_vbs") or "")})
    else:
        try:
            autostart_ok, out = run_autostart(install=True, timeout=AUTOSTART_TIMEOUT)
        except Exception as exc:
            autostart_ok, out = False, "安装开机自启时出现异常：%s" % exc
        try:
            auto_after = autostart_info()
        except Exception:
            auto_after = {"installed": False, "startup_vbs": ""}
        if autostart_ok and auto_after.get("installed"):
            steps.append({"key": "autostart", "label": "开机自启", "ok": True,
                          "detail": "开机自启已安装：" + str(auto_after.get("startup_vbs") or STARTUP_VBS_NAME)})
        elif autostart_ok:
            steps.append({"key": "autostart", "label": "开机自启", "ok": False,
                          "detail": "安装脚本已运行，但没有找到启动项 " + str(auto_after.get("startup_vbs") or STARTUP_VBS_NAME)})
        else:
            reason = _tail_text(out, 500) or "安装脚本返回失败"
            steps.append({"key": "autostart", "label": "开机自启", "ok": False,
                          "detail": "安装开机自启失败：" + reason})

    # 4) 守护进程：已在运行则 reload 并等待 config_loaded_at 变化；否则启动并等待就绪
    st = _safe_daemon_status()
    daemon_ok = False
    daemon_detail = ""
    auto_check_scheduled = False
    if st.get("running"):
        before_loaded = st.get("config_loaded_at")
        reply = send_command("reload")
        if reply is None:
            st = _safe_daemon_status()
            if st.get("running"):
                daemon_ok = False
                daemon_detail = "守护进程正在运行，但「重载配置」指令没有响应；请稍后重试或查看运行日志"
        else:
            deadline = time.monotonic() + RELOAD_WAIT_SECONDS
            latest = st
            reloaded = False
            while True:
                latest = _safe_daemon_status()
                if not latest.get("running"):
                    break
                loaded = latest.get("config_loaded_at")
                if loaded is not None and (before_loaded is None or loaded != before_loaded):
                    reloaded = True
                    break
                if time.monotonic() >= deadline:
                    break
                time.sleep(POLL_INTERVAL)
            st = latest
            if reloaded:
                daemon_ok = True
                daemon_detail = "守护进程已重载配置（pid=%s）" % (st.get("pid", "?"),)
                auto_check_scheduled = True
            elif st.get("running"):
                daemon_ok = False
                daemon_detail = ("守护进程正在运行（pid=%s），但 %g 秒内未确认重载配置；请查看运行日志"
                                 % (st.get("pid", "?"), RELOAD_WAIT_SECONDS))
    if not st.get("running"):
        spawn_error = None
        try:
            spawn_daemon()
        except Exception as exc:
            spawn_error = str(exc) or exc.__class__.__name__
        if spawn_error is not None:
            daemon_ok = False
            daemon_detail = "启动守护进程失败：" + spawn_error
        else:
            deadline = time.monotonic() + SPAWN_WAIT_SECONDS
            latest = st
            while True:
                latest = _safe_daemon_status()
                if latest.get("running"):
                    break
                if time.monotonic() >= deadline:
                    break
                time.sleep(POLL_INTERVAL)
            st = latest
            if st.get("running"):
                daemon_ok = True
                daemon_detail = "守护进程已启动（pid=%s）" % (st.get("pid", "?"),)
                auto_check_scheduled = True
            else:
                daemon_ok = False
                daemon_detail = ("守护进程启动超时（%g 秒内未就绪）；请查看运行日志后重试"
                                 % (SPAWN_WAIT_SECONDS,))
    steps.append({
        "key": "daemon",
        "label": "守护进程",
        "ok": bool(daemon_ok),
        "detail": daemon_detail or ("守护进程运行中" if daemon_ok else "守护进程未运行"),
    })

    # 5) 立即检测
    if st.get("running"):
        if auto_check_scheduled:
            # 新启动的守护进程第一步就会检测；reload 后 configure() 也会置 _force_due。
            # 这里再发 check 会让第一次检测刚结束又立刻补一次，造成重复认证/重复日志。
            check_ok = True
            check_detail = "已随配置重载/守护进程启动自动发起立即检测，结果会显示在「当前状态」中"
        else:
            reply = send_command("check")
            if reply is not None:
                check_ok = True
                check_detail = "已通知守护进程立即检测，检测结果会显示在「当前状态」中"
            else:
                check_ok = False
                check_detail = "守护进程未响应「立即检测」指令，请稍后重试"
    else:
        check_ok = False
        check_detail = "守护进程未运行，已跳过立即检测"
    steps.append({"key": "check", "label": "立即检测", "ok": check_ok, "detail": check_detail})

    latest = _safe_daemon_status()
    running = bool(latest.get("running"))
    ok = bool(insp.get("valid")) and running
    payload = {"ok": ok, "steps": steps, "daemon": latest}
    if not ok:
        if not running:
            payload["error"] = "配置有效，但守护进程未能启动；请查看「运行日志」后重试"
        else:
            payload["error"] = "激活未完成，请稍后重试"
    return 200, payload


def activate_flow(body):
    """解析 /api/activate 的 body 并执行流程。返回 (http_status, payload)。"""
    if not isinstance(body, dict):
        return 400, {"ok": False, "error": "请求体必须是一个 JSON 对象"}
    updates = body.get("config") if "config" in body else None
    install = body.get("install_autostart", True)
    return perform_activate(updates, install)


def uninstall_autostart_flow():
    """POST /api/uninstall-autostart：只卸载开机自启，不停止正在运行的守护进程。"""
    try:
        ok, out = run_autostart(install=False, timeout=AUTOSTART_TIMEOUT)
    except Exception as exc:
        ok, out = False, "卸载开机自启时出现异常：%s" % exc
    try:
        info = autostart_info()
    except Exception:
        info = {"installed": False, "startup_vbs": ""}
    still = bool(info.get("installed"))
    if ok and not still:
        return {"ok": True, "message": "开机自启已卸载"}
    if ok and still:
        return {"ok": False, "message": "卸载脚本已运行，但启动项仍然存在：" + str(info.get("startup_vbs") or STARTUP_VBS_NAME)}
    reason = _tail_text(out, 500) or "install.ps1 -Uninstall 返回失败"
    return {"ok": False, "message": "卸载开机自启失败：" + reason}


# ---------------------------------------------------------------------------
# HTTP 服务
# ---------------------------------------------------------------------------

def _split_host_port(host):
    """解析 Host 头为 (hostname, port_text_or_None)；格式不合法返回 (None, None)。"""
    if not host or not isinstance(host, str):
        return None, None
    host = host.strip().lower()
    if not host:
        return None, None
    if host.startswith("["):
        return None, None
    if ":" in host:
        name, _, port = host.partition(":")
        if not port or not port.isdigit() or len(port) > 5:
            return None, None
        if int(port) < 1 or int(port) > 65535:
            return None, None
        return name, port
    return host, None


def host_allowed(host):
    """Host 头只允许 127.0.0.1[:port] 或 localhost[:port]（防 DNS rebinding）。"""
    name, _port = _split_host_port(host)
    return name in ("127.0.0.1", "localhost")


class WebUIHandler(BaseHTTPRequestHandler):
    """处理静态页面与 /api/*；所有响应统一加安全头并关闭连接。"""

    server_version = "GDOUWebUI"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静默；需要排查时看异常堆栈即可
        return

    def finish(self):
        # 先把可能还没读走的请求体读掉，再关闭连接。否则 Windows 上关闭带未读数据的
        # socket 会发 RST，客户端可能收不到已经写出的 4xx 响应（413/415/405/403 等）。
        try:
            self._drain_unread_body()
        except Exception:
            pass
        try:
            super().finish()
        except Exception:
            pass

    def _drain_unread_body(self):
        """响应写完后，把客户端已发送但尚未被读走的请求体读掉（有上限、不长时间阻塞）。"""
        raw_len = self.headers.get("Content-Length") if self.headers is not None else None
        try:
            length = int(raw_len) if raw_len not in (None, "") else 0
        except (TypeError, ValueError):
            length = 0
        remaining = length - int(getattr(self, "_body_bytes_read", 0) or 0)
        if remaining <= 0:
            return
        try:
            self.connection.settimeout(0.1)
        except Exception:
            return
        deadline = time.monotonic() + 0.6
        drained = 0
        try:
            while drained < remaining and drained < 2 * 1024 * 1024 and time.monotonic() < deadline:
                try:
                    chunk = self.rfile.read1(min(65536, remaining - drained))
                except OSError:
                    break
                if not chunk:
                    break
                drained += len(chunk)
        finally:
            try:
                self.connection.settimeout(None)
            except Exception:
                pass

    def __getattr__(self, name):
        # 任何非 GET/POST 的方法（PUT/DELETE/PATCH/OPTIONS/HEAD/TRACE/自定义）都返回 405。
        if name.startswith("do_"):
            return self._handle_unsupported_method
        raise AttributeError(name)

    def send_error(self, code, message=None, explain=None):
        # BaseHTTPRequestHandler 内置错误（坏请求行等）也返回 JSON + 安全头。
        try:
            self._send_json(code, {"ok": False, "error": message or ("请求无效（%s）" % code)})
        except Exception:
            pass

    def _handle_unsupported_method(self):
        try:
            self._send_json(405, {"ok": False, "error": "不支持的请求方法：只允许 GET / POST"},
                            extra={"Allow": "GET, POST"})
        except Exception:
            pass

    # -- 响应 ---------------------------------------------------------------

    def _send(self, status, body, content_type="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", CSP)
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
            try:
                self.wfile.flush()
            except Exception:
                pass
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            self.close_connection = True
            # 错误响应（400/413/415/403/405…）可能在请求体还没读完时就返回。
            # 如果此时直接 close，Windows 会对未读数据回 RST，客户端偶发读不到响应
            # （ConnectionAbortedError / WinError 10053）。先把已到达的请求体读掉再关连接。
            try:
                _raw_len = self.headers.get("Content-Length") if self.headers is not None else None
                _declared = int(_raw_len) if _raw_len not in (None, "") else 0
            except Exception:
                _declared = -1
            if _declared != getattr(self, "_body_bytes_read", 0):
                self._drain_unread_body()

    def _drain_unread_body(self):
        """丢弃请求里尚未读取的字节（最多等 50ms），避免 close 时触发 TCP RST。"""
        try:
            self.connection.settimeout(0.05)
            for _ in range(64):
                try:
                    chunk = self.rfile.read1(65536)
                except Exception:
                    break
                if not chunk:
                    break
        except Exception:
            pass

    def _send_json(self, status, obj, extra=None):
        body = json.dumps(obj, ensure_ascii=False, default=str)
        self._send(status, body, content_type="application/json; charset=utf-8", extra=extra)

    # -- 鉴权 / 入口 ---------------------------------------------------------

    def _token_ok(self):
        supplied = self.headers.get("X-GDOU-Token")
        if supplied is None:
            return False
        try:
            return hmac.compare_digest(supplied.encode("utf-8"), str(self.server.token).encode("utf-8"))
        except Exception:
            return False

    def _dispatch(self, method):
        self._body_bytes_read = 0
        try:
            path = urlsplit(self.path or "/").path or "/"
            host = self.headers.get("Host", "") if self.headers is not None else ""
            if not host_allowed(host):
                self._send_json(403, {"ok": False, "error": "禁止访问：Host 头不被允许"})
                return
            if method not in ("GET", "POST"):
                self._send_json(405, {"ok": False, "error": "不支持的请求方法：只允许 GET / POST"},
                                extra={"Allow": "GET, POST"})
                return
            if path.startswith("/api/"):
                if not self._token_ok():
                    self._send_json(403, {"ok": False, "error": "未授权：缺少或错误的 X-GDOU-Token"})
                    return
                self._handle_api(method, path)
                return
            if method == "GET":
                if path in ("/", "/index.html"):
                    self._serve_index()
                    return
                if path == "/healthz":
                    self._send_json(200, {"ok": True})
                    return
                self._send_json(404, {"ok": False, "error": "页面不存在"})
                return
            # POST 到非 /api 路径
            self._send_json(404, {"ok": False, "error": "接口不存在"})
        except Exception as exc:
            try:
                traceback.print_exc()
            except Exception:
                pass
            try:
                self._send_json(500, {"ok": False, "error": "服务器内部错误：%s" % exc})
            except Exception:
                pass

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    # -- 静态页面 ------------------------------------------------------------

    def _serve_index(self):
        path = getattr(self.server, "html_path", None) or HTML_PATH
        try:
            with open(path, "rb") as f:
                data = f.read()
        except FileNotFoundError:
            msg = ("找不到控制台页面 webui.html（%s）。请确认它与 gdou_webui.py 在同一目录。"
                   % html_lib.escape(str(path)))
            self._send(500, msg, content_type="text/html; charset=utf-8")
            return
        except OSError as exc:
            msg = "读取控制台页面失败：%s" % html_lib.escape(str(exc))
            self._send(500, msg, content_type="text/html; charset=utf-8")
            return
        self._send(200, data, content_type="text/html; charset=utf-8")

    # -- /api/* --------------------------------------------------------------

    def _read_json_body(self):
        """读取并解析 JSON 请求体。出错时已发送错误响应并返回 None；空 body 返回 {}。"""
        raw_len = self.headers.get("Content-Length")
        try:
            length = int(raw_len) if raw_len not in (None, "") else 0
        except (TypeError, ValueError):
            self._send_json(400, {"ok": False, "error": "Content-Length 不合法"})
            return None
        if length < 0:
            self._send_json(400, {"ok": False, "error": "Content-Length 不合法"})
            return None
        if length > MAX_BODY_BYTES:
            self._send_json(413, {"ok": False, "error": "请求体过大"})
            return None
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if length == 0:
            return {}
        if ctype != "application/json":
            self._send_json(415, {"ok": False, "error": "请求体必须是 application/json"})
            return None
        try:
            raw = self.rfile.read(length)
            self._body_bytes_read = len(raw)
        except Exception:
            self._send_json(400, {"ok": False, "error": "读取请求体失败"})
            return None
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send_json(400, {"ok": False, "error": "请求体不是合法的 JSON"})
            return None
        if not isinstance(data, dict):
            self._send_json(400, {"ok": False, "error": "请求体必须是一个 JSON 对象"})
            return None
        return data

    def _method_not_allowed(self, allow):
        self._send_json(405, {"ok": False, "error": "该接口不支持此请求方法"}, extra={"Allow": allow})

    def _handle_api(self, method, path):
        if path == "/api/overview":
            if method != "GET":
                self._method_not_allowed("GET")
                return
            try:
                payload = overview_payload()
            except Exception as exc:
                traceback.print_exc()
                self._send_json(500, {"ok": False, "error": "读取状态失败：%s" % exc})
                return
            self._send_json(200, payload)
            return

        if path == "/api/activate":
            if method != "POST":
                self._method_not_allowed("POST")
                return
            body = self._read_json_body()
            if body is None:
                return
            lock = self.server.activate_lock
            if not lock.acquire(blocking=False):
                self._send_json(409, {"ok": False, "error": "已有「保存并激活」操作正在进行，请稍候再试"})
                return
            try:
                status, payload = activate_flow(body)
            except Exception as exc:
                traceback.print_exc()
                status, payload = 500, {"ok": False, "error": "激活过程出错：%s" % exc}
            finally:
                lock.release()
            self._send_json(status, payload)
            return

        if path == "/api/check":
            if method != "POST":
                self._method_not_allowed("POST")
                return
            body = self._read_json_body()
            if body is None:
                return
            st = _safe_daemon_status()
            if not st.get("running"):
                self._send_json(400, {"ok": False, "error": "守护进程未运行，请先点击「保存并激活」"})
                return
            reply = send_command("check")
            if reply is None:
                self._send_json(502, {"ok": False, "error": "守护进程未响应「立即检测」指令，请稍后重试"})
                return
            self._send_json(200, {"ok": True})
            return

        if path == "/api/open-portal":
            if method != "POST":
                self._method_not_allowed("POST")
                return
            body = self._read_json_body()
            if body is None:
                return
            try:
                ok, message = run_open_portal()
            except Exception as exc:
                ok, message = False, "打开认证页时出现异常：%s" % exc
            self._send_json(200, {"ok": bool(ok), "message": str(message or "")})
            return

        if path == "/api/uninstall-autostart":
            if method != "POST":
                self._method_not_allowed("POST")
                return
            body = self._read_json_body()
            if body is None:
                return
            try:
                payload = uninstall_autostart_flow()
            except Exception as exc:
                payload = {"ok": False, "message": "卸载开机自启时出现异常：%s" % exc}
            self._send_json(200, payload)
            return

        if path == "/api/shutdown":
            if method != "POST":
                self._method_not_allowed("POST")
                return
            body = self._read_json_body()
            if body is None:
                return
            # 先把 {ok:true} 写回去，再在后台线程里 shutdown，避免死锁/连接被提前掐断。
            self._send_json(200, {"ok": True})
            self.server.request_shutdown()
            return

        self._send_json(404, {"ok": False, "error": "接口不存在"})


class WebUIServer(ThreadingHTTPServer):
    """ThreadingHTTPServer + 会话 token + activate 互斥锁 + 可测试的优雅退出。"""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, handler_class=WebUIHandler, token="", html_path=None):
        self.token = token or ""
        self.html_path = html_path or HTML_PATH
        self.activate_lock = threading.Lock()
        self._shutdown_lock = threading.Lock()
        self._shutdown_started = False
        self.shutdown_requested_at = None
        super().__init__(server_address, handler_class)

    def request_shutdown(self):
        """请求优雅退出：后台线程调用 shutdown() 让 serve_forever 返回，再关闭监听 socket。"""
        with self._shutdown_lock:
            if self._shutdown_started:
                return
            self._shutdown_started = True
            self.shutdown_requested_at = time.time()
        t = threading.Thread(target=self._shutdown_worker, name="gdou-webui-shutdown", daemon=True)
        t.start()

    def _shutdown_worker(self):
        try:
            self.shutdown()
        except Exception:
            pass
        try:
            self.server_close()
        except Exception:
            pass


def create_server(port=0, token=None, html_path=None):
    """创建监听 127.0.0.1 的服务实例（不启动 serve_forever）。port=0 自动选空闲端口。"""
    if token is None:
        token = secrets.token_urlsafe(32)
    return WebUIServer((HOST, int(port)), WebUIHandler, token=token, html_path=html_path)


def build_console_url(server):
    port = server.server_address[1]
    return "http://127.0.0.1:%d/?t=%s" % (port, server.token)


def main(argv=None):
    parser = argparse.ArgumentParser(description="GDOU.NET 自动登录 · 本地网页控制台")
    parser.add_argument("--port", type=int, default=0,
                        help="监听端口（仅 127.0.0.1；默认 0 表示自动选择空闲端口）")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    args = parser.parse_args(argv)
    if args.port < 0 or args.port > 65535:
        print("端口不合法：%s（需在 0 到 65535 之间）" % args.port, file=sys.stderr)
        return 2
    token = secrets.token_urlsafe(32)
    try:
        server = create_server(port=args.port, token=token)
    except OSError as exc:
        print("启动本地控制台失败：%s" % exc, file=sys.stderr)
        print("如果端口 %s 已被占用，请换一个端口（--port N），或使用默认 --port 0 自动选择。" % args.port,
              file=sys.stderr)
        return 1
    url = build_console_url(server)
    print("GDOU.NET 自动登录 · 本地网页控制台")
    print(url)
    print("仅监听本机 127.0.0.1；关闭本窗口或点击页面上的「关闭控制台」即可退出。")
    sys.stdout.flush()
    if not args.no_browser:
        try:
            webbrowser.open(url)
        except Exception as exc:
            print("自动打开浏览器失败：%s；请手动复制上面的地址到浏览器打开。" % exc)
            sys.stdout.flush()
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            server.server_close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
