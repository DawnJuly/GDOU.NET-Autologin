#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""广东海洋大学校园网（GDOU.NET）自动认证与保活。

协议：深澜 srun（srun_portal）。只依赖 Python 3.8+ 标准库，无需安装任何第三方包。

守护进程的节奏：
  * 使用电脑时：每隔 check_interval 秒确认能否上网，掉线就自动认证；
    认证失败按 retry_interval 逐步退避（最长 300 秒）后再试。
  * 超过 idle_timeout 秒没有键盘/鼠标操作：停止一切网络探测与登录，
    只每 idle_poll_interval 秒读一次 Windows 的空闲时间（不访问网络）。
  * 重新操作电脑 / 从睡眠唤醒：立即恢复检测并尝试重新认证。

命令行：
    python gdou_login.py --daemon       # 守护模式（开机自启动使用）
    python gdou_login.py --once         # 检测一次，未联网就登录一次
    python gdou_login.py --force        # 即使已联网也走一次认证接口（调试凭据）
    python gdou_login.py --probe        # 诊断：配置、网络、认证服务器探测
    python gdou_login.py --status       # 查看外网与守护进程状态
    python gdou_login.py --open-portal  # 打开认证网页
    python gdou_login.py --logout       # 注销当前 IP（调试用）
"""

import argparse
import concurrent.futures
import copy
import ctypes
import hashlib
import hmac
import http.server
import json
import math
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

# ----------------------------------------------------------------------------
# 常量
# ----------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
LOG_DIR = os.path.join(BASE_DIR, "logs")
LOG_PATH = os.path.join(LOG_DIR, "gdou_login.log")
LOCK_PATH = os.path.join(BASE_DIR, "gdou_login.lock")

# 空闲调度（秒）
STARTUP_GRACE = 180.0     # 进程刚启动后的宽限期：期间即使没有输入也先确保连上网
WAKE_GRACE = 120.0        # 睡眠唤醒后的宽限期：先检查/重连，再按空闲规则决定是否暂停
GAP_TOLERANCE = 30.0      # 两次 step 的间隔超过“上次等待 + 该值” => 认为系统睡过一觉
MAX_BACKOFF = 300.0       # 认证失败退避上限

# 深澜自定义 base64 字母表
ALPHA = "LVoJPiCN2R8G90yg+hmFHuacZ1OWMnrsSTXkYpUq/3dlbfKwv6xztjI7DeBE45QA"
# info 字段前缀，深澜 2020 之后的后端用 SRBX1
INFO_PREFIX = "{SRBX1}"
ENC_VER = "srun_bx1"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

# 很多校园网只对“像浏览器的请求”才吐认证页，对 Accept:*/* 的请求直接回一个空 <html></html>。
# 所以探测阶段必须带浏览器请求头，否则永远找不到认证页。
BROWSER_HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
}

# 用来判断“是否真的能上网”的探测地址。未认证时这些地址会被劫持到认证页，
# 所以不能只看状态码：204 直通只认 204；返回 200 的地址要校验正文指纹。
PROBE_TARGETS = [
    ("http://connect.rom.miui.com/generate_204", "204"),
    ("http://www.gstatic.com/generate_204", "204"),
    ("http://connectivitycheck.platform.hicloud.com/generate_204", "204"),
    ("http://captive.apple.com/hotspot-detect.html", "apple"),
    ("http://www.msftconnecttest.com/connecttest.txt", "msft"),
]

# 未认证时用来“钓”出认证页的地址。msftconnecttest 就是 Windows 自己判定
# “需要打开浏览器登录”时用的那个，命中率最高。
CAPTIVE_DETECT_URLS = [
    "http://www.msftconnecttest.com/redirect",
    "http://www.msftconnecttest.com/connecttest.txt",
    "http://captive.apple.com/hotspot-detect.html",
    "http://connect.rom.miui.com/generate_204",
    "http://www.gstatic.com/generate_204",
    "http://www.baidu.com/",
]

# 响应里出现这些词，基本就是认证页
PORTAL_URL_HINT = re.compile(r"srun_portal|/cgi-bin/get_challenge|eportal|ac_id=|"
                             r"wlan_user_ip|portal|login", re.I)

# 没检测到认证页面时，按顺序尝试这些深澜常见地址
DEFAULT_PORTAL_CANDIDATES = ["10.0.0.55", "10.0.1.1"]

NO_WINDOW = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW

# ---- 配置项 / 环境变量 ------------------------------------------------------
ENV_FIELDS = {
    "username": "GDOU_USERNAME",
    "password": "GDOU_PASSWORD",
    "domain": "GDOU_DOMAIN",
    "portal": "GDOU_PORTAL",
    "ac_id": "GDOU_AC_ID",
    "wifi_ssid": "GDOU_WIFI_SSID",
    "check_interval": "GDOU_CHECK_INTERVAL",
    "retry_interval": "GDOU_RETRY_INTERVAL",
    "idle_timeout": "GDOU_IDLE_TIMEOUT",
    "idle_poll_interval": "GDOU_IDLE_POLL_INTERVAL",
}
ENV_NOTES = {
    "GDOU_USERNAME": "学号 / 工号（必需）",
    "GDOU_PASSWORD": "上网密码（必需）",
    "GDOU_DOMAIN": "运营商后缀，如 telecom / cmcc / unicom（可空）",
    "GDOU_PORTAL": "认证服务器地址，如 10.129.1.1（可空，留空自动探测）",
    "GDOU_AC_ID": "认证参数 ac_id（默认 17）",
    "GDOU_WIFI_SSID": "校园 Wi-Fi 名称（默认 GDOU.NET）",
    "GDOU_CHECK_INTERVAL": "在线时检查间隔秒数（默认 60）",
    "GDOU_RETRY_INTERVAL": "认证失败后的重试间隔秒数（默认 15）",
    "GDOU_IDLE_TIMEOUT": "无操作多少秒后暂停检测，0=不暂停（默认 1800）",
    "GDOU_IDLE_POLL_INTERVAL": "空闲时检查键鼠活动的间隔秒数（默认 5）",
}
REQUIRED_ENV = ["GDOU_USERNAME", "GDOU_PASSWORD"]
INT_FIELDS = ("check_interval", "retry_interval", "idle_timeout", "idle_poll_interval")
INT_RANGES = {
    "check_interval": (1, 86400),
    "retry_interval": (1, 3600),
    "idle_timeout": (0, 86400),
    "idle_poll_interval": (1, 60),
}
STRING_FIELDS = ("username", "password", "domain", "portal", "ac_id",
                 "wifi_ssid", "n", "type", "os", "name")
LIST_FIELDS = ("ac_id_candidates", "portal_candidates")
SAVE_FIELDS = STRING_FIELDS + LIST_FIELDS + INT_FIELDS
DEFAULTS = {
    "username": "",
    "password": "",
    "domain": "",
    "portal": "10.129.1.1",
    "ac_id": "17",
    "ac_id_candidates": ["17", "1"],
    "portal_candidates": ["10.129.1.1"] + list(DEFAULT_PORTAL_CANDIDATES),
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


# ----------------------------------------------------------------------------
# 日志
# ----------------------------------------------------------------------------
class Log:
    def __init__(self, path=None, echo=True):
        self.path = path
        self.echo = echo
        self._lock = threading.Lock()
        if path:
            # 目录建不出来（只读安装位置/权限不足）不应该让程序直接崩掉
            try:
                d = os.path.dirname(path)
                if d:
                    os.makedirs(d, exist_ok=True)
            except Exception:
                pass

    def __call__(self, msg, level="INFO"):
        line = "%s [%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), level, msg)
        with self._lock:
            if self.echo:
                try:
                    print(line, flush=True)
                except Exception:
                    pass
            if self.path:
                try:
                    self._rotate()
                    with open(self.path, "a", encoding="utf-8") as f:
                        f.write(line + "\n")
                except Exception:
                    pass

    def _rotate(self, limit=2 * 1024 * 1024):
        try:
            if os.path.exists(self.path) and os.path.getsize(self.path) > limit:
                bak = self.path + ".1"
                if os.path.exists(bak):
                    os.remove(bak)
                os.replace(self.path, bak)
        except Exception:
            pass


# ----------------------------------------------------------------------------
# 深澜 srun 加密算法（与官网 JS 的 xEncode / base64 完全等价）
# ----------------------------------------------------------------------------
def _ordat(msg, idx):
    return ord(msg[idx]) if len(msg) > idx else 0


def _sencode(msg, key):
    """把字符串按 4 字节切分成 32 位字（小端）"""
    out = []
    for i in range(0, len(msg), 4):
        out.append(_ordat(msg, i)
                   | _ordat(msg, i + 1) << 8
                   | _ordat(msg, i + 2) << 16
                   | _ordat(msg, i + 3) << 24)
    if key:
        out.append(len(msg))
    return out


def _lencode(msg, key):
    """32 位字还原成字符串（小端，逐字节）"""
    n = len(msg)
    ll = (n - 1) << 2
    if key:
        m = msg[n - 1]
        if m < ll - 3 or m > ll:
            return None
        ll = m
    buf = []
    for w in msg:
        buf.append(chr(w & 0xFF))
        buf.append(chr((w >> 8) & 0xFF))
        buf.append(chr((w >> 16) & 0xFF))
        buf.append(chr((w >> 24) & 0xFF))
    text = "".join(buf)
    return text[:ll] if key else text


def xencode(msg, key):
    """深澜的 XXTEA 变种加密"""
    if not msg:
        return ""
    pwd = _sencode(msg, True)
    pwdk = _sencode(key, False)
    if len(pwdk) < 4:
        pwdk += [0] * (4 - len(pwdk))

    n = len(pwd) - 1
    z = pwd[n]
    y = pwd[0]
    c = 0x86014019 | 0x183639A0  # 0x9E3779B9
    m = 0
    e = 0
    p = 0
    d = 0
    q = math.floor(6 + 52 / (n + 1))
    while q > 0:
        d = (d + c) & 0xFFFFFFFF
        e = (d >> 2) & 3
        p = 0
        while p < n:
            y = pwd[p + 1]
            m = (z >> 5) ^ (y << 2)
            m += ((y >> 3) ^ (z << 4)) ^ (d ^ y)
            m += pwdk[(p & 3) ^ e] ^ z
            pwd[p] = (pwd[p] + m) & 0xFFFFFFFF
            z = pwd[p]
            p += 1
        y = pwd[0]
        m = (z >> 5) ^ (y << 2)
        m += ((y >> 3) ^ (z << 4)) ^ (d ^ y)
        m += pwdk[(p & 3) ^ e] ^ z
        pwd[n] = (pwd[n] + m) & 0xFFFFFFFF
        z = pwd[n]
        q -= 1
    return _lencode(pwd, False)


def srun_base64(s):
    """深澜自定义字母表的 base64"""
    if not s:
        return s
    pad = "="
    out = []
    imax = len(s) - len(s) % 3
    for i in range(0, imax, 3):
        b10 = (ord(s[i]) << 16) | (ord(s[i + 1]) << 8) | ord(s[i + 2])
        out.append(ALPHA[b10 >> 18])
        out.append(ALPHA[(b10 >> 12) & 63])
        out.append(ALPHA[(b10 >> 6) & 63])
        out.append(ALPHA[b10 & 63])
    rest = len(s) - imax
    if rest == 1:
        b10 = ord(s[imax]) << 16
        out.append(ALPHA[b10 >> 18] + ALPHA[(b10 >> 12) & 63] + pad + pad)
    elif rest == 2:
        b10 = (ord(s[imax]) << 16) | (ord(s[imax + 1]) << 8)
        out.append(ALPHA[b10 >> 18] + ALPHA[(b10 >> 12) & 63]
                   + ALPHA[(b10 >> 6) & 63] + pad)
    return "".join(out)


def md5_hex(text):
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def sha1_hex(text):
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def hmac_md5_hex(key, text):
    return hmac.new(key.encode("utf-8"), text.encode("utf-8"), hashlib.md5).hexdigest()


def build_info(username, password, ip, acid, token):
    """构造 info 字段：{SRBX1} + base64(xencode(json))"""
    plain = json.dumps({
        "username": username,
        "password": password,
        "ip": ip,
        "acid": acid,
        "enc_ver": ENC_VER,
    }, separators=(",", ":"), ensure_ascii=False)
    # 深澜的 xencode 只处理 latin-1 范围字符，非 ASCII 会报错
    plain.encode("latin-1")
    return INFO_PREFIX + srun_base64(xencode(plain, token))


def build_chksum(token, username, hmd5, ac_id, ip, n, typ, info):
    chk = token + username
    chk += token + hmd5
    chk += token + ac_id
    chk += token + ip
    chk += token + n
    chk += token + typ
    chk += token + info
    return sha1_hex(chk)



# ----------------------------------------------------------------------------
# 网络工具
# ----------------------------------------------------------------------------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # 禁止自动跟随，方便拿 Location 判断是否被劫持


def http_get(url, timeout=6, follow=False, headers=None):
    """返回 (status, headers_dict, body_bytes, final_url)，3xx 也当正常结果返回"""
    hdrs = dict(BROWSER_HEADERS)
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    handlers = [] if follow else [_NoRedirect()]
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read(), resp.geturl()
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
        except Exception:
            body = b""
        return exc.code, dict(exc.headers or {}), body, url


def decode(body):
    if isinstance(body, bytes):
        for enc in ("utf-8", "gbk", "latin-1"):
            try:
                return body.decode(enc)
            except Exception:
                continue
        return body.decode("utf-8", "replace")
    return body


def local_ip_for(host, port=80):
    """本机在通往 host 的那块网卡上的 IP"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, port))
        return s.getsockname()[0]
    except Exception:
        return None
    finally:
        s.close()


