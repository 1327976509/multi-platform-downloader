"""bilibili 的服务端登录校验；浏览器登录流程统一在 accounts.py。"""
import os
from common import LoginCheckError
BASE = os.path.dirname(os.path.abspath(__file__))
COOKIE_FILE = os.path.join(BASE, 'sessdata.txt')
LOGIN_KEYS = ('SESSDATA', 'DedeUserID', 'bili_jct')


def verify_cookie(cookie_str):
    """
    用 /x/web-interface/nav 接口验证 cookie 是否真实有效 (登录态).
    返回昵称表示有效，None 表示确认未登录；接口异常抛出 LoginCheckError。
    """
    import requests

    try:
        UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        s = requests.Session()
        s.trust_env = False
        s.headers.update({
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": "https://www.bilibili.com/",
            "Cookie": cookie_str,
        })
        r = s.get("https://api.bilibili.com/x/web-interface/nav", timeout=15)
        r.raise_for_status()
        d = r.json()
        if d.get("code") == -101:
            return None
        if d.get("code") == 0:
            data = d.get("data") or {}
            if data.get("isLogin") is True:
                return data.get("uname") or "已登录"
            if data.get("isLogin") is False:
                return None
        raise LoginCheckError(f'B站校验接口返回异常状态（code={d.get("code")}），不能判定登录失效。')
    except requests.RequestException:
        raise LoginCheckError('B站校验请求失败（网络超时、连接失败或 HTTP 错误），不能判定登录失效。') from None
    except (ValueError, TypeError, AttributeError):
        raise LoginCheckError('B站校验接口未返回正常登录数据，可能被限流或风控。') from None
