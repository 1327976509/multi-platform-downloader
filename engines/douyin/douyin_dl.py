#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
抖音下载器 (Douyin Downloader)
支持下载抖音分享链接中的: 视频 / 图文(图片+动图) / 作者主页批量下载
保存命名规则与哔哩哔哩下载器完全一致:
  下载目录/downloads/{作者名}/
    视频: {作者名}-{源链接}[-q画质]-{发布时间YYYYMMDDHHMMSS}.mp4        + -cover.jpg 封面
    图片: {作者名}-{源链接}-{发布时间YYYYMMDDHHMMSS}-NN a.{ext}
    动图: {作者名}-{源链接}-{发布时间YYYYMMDDHHMMSS}-NN b-live.mp4
技术方案:
  短链接重定向解析 -> 详情API(带 a_bogus 签名) -> 按清晰度和编码选择视频
  注: 抖音已对内容类接口启用 Argus 风控(纯 requests 客户端返回
      HTTP 403 "Blocked by ArgusSecurityPlugin Uifid Not Found"), 因此:
        · 单个作品(detail): 接口失败时回退网页内嵌数据解析 ——
          PC 作品页 SSR (self.__pace_f 流式载荷, 含 bitRateList 最高码率, 优先)
          -> 移动端分享页 _ROUTER_DATA (与接口同构的 snake_case 数据)
        · 作者主页(post): 接口失败时回退浏览器兜底 (douyin_browser.py) ——
          真实 Chrome 打开主页, 在页面上下文内调用接口, 由网页 secsdk 自动
          补 x-secsdk-web-signature 签名头, 支持 max_cursor 连续翻页