def _decode_console(raw):
    """系统命令输出可能是 UTF-8（netsh）也可能是 GBK（route），逐个试，绝不让它抛异常"""
    if not raw:
        return ""
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", "replace")


def _run_text(cmd, timeout=20):
    """按字节取命令行输出再解码。用 text=True 会按 locale 解码，
    遇到编码不匹配会在读取线程里抛 UnicodeDecodeError 并把进程卡死。"""
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=timeout, creationflags=NO_WINDOW)
    except Exception:
        return ""
    return _decode_console(proc.stdout)


def default_gateway():
    """默认网关（第一条 0.0.0.0 路由）"""
    for line in _run_text(["route", "print", "-4"]).splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0] == "0.0.0.0" and parts[1] == "0.0.0.0":
            return parts[2]
    return None


def _probe_payload_ok(kind, status, body):
    """校验外网探测响应。认证页/劫持页也常返回 200，所以不能只看状态码。"""
    if kind == "204":
        return status == 204
    text = decode(body or b"")[:4096].strip().lower()
    if kind == "apple":
        return status == 200 and bool(re.search(r"<title>\s*success\s*</title>", text))
    if kind == "msft":
        return status == 200 and text == "microsoft connect test"
    return False


def internet_ok(timeout=4):
    """能否直连外网（True = 已认证、可以正常上网）。

    多个探测地址并行请求，任意一个命中即在线；全部请求限时 timeout 秒，
    未认证时就算被劫持页或超时拖住，也不会把一次检查拖成几十秒。
    """
    def probe(target):
        url, kind = target
        try:
            status, _hdrs, body, _final = http_get(url, timeout=timeout, follow=False)
        except Exception:
            return False
        return _probe_payload_ok(kind, status, body)

    pool = concurrent.futures.ThreadPoolExecutor(
        max_workers=len(PROBE_TARGETS), thread_name_prefix="gdou-probe")
    try:
        pending = {pool.submit(probe, t) for t in PROBE_TARGETS}
        deadline = time.monotonic() + timeout + 1.0
        while pending:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            done, pending = concurrent.futures.wait(
                pending, timeout=left,
                return_when=concurrent.futures.FIRST_COMPLETED)
            if not done:
                break
            for fut in done:
                try:
                    if fut.result():
                        return True
                except Exception:
                    pass
        return False
    finally:
        # 不等慢的探测线程：它们的 socket 自带 timeout，最多再活 timeout 秒
        pool.shutdown(wait=False)


# ----------------------------------------------------------------------------
# 认证服务器 / Wi-Fi
# ----------------------------------------------------------------------------
def _host_of(url):
    parts = urllib.parse.urlsplit(url if "://" in url else "http://" + url)
    return parts.netloc or ""


def _looks_blank(text):
    """校园网 AC 对“不像浏览器”的请求经常只回一个空壳：<html></html>"""
    t = re.sub(r"\s+", "", (text or "").lower())
    return t in ("", "<html></html>", "<html/>",
                 "<html><head></head><body></body></html>",
                 "<html><body></body></html>")


def _dns_hijack_ip():
    """认证网关上常见做法：任何域名都解析到同一个 IP，那个 IP 通常就是认证服务器"""
    for host in ("zz9f3a-portal-detect.invalid", "no-such-host-8c7f1.example.com"):
        try:
            ip = socket.gethostbyname(host)
        except Exception:
            continue
        if ip and not ip.startswith(("127.", "0.")):
            return ip
    return None


