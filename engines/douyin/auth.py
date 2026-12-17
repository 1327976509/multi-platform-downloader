"""douyin 的服务端登录校验；浏览器登录流程统一在 accounts.py。"""
import os
from common import LoginCheckError
BASE = os.path.dirname(os.path.abspath(__file__))
COOKIE_FILE = os.path.join(BASE, 'cookie.txt')
LOGIN_KEYS = ('sessionid', 'sid_guard', 'sessionid_ss', 'sid_tt')


def verify_cookie(cookie_str):
    """
    用 /aweme/v1/web/user/profile/self/ 接口验证 cookie 是否真实有效 (登录态).
    返回昵称表示有效，None 表示确认未登录；接口异常抛出 LoginCheckError。
    """
    try:
        import random
        import string as _string

        import requests
        from urllib.parse import urlencode, quote

        from .abogus import ABogus
    except ImportError:
        raise LoginCheckError('缺少抖音校验依赖，请先运行安装依赖.bat。') from None

    try:
        UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/90.0.4430.212 Safari/537.36"
        s = requests.Session()
        s.trust_env = False
        s.headers.update({
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": "https://www.douyin.com/",
            "Cookie": cookie_str,
        })
        params = {
            "device_platform": "webapp", "aid": "6383", "channel": "channel_pc_web",
            "pc_client_type": "1", "version_code": "190500", "version_name": "19.5.0",
            "cookie_enabled": "true", "screen_width": "1536", "screen_height": "864",
            "browser_language": "zh-CN", "browser_platform": "Win32", "browser_name": "Chrome",
            "browser_version": "126.0.0.0", "browser_online": "true", "engine_name": "Blink",
            "engine_version": "126.0.0.0", "os_name": "Windows", "os_version": "10",
            "cpu_core_num": "8", "device_memory": "8", "platform": "PC", "downlink": "10",
            "effective_type": "4g", "round_trip_time": "50",
        }
        params["msToken"] = "".join(
            random.choice(_string.ascii_letters + _string.digits + "-_") for _ in range(120)
        )
        ab = quote(ABogus().get_value(params), safe="")
        url = f"https://www.douyin.com/aweme/v1/web/user/profile/self/?{urlencode(params)}&a_bogus={ab}"
        r = s.get(url, timeout=15)
        r.raise_for_status()
        d = r.json()
        sc = d.get("status_code")
        user = d.get("user") or {}
        if sc == 0 and isinstance(user, dict) and (user.get("uid") or user.get("sec_uid")):
            return user.get("nickname") or "已登录"
        if sc == 0 and "user" in d and not user:
            return None
        raise LoginCheckError(f'抖音校验接口返回异常状态（status_code={sc}），不能判定登录失效。')
    except requests.RequestException:
        raise LoginCheckError('抖音校验请求失败（网络超时、连接失败或 HTTP 错误），不能判定登录失效。') from None
    except (ValueError, TypeError, AttributeError):
        raise LoginCheckError('抖音校验接口未返回正常登录数据，可能被限流或风控。') from None
