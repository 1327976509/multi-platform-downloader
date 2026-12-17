#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
抖音浏览器兜底 (Browser Fallback)
=================================
背景: 抖音边缘的 ArgusSecurityPlugin 会对内容类接口的非浏览器请求直接返回
      HTTP 403 "Blocked by ArgusSecurityPlugin Uifid Not Found", 带不带 Cookie
      都一样。放行所需的 x-secsdk-web-signature 请求头只能由抖音网页内的 SDK
      生成, 因此纯 requests 客户端无法通过。

方案: 启动真实 Chrome 打开作者主页, 然后在【页面上下文内】调用作品列表接口。
      该请求会经过抖音网页自己的 secsdk, 由 SDK 自动补齐签名头, 因此可以正常
      返回数据, 并且支持用 max_cursor 连续翻页。

与 accounts.py 的关系: 复用同一个独立 profile (.chrome_profile), 因此浏览器里
      的登录态与 cookie.txt 保持一致; 不会影响你日常使用的浏览器。
"""

import json
import os
import time
from common import LoginCheckError, sleep

BASE = os.path.dirname(os.path.abspath(__file__))
PROFILE_DIR = os.path.join(BASE, ".chrome_profile")
COOKIE_FILE = os.path.join(BASE, "cookie.txt")

CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
]
EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe"),
]

# 作品列表接口的公共查询参数 (与网页端保持一致)
_COMMON_QS = (
    "&device_platform=webapp&aid=6383&channel=channel_pc_web&pc_client_type=1"
    "&version_code=190500&version_name=19.5.0&cookie_enabled=true"
    "&screen_width=1536&screen_height=864&browser_language=zh-CN&browser_platform=Win32"
    "&browser_name=Chrome&browser_version=126.0.0.0&browser_online=true&engine_name=Blink"
    "&engine_version=126.0.0.0&os_name=Windows&os_version=10&cpu_core_num=8"
    "&device_memory=8&platform=PC&downlink=10&effective_type=4g&round_trip_time=50"
    "&publish_video_strategy_type=2&locate_query=false"
)

# 在页面上下文内调用接口: 由页面自己的 secsdk 补签名
_JS_POST_PAGE = """
var cb = arguments[arguments.length - 1];
var sec = arguments[0], cursor = arguments[1], count = arguments[2];
var u = '/aweme/v1/web/aweme/post/?sec_user_id=' + encodeURIComponent(sec)
      + '&max_cursor=' + cursor + '&count=' + count + '%(qs)s';