def detect_interception(log=None):
    """未认证时“钓”出真实的认证页地址。

    返回候选列表 [(host, ac_id, page_url)]；同时记录 _last_portal_page 供 --open-portal 使用。
    """
    global _last_portal_page
    _last_portal_page = None
    hits = []
    saw_blank = False

    for url in CAPTIVE_DETECT_URLS:
        try:
            status, hdrs, body, _final = http_get(url, timeout=5)
        except Exception:
            continue
        text = decode(body)
        loc = hdrs.get("Location") or hdrs.get("location") or ""

        cands = [loc] if loc else []
        cands += re.findall(r"https?://[^\s\"'<>]+", text)

        matched = None
        for cand in cands:
            cand = cand.strip().strip("\"'")
            if not cand.lower().startswith("http"):
                continue
            if PORTAL_URL_HINT.search(cand):
                matched = cand
                break

        if matched:
            host = _host_of(matched)
            ac = re.search(r"ac_id=(\d+)", matched)
            if host and not any(h[0] == host for h in hits):
                hits.append((host, ac.group(1) if ac else None, matched))
        elif status in (200, 204) and _looks_blank(text):
            saw_blank = True

    if not hits and saw_blank:
        # 所有请求都只拿到空壳：试试 DNS 劫持，把解析到的 IP 当认证服务器
        ip = _dns_hijack_ip()
        if ip:
            hits.append((ip, None, "http://%s/" % ip))

    if hits:
        _last_portal_page = hits[0][2]
    return hits


def probe_portal(host, username, ip, timeout=4):
    """确认 host 是不是深澜认证服务器：get_challenge 能返回 challenge 就是"""
    url = "http://%s/cgi-bin/get_challenge?callback=cb&username=%s&ip=%s&_=%d" % (
        host, urllib.parse.quote(username), urllib.parse.quote(ip or ""), int(time.time() * 1000))
    try:
        status, _h, body, _f = http_get(url, timeout=timeout)
    except Exception as exc:
        return False, "连接失败：%s" % exc
    text = decode(body)
    m = re.search(r'"challenge"\s*:\s*"([^"]*)"', text)
    if m:
        return True, text
    return False, text.strip()[:200]


def find_portal(cfg, log):
    """返回 (host, ac_id)"""
    global _cached_portal

    if cfg.get("portal"):
        host = _host_of(cfg["portal"])
        ip = local_ip_for(host.split(":")[0])
        ok, _ = probe_portal(host, cfg["username"], ip)
        if ok:
            log("使用配置里的认证服务器：%s" % host)
            ac = cfg.get("ac_id") or None
            _cached_portal = (host, ac)
            return host, ac
        log("配置的认证服务器 %s 无响应，改为自动探测" % host, "WARN")

    if _cached_portal:
        host, ac = _cached_portal
        ip = local_ip_for(host.split(":")[0])
        ok, _ = probe_portal(host, cfg["username"], ip)
        if ok:
            log("复用上次的认证服务器：%s" % host)
            return host, ac
        log("上次的认证服务器 %s 这次无响应，重新探测" % host, "WARN")
        _cached_portal = None

    for host, ac, page in detect_interception(log):
        ip = local_ip_for(host.split(":")[0])
        ok, detail = probe_portal(host, cfg["username"], ip)
        if ok:
            log("从认证页探测到服务器：%s（ac_id=%s）" % (host, ac))
            _cached_portal = (host, ac)
            return host, ac
        log("候选 %s 不是深澜接口：%s" % (host, detail[:80]), "WARN")

    candidates = []
    gw = default_gateway()
    if gw:
        candidates.append(gw)
    candidates += cfg.get("portal_candidates") or DEFAULT_PORTAL_CANDIDATES

    seen = set()
    for cand in candidates:
        host = _host_of(cand)
        if not host or host in seen:
            continue
        seen.add(host)
        ip = local_ip_for(host.split(":")[0])
        ok, _ = probe_portal(host, cfg["username"], ip)
        if ok:
            log("探测到认证服务器：%s" % host)
            _cached_portal = (host, None)
            return host, None
    return None, None


def current_ssid():
    """当前连着的 Wi-Fi 名字（读不到就返回 None）"""
    out = _run_text(["netsh", "wlan", "show", "interfaces"], timeout=10)
    m = re.search(r"^\s+SSID\s+:\s*(.+)$", out, re.M)
    return m.group(1).strip() if m else None


def wifi_connect(ssid, log):
    """尝试连接 Wi-Fi（需要系统里已保存该 SSID 的配置文件）"""
    if not ssid:
        return False
    try:
        profiles = _run_text(["netsh", "wlan", "show", "profiles"], timeout=20)
        if not profiles:
            log("读取 Wi-Fi 配置列表失败，跳过自动连接", "WARN")
            return False
        if ssid not in profiles:
            log("系统里还没有 Wi-Fi「%s」的配置，跳过自动连接"
                "（在 Windows 里手动连一次并勾选自动连接即可）" % ssid, "WARN")
            return False

        out = _run_text(["netsh", "wlan", "connect", "name=" + ssid, "ssid=" + ssid], timeout=25)
        if "已成功" in out or "successfully" in out.lower():
            log("已发起 Wi-Fi 连接：%s" % ssid)
            time.sleep(5)
            return True
        if "需要提升" in out or "requires elevation" in out.lower():
            log("自动连 Wi-Fi 需要管理员权限；建议让 Windows 自己连（勾选「自动连接」）", "WARN")
            return False
        log("连接 Wi-Fi 失败：%s" % out.strip()[:160], "WARN")
    except Exception as exc:
        log("连接 Wi-Fi 出错：%s" % exc, "WARN")
    return False


# ----------------------------------------------------------------------------
# 登录
# ----------------------------------------------------------------------------
_token = ""
_last_portal_page = None   # 最近一次探测到的认证页地址，供 --open-portal 使用
_cached_portal = None      # 上次成功用过的 (host, ac_id)，优先复用，省掉每轮完整探测

# 认证接口说成功之后，再确认外网真的通了才算成功（间隔越短越好）
VERIFY_DELAYS = (0.0, 1.0, 1.5)


def full_username(cfg):
    """按运营商后缀补全账号（login/logout 共用）"""
    username = cfg["username"]
    if cfg.get("domain"):
        domain = cfg["domain"] if cfg["domain"].startswith("@") else "@" + cfg["domain"]
        if not username.endswith(domain):
            username = username + domain
    return username


def _verify_online(log, failure_message=None):
    """认证接口回成功并不代表真能上网；再探测几次外网确认。"""
    for delay in VERIFY_DELAYS:
        if delay:
            time.sleep(delay)
        try:
            if internet_ok():
                return True
        except Exception:
            pass
    log(failure_message or ("认证接口返回成功，但仍无法访问外网：可能未真正上线、欠费/限速，"
                            "或需要先在认证网页里选择运营商套餐"), "WARN")
    return False


def _is_ac_id_error(reason):
    r = str(reason or "").lower()
    return ("ac_id" in r) or ("acid" in r) or ("ac-id" in r)