"""

import json
import os
import random
import re
import string
import sys
import time
import common
from common import sleep, safe_name, download_file, check_cancel, download_media_batch, LoginCheckError, publication_time, set_file_time
import urllib.parse

try:
    import requests
    from .abogus import ABogus
except ImportError as _e:
    print(f"[错误] 缺少必要依赖: {_e}")
    print("  请运行 安装依赖.bat")
    sys.exit(1)

# ========== 常量 ==========
# 注意: a_bogus 签名中 UA 参与计算, 必须使用与 abogus.py 中 ua_code 匹配的 UA
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/90.0.4430.212 Safari/537.36"
)

HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": "https://www.douyin.com/",
}

DOUYIN_DOMAIN = "https://www.douyin.com"
POST_DETAIL_API = f"{DOUYIN_DOMAIN}/aweme/v1/web/aweme/detail/"
USER_PROFILE_API = f"{DOUYIN_DOMAIN}/aweme/v1/web/user/profile/other/"
USER_POST_API = f"{DOUYIN_DOMAIN}/aweme/v1/web/aweme/post/"

# 网页回退解析所需的 UA
PC_UA = UA  # PC 页面沿用与签名一致的 UA
MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1"
)
MOBILE_SHARE = "https://www.iesdouyin.com/share"


class ArgusBlocked(Exception):
    """抖音 Argus 风控拦截 (HTTP 403), 触发网页回退方案"""

# ========== 工具函数 ==========
def sanitize(name, max_len=80):
    return safe_name(name, max_len)

def gen_fake_ms_token():
    """生成随机 msToken (长度 120 或 128)"""
    length = random.choice([120, 128])
    chars = string.ascii_letters + string.digits + "-_"
    return "".join(random.choice(chars) for _ in range(length))


# ========== 下载器类 ==========
class DouyinDownloader:
    """抖音分享链接内容下载器"""

    def __init__(self, output_dir="downloads", max_retries=3, timeout=20):
        self.output_dir = output_dir
        self.max_retries = max_retries
        self.timeout = timeout

        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update(HEADERS)
        self.bogus = ABogus()

        # 初始化 cookies (ttwid / __ac_nonce), 否则 API 会被风控拦截
        self._init_cookies()
        # 读取登录 Cookie (cookie.txt, 可选但强烈推荐: 用于作者主页完整翻页)
        # 返回值为 True 表示 cookie 经 self 接口校验真实有效 (可翻页拿全部作品)
        self._login_valid = self._load_cookie_file()

        # 浏览器兜底: 主页作品列表接口被 Argus 风控拦截时, 改用真实浏览器取数
        self.browser_fallback = True
        # 浏览器默认无头静默运行 (运行完自动关闭); --show-browser 可显示窗口
        self.show_browser = False
        self._browser = None
        self._detail_api_blocked = False

        os.makedirs(self.output_dir, exist_ok=True)

    # ---- 登录 Cookie ----
    def _load_cookie_file(self):
        """
        从项目目录读取 cookie.txt (可选).
        格式: 一行, 形如  sessionid=xxx; odin_tt=xxx; sid_guard=xxx;
        获取方法: 浏览器登录 www.douyin.com 后, F12 -> 应用/Application -> Cookies,
        复制全部 Cookie 值粘贴到 cookie.txt 即可.
        有登录 Cookie 时, 作者主页可翻页获取全部作品; 否则仅能获取第一页(约14条).
        """
        cookie_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookie.txt")
        if not os.path.isfile(cookie_file):
            return False
        try:
            with open(cookie_file, "r", encoding="utf-8") as f:
                content = f.read().strip()
            if not content or content.startswith("#"):
                return False
            added = 0
            for pair in content.split(";"):
                pair = pair.strip()
                if not pair or "=" not in pair:
                    continue
                key, _, val = pair.partition("=")
                key = key.strip()
                val = val.strip()
                if not key or not val or key.lower() in ("path", "domain", "expires", "max-age", "samesite", "secure", "httponly", "priority"):
                    continue
                self.session.cookies.set(key, val, domain=".douyin.com", path="/")
                added += 1
            if added > 0:
                has_session = any(
                    k in {c.name.lower() for c in self.session.cookies}
                    for k in ("sessionid", "sid_guard", "sessionid_ss", "sid_tt")
                )
                if has_session:
                    # 校验 cookie 是否真实有效 (self 接口验证, 防"假登录")
                    try:
                        valid = self._verify_cookie_valid()
                    except LoginCheckError as exc:
                        print(f'  [Cookie] 登录状态暂时无法校验：{exc}')
                        print('          已保留 Cookie，继续尝试可访问内容；不会将校验异常当成登录过期。')
                        return False
                    if valid:
                        print(f"  [Cookie] 已加载 {added} 个 Cookie (登录有效, 账号: {valid})")
                        return True
                    print(f"  [Cookie] 已加载 {added} 个 Cookie, 但【登录态无效/已过期】")
                    print("          主页历史范围可能受限，请在程序页面中重新校验或登录：")
                    print("          方式1: 点击程序页面中的抖音登录按钮")
                    print("          方式2: 浏览器登录 www.douyin.com 后 F12 复制最新 Cookie 到 cookie.txt")
                    return False
                print(f"  [Cookie] 已加载 {added} 个 Cookie (未检测到登录态)")
                return False
        except Exception as e:
            print(f"  [警告] 读取 cookie.txt 失败: {e}")
        return False

    def _verify_cookie_valid(self):
        from .auth import verify_cookie
        cookie = '; '.join(f'{item.name}={item.value}' for item in self.session.cookies)
        return verify_cookie(cookie)

    def _has_login_cookie(self):
        """是否为有效登录态 (cookie 经 self 接口校验通过)"""
        return bool(getattr(self, "_login_valid", False))

    # ---- 初始化 ----
    def _init_cookies(self):
        """获取 ttwid 及基础 cookies"""
        try:
            # 1. 从 bytedance 官方接口获取 ttwid
            resp = self.session.post(
                "https://ttwid.bytedance.com/ttwid/union/register/",
                data=(
                    '{"region":"cn","aid":1768,"needFid":false,'
                    '"service":"www.ixigua.com","migrate_info":'
                    '{"ticket":"","source":"node"},"cbUrlProtocol":"https","union":true}'
                ),
                headers={"Content-Type": "application/json"},
                timeout=self.timeout,
            )
            ttwid = resp.cookies.get("ttwid")
            if ttwid:
                self.session.cookies.set("ttwid", ttwid, domain=".douyin.com", path="/")
        except Exception as e:
            print(f"  [警告] 获取 ttwid 失败: {e}")

        # 2. 访问首页获取 __ac_nonce 等基础 cookies
        try:
            self.session.get("https://www.douyin.com/", timeout=self.timeout)
        except Exception:
            pass

    # ---- a_bogus 签名请求 ----
    def _api_get(self, path, extra_params):
        """带 a_bogus 签名的 GET 请求"""
        params = {
            "device_platform": "webapp",
            "aid": "6383",
            "channel": "channel_pc_web",
            "pc_client_type": "1",
            "version_code": "190500",
            "version_name": "19.5.0",
            "cookie_enabled": "true",
            "screen_width": "1536",
            "screen_height": "864",
            "browser_language": "zh-CN",
            "browser_platform": "Win32",
            "browser_name": "Chrome",
            "browser_version": "126.0.0.0",
            "browser_online": "true",
            "engine_name": "Blink",
            "engine_version": "126.0.0.0",
            "os_name": "Windows",
            "os_version": "10",
            "cpu_core_num": "8",
            "device_memory": "8",
            "platform": "PC",
            "downlink": "10",
            "effective_type": "4g",
            "round_trip_time": "50",
        }
        params.update(extra_params)
        params["msToken"] = gen_fake_ms_token()

        a_bogus = urllib.parse.quote(self.bogus.get_value(params), safe="")
        url = f"{DOUYIN_DOMAIN}{path}?{urllib.parse.urlencode(params)}&a_bogus={a_bogus}"

        for attempt in range(self.max_retries):
            try:
                resp = self.session.get(url, timeout=self.timeout)
                # 抖音 Argus 风控: 内容类接口对非浏览器客户端直接 403, 重试无意义
                if resp.status_code == 403 and "ArgusSecurityPlugin" in resp.text:
                    raise ArgusBlocked(resp.text.strip())
                if resp.status_code in (401, 403, 429) or not resp.text.strip():
                    raise ArgusBlocked(f'接口受限或返回空响应 (HTTP {resp.status_code})')
                resp.raise_for_status()
                try:
                    data = resp.json()
                except ValueError:
                    raise ArgusBlocked('接口返回了非 JSON 页面，需要使用页面备用方案或重新登录')
                if not isinstance(data, dict):
                    raise ArgusBlocked('接口未返回有效数据对象')
                return data
            except ArgusBlocked:
                raise
            except Exception as e:
                if attempt < self.max_retries - 1:
                    wait = 2 ** attempt
                    print(f"  [API] 请求失败, {wait}s 后重试: {e}")
                    sleep(wait)
        raise Exception("API 请求多次失败")

    # ---- 短链接解析 ----

    # ---- URL 类型判断 ----

    def extract_aweme_id(self, url):
        """从 URL 提取作品 ID"""
        m = re.search(r"/(?:share/)?(?:video|note|slides|gallery)/(\d+)", url)
        if m:
            return m.group(1)
        m = re.search(r"aweme_id=(\d+)", url)
        if m:
            return m.group(1)
        raise ValueError(f"无法从 URL 提取作品 ID: {url}")


    # ---- 详情 API ----
    def fetch_detail(self, aweme_id):
        if self._detail_api_blocked:
            return self.fetch_detail_from_page(aweme_id)
        """
        获取作品详情。
        优先官方接口; 若接口被抖音 Argus 风控拦截(HTTP 403), 自动回退到网页解析,
        解析结果与接口同构, 因此下载逻辑无需改动。
        """
        try:
            data = self._api_get("/aweme/v1/web/aweme/detail/", {"aweme_id": aweme_id})
            detail = data.get("aweme_detail")
            if not detail:
                msg = (data.get("filter_detail") or {}).get("detail_msg", "未知原因")
                raise PermissionError(f"作品 {aweme_id} 不可下载: {msg}")
            return detail
        except ArgusBlocked as e:
            self._detail_api_blocked = True
            print(f"  [风控] 详情接口被拦截: {e}")
            print("         改用网页数据解析，使用页面提供的可用画质...")
            return self.fetch_detail_from_page(aweme_id)

    # ---- 网页回退: 从页面内嵌数据提取作品详情 ----
    @staticmethod
    def _collect_urls(obj):
        """把 [{'src': u}] / [u] / u 统一成 [u] (兼容页面里的多种字段写法)"""
        out = []
        if isinstance(obj, str):
            if obj:
                out.append(obj)
        elif isinstance(obj, dict):
            if obj.get('urlList') or obj.get('url_list'):
                return DouyinDownloader._collect_urls(obj.get('urlList') or obj.get('url_list'))
            for k in ("src", "url", "uri"):
                v = obj.get(k)
                if isinstance(v, str) and v.startswith("http"):
                    out.append(v)
                    break
        elif isinstance(obj, list):
            for it in obj:
                out.extend(DouyinDownloader._collect_urls(it))
        return out

    @staticmethod
    def _extract_pace_aweme(html):
        """
        从 PC 作品页的 React 流式载荷 (self.__pace_f.push) 中提取 aweme detail。
        该数据为 camelCase 结构, 与接口返回同源 (含 bitRateList 全部码率)。
        """
        for blob in re.findall(r'self\.__pace_f\.push\(\[1,"(.*?)"\]\)', html, re.S):
            try:
                text = json.loads('"' + blob + '"')  # 反转义 JS 字符串字面量
            except Exception:
                continue
            if '"awemeId"' not in text:
                continue
            m = re.match(r"^[0-9a-fA-F]+:(.*)$", text, re.S)
            body = m.group(1) if m else text
            try:
                items = json.loads(body)
            except Exception:
                continue
            for item in items:
                if isinstance(item, dict):
                    aweme = item.get("aweme")
                    if isinstance(aweme, dict) and aweme.get("detail"):
                        return aweme["detail"]
        return None

    @staticmethod
    def _extract_router_aweme(html, aweme_id):
        """从移动端分享页 window._ROUTER_DATA 提取作品 (本身即 snake_case, 可直接使用)"""
        m = re.search(r"window\._ROUTER_DATA\s*=\s*(\{)", html)
        if not m:
            return None
        raw = html[m.start(1):]
        depth, in_str, esc = 0, False, False
        for i, ch in enumerate(raw):  # 按括号配平截取完整 JSON
            if esc:
                esc = False
                continue
            if ch == "\\":
                esc = True
                continue
            if ch == '"':
                in_str = not in_str
                continue
            if in_str:
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    raw = raw[: i + 1]
                    break
        try:
            data = json.loads(raw)
        except Exception:
            return None
        for val in (data.get("loaderData") or {}).values():
            if not isinstance(val, dict):
                continue
            for item in ((val.get("videoInfoRes") or {}).get("item_list") or []):
                if str(item.get("aweme_id")) == str(aweme_id):
                    return item
        return None

    @staticmethod
    def _ssr_to_api_shape(d):
        """把 PC 作品页的 camelCase 结构转成与接口同构的 snake_case 结构"""
        urls = DouyinDownloader._collect_urls
        video = d.get("video") or {}

        def stream_fields(item):
            address = item.get('playAddr') or {}
            metadata = address if isinstance(address, dict) else {}
            return {
                'play_addr': {'url_list': urls(address), 'width': metadata.get('width'), 'height': metadata.get('height')},
                'width': metadata.get('width') or item.get('width'),
                'height': metadata.get('height') or item.get('height'),
                'codec_type': item.get('codecType') or item.get('codec') or item.get('encodeType') or metadata.get('codecType'),
                'is_h265': item.get('isH265'),
                'is_bytevc1': item.get('isBytevc1'),
                'gear_name': item.get('gearName') or '',
                'bit_rate': item.get('bitRate') or 0,
                'data_size': item.get('dataSize') or metadata.get('dataSize') or 0,
            }

        bit_rate = []
        for br in (video.get("bitRateList") or []):
            stream = stream_fields(br)
            if stream['play_addr']['url_list']:
                bit_rate.append(stream)

        images = []
        for img in (d.get("images") or []):
            iv = img.get("video") or {}
            images.append({
                "url_list": urls(img.get("urlList")) or urls(img.get("downloadUrlList")),
                "download_url_list": urls(img.get("downloadUrlList")),
                "video": {
                    "play_addr": {"url_list": urls(iv.get("playAddr"))},
                    "bit_rate": [
                        {"bit_rate": b.get("bitRate") or 0,
                         "play_addr": {"url_list": urls(b.get("playAddr"))}}
                        for b in (iv.get("bitRateList") or [])
                        if urls(b.get("playAddr"))
                    ],
                } if iv else {},
            })

        author = d.get("authorInfo") or d.get("author") or {}
        if not isinstance(author, dict):
            author = {}

        return {
            "aweme_id": d.get("awemeId"),
            "aweme_type": d.get("awemeType"),
            "create_time": d.get("createTime") or 0,
            "desc": d.get("desc") or "",
            "author": {"nickname": author.get("nickname") or "未知"},
            "video": {
                **stream_fields(video),
                "play_addr_h264": {"url_list": urls(video.get("playAddrH264"))},
                "bit_rate": bit_rate,
                "cover": {"url_list": urls(video.get("coverUrlList")) or urls(video.get("cover"))},
                "origin_cover": {"url_list": urls(video.get("originCoverUrlList"))
                                 or urls(video.get("originCover"))},
            },
            "images": images,
        }

    def fetch_detail_from_page(self, aweme_id):
        """网页回退方案: PC 作品页 SSR (优先, 含最高码率) -> 移动端分享页"""
        pc_headers = {"User-Agent": PC_UA,
                      "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
        for kind in ('video', 'note'):
            try:
                resp = self.session.get(f"{DOUYIN_DOMAIN}/{kind}/{aweme_id}",
                                        headers=pc_headers, timeout=self.timeout)
                detail = self._extract_pace_aweme(resp.text)
                if detail and str(detail.get('awemeId')) == str(aweme_id):
                    print("  [页面] 已从 PC 作品页获取数据")
                    return self._ssr_to_api_shape(detail)
                print(f"  [页面] PC {kind} 页无对应作品数据 (HTTP {resp.status_code})")
            except Exception as e:
                print(f"  [页面] PC 作品页获取失败: {e}")

        mobile_headers = {"User-Agent": MOBILE_UA, "Accept": "text/html,*/*;q=0.8"}
        for kind in ("video", "note"):
            try:
                resp = self.session.get(f"{MOBILE_SHARE}/{kind}/{aweme_id}/",
                                        headers=mobile_headers, timeout=self.timeout)
                detail = self._extract_router_aweme(resp.text, aweme_id)
                if detail:
                    print("  [页面] 已从移动端分享页获取数据")
                    return detail
            except Exception:
                continue
        raise PermissionError(
            f"作品 {aweme_id} 解析失败: 接口被风控拦截且页面内无可用数据"
        )

    # ---- 媒体地址提取 ----
    @staticmethod
    def get_video_urls(video_obj, *, live=False):
        """选择普通视频清晰度，实况图保留原有最高码率逻辑。"""
        if not video_obj:
            return [], 0
        streams = []
        for item in video_obj.get('bit_rate') or []:
            addr = item.get('play_addr') or {}
            gear = str(item.get('gear_name') or '').lower()
            codec = str(item.get('codec_type') or item.get('codec') or '').lower() + ' ' + gear
            avc = bool(re.search(r'h\.?264|avc', codec))
            if not avc and not re.search(r'h\.?265|hevc|bytevc|av1', codec):
                avc = item.get('is_h265') in (False, 0, '0') and not common.stream_number(item.get('is_bytevc1'))
            pixels = re.search(r'(?<!\d)(4320|2160|1440|1080|960|720|576|540|480|360|240)(?!\d)', gear)
            stream = common.video_stream(
                addr.get('url_list') or [], width=addr.get('width') or item.get('width'),
                height=addr.get('height') or item.get('height'), resolution=pixels[1] if pixels else 0,
                avc=avc, bitrate=item.get('bit_rate'))
            if stream['urls']:
                stream['size'] = common.stream_number(item.get('data_size') or addr.get('data_size'))
                streams.append(stream)
        if live and streams:
            best = max(streams, key=lambda s: s['bitrate'])
            return best['urls'], best['bitrate']

        quality = common.video_quality()
        for key in ('play_addr', 'play_addr_h264'):
            addr = video_obj.get(key) or {}
            # 视频原始宽高不一定等于默认播放流的宽高，避免误选默认低画质流。
            if streams and not (addr.get('width') or addr.get('height')):
                if quality != 'compatible' or key != 'play_addr_h264':
                    continue
            urls = [u.replace('playwm', 'play') for u in (addr.get('url_list') or []) if isinstance(u, str)]
            stream = common.video_stream(
                urls, width=addr.get('width') or (video_obj.get('width') if not streams else 0),
                height=addr.get('height') or (video_obj.get('height') if not streams else 0),
                avc=key == 'play_addr_h264' or bool(re.search(r'h\.?264|avc', str(video_obj.get('codec_type')), re.I)))
            if stream['urls']:
                if live:
                    return stream['urls'], 0
                streams.append(stream)
        best = common.choose_video_stream(streams, quality)
        return (best['urls'], best['bitrate']) if best else ([], 0)

    @staticmethod
    def get_image_url(image_obj):
        """
        提取图片最高清地址 (优先 jpeg 变体, 便于保存为 .jpg)
        url_list 通常包含 3 个: [webp, webp, jpeg], 均为原分辨率无水印
        """
        url_list = [u for u in (image_obj.get('url_list') or []) if u]
        if url_list:
            # 优先 .jpeg/.jpg 变体 (通用格式, 保存为 .jpg)
            for u in url_list:
                low = u.lower()
                if re.search(r"\.(jpe?g)(\?|$)", low):
                    return u
            return url_list[0]
        download_list = [u for u in (image_obj.get('download_url_list') or []) if u]
        if download_list:
            for u in download_list:
                low = u.lower()
                if re.search(r"\.(jpe?g)(\?|$)", low):
                    return u
            return download_list[0]
        return None

    @staticmethod
    def get_image_ext(url):
        """图片扩展名: 优先 .jpg (jpeg变体), 无 jpeg 时才保留原格式"""
        if not url:
            return ".jpg"
        low = url.lower()
        if re.search(r"\.(jpe?g)(\?|$)", low):
            return ".jpg"
        if ".png" in low:
            return ".png"
        if ".gif" in low:
            return ".gif"
        if ".webp" in low:
            return ".webp"
        return ".jpg"

    @classmethod
    def get_image_urls(cls, image_obj):
        preferred = cls.get_image_url(image_obj)
        if not preferred:
            return []
        # Keep the chosen image format so fallback files match their extension.
        alternatives = (image_obj.get('url_list') or []) + (image_obj.get('download_url_list') or [])
        return list(dict.fromkeys([preferred] + [u for u in alternatives
                    if u and cls.get_image_ext(u) == cls.get_image_ext(preferred)]))

    # ---- 文件下载 ----
    def download_file(self, url, filepath, referer=None):
        headers = dict(HEADERS)
        if referer:
            headers['Referer'] = referer
        return download_file(self.session, url, filepath, self.max_retries, self.timeout, headers)

    def download_post(self, detail, source_url):
        """
        下载单个作品 (视频或图文)
        命名: {作者}-{源链接}-{发布时间}.mp4 / -NNa.{ext} / -NNb-live.mp4
        """
        author = (detail.get("author") or {}).get("nickname", "未知")
        create_time = detail.get("create_time") or 0
        aweme_type = detail.get("aweme_type")
        desc = (detail.get("desc") or "")[:50]

        # 时间戳
        group_ts, pub_time, date_num = publication_time(create_time)

        # 文件名前缀: 作者-源链接[-q画质]-发布时间 (与哔哩哔哩下载器一致)
        images = detail.get("images") or []
        name_parts = [sanitize(author, max_len=30), sanitize(source_url, max_len=60)]
        quality = common.video_quality()
        if not images and quality != 'best':
            name_parts.append('q' + quality)
        if date_num:
            name_parts.append(date_num)
        prefix = "-".join(name_parts)

        # 作者子文件夹
        author_dir = os.path.join(self.output_dir, sanitize(author, max_len=30))
        os.makedirs(author_dir, exist_ok=True)

        kind = "图文" if (aweme_type in (68, 55) or images) else "视频"
        print(f"\n  作者: {author} | 类型: {kind} | 发布时间: {pub_time if create_time else '未知'}")
        print(f"  描述: {desc}")

        results = []

        # 情况1: 纯视频 (无 images 字段)
        if not images and aweme_type in (68, 55):
            raise RuntimeError('图文详情未返回图片，未标记完成')
        if not images:
            results = self._download_video_media(detail, author_dir, prefix, group_ts)
        else:
            results = self._download_image_media(images, author_dir, prefix, group_ts)

        return results

    def _download_video_media(self, detail, author_dir, prefix, group_ts):
        """下载视频本体 + 封面"""
        results = []
        video_obj = detail.get("video") or {}

        # 1. 下载所选视频
        filename = f"{prefix}.mp4"
        filepath = os.path.join(author_dir, filename)
        if not common.reusable_file(filepath):
            video_urls, bit_rate = self.get_video_urls(video_obj)
            if not video_urls:
                raise RuntimeError("未找到视频播放地址")
            rate = f'{bit_rate} bps' if bit_rate else '码率未知'
            print(f"  [视频] {rate}, 保存: {filename}")
            self.download_file(video_urls, filepath)
        set_file_time(filepath, group_ts)
        results.append((filename, filepath))

        # 2. 下载封面
        cover = video_obj.get("cover") or {}
        origin = video_obj.get('origin_cover') or {}
        cover_urls = list(dict.fromkeys((cover.get('url_list') or []) + (origin.get('url_list') or [])))
        if cover_urls:
            cover_filename = f"{prefix}-cover.jpg"
            cover_path = os.path.join(author_dir, cover_filename)
            print(f"  [封面] 保存: {cover_filename}")
            try:
                self.download_file(cover_urls, cover_path)
            except Exception as exc:
                raise RuntimeError(f'视频已保存，封面下载失败，可重试补齐: {exc}') from exc
            set_file_time(cover_path, group_ts)
            results.append((cover_filename, cover_path))

        return results

    def _download_image_media(self, images, author_dir, prefix, group_ts):
        results, tasks, errors = [], [], []
        print(f"  [图文] 共 {len(images)} 张图片/实况图，按传输情况调整并发")
        for i, img in enumerate(images, 1):
            check_cancel()
            urls = self.get_image_urls(img)
            if urls:
                name = f"{prefix}-{i:02d}a{self.get_image_ext(urls[0])}"
                path = os.path.join(author_dir, name)
                tasks.append((urls, path))
                results.append((name, path))
            else:
                errors.append(f'第 {i} 张图片缺少下载地址')
            video = img.get('video') or {}
            if video:
                urls, _ = self.get_video_urls(video, live=True)
                if urls:
                    name = f"{prefix}-{i:02d}b-live.mp4"
                    path = os.path.join(author_dir, name)
                    tasks.append((urls, path))
                    results.append((name, path))
                else:
                    errors.append(f'第 {i} 个实况视频缺少下载地址')
        download_media_batch(self.session, tasks, timestamp=group_ts)
        if errors:
            raise RuntimeError("图集未完整下载: " + "; ".join(errors))
        return results

    # ---- 作者主页批量下载 ----
    def fetch_user_profile(self, sec_uid):
        """获取作者信息 (被风控拦截时返回空字典, 不阻断后续流程)"""
        try:
            data = self._api_get(USER_PROFILE_API.replace(DOUYIN_DOMAIN, ""), {"sec_user_id": sec_uid})
        except ArgusBlocked:
            return {}
        return data.get("user") or {}

    # ---- 浏览器兜底 (主页作品列表) ----
    def _start_browser(self, sec_uid):
        """
        惰性启动浏览器兜底。放在这里而不是模块顶层, 是为了在 selenium 未安装时
        不影响其它功能 (只影响主页批量下载)。
        """
        if self._browser is not None:
            return
        from . import douyin_browser
        self._browser = douyin_browser.BrowserPostFetcher(headless=not self.show_browser)
        self._browser.open(sec_uid)

    def close_browser(self):
        """关闭浏览器兜底 (下载结束后必须调用, 否则会残留浏览器窗口)"""
        if self._browser is not None:
            self._browser.close()
            self._browser = None

    def fetch_user_posts(self, sec_uid, max_cursor=0, count=50):
        """
        获取作者作品列表 (一页)。
        内置策略 (关键参数): publish_video_strategy_type=2 提升返回量,
        locate_query=false 稳定翻页。
        顺序: 官方接口 -> 被 Argus 风控拦截时自动切到浏览器兜底 (页面内 SDK 签名)。
        返回结构与官方接口一致: (aweme_list, has_more, max_cursor)
        """
        if self._browser is not None:
            # 浏览器翻页实测每页 20 条最稳 (与网页端一致)
            return self._browser.posts_page(sec_uid, max_cursor, min(count, 20))

        try:
            data = self._api_get(
                USER_POST_API.replace(DOUYIN_DOMAIN, ""),
                {
                    "sec_user_id": sec_uid,
                    "max_cursor": str(max_cursor),
                    "count": count,
                    "publish_video_strategy_type": "2",
                    "locate_query": "false",
                },
            )
        except ArgusBlocked as e:
            if not self.browser_fallback:
                raise
            print(f"[风控] 主页作品接口被拦截: {e}")
            print("       该接口要求浏览器内生成的签名头, 自动改用浏览器兜底取数 ...")
            self._start_browser(sec_uid)
            return self._browser.posts_page(sec_uid, max_cursor, min(count, 20))

        if data.get("status_code") not in (0, "0", None):
            raise RuntimeError(f"作品列表接口 status_code={data['status_code']}，{data.get('status_msg') or '未返回作品列表'}")
        return data.get("aweme_list") or [], data.get("has_more", 0), data.get("max_cursor", 0)