fetch(u, {credentials: 'include'}).then(function (r) {
  return r.text().then(function (t) { cb({status: r.status, body: t}); });
}).catch(function (e) {
  // 退化到 XHR (同样会被 secsdk 钩子签名)
  try {
    var x = new XMLHttpRequest();
    x.open('GET', u, true);
    x.withCredentials = true;
    x.onload = function () { cb({status: x.status, body: x.responseText || ''}); };
    x.onerror = function () { cb({error: 'XHR error: ' + String(e)}); };
    x.send();
  } catch (e2) {
    cb({error: String(e) + ' / ' + String(e2)});
  }
});
"""


def fetch_logged_in_user(driver):
    """通过已打开的网页验证登录，避免把接口拒绝误判为登录过期。"""
    driver.set_script_timeout(20)
    result = driver.execute_async_script("""
        var cb = arguments[arguments.length - 1];
        fetch(arguments[0], {credentials: 'include'}).then(function (r) {
            return r.text().then(function (t) { cb({status: r.status, body: t}); });
        }).catch(function (e) { cb({error: String(e)}); });
    """, '/aweme/v1/web/user/profile/self/?' + _COMMON_QS.lstrip('&'))
    try:
        if not isinstance(result, dict) or result.get('status') != 200:
            raise LoginCheckError('抖音网页校验请求未成功，请稍后重试。')
        data = json.loads(result.get('body', ''))
        user = data.get('user') or {}
        if data.get('status_code') == 0 and isinstance(user, dict):
            if user.get('uid') or user.get('sec_uid'):
                return user.get('nickname') or '已登录'
            if 'user' in data and not user:
                return None
        raise LoginCheckError('抖音网页未能确认登录状态，已保留原有登录信息。')
    except (ValueError, TypeError, AttributeError):
        raise LoginCheckError('抖音网页未返回正常登录数据，请稍后重试。') from None


def find_browser():
    """查找 Chrome / Edge 可执行文件"""
    for cand in CHROME_CANDIDATES:
        if os.path.isfile(cand):
            return cand, "chrome"
    for cand in EDGE_CANDIDATES:
        if os.path.isfile(cand):
            return cand, "edge"
    return None, None


def ensure_localhost_no_proxy():
    """
    selenium 通过本机 HTTP 与 chromedriver 通信; 若系统设置了 HTTP_PROXY 而没有
    no_proxy, 这些本地命令会被代理吞掉, 表现为 "unhandled request"。
    这里仅为本进程补上 no_proxy (不改系统设置)。
    """
    no_proxy = os.environ.get("no_proxy", "")
    need = {"localhost", "127.0.0.1", "::1"}
    have = {x.strip() for x in no_proxy.split(",") if x.strip()}
    if not need.issubset(have):
        merged = ",".join(sorted(have | need))
        os.environ["no_proxy"] = merged
        os.environ["NO_PROXY"] = merged
        return True
    return False


class BrowserPostFetcher:
    """用真实浏览器获取作者作品列表 (绕开 Argus 对非浏览器请求的门禁)"""

    def __init__(self, profile_dir=None, headless=True, timeout=60):
        """
        headless: True = 无头静默运行 (默认, 不弹窗口, 用完自动退出);
                  False = 显示浏览器窗口 (排障用, 或无头被风控拦截时)。
        """
        self.profile_dir = profile_dir or PROFILE_DIR
        self.headless = headless
        self.timeout = timeout
        self.driver = None
        self.sec_uid = None
        self.last_author = None
        self.page_count = 0

    # ---- 生命周期 ----
    def open(self, sec_uid, ready_wait=8.0):
        """启动浏览器并打开作者主页, 等待页面 secsdk 就绪"""
        if self.driver is not None:
            if self.sec_uid == sec_uid:
                return
            self.close()

        try:
            from selenium import webdriver
            from selenium.webdriver.chrome.options import Options as ChromeOptions
            from selenium.webdriver.edge.options import Options as EdgeOptions
        except ImportError:
            raise RuntimeError(
                "缺少 selenium, 无法使用浏览器兜底。请先运行:\n"
                f'    "{os.sys.executable}" -m pip install selenium'
            )

        if ensure_localhost_no_proxy():
            print("  [浏览器] 已为 localhost 补充 no_proxy (避免本地驱动连接被代理拦截)")

        browser_path, browser_type = find_browser()
        if not browser_path:
            raise RuntimeError("未找到 Chrome 或 Edge, 无法使用浏览器兜底")

        options = ChromeOptions() if browser_type == "chrome" else EdgeOptions()
        options.binary_location = browser_path
        options.add_argument(f"--user-data-dir={self.profile_dir}")
        options.add_argument("--disable-blink-features=AutomationControlled")
        options.add_argument("--no-first-run")
        if self.headless:
            # 无头静默运行 (默认): 新版 headless 引擎 + 抹掉常见无头特征
            options.add_argument("--headless=new")
            # headless 默认 800x600, 与接口参数里声明的 1536x864 对齐, 减少指纹差异
            options.add_argument("--window-size=1536,864")
            options.add_argument("--mute-audio")
            options.add_argument("--hide-scrollbars")
            # 抹掉 UA 里的 "HeadlessChrome" 字样 (无头检测最常用的一条)
            options.add_argument(
                "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            )
        else:
            options.add_argument("--window-size=1500,1000")
        options.add_experimental_option("excludeSwitches", ["enable-automation"])
        options.add_experimental_option("useAutomationExtension", False)

        print(f"  [浏览器] 启动 {browser_type}: {browser_path}"
              + (" (无头静默)" if self.headless else ""))
        print(f"  [浏览器] profile: {self.profile_dir}")
        try:
            self.driver = (webdriver.Chrome(options=options) if browser_type == "chrome"
                           else webdriver.Edge(options=options))
        except Exception as e:
            raise RuntimeError(
                f"浏览器启动失败: {e}\n"
                "  可能原因: 目标 profile 正被另一个浏览器窗口占用, 请关闭后重试"
            )

        self.driver.set_script_timeout(self.timeout)
        url = f"https://www.douyin.com/user/{sec_uid}"
        print(f"  [浏览器] 打开作者主页, 等待页面脚本就绪 ...")
        self.driver.get(url)
        sleep(ready_wait)
        self.sec_uid = sec_uid

    def close(self):
        if self.driver is not None:
            try:
                self.driver.quit()
            except Exception:
                pass
            self.driver = None
        self.sec_uid = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    # ---- 取数 ----
    def posts_page(self, sec_uid, max_cursor=0, count=20):
        """
        取一页作者作品。
        返回: (aweme_list, has_more, max_cursor) —— 与官方接口返回结构一致
        """
        if self.driver is None:
            self.open(sec_uid)
        elif self.sec_uid != sec_uid:
            self.open(sec_uid)

        js = _JS_POST_PAGE % {"qs": _COMMON_QS}
        res = self.driver.execute_async_script(js, sec_uid, max_cursor, count)
        if not res or res.get("error"):
            raise RuntimeError(f"浏览器内请求失败: {(res or {}).get('error')}")

        body = res.get("body") or ""
        try:
            data = json.loads(body)
        except Exception:
            # 页面可能还没加载完 / 被弹窗打断
            raise RuntimeError(
                f"浏览器返回内容不是 JSON (HTTP {res.get('status')}): {body[:120]!r}"
            )

        status = data.get("status_code")
        if status != 0:
            raise RuntimeError(
                f"接口返回 status_code={status}, "
                f"{(data.get('status_msg') or '').strip() or '请确认浏览器已登录抖音'}"
            )

        posts = data.get("aweme_list") or []
        self.page_count += 1
        if not self.last_author and posts:
            self.last_author = ((posts[0].get("author") or {}).get("nickname")) or None
        return posts, data.get("has_more", 0), data.get("max_cursor", 0)