def login_once(cfg, log, verbose=False):
    """执行一次完整登录。只有“认证接口成功 + 外网确实可通”才返回 True。"""
    global _token

    username = full_username(cfg)
    password = cfg["password"]

    host, detected_ac = find_portal(cfg, log)
    if not host:
        ssid = current_ssid()
        log("当前 Wi-Fi：%s" % (ssid or "（读不到/没连 Wi-Fi）"), "ERROR")
        if ssid and cfg.get("wifi_ssid") and ssid != cfg["wifi_ssid"]:
            log("注意：当前连的不是「%s」，校园网认证只在校园 Wi-Fi 下才有意义"
                % cfg["wifi_ssid"], "ERROR")
        log("没能找到校园网认证服务器。可能原因：没连上校园网 / 已经在线 / 认证页改版", "ERROR")
        if _last_portal_page:
            log("但探测到了认证页：%s ，可以手动打开它（或双击 打开认证页.bat）"
                % _last_portal_page, "ERROR")
        else:
            log("可以双击 打开认证页.bat 让浏览器直接跳到认证页；"
                "也可以把认证服务器地址填进 config.json 的 portal 字段", "ERROR")
        return False

    base = "http://%s" % host
    ip = local_ip_for(host.split(":")[0]) or ""

    ac_ids = []
    for cand in [cfg.get("ac_id"), detected_ac] + list(cfg.get("ac_id_candidates") or ["1"]):
        if cand and str(cand) not in ac_ids:
            ac_ids.append(str(cand))
    if not ac_ids:
        ac_ids = ["1"]

    n = str(cfg.get("n") or "200")
    typ = str(cfg.get("type") or "1")
    os_name = cfg.get("os") or "windows+10"
    dev_name = cfg.get("name") or "windows"

    for index, ac_id in enumerate(ac_ids):
        # 1) 取 token
        ts = int(time.time() * 1000)
        challenge_url = ("%s/cgi-bin/get_challenge?callback=cb%d&username=%s&ip=%s&_=%d"
                         % (base, ts, urllib.parse.quote(username),
                            urllib.parse.quote(ip), ts))
        try:
            status, _h, body, _f = http_get(challenge_url, timeout=6)
        except Exception as exc:
            log("获取 token 失败：%s" % exc, "ERROR")
            return False
        text = decode(body)
        m = re.search(r'"challenge"\s*:\s*"([^"]*)"', text)
        if not m:
            log("认证服务器返回内容异常：%s" % text.strip()[:200], "ERROR")
            return False
        _token = m.group(1)

        # token 里带了真实 client_ip 时以它为准（多网卡/路由时更准）
        ipm = re.search(r'"client_ip"\s*:\s*"([^"]*)"', text)
        if ipm and ipm.group(1):
            ip = ipm.group(1)

        if verbose:
            log("token=%s  ip=%s  ac_id=%s" % (_token[:8] + "...", ip, ac_id))

        # 2) 算三个加密字段
        info = build_info(username, password, ip, ac_id, _token)
        hmd5 = hmac_md5_hex(_token, password)
        chksum = build_chksum(_token, username, hmd5, ac_id, ip, n, typ, info)

        # 3) 发起登录
        params = {
            "callback": "cb%d" % ts,
            "action": "login",
            "username": username,
            "password": "{MD5}" + hmd5,
            "ac_id": ac_id,
            "ip": ip,
            "chksum": chksum,
            "info": info,
            "n": n,
            "type": typ,
            "os": os_name,
            "name": dev_name,
            "double_stack": "0",
            "_": str(ts),
        }
        login_url = "%s/cgi-bin/srun_portal?%s" % (base, urllib.parse.urlencode(params))
        try:
            status, _h, body, _f = http_get(
                login_url, timeout=8,
                headers={"Referer": "%s/srun_portal_pc?ac_id=%s" % (base, ac_id)})
        except Exception as exc:
            log("登录请求失败：%s" % exc, "ERROR")
            continue

        text = decode(body)
        result = _parse_jsonp(text)
        if verbose:
            log("服务器返回：%s" % text.strip()[:300])
        if _login_ok(result):
            log("认证成功（ac_id=%s，账号 %s）" % (ac_id, username))
            if _verify_online(log):
                log("登录成功，已联网 ✓")
                return True
            return False

        reason = ""
        if isinstance(result, dict):
            reason = result.get("error_msg") or result.get("error") or result.get("suc_msg") or ""
        reason = str(reason)
        low = reason.lower()
        # 有些情况下认证网关已经接受登录，却因 BAS 处理慢/回执丢失返回
        # “AUTH failed, BAS respond timeout.”。此时不要立刻判死并反复重登：
        # 先探测外网，确实已通则按成功处理，避免守护进程把在线状态误报为失败。
        timeout_text = (low + " " + (text or "").lower())
        if ("timeout" in timeout_text or "timed out" in timeout_text or "超时" in timeout_text) \
                and "ldap_bind" not in low and "ip_already_online" not in low \
                and not _is_ac_id_error(reason):
            log("认证服务器回执超时（ac_id=%s）：%s；先探测外网确认是否其实已经上线"
                % (ac_id, reason or "响应超时"), "WARN")
            if _verify_online(log, "服务器回执超时，且外网仍不可用；稍后按重试间隔再检测"):
                log("服务器回执超时，但外网已经恢复，判定登录成功（ac_id=%s）" % ac_id)
                return True
            return False
        log("登录被拒绝（ac_id=%s）：%s" % (ac_id, reason or text.strip()[:160]), "WARN")
        if not isinstance(result, dict):
            # 返回的不是 JSON（网关错误页等）：换一个 ac_id 候选再碰碰运气
            if index + 1 < len(ac_ids):
                continue
            return False
        if "ip_already_online" in low:
            log("服务器表示该 IP 已经在线（可能是同一账号的其它设备占着会话）；"
                "本轮不重复抢登，稍后再检查", "WARN")
            return False
        if "ldap_bind" in low:
            log("这通常表示账号或密码不对：请先用浏览器打开认证页确认密码，"
                "再到控制台更新（保存后会立即重载）", "WARN")
            return False
        if _is_ac_id_error(reason) and index + 1 < len(ac_ids):
            log("ac_id=%s 可能无效，改用下一个候选重试" % ac_id, "WARN")
            continue
        return False

    return False


def logout_once(cfg, log):
    """注销当前 IP，调试用。服务器回执成功，或注销后确实断网了，都算成功"""
    host, detected_ac = find_portal(cfg, log)
    if not host:
        log("没能找到认证服务器，无法注销", "ERROR")
        return False

    username = full_username(cfg)
    ac_id = str(cfg.get("ac_id") or detected_ac or "1")
    ip = local_ip_for(host.split(":")[0]) or ""

    params = {
        "callback": "cb",
        "action": "logout",
        "username": username,
        "ac_id": ac_id,
        "ip": ip,
        "_": str(int(time.time() * 1000)),
    }
    url = "http://%s/cgi-bin/srun_portal?%s" % (host, urllib.parse.urlencode(params))
    try:
        _status, _h, body, _f = http_get(url, timeout=8)
    except Exception as exc:
        log("注销请求失败：%s" % exc, "ERROR")
        return False

    text = decode(body)
    result = _parse_jsonp(text)
    ecode = result.get("ecode") if isinstance(result, dict) else None
    time.sleep(2)
    if str(ecode) == "0" or not internet_ok():
        log("已注销（服务器回执：%s）" % text.strip()[:160])
        return True
    log("注销可能未生效，外网仍可访问：%s" % text.strip()[:160], "WARN")
    return False


def _parse_jsonp(text):
    text = (text or "").strip()
    if text.startswith("{"):
        try:
            return json.loads(text)
        except Exception:
            pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(text[start:end + 1])
        except Exception:
            pass
    return None


def _login_ok(result):
    """判断认证接口是否真的成功。"""
    if not isinstance(result, dict):
        return False
    # 这个 IP 已经在线时，服务器会直接回 ecode:0 + suc_msg=ip_already_online_error，
    # 那并不是真的完成了一次认证，不能算成功（portal 自己的 JS 也是当提示处理的）。
    if str(result.get("suc_msg", "")).lower() == "ip_already_online_error":
        return False
    err = str(result.get("error", "")).strip().lower()
    ecode = str(result.get("ecode", "")).strip()
    if err in ("ok", "success"):
        return True
    if ecode == "0" and err in ("", "ok", "success"):
        return True
    return False


# ----------------------------------------------------------------------------
# 配置：config.json + GDOU_* 环境变量
# ----------------------------------------------------------------------------
class ConfigError(Exception):
    """配置无效（消息是面向用户的中文说明）"""


def _env_get(name, strip=True):
    v = os.environ.get(name)
    if v is None:
        return None
    if strip:
        v = v.strip()
    if v == "":
        return None
    return v


def _normalize_field(field, value):
    """把一项配置规范成正确的类型；不合法时抛 ValueError（中文原因）"""
    if field in INT_FIELDS:
        if isinstance(value, bool) or value is None or isinstance(value, (dict, list, tuple)):
            raise ValueError("%s 必须是整数" % field)
        if isinstance(value, float):
            if not value.is_integer():
                raise ValueError("%s 必须是整数" % field)
            n = int(value)
        else:
            try:
                n = int(str(value).strip())
            except Exception:
                raise ValueError("%s 必须是整数" % field)
        lo, hi = INT_RANGES[field]
        if n < lo or n > hi:
            raise ValueError("%s 需在 %d 到 %d 之间" % (field, lo, hi))
        return n
    if field in LIST_FIELDS:
        if isinstance(value, str):
            items = value.replace("，", ",").split(",")
        elif isinstance(value, (list, tuple)):
            items = list(value)
        else:
            raise ValueError("%s 必须是列表或逗号分隔的文本" % field)
        out = []
        for item in items:
            s = str(item).strip()
            if s and s not in out:
                out.append(s)
        return out
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple)):
        raise ValueError("%s 必须是文本" % field)
    s = str(value)
    if field != "password":
        s = s.strip()
    return s


def _read_raw(path):
    """读 config.json 原文。返回 (raw_dict, exists, file_error)"""
    if not os.path.exists(path):
        return {}, False, None
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except Exception as exc:
        return {}, True, "config.json 读取失败：%s" % exc
    if not isinstance(data, dict):
        return {}, True, "config.json 顶层必须是一个 JSON 对象"
    return data, True, None


def _evaluate(path=None, use_env=True, raw=None, exists=None, file_error=None):
    """把文件配置 + 环境变量 + 默认值合成一份完整配置并做校验。

    返回 (inspection, effective_config)；inspection 里不含密码明文。
    """
    path = os.path.abspath(path or CONFIG_PATH)
    if raw is None and exists is None and file_error is None:
        raw, exists, file_error = _read_raw(path)
    if raw is None:
        raw = {}

    errors = []
    if file_error:
        errors.append(file_error)

    effective = copy.deepcopy(DEFAULTS)
    from_file = set()
    for field in SAVE_FIELDS:
        if field not in raw or raw[field] is None:
            continue
        try:
            val = _normalize_field(field, raw[field])
        except ValueError as exc:
            errors.append("config.json 的 %s：%s" % (field, exc))
            continue
        effective[field] = val
        if field == "password":
            if str(val).strip():
                from_file.add(field)
        elif field in LIST_FIELDS:
            if val:
                from_file.add(field)
        elif str(val) != "":
            from_file.add(field)

    from_env = {}
    if use_env:
        for field in ENV_FIELDS:
            name = ENV_FIELDS[field]
            val = _env_get(name, strip=(field != "password"))
            if val is None:
                continue
            try:
                nval = _normalize_field(field, val)
            except ValueError as exc:
                errors.append("环境变量 %s：%s" % (name, exc))
                continue
            effective[field] = nval
            from_env[field] = name

    missing_fields = [f for f in ("username", "password")
                      if not str(effective.get(f) or "").strip()]
    for f in ("username", "password"):
        v = str(effective.get(f) or "")
        if v:
            try:
                v.encode("latin-1")
            except UnicodeEncodeError:
                errors.append("%s 含有中文或其它非 ASCII 字符：深澜协议加密只支持 ASCII，"
                              "请改用纯英文/数字的账号密码" % f)

    env_overrides = [name for field, name in ENV_FIELDS.items()
                     if field in from_env and field in from_file]
    missing_env = [name for name in REQUIRED_ENV if _env_get(name) is None]
    env_items = []
    for field, name in ENV_FIELDS.items():
        env_items.append({
            "name": name,
            "field": field,
            "set": _env_get(name) is not None,
            "required": name in REQUIRED_ENV,
            "note": ENV_NOTES.get(name, ""),
        })

    sources = {}
    for f in ("username", "password"):
        if f in from_env:
            sources[f] = "env"
        elif f in from_file:
            sources[f] = "config"
        else:
            sources[f] = None

    eff_view = {}
    for k in ("username", "domain", "portal", "ac_id", "wifi_ssid",
              "check_interval", "retry_interval", "idle_timeout", "idle_poll_interval"):
        eff_view[k] = effective.get(k)
    eff_view["password_set"] = bool(str(effective.get("password") or "").strip())
    eff_view["ac_id_candidates"] = list(effective.get("ac_id_candidates") or [])
    eff_view["portal_candidates"] = list(effective.get("portal_candidates") or [])

    insp = {
        "path": path,
        "exists": bool(exists),
        "file_error": file_error,
        "effective": eff_view,
        "sources": sources,
        "env_overrides": env_overrides,
        "env": env_items,
        "missing_env": missing_env,
        "missing_fields": missing_fields,
        "errors": errors,
        "valid": (not errors) and (not missing_fields),
    }
    return insp, effective


def inspect_config(path=None):
    """只读体检：配置是否有效、缺哪些环境变量/字段。永不抛异常，供网页控制台直接使用。"""
    path = os.path.abspath(path or CONFIG_PATH)
    try:
        return _evaluate(path)[0]
    except Exception as exc:
        env_items = [{"name": n, "field": f, "set": _env_get(n) is not None,
                      "required": n in REQUIRED_ENV, "note": ENV_NOTES.get(n, "")}
                     for f, n in ENV_FIELDS.items()]
        eff = {}
        for k in ("username", "domain", "portal", "ac_id", "wifi_ssid",
                  "check_interval", "retry_interval", "idle_timeout", "idle_poll_interval"):
            eff[k] = DEFAULTS.get(k, "")
        eff["username"] = ""
        eff["password_set"] = False
        eff["ac_id_candidates"] = list(DEFAULTS.get("ac_id_candidates") or [])
        eff["portal_candidates"] = list(DEFAULTS.get("portal_candidates") or [])
        return {
            "path": path,
            "exists": os.path.exists(path),
            "file_error": None,
            "effective": eff,
            "sources": {"username": None, "password": None},
            "env_overrides": [],
            "env": env_items,
            "missing_env": [name for name in REQUIRED_ENV if _env_get(name) is None],
            "missing_fields": ["username", "password"],
            "errors": ["读取配置时出现意外错误：%s" % exc],
            "valid": False,
        }


def _config_problem_text(insp):
    parts = []
    if insp.get("missing_fields"):
        parts.append("缺少必填项：" + "、".join(insp["missing_fields"]))
    for e in insp.get("errors") or []:
        if e not in parts:
            parts.append(e)
    text = "；".join(parts) if parts else "配置无效"
    if insp.get("missing_fields"):
        names = [ENV_FIELDS[f] for f in insp["missing_fields"] if f in ENV_FIELDS]
        if names:
            text += "。请双击 打开控制台.bat 填写账号密码并保存，或设置环境变量 " + "、".join(names)
    return text


def load_config(path=None, *, use_env=True):
    """读取并校验配置。失败抛 ConfigError（中文、可直接展示给用户）。"""
    p = os.path.abspath(path or CONFIG_PATH)
    insp, cfg = _evaluate(p, use_env=use_env)
    if insp["valid"]:
        return cfg
    raise ConfigError(_config_problem_text(insp))


def save_config(updates, path=None):
    """保存配置（只改允许的字段；password 留空=保留旧密码）。

    校验通过后原子写盘，返回新的 inspect_config()。
    """
    if not isinstance(updates, dict):
        raise ConfigError("提交的配置格式不对（应为 JSON 对象）")
    p = os.path.abspath(path or CONFIG_PATH)
    raw, exists, file_error = _read_raw(p)
    if file_error:
        raise ConfigError(file_error + "。请先修正或删除该文件再保存。")

    merged = {}
    for k in SAVE_FIELDS:
        if k not in raw or raw[k] is None:
            continue
        try:
            merged[k] = _normalize_field(k, raw[k])
        except ValueError:
            # 旧文件里这个字段本身不合法：保留原值，交给下面的 _evaluate 统一报
            # “保存失败：config.json 的 …”；若本次 updates 覆盖了它，会用新值覆盖。
            merged[k] = raw[k]
    for key, val in updates.items():
        if key not in SAVE_FIELDS:
            continue
        if key == "password" and (val is None or (isinstance(val, str) and val == "")):
            continue  # 留空 = 不改密码
        try:
            merged[key] = _normalize_field(key, val)
        except ValueError as exc:
            raise ConfigError(str(exc))

    candidate = copy.deepcopy(DEFAULTS)
    for k in SAVE_FIELDS:
        if k in merged:
            candidate[k] = merged[k]

    insp, _eff = _evaluate(p, use_env=True, raw=candidate, exists=True, file_error=None)
    if not insp["valid"]:
        raise ConfigError("保存失败：" + _config_problem_text(insp))

    out = {}
    for k in DEFAULTS:
        out[k] = candidate.get(k, DEFAULTS[k])
    # 手写进 config.json 的未知顶层键不属于可编辑字段，但原样保留，保存时不要丢掉用户数据。
    for k, v in raw.items():
        if k not in out:
            out[k] = copy.deepcopy(v)
    directory = os.path.dirname(p) or "."
    tmp = None
    try:
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=directory)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, p)
        tmp = None
    except Exception as exc:
        raise ConfigError("写入 config.json 失败：%s" % exc)
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except Exception:
                pass
    return inspect_config(p)


# ----------------------------------------------------------------------------
# 空闲检测 / 守护调度
# ----------------------------------------------------------------------------
class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


def get_idle_seconds():
    """距离最后一次键盘/鼠标操作过去了多少秒。

    非 Windows、或读不到时返回 None（调用方应当按“正在使用”处理，不要误暂停）。
    """
    if os.name != "nt":
        return None
    try:
        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        if not user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        kernel32.GetTickCount64.restype = ctypes.c_ulonglong
        uptime_ms = int(kernel32.GetTickCount64())
        tick = int(kernel32.GetTickCount()) & 0xFFFFFFFF
        idle_ms = (tick - int(info.dwTime)) & 0xFFFFFFFF
        # 休眠时 dwTime 不走而 uptime 会走，idle 可能反而比 uptime 还大；
        # 这种异常值按“刚操作过”处理，避免刚唤醒就被判成空闲。
        if idle_ms > uptime_ms + 60000:
            return 0.0
        return idle_ms / 1000.0
    except Exception:
        return None


class Daemon:
    """守护调度器（与真实网络/时钟解耦，便于单元测试）。

    step() 决定“现在该做什么”，返回下一次该醒来的秒数；run() 负责等待与事件。
    """

    def __init__(self, cfg, log, *, idle_fn=None, mono_fn=None, wall_fn=None,
                 check_fn=None, login_fn=None, startup_grace=STARTUP_GRACE,
                 wake_grace=WAKE_GRACE, gap_tolerance=GAP_TOLERANCE):
        self.cfg = dict(cfg)
        self.log = log
        self.idle_fn = idle_fn or get_idle_seconds
        self.mono_fn = mono_fn or time.monotonic
        self.wall_fn = wall_fn or time.time
        self.check_fn = check_fn or (lambda: internet_ok(timeout=3))
        self.login_fn = login_fn or (lambda c, l: login_once(c, l))
        self.startup_grace = float(startup_grace)
        self.wake_grace = float(wake_grace)
        self.gap_tolerance = float(gap_tolerance)

        self._lock = threading.RLock()
        self.wake_event = threading.Event()
        self.stop_event = threading.Event()

        nowm = self.mono_fn()
        now = self.wall_fn()
        self.pid = os.getpid()
        self.started_at = now
        self.config_loaded_at = now
        self._mode = "active"
        self._phase = "starting"
        self._online = None
        self._fails = 0
        self._last_check_at = None
        self._last_check_result = None
        self._last_message = "守护进程已启动，等待首次检测"
        self._last_idle = None
        self._next_check_mono = nowm
        self._next_check_wall = now
        self._active_until = nowm + self.startup_grace
        self._last_step_mono = nowm
        self._last_wait = 0.0
        self._force_due = True
        self._reload_requested = False
        self._has_stepped = False

    # ---- 外部控制（控制端口线程调用） ----
    def configure(self, cfg):
        with self._lock:
            self.cfg = dict(cfg)
            self.config_loaded_at = self.wall_fn()
            self._fails = 0
            self._force_due = True
            self._next_check_mono = min(self._next_check_mono, self.mono_fn())
            self._last_message = "配置已更新，立即重新检测"
            self._online = None

    def request_check(self):
        with self._lock:
            self._force_due = True
            self._next_check_mono = min(self._next_check_mono, self.mono_fn())
        self.wake_event.set()

    def request_reload(self):
        with self._lock:
            self._reload_requested = True
        self.wake_event.set()

    def consume_reload_request(self):
        with self._lock:
            flag = self._reload_requested
            self._reload_requested = False
            return flag

    def request_stop(self):
        self.stop_event.set()
        self.wake_event.set()

    def snapshot(self):
        with self._lock:
            idle = None
            if self._last_idle is not None:
                try:
                    idle = round(float(self._last_idle), 1)
                except Exception:
                    idle = None
            return {
                "pid": self.pid,
                "started_at": self.started_at,
                "config_loaded_at": self.config_loaded_at,
                "mode": self._mode,
                "paused": self._mode == "idle",
                "online": self._online,
                "phase": self._phase,
                "user_active": self._mode == "active",
                "idle_seconds": idle,
                "idle_timeout": self.cfg.get("idle_timeout", DEFAULTS["idle_timeout"]),
                "check_interval": self.cfg.get("check_interval", DEFAULTS["check_interval"]),
                "last_check_at": self._last_check_at,
                "last_check_result": self._last_check_result,
                "last_message": self._last_message,
                "consecutive_failures": self._fails,
                "next_check_at": (self._next_check_wall if self._mode == "active" else None),
                "username": self.cfg.get("username", ""),
                "wifi_ssid": self.cfg.get("wifi_ssid", ""),
            }

    # ---- 调度核心 ----
    def _idle(self):
        try:
            v = self.idle_fn()
            return None if v is None else float(v)
        except Exception:
            return None

    def _wait_until_due(self, nowm, idle, timeout):
        with self._lock:
            wait = max(0.05, self._next_check_mono - nowm)
            if timeout > 0 and idle is not None:
                if idle < timeout:
                    wait = min(wait, max(0.05, timeout - idle))
                elif nowm >= self._active_until:
                    poll = max(0.5, float(self.cfg.get("idle_poll_interval", DEFAULTS["idle_poll_interval"])))
                    wait = min(wait, poll)
            if nowm < self._active_until:
                wait = min(wait, max(0.05, self._active_until - nowm))
            return wait

    def _perform_check(self):
        try:
            online = bool(self.check_fn())
        except Exception as exc:
            self.log("网络检测出错：%s" % exc, "ERROR")
            online = False
        if online:
            with self._lock:
                was = self._online
                self._online = True
                self._fails = 0
                self._phase = "online"
                self._last_check_result = "online"
                self._last_check_at = self.wall_fn()
                self._last_message = "已联网，连接正常"
            if was is not True:
                self.log("当前已联网 ✓")
            return True

        self.log("检测到未联网，尝试认证……")
        try:
            ok = bool(self.login_fn(self.cfg, self.log))
        except Exception as exc:
            self.log("登录过程出错：%s" % exc, "ERROR")
            ok = False
        now_wall = self.wall_fn()
        if ok:
            with self._lock:
                self._online = True
                self._fails = 0
                self._phase = "online"
                self._last_check_result = "login_ok"
                self._last_check_at = now_wall
                self._last_message = "认证成功，已联网"
            return True

        with self._lock:
            self._online = False
            self._fails += 1
            self._phase = "offline"
            self._last_check_result = "login_failed"
            self._last_check_at = now_wall
            self._last_message = "未联网，认证未成功，稍后重试"
            fails = self._fails
            wait0 = min(float(self.cfg.get("retry_interval", DEFAULTS["retry_interval"])) * fails, MAX_BACKOFF)
        self.log("认证未成功，%d 秒后重试（连续第 %d 次）" % (int(wait0), fails), "WARN")
        return False

    def step(self):
        """执行一步调度，返回下次醒来的等待秒数。"""
        nowm = self.mono_fn()
        idle = self._idle()
        try:
            timeout = int(self.cfg.get("idle_timeout", DEFAULTS["idle_timeout"]))
        except Exception:
            timeout = DEFAULTS["idle_timeout"]

        # 当前是否“正在使用电脑”。先判空闲、再处理睡眠 gap：
        # 如果睡醒时用户并不在电脑前（仍处于空闲），就只回到暂停状态，
        # 不要因为“睡了一觉”而强行检测、把校园网从手机上抢回来。
        if timeout <= 0 or idle is None:
            active_now = True
        else:
            active_now = (idle < timeout) or (nowm < self._active_until)

        # 睡眠期间 GetTickCount 和最后输入时间都会继续走，长睡后 idle 可能已超过
        # 阈值；判断“睡前是否在用电脑”必须看上一次观测到的 idle，否则活跃状态下午睡
        # 超过 idle_timeout 再唤醒会被误判为空闲，永远触发不了补检。
        if timeout <= 0 or idle is None or self._last_idle is None:
            was_active_before_sleep = True
        else:
            was_active_before_sleep = self._last_idle < timeout

        # 1) 两次 step 的间隔明显超过“上次约定的等待时长” => 系统睡过一觉。
        #    睡前在活跃状态，或者醒来已有操作：立即补一次检测；
        #    睡前就已经空闲：不要因为睡了一觉就抢网。
        if self._has_stepped:
            gap = nowm - self._last_step_mono
            if gap > self._last_wait + self.gap_tolerance and (active_now or was_active_before_sleep):
                with self._lock:
                    # 只有“醒来时用户已回来”（active_now）才给完整唤醒宽限期；
                    # 长睡后仍无人操作（idle 已超阈值）只补检一次，随后回空闲，不长期抢网。
                    if active_now:
                        self._active_until = max(self._active_until, nowm + self.wake_grace)
                    self._next_check_mono = min(self._next_check_mono, nowm)
                    self._force_due = True
                    self._last_message = "检测到系统睡眠后恢复，立即重新检测"
                self.log("检测到系统睡眠后恢复（间隔约 %.0f 秒），立即重新检测" % gap)

        with self._lock:
            self._last_idle = idle
            if timeout <= 0 or idle is None:
                active = True
            else:
                active = (idle < timeout) or (nowm < self._active_until)
            forced = self._force_due
            if forced:
                self._force_due = False
            prev_mode = self._mode

            if not active and not forced:
                self._mode = "idle"
                self._phase = "idle"
                self._next_check_wall = None
                if prev_mode != "idle":
                    mins = max(1, int(round(timeout / 60.0)))
                    self._last_message = ("已连续 %d 分钟没有键鼠操作，暂停网络检测（把校园网让给其他设备）" % mins)
                    self.log(self._last_message)
                wait = max(0.5, float(self.cfg.get("idle_poll_interval", DEFAULTS["idle_poll_interval"])))
                self._last_wait = wait
                self._last_step_mono = self.mono_fn()
                self._has_stepped = True
                return wait

            if prev_mode == "idle":
                self.log("检测到键鼠操作，恢复网络检测；已恢复操作，立即重新检测")
                self._last_message = "已恢复操作，立即重新检测"
                self._next_check_mono = min(self._next_check_mono, nowm)
            self._mode = "active"

            due = forced or (nowm >= self._next_check_mono)
            if due:
                self._phase = "checking"
                self._last_message = "正在检测网络……"
                self._next_check_wall = None

        if due:
            ok = self._perform_check()
            nowm2 = self.mono_fn()
            with self._lock:
                if ok:
                    wait0 = float(self.cfg.get("check_interval", DEFAULTS["check_interval"]))
                else:
                    wait0 = min(float(self.cfg.get("retry_interval", DEFAULTS["retry_interval"]))
                                * max(1, self._fails), MAX_BACKOFF)
                self._next_check_mono = nowm2 + wait0
                self._next_check_wall = self.wall_fn() + wait0

        wait = self._wait_until_due(self.mono_fn(), self._idle(), timeout)
        with self._lock:
            self._last_wait = wait
            self._last_step_mono = self.mono_fn()
            self._has_stepped = True
        return wait

    def run(self, reload_fn=None):
        """主循环：直到 stop_event 被置位。reload_fn 无参、返回新配置 dict。"""
        while not self.stop_event.is_set():
            self.wake_event.clear()
            if self.consume_reload_request() and reload_fn is not None:
                try:
                    new_cfg = reload_fn()
                    self.configure(new_cfg)
                    self.log("配置已重新加载，立即重新检测")
                except Exception as exc:
                    self.log("重新加载配置失败，继续使用当前配置：%s" % exc, "ERROR")
            try:
                wait = self.step()
            except Exception:
                self.log("调度循环出错：\n" + traceback.format_exc(), "ERROR")
                wait = 10.0
            if self.stop_event.is_set():
                break
            self.wake_event.wait(max(0.05, float(wait)))


# ----------------------------------------------------------------------------
# 单实例锁 + 本地控制端口（127.0.0.1 随机端口，带 token）
# ----------------------------------------------------------------------------
def _read_lock():
    try:
        with open(LOCK_PATH, "r", encoding="utf-8") as f:
            text = f.read().strip()
    except Exception:
        return None
    if not text:
        return None
    try:
        data = json.loads(text)
    except Exception:
        data = None
    if isinstance(data, dict):
        if data.get("port") is not None:
            try:
                data["port"] = int(data["port"])
            except (TypeError, ValueError):
                return None
            # port=0 表示控制端口启动失败、以无控制端口模式运行的守护实例，
            # 仍要认它这个锁（owner 是否存活用 pid 判断），不能当陈旧锁删掉。
            if data["port"] >= 0:
                return data
        return None
    try:
        return {"port": int(text), "token": "", "legacy": True, "pid": None, "started": None}
    except Exception:
        return None


def _http_json(info, method, path, timeout=2.0, body=None):
    """请求守护进程的本地控制端口（绕过系统代理）"""
    port = info.get("port") if info else None
    if not port:
        return None
    try:
        url = "http://127.0.0.1:%d%s" % (int(port), path)
        data = None
        if method == "POST":
            data = json.dumps(body if body is not None else {}).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method, headers={
            "X-GDOU-Token": str(info.get("token") or ""),
            "Content-Type": "application/json",
        })
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return None


def _legacy_alive(port):
    """兼容旧版锁文件（内容是纯端口号）：能连上就说明老实例还活着"""
    try:
        s = socket.create_connection(("127.0.0.1", int(port)), timeout=0.5)
        s.close()
        return True
    except Exception:
        return False


def _pid_alive(pid):
    """判断进程是否还在（用于 port=0 无控制端口的实例；不用 os.kill，Windows 上 sig=0 不可靠）。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        handle = kernel32.OpenProcess(0x1000, 0, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            ok = kernel32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code))
            return bool(ok) and int(code.value) == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(handle))
    except Exception:
        return False


def _lock_owner_alive(info):
    if not info:
        return False
    if info.get("legacy"):
        return _legacy_alive(info.get("port"))
    if not info.get("port"):
        return _pid_alive(info.get("pid"))
    reply = _http_json(info, "GET", "/status", timeout=1.5)
    return isinstance(reply, dict) and bool(reply.get("ok"))


def daemon_status():
    """返回守护进程状态。未运行 {running: False, stale: bool}。"""
    info = _read_lock()
    if not info:
        # 没有 lock 文件才是“没在运行”；lock 存在但内容损坏/为空，算陈旧残留。
        return {"running": False, "stale": os.path.exists(LOCK_PATH)}
    if info.get("legacy"):
        alive = _legacy_alive(info.get("port"))
        # 旧版锁没有可用的控制端口，不能当作可管理的“运行中”。
        return {"running": False, "stale": not alive}
    if not info.get("port"):
        alive = _pid_alive(info.get("pid"))
        return {"running": bool(alive), "stale": not alive, "pid": info.get("pid"),
                "port": 0, "control": False, "started_at": info.get("started")}
    reply = _http_json(info, "GET", "/status", timeout=1.5)
    if not isinstance(reply, dict) or not reply.get("ok"):
        return {"running": False, "stale": True}
    reply = dict(reply)
    reply.pop("ok", None)
    reply["running"] = True
    return reply


def send_daemon_command(command, timeout=3.0):
    """给守护进程发控制指令：reload / check / stop。成功返回回复 dict，失败 None。"""
    if command not in ("reload", "check", "stop"):
        raise ValueError("unknown command: %s" % command)
    info = _read_lock()
    if not info or info.get("legacy"):
        return None
    reply = _http_json(info, "POST", "/cmd", timeout=timeout, body={"command": command})
    if isinstance(reply, dict) and reply.get("ok"):
        return reply
    return None


class _ControlServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _make_control_handler(daemon, token):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, fmt, *args):
            pass

        def _send(self, code, payload):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except Exception:
                pass

        def _authorized(self):
            host = (self.headers.get("Host") or "").strip().lower()
            if host.startswith("["):
                host = host.split("]")[0] + "]"
            else:
                host = host.split(":")[0]
            if host not in ("127.0.0.1", "localhost"):
                return False
            supplied = self.headers.get("X-GDOU-Token") or ""
            try:
                return secrets.compare_digest(supplied, token)
            except Exception:
                return False

        def do_GET(self):
            if not self._authorized():
                return self._send(403, {"ok": False, "error": "forbidden"})
            if self.path.split("?")[0] == "/status":
                try:
                    snap = daemon.snapshot()
                except Exception as exc:
                    return self._send(500, {"ok": False, "error": str(exc)})
                snap["running"] = True
                snap["ok"] = True
                return self._send(200, snap)
            return self._send(404, {"ok": False, "error": "not found"})

        def do_POST(self):
            if not self._authorized():
                return self._send(403, {"ok": False, "error": "forbidden"})
            path = self.path.split("?")[0]
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except Exception:
                length = 0
            raw = b""
            if 0 < length <= 4096:
                raw = self.rfile.read(length)
            cmd = None
            if path == "/cmd":
                try:
                    cmd = (json.loads(raw.decode("utf-8")) or {}).get("command")
                except Exception:
                    cmd = None
            elif path in ("/reload", "/check", "/stop"):
                cmd = path[1:]
            if cmd == "reload":
                daemon.request_reload()
                msg = "已请求重新加载配置"
            elif cmd == "check":
                daemon.request_check()
                msg = "已请求立即检测"
            elif cmd == "stop":
                daemon.request_stop()
                msg = "已请求停止守护进程"
            else:
                return self._send(400, {"ok": False, "error": "unknown command"})
            return self._send(200, {"ok": True, "message": msg})

    return Handler


def _acquire_lock(info):
    """抢单实例锁。成功 True；已有存活实例 False。没有写权限时退化为不锁（照常运行）。"""
    # 清理/替换陈旧锁时必须串行：否则两个新实例会同时判定旧锁已死，
    # 后到者可能把先到者刚写入的新锁删掉，出现双实例。
    # 所有“读旧锁 → 确认 owner 已死 → 删除 → 建新锁”的动作都在 .guard 内完成。
    guard_path = LOCK_PATH + ".guard"
    for _ in range(200):
        prev = _read_lock()
        if prev is not None and _lock_owner_alive(prev):
            return False
        guard = None
        try:
            guard = os.open(guard_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            # 持有者通常几毫秒内就释放；若长期残留（崩溃），超过 15 秒才清理。
            try:
                if time.time() - os.path.getmtime(guard_path) > 15.0:
                    os.remove(guard_path)
            except Exception:
                pass
            time.sleep(0.1)
            continue
        except OSError:
            return True
        try:
            try:
                os.write(guard, str(os.getpid()).encode("ascii"))
            except Exception:
                pass
            # 拿到 guard 后必须重读：可能刚才的赢家已经建好新锁。
            prev = _read_lock()
            if prev is not None and _lock_owner_alive(prev):
                return False
            # prev 为 None 也可能是损坏/空的残留锁（不是“没有锁”）：存在就清掉，
            # 否则后面的 O_EXCL 会一直撞上它，导致守护进程永远起不来。
            if prev is not None or os.path.exists(LOCK_PATH):
                try:
                    os.remove(LOCK_PATH)
                except FileNotFoundError:
                    pass
            try:
                fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                continue
            except OSError:
                return True
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(info, f)
                    f.flush()
                    try:
                        os.fsync(f.fileno())
                    except OSError:
                        pass
            except Exception:
                try:
                    os.remove(LOCK_PATH)
                except Exception:
                    pass
                return False
            return True
        finally:
            if guard is not None:
                try:
                    os.close(guard)
                except Exception:
                    pass
            try:
                os.remove(guard_path)
            except Exception:
                pass
    return False


def _release_lock(info):
    cur = _read_lock()
    if (cur and cur.get("pid") == info.get("pid") and cur.get("port") == info.get("port")
            and not cur.get("legacy")):
        try:
            os.remove(LOCK_PATH)
        except Exception:
            pass


def run_daemon(cfg, log):
    daemon = Daemon(cfg, log)
    token = secrets.token_urlsafe(24)
    server = None
    try:
        server = _ControlServer(("127.0.0.1", 0), _make_control_handler(daemon, token))
    except Exception as exc:
        log("启动本地控制端口失败，继续以无控制端口模式运行：%s" % exc, "WARN")
    port = server.server_address[1] if server is not None else 0
    info = {"pid": os.getpid(), "port": port, "token": token, "started": daemon.started_at}

    if not _acquire_lock(info):
        if server is not None:
            server.server_close()
        log("已有一个实例在运行，退出", "WARN")
        return 0

    thread = None
    if server is not None:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2},
                                  name="gdou-control", daemon=True)
        thread.start()

    log("守护进程已启动（pid=%d，控制端口=%s）" % (os.getpid(), port or "未启用"))
    timeout = int(cfg.get("idle_timeout", DEFAULTS["idle_timeout"]))
    if timeout > 0:
        log("节奏：使用电脑时每 %s 秒检查一次，掉线自动重连；"
            "连续 %g 分钟无键盘/鼠标操作后暂停全部网络检测；重新操作或睡眠唤醒后立即恢复"
            % (cfg.get("check_interval"), timeout / 60.0))
    else:
        log("节奏：每 %s 秒检查一次；空闲暂停已关闭（idle_timeout=0）" % cfg.get("check_interval"))

    try:
        if cfg.get("wifi_ssid"):
            try:
                wifi_connect(cfg["wifi_ssid"], log)
            except Exception as exc:
                log("Wi-Fi 预连接步骤异常：%s（不影响后续认证）" % exc, "WARN")
        daemon.run(reload_fn=load_config)
    except KeyboardInterrupt:
        log("收到 Ctrl+C，停止守护进程")
    finally:
        daemon.request_stop()
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        _release_lock(info)
        log("守护进程已退出")
    return 0


# ----------------------------------------------------------------------------
# 命令行入口
# ----------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description="广东海洋大学校园网 srun 自动登录 / 保活")
    ap.add_argument("--daemon", action="store_true", help="守护模式（默认行为，供开机自启动调用）")
    ap.add_argument("--once", action="store_true", help="立即检测一次，未联网就登录一次后退出")
    ap.add_argument("--force", action="store_true", help="配合 --once：跳过“已联网”预检，强制走一次认证接口")
    ap.add_argument("--probe", action="store_true", help="诊断：配置、网络、认证服务器")
    ap.add_argument("--status", action="store_true", help="查看外网与守护进程状态")
    ap.add_argument("--wifi", action="store_true", help="配合 --once：先尝试连接配置里的 Wi-Fi")
    ap.add_argument("--logout", action="store_true", help="注销当前 IP（调试用）")
    ap.add_argument("--open-portal", action="store_true",
                    help="找出认证页并用浏览器打开（Windows 那个「打开浏览器」不灵时用这个）")
    ap.add_argument("--no-echo", action="store_true", help="不往控制台打印（只在日志里记录）")
    args = ap.parse_args(argv)

    log = Log(LOG_PATH, echo=not args.no_echo)

    if args.status:
        ok = internet_ok()
        print("已联网（无需认证）" if ok else "未联网（需要认证）")
        st = daemon_status()
        if st.get("running"):
            print("守护进程：运行中（pid=%s，%s，%s）" % (
                st.get("pid"), "空闲暂停" if st.get("paused") else "活跃",
                st.get("last_message") or ""))
        else:
            print("守护进程：未运行" + ("（发现失效的锁文件，可忽略）" if st.get("stale") else ""))
        return 0 if ok else 1

    if args.open_portal:
        hits = detect_interception(log)
        target = _last_portal_page
        if not target:
            insp = inspect_config()
            portal = (insp.get("effective") or {}).get("portal") or ""
            if portal:
                target = portal if "://" in portal else "http://%s/" % portal
        if not target:
            gw = default_gateway()
            if gw:
                target = "http://%s/" % gw
        if not target:
            print("没找到认证页。请确认已经连上校园网 Wi-Fi（不是手机热点）。")
            return 1
        print("认证页地址：%s" % target)
        for host, ac, page in hits:
            print("  候选服务器：%s  ac_id=%s" % (host, ac))
        try:
            os.startfile(target)  # 用系统默认浏览器打开
        except Exception as exc:
            print("自动打开失败（%s），请手动复制上面的地址到浏览器。" % exc)
            return 1
        return 0

    if args.probe:
        insp = inspect_config()
        print("配置文件：%s（%s）" % (insp["path"], "存在" if insp["exists"] else "不存在"))
        print("配置有效：%s" % ("是" if insp["valid"] else "否"))
        if insp.get("missing_env"):
            print("未设置的必需环境变量：" + "、".join(insp["missing_env"]))
        if insp.get("missing_fields"):
            print("配置里缺少字段：" + "、".join(insp["missing_fields"]))
        for e in insp.get("errors") or []:
            print("配置问题：%s" % e)
        if insp["valid"]:
            cfg = load_config()
        else:
            cfg = copy.deepcopy(DEFAULTS)
            eff = insp.get("effective") or {}
            for k in ("username", "domain", "portal", "ac_id", "wifi_ssid",
                      "check_interval", "retry_interval", "idle_timeout", "idle_poll_interval",
                      "ac_id_candidates", "portal_candidates"):
                if k in eff:
                    cfg[k] = eff[k]
            cfg["password"] = ""
            if not cfg.get("username"):
                cfg["username"] = "0"
        log("===== 诊断开始 =====")
        log("当前 Wi-Fi：%s" % (current_ssid() or "（读不到/没连 Wi-Fi）"))
        gw = default_gateway()
        log("默认网关：%s" % gw)
        log("能直连外网：%s" % internet_ok())
        hits = detect_interception(log)
        if hits:
            for host, ac, page in hits:
                log("认证页线索：host=%s ac_id=%s page=%s" % (host, ac, page))
        else:
            log("劫持探测：没有拿到认证页线索（可能已在线，或网络只回空页面）")
        for cand in [gw] + (cfg.get("portal_candidates") or DEFAULT_PORTAL_CANDIDATES):
            if not cand:
                continue
            h = _host_of(cand)
            ip = local_ip_for(h.split(":")[0])
            ok, detail = probe_portal(h, cfg["username"], ip)
            log("  探测 %-16s -> %s  %s" % (h, "深澜认证接口" if ok else "不是/无响应",
                                            "" if ok else detail[:100]))
        log("===== 诊断结束 =====")
        return 0

    try:
        cfg = load_config()
    except ConfigError as exc:
        print("配置无效：%s" % exc)
        log("配置无效：%s" % exc, "ERROR")
        return 2

    if args.logout:
        return 0 if logout_once(cfg, log) else 1

    if args.once:
        if args.wifi and cfg.get("wifi_ssid"):
            try:
                wifi_connect(cfg["wifi_ssid"], log)
            except Exception as exc:
                log("Wi-Fi 预连接异常：%s" % exc, "WARN")
        if not args.force and internet_ok():
            log("当前已联网，无需认证")
            return 0
        if args.force:
            log("强制认证模式：跳过“已联网”预检，直接走认证接口")
        return 0 if login_once(cfg, log, verbose=True) else 1

    return run_daemon(cfg, log)


def _fatal_log(text):
    """pythonw 没有控制台，把致命错误也写进日志，免得静默失败"""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("%s [FATAL] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), text))
    except Exception:
        pass


if __name__ == "__main__":
    try:
        _code = main()
    except SystemExit as _exc:
        if _exc.code not in (0, None):
            _fatal_log("启动失败：%s" % (_exc.code,))
        raise
    except BaseException:
        _fatal_log("未捕获异常：\n" + traceback.format_exc())
        raise
    sys.exit(_code)
