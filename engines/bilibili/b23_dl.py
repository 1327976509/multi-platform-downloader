#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
B站图集/视频下载器 - 高效版
从页面HTML提取图片URL，HTML无图片时回退到API
支持: 动态图文(opus/dynamic)、视频
"""
import os
import re
import sys
import json
import time
from pathlib import Path
import tempfile
import common
from common import sleep, safe_name, download_file, find_ffmpeg, check_cancel, download_media_batch, publication_time, publication_timestamp, set_file_time
import random
import hashlib
import subprocess
import urllib.parse
try:
    import requests
except ImportError:
    print("[错误] 缺少 requests 依赖, 请运行 安装依赖.bat")
    sys.exit(1)

# curl_cffi 用于模拟浏览器 TLS 指纹，绕过 B站 -412 封禁
try:
    from curl_cffi import requests as cffi_requests
    HAS_CFFI = True
except ImportError:
    HAS_CFFI = False

# ─── 配置 ────────────────────────────────────────────────
LIST_WARNINGS = []

# 读取登录 Cookie（可选，用于获取高画质视频 + 大幅降低翻页风控）
# 两种格式任选:
#   1) 纯 SESSDATA 值 (一行) — 手动从浏览器 F12 复制
#   2) 完整 cookie 字符串 "k1=v1; k2=v2; ..." — 由页面登录功能自动保存
_sessdata_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sessdata.txt")
LOGIN_COOKIE = ""

def _load_login_cookie():
    global LOGIN_COOKIE
    if not os.path.exists(_sessdata_file):
        return ""
    try:
        with open(_sessdata_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    LOGIN_COOKIE = line  # 完整 cookie 字符串
                else:
                    LOGIN_COOKIE = f"SESSDATA={line}"  # 纯 SESSDATA 值
                break
    except Exception:
        LOGIN_COOKIE = ""
    if LOGIN_COOKIE:
        print("[提示] 已加载登录 Cookie (sessdata.txt)，将获取高画质视频并降低翻页风控")
    return LOGIN_COOKIE

_load_login_cookie()

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/126.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate",
}

API_HEADERS = {
    "User-Agent": HEADERS["User-Agent"],
    "Referer": "https://www.bilibili.com",
    "Origin": "https://www.bilibili.com",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate",
    # 以下为真实浏览器特征头，缺失会导致空间翻页被 -412 风控
    "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-site",
}

# 空间页 API 专用请求头（翻页场景，Referer 指向空间页）
SPACE_API_HEADERS = dict(API_HEADERS)
SPACE_API_HEADERS.update({
    "Referer": "https://space.bilibili.com/",
    "Origin": "https://space.bilibili.com",
})

# ─── 工具函数 ────────────────────────────────────────────
def sanitize(name, max_len=80):
    return safe_name(name, max_len)

def get_orig_url(url):
    """移除B站图片URL中的压缩参数"""
    return re.sub(r'@.*', '', url)


def api_get_with_retry(session, url, params=None, max_retries=5):
    """调用API并重试（处理-352风控）"""
    wait_times = [2, 5, 8, 12, 20]
    for attempt in range(max_retries):
        try:
            resp = session.get(url, params=params, timeout=15)
            if resp.status_code != 200:
                sleep(wait_times[min(attempt, len(wait_times)-1)])
                continue
            data = resp.json()
            if data.get("code") == -352:
                wait = wait_times[min(attempt, len(wait_times)-1)]
                sleep(wait)
                continue
            return data
        except Exception:
            sleep(wait_times[min(attempt, len(wait_times)-1)])
    return None


# ─── WBI签名 & 反风控 ──────────────────────────────────
WBI_MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
    36, 20, 34, 44, 52
]

DM_IMG_STR = "V2ViR0wgMS4wIChPcGVuR0wgRVMgMi4wIENocm9taXVtKQ"
DM_COVER_IMG_STR = (
    "QU5HTEUgKEludGVsLCBJbnRlbChSKSBVSEQgR3JhcGhpY3MgNjMwICgweDAwMDAzRTlCKS"
    "BEaXJlY3QzRDExIHZzXzVfMCBwc181XzAsIEQzRDExKUdvb2dsZSBJbmMuIChJbnRlbC"
)
DM_IMG_INTER = '{"ds":[],"wh":[3256,5442,64],"of":[495,990,495]}'

_wbi_keys_cache = None
_wbi_keys_time = 0


def _get_mixin_key(orig):
    """WBI mixin key 重排算法"""
    return ''.join(orig[i] for i in WBI_MIXIN_KEY_ENC_TAB)[:32]


def _get_wbi_keys(session):
    """从 nav API 获取 img_key 和 sub_key（带1小时缓存）
    注意: 未登录时 nav 返回 code=-101，但 wbi_img 仍然存在"""
    global _wbi_keys_cache, _wbi_keys_time
    if _wbi_keys_cache and (time.time() - _wbi_keys_time < 3600):
        return _wbi_keys_cache
    try:
        resp = session.get("https://api.bilibili.com/x/web-interface/nav", timeout=15)
        data = resp.json()
        # 未登录时 code=-101，但 wbi_img 仍在 data 中
        wbi_img = data.get("data", {}).get("wbi_img", {})
        if wbi_img:
            img_url = wbi_img.get("img_url", "")
            sub_url = wbi_img.get("sub_url", "")
            img_key = img_url.rsplit('/', 1)[1].split('.')[0]
            sub_key = sub_url.rsplit('/', 1)[1].split('.')[0]
            _wbi_keys_cache = (img_key, sub_key)
            _wbi_keys_time = time.time()
            return _wbi_keys_cache
    except Exception as e:
        print(f"[警告] 获取WBI keys失败: {e}")
    return None, None


def _sign_wbi(params, img_key, sub_key):
    """WBI 签名：添加 wts 时间戳和 w_rid 签名"""
    mixin_key = _get_mixin_key(img_key + sub_key)
    params['wts'] = round(time.time())
    params = dict(sorted(params.items()))
    # 过滤值中的特殊字符
    params = {
        k: ''.join(c for c in str(v) if c not in "!'()*")
        for k, v in params.items()
    }
    query = urllib.parse.urlencode(params)
    wbi_sign = hashlib.md5((query + mixin_key).encode()).hexdigest()
    params['w_rid'] = wbi_sign
    return params


def init_session():
    """初始化带完整cookies和设备指纹的session
    使用 curl_cffi 模拟 Chrome TLS 指纹，避免 -412 封禁"""
    if HAS_CFFI:
        session = cffi_requests.Session(impersonate="chrome131")
        print("[提示] 使用 curl_cffi (Chrome131 TLS 指纹)")
    else:
        session = requests.Session()
        print("[提示] 使用标准 requests (建议安装 curl_cffi: pip install curl_cffi)")
    
    session.trust_env = False
    session.headers.update(HEADERS)
    for pair in LOGIN_COOKIE.split(';'):
        key, sep, value = pair.strip().partition('=')
        if sep and key and value:
            session.cookies.set(key, value, domain='.bilibili.com', path='/')

    # 1. 访问B站首页获取基础cookies (b_nut, b_lsid 等)
    try:
        session.get("https://www.bilibili.com", timeout=10)
    except Exception:
        pass

    # 2. 获取 buvid3/buvid4 设备指纹
    try:
        spi_resp = session.get(
            "https://api.bilibili.com/x/frontend/finger/spi", timeout=10
        )
        spi_data = spi_resp.json()
        if spi_data.get("code") == 0:
            buvid3 = spi_data["data"]["b_3"]
            buvid4 = spi_data["data"]["b_4"]
            session.cookies.set("buvid3", buvid3, domain=".bilibili.com")
            session.cookies.set("buvid4", buvid4, domain=".bilibili.com")
            print(f"[提示] 已获取设备指纹 buvid3={buvid3[:20]}...")
    except Exception as e:
        print(f"[警告] 获取设备指纹失败: {e}")

    # 3. 访问空间页面获取更多cookies
    try:
        session.get("https://space.bilibili.com", timeout=10)
    except Exception:
        pass

    return session


# ─── 视频下载 ────────────────────────────────────────────
def _video_results(final_path, cover_path, group_ts):
    """视频和封面统一使用作品发布时间，包括已存在的文件。"""
    results = [('video', final_path)]
    if cover_path and os.path.isfile(cover_path):
        results.append(('cover', cover_path))
    for _, path in results:
        set_file_time(path, group_ts)
    return results


_QN_PIXELS = {6: 240, 16: 360, 32: 480, 64: 720, 74: 720, 80: 1080, 112: 1080,
              116: 1080, 120: 2160, 125: 2160, 126: 2160, 127: 4320}
_HTML5_QN = {'480': 32, '720': 64, '1080': 80, '2160': 120}


def _select_dash(dash):
    streams = []
    for video in dash.get('video') or []:
        qn = common.stream_number(video.get('id'))
        codec = str(video.get('codecs') or '').lower()
        urls = [video.get('baseUrl') or video.get('base_url'),
                *(video.get('backupUrl') or video.get('backup_url') or [])]
        streams.append(common.video_stream(
            urls, width=video.get('width'), height=video.get('height'), resolution=_QN_PIXELS.get(qn),
            avc=codec.startswith(('avc', 'h264', 'h.264')) or str(video.get('codecid')) == '7',
            bitrate=video.get('bandwidth'), rank=qn))
    return common.choose_video_stream(streams, common.video_quality())


def _download_dash(session, dash, save_dir, video_prefix, cover_path, cover, group_ts, *, best=None):
    """Keep source streams on merge failure and never publish a silent fallback."""
    audios = dash.get('audio') or []
    best = best or _select_dash(dash)
    if not best:
        raise RuntimeError('未找到视频流')
    final_path = os.path.join(save_dir, video_prefix + '.mp4')
    if common.reusable_file(final_path):
        return _video_results(final_path, cover_path, group_ts)
    ff = find_ffmpeg()
    if not ff:
        raise RuntimeError('缺少 ffmpeg，请运行安装依赖.bat')
    # Full content-derived prefix prevents collisions between two posts.
    stem = hashlib.sha256(video_prefix.encode()).hexdigest()[:20]
    video_path = os.path.join(save_dir, stem + '_video_tmp.m4s')
    audio_path = os.path.join(save_dir, stem + '_audio_tmp.m4s')
    merged = final_path + '.merging.mp4'
    tasks = [(best['urls'], video_path)]
    command = [ff, '-nostdin', '-y', '-i', video_path]
    if audios:
        audio = max(audios, key=lambda a: a.get('bandwidth', 0))
        tasks.append(([audio.get('baseUrl') or audio.get('base_url'), *(audio.get('backupUrl') or audio.get('backup_url') or [])], audio_path))
        command += ['-i', audio_path, '-map', '0:v:0', '-map', '1:a:0']
    download_media_batch(session, tasks)
    command += ['-c', 'copy', '-movflags', '+faststart', merged]
    check_cancel()
    proc = subprocess.run(command, capture_output=True, timeout=300,
                          creationflags=0x08000000 if os.name == 'nt' else 0)
    if proc.returncode or not os.path.isfile(merged) or not os.path.getsize(merged):
        raise RuntimeError('音视频合并失败，已保留源流以便重试: ' + proc.stderr.decode(errors='replace')[-400:])
    check_cancel()
    common.publish_media(merged, final_path)
    for _, path in tasks:
        common.remove_staging(path)
    return _video_results(final_path, cover_path, group_ts)


def _segment_info(probe, path):
    """逐包检查，防止 concat 只输出前几段也以成功退出。"""
    check_cancel()
    proc = subprocess.run(
        [str(probe), '-v', 'error', '-count_packets', '-show_entries',
         'stream=codec_type,codec_name,nb_read_packets:format=duration', '-of', 'json', str(path)],
        capture_output=True, timeout=300, creationflags=0x08000000 if os.name == 'nt' else 0)
    if proc.returncode or proc.stderr.strip():
        raise RuntimeError('视频分段检查失败: ' + proc.stderr.decode(errors='replace')[-400:])
    info = json.loads(proc.stdout)
    streams = [s for s in info['streams'] if s['codec_type'] in ('video', 'audio')]
    structure = sorted((s['codec_type'], s['codec_name']) for s in streams)
    packets = sum(int(s['nb_read_packets']) for s in streams if s['codec_type'] == 'video')
    duration = float(info['format']['duration'])
    if not packets or duration <= 0:
        raise RuntimeError('分段缺少视频或有效时长: ' + str(path))
    return structure, packets, duration


def _join_html5_segments(session, durl, final_path):
    ff = find_ffmpeg()
    probe = Path(ff).with_name('ffprobe.exe' if os.name == 'nt' else 'ffprobe') if ff else None
    if not probe or not probe.is_file():
        raise RuntimeError('多段视频需要 ffmpeg 和 ffprobe，请检查 ffmpeg 文件夹')
    if any('order' in item for item in durl):
        durl = sorted(durl, key=lambda item: int(item.get('order') or 0))
        if [int(item.get('order') or 0) for item in durl] != list(range(1, len(durl) + 1)):
            raise RuntimeError('视频分段编号缺失或重复，请重试')
    # 稳定的分段路径让失败的任务只补缺段。清单只引用本地生成的 ASCII 文件名。
    target = Path(final_path)
    identity = [(urllib.parse.urlsplit(item['url']).path, item.get('size'), item.get('length')) for item in durl]
    stem = hashlib.sha256((target.name + json.dumps(identity)).encode()).hexdigest()[:24]
    parts = []
    for index, item in enumerate(durl, 1):
        check_cancel()
        path = target.with_name(f'{stem}_{index:04d}.mp4')
        urls = [item['url'], *(item.get('backup_url') or [])]
        download_file(session, urls, path, expected_size=int(item.get('size') or 0) or None)
        parts.append(path)
    info = [_segment_info(probe, path) for path in parts]
    if any(streams != info[0][0] for streams, _, _ in info):
        raise RuntimeError('视频分段音视频流不一致，已保留各段以便重试')
    with tempfile.NamedTemporaryFile(mode='w', encoding='ascii', suffix='.ffconcat',
                                     dir=target.parent, delete=False) as manifest:
        manifest.writelines(f"file '{path.name}'\n" for path in parts)
    try:
        with tempfile.TemporaryDirectory(dir=target.parent) as folder:
            merged = Path(folder) / 'merged.mp4'
            check_cancel()
            # 让复用器修正相邻段 AAC 编码预留造成的时间戳重叠，媒体流始终直接复制。
            proc = subprocess.run(
                [ff, '-nostdin', '-v', 'error', '-f', 'concat', '-safe', '1',
                 '-i', manifest.name, '-map', '0:v', '-map', '0:a?', '-c', 'copy',
                 '-movflags', '+faststart', str(merged)],
                capture_output=True, timeout=300, creationflags=0x08000000 if os.name == 'nt' else 0)
            if proc.returncode or proc.stderr.strip():
                raise RuntimeError('视频拼接失败，已保留各段: ' + proc.stderr.decode(errors='replace')[-400:])
            streams, packets, duration = _segment_info(probe, merged)
            if (streams != info[0][0] or packets != sum(p for _, p, _ in info)
                    or abs(duration - sum(d for _, _, d in info)) > max(0.25, 0.05 * len(parts))):
                raise RuntimeError('视频拼接后流、包数或时长不符，已保留各段以便重试')
            check_cancel()
            common.publish_media(merged, target)
    finally:
        Path(manifest.name).unlink(missing_ok=True)
    for path in parts:
        common.remove_staging(path)


def _download_html5(session, bvid, cid, save_dir, video_prefix, cover_path, cover, group_ts):
    """MP4 后备方案，单段直存，多段无损拼接。"""
    requested = common.video_quality()
    play_data = api_get_with_retry(
        session,
        "https://api.bilibili.com/x/player/playurl",
        params={
            "bvid": bvid, "cid": cid,
            "qn": _HTML5_QN.get(requested, 127), "fnval": 1, "fnver": 0,
            "platform": "html5", "high_quality": 1
        }
    )
    if not play_data or play_data.get("code") != 0:
        raise Exception(f"HTML5后备获取失败: {bvid}")

    data = play_data.get("data", {})
    accept_quality = data.get("accept_quality", [])
    accept_desc = data.get("accept_description", [])
    if accept_quality:
        print(f"  HTML5可用清晰度: {list(zip(accept_quality, accept_desc))}")

    durl = data.get("durl", [])
    if not durl:
        raise Exception("HTML5无视频流")

    final_path = os.path.join(save_dir, f"{video_prefix}.mp4")
    quality = common.stream_number(data.get("quality"))
    pixels = _QN_PIXELS.get(quality)
    if requested.isdigit() and (not pixels or pixels > int(requested)):
        print(f'  [画质] HTML5 后备未提供符合 {requested}P 上限的流，使用平台返回的 qn={quality}。')
    print(f"  MP4画质: qn={quality}，共 {len(durl)} 段")

    if len(durl) == 1:
        item = durl[0]
        download_file(session, [item.get('url'), *(item.get('backup_url') or [])], final_path,
                      expected_size=int(item.get('size') or 0) or None)
    elif not common.reusable_file(final_path):
        _join_html5_segments(session, durl, final_path)
    return _video_results(final_path, cover_path, group_ts)


def download_video(session, bvid, save_dir, source_url):
    """下载B站视频（多方案：DASH+try_look -> HTML5后备）"""
    # 1. 获取视频信息
    info_data = api_get_with_retry(
        session,
        f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}"
    )
    if not info_data or info_data.get("code") != 0:
        raise Exception(f"获取视频信息失败: {bvid}")

    info = info_data["data"]
    title = info.get("title", bvid)
    author = info.get("owner", {}).get("name", "未知")
    cid = info.get("cid", 0)
    page = int(urllib.parse.parse_qs(urllib.parse.urlsplit(source_url).query).get('p', ['1'])[0])
    pages = info.get('pages') or []
    if page < 1 or (pages and page > len(pages)):
        raise ValueError('视频分 P 编号超出范围')
    if pages:
        cid = pages[page - 1]['cid']
    cover = info.get("pic", "")
    pubdate = info.get("pubdate", 0)

    # 发布日期数字
    group_ts, pub_time, date_num = publication_time(pubdate)

    # 文件名前缀: 作者-源链接-发布日期（视频无编号）
    name_parts = [sanitize(author, max_len=30), sanitize(source_url, max_len=60)]
    quality = common.video_quality()
    if quality != 'best':
        name_parts.append('q' + quality)
    if date_num:
        name_parts.append(date_num)
    video_prefix = "-".join(name_parts)

    # 创建作者子文件夹（已存在则不创建）
    author_dir = os.path.join(save_dir, sanitize(author, max_len=30))
    os.makedirs(author_dir, exist_ok=True)

    # 下载视频封面，沿用原程序的 cover 后缀。
    cover_path = ""
    cover_error = None
    if cover:
        ext = ".png" if ".png" in cover.lower() else ".jpg"
        cover_filename = f"{video_prefix}-cover{ext}"
        cover_path = os.path.join(author_dir, cover_filename)
        try:
            download_file(session, get_orig_url(cover), cover_path)
            set_file_time(cover_path, group_ts)
        except Exception as exc:
            cover_error = exc
            cover_path = ""

    # 补封面时，不必为已经校验过的视频再次请求播放接口。
    final_path = os.path.join(author_dir, video_prefix + '.mp4')
    if common.reusable_file(final_path):
        results = _video_results(final_path, cover_path, group_ts)
    else:
        results = _download_video_stream(session, bvid, cid, author_dir, video_prefix, cover_path, cover, group_ts)
    if cover_error is not None:
        raise RuntimeError(f'视频已保存，封面下载失败，请重试: {cover_error}') from cover_error
    return results


def _download_video_stream(session, bvid, cid, author_dir, video_prefix, cover_path, cover, group_ts):
    play_data = api_get_with_retry(
        session,
        "https://api.bilibili.com/x/player/playurl",
        params={"bvid": bvid, "cid": cid, "qn": 127, "fnval": 4048, "fourk": 1, "try_look": 1}
    )
    if not play_data or play_data.get("code") != 0:
        raise Exception(f"获取播放地址失败: {bvid}")

    # 打印可用清晰度
    data = play_data.get("data", {})
    accept_quality = data.get("accept_quality", [])
    accept_desc = data.get("accept_description", [])
    if accept_quality:
        print(f"  可用清晰度: {list(zip(accept_quality, accept_desc))}")

    dash = data.get("dash") or {}
    best = _select_dash(dash)
    if best:
        return _download_dash(session, dash, author_dir, video_prefix, cover_path, cover, group_ts, best=best)
    print("  DASH 无可用视频流，尝试 MP4 后备方案。")
    return _download_html5(session, bvid, cid, author_dir, video_prefix, cover_path, cover, group_ts)


# ─── 图集提取和下载 ──────────────────────────────────────
def _extract_initial_state(html):
    """从HTML提取__INITIAL_STATE__ JSON（多种正则模式 + DOTALL）"""
    patterns = [
        r'window\.__INITIAL_STATE__\s*=\s*({.*?});\s*\(function',
        r'__INITIAL_STATE__\s*=\s*({.*?});\s*\(function',
        r'window\.__INITIAL_STATE__\s*=\s*({.*?});\s*\n',
        r'__INITIAL_STATE__\s*=\s*({.*?});\s*\n',
        r'__INITIAL_STATE__=(\{.*?\});\s*\(',
    ]
    for pattern in patterns:
        m = re.search(pattern, html, re.DOTALL)
        if m:
            try:
                return json.loads(m.group(1))
            except json.JSONDecodeError:
                continue
    return {}


def fallback_extract_images(html):
    """从HTML正则提取B站CDN图片URL（最终兜底方案）"""
    media = []
    seen = set()
    for u in re.findall(
        r'https?://[a-z0-9]+\.hdslb\.com/[^\s"\'<>]+\.(?:jpg|jpeg|png|webp|gif)',
        html, re.IGNORECASE
    ):
        if any(kw in u for kw in ['album', 'opus', 'dynamic', 'archive', 'new_dyn', 'bfs/']):
            clean = get_orig_url(u)
            if clean not in seen:
                seen.add(clean)
                media.append({"url": clean, "live_url": "", "w": 0, "h": 0})
    return media


def extract_pics_from_html(html):
    """从页面HTML的__INITIAL_STATE__提取图片，返回 (pics, author_name, pub_time)"""
    pics = []
    author_name = "未知"
    pub_time = ""

    state = _extract_initial_state(html)
    if not state:
        return pics, author_name, pub_time

    try:
        detail = state.get("detail", {})
        modules = detail.get("modules", [])

        for mod in modules:
            mod_type = mod.get("module_type", "")
            try:
                if mod_type == "MODULE_TYPE_AUTHOR":
                    author_data = mod.get("module_author", {})
                    author_name = author_data.get("name", "") or author_name
                    # 优先使用时间戳 pub_ts，其次用 pub_time 字符串
                    pub_ts_val = author_data.get("pub_ts", 0)
                    if pub_ts_val:
                        pub_ts_val = int(pub_ts_val)
                        pub_time = publication_time(pub_ts_val)[1]
                    else:
                        pub_time = author_data.get("pub_time", "") or pub_time

                elif mod_type == "MODULE_TYPE_CONTENT":
                    content = mod.get("module_content", {})
                    paragraphs = content.get("paragraphs", [])
                    for para in paragraphs:
                        pic_data = para.get("pic")
                        if pic_data:
                            raw_pics = pic_data.get("pics", [])
                            for p in raw_pics:
                                pics.append({
                                    "url": p.get("url", ""),
                                    "live_url": p.get("live_url", ""),
                                    "w": p.get("width", 0),
                                    "h": p.get("height", 0),
                                })

                elif mod_type == "MODULE_TYPE_DYNAMIC":
                    major = mod.get("module_dynamic", {}).get("major", {})
                    major_type = major.get("type", "")
                    if major_type == "MAJOR_TYPE_DRAW":
                        for item in major.get("draw", {}).get("items", []):
                            pics.append({
                                "url": item.get("src", ""),
                                "live_url": "",
                                "w": item.get("width", 0),
                                "h": item.get("height", 0),
                            })
                    elif major_type == "MAJOR_TYPE_OPUS":
                        for p in major.get("opus", {}).get("pics", []):
                            pics.append({
                                "url": p.get("url", ""),
                                "live_url": p.get("live_url", ""),
                                "w": p.get("width", 0),
                                "h": p.get("height", 0),
                            })
            except Exception:
                pass

        # 旧版动态格式 data.card.card
        if not pics:
            try:
                card_str = state.get("data", {}).get("card", {}).get("card", "")
                if card_str:
                    card = json.loads(card_str) if isinstance(card_str, str) else card_str
                    author_name = card.get("user", {}).get("name", "") or author_name
                    # 旧版发布时间戳（秒）
                    ctime = card.get("item", {}).get("timestamp", 0)
                    if ctime:
                        ctime = int(ctime)
                        pub_time = publication_time(ctime)[1]
                    for pic in card.get("item", {}).get("pictures", []):
                        pics.append({
                            "url": pic.get("img_src", ""),
                            "live_url": "",
                            "w": pic.get("img_width", 0),
                            "h": pic.get("img_height", 0),
                        })
            except Exception:
                pass

    except Exception:
        pass

    return pics, author_name, pub_time


def extract_pics_from_api(session, dynamic_id):
    """从动态API提取图片（后备方案），返回 (pics, author_name, pub_time)"""
    api_url = "https://api.bilibili.com/x/polymer/web-dynamic/v1/detail"
    params = {
        "id": dynamic_id,
        "features": "itemOpusStyle,opusBigCover",
        "timezone_offset": "-480",
        "platform": "web",
    }

    data = api_get_with_retry(session, api_url, params)
    if not data or data.get("code") != 0:
        return [], "未知", ""

    item = data.get("data", {}).get("item", {})
    d_type = item.get("type", "")
    modules = item.get("modules", {}) or {}
    major = modules.get("module_dynamic", {}).get("major", {}) or {}
    major_type = major.get("type", "")
    author_name = modules.get("module_author", {}).get("name", "未知")
    # 优先使用时间戳 pub_ts
    pub_ts_val = modules.get("module_author", {}).get("pub_ts", 0)
    if pub_ts_val:
        pub_time = publication_time(pub_ts_val)[1]
    else:
        pub_time = modules.get("module_author", {}).get("pub_time", "")

    pics = []
    if d_type == "DYNAMIC_TYPE_DRAW" and major_type == "MAJOR_TYPE_OPUS":
        for p in major.get("opus", {}).get("pics", []):
            pics.append({
                "url": p.get("url", ""),
                "live_url": p.get("live_url", ""),
                "w": p.get("width", 0),
                "h": p.get("height", 0),
            })
    elif d_type == "DYNAMIC_TYPE_DRAW" and major_type == "MAJOR_TYPE_DRAW":
        for item in major.get("draw", {}).get("items", []):
            pics.append({
                "url": item.get("src", ""),
                "live_url": "",
                "w": item.get("width", 0),
                "h": item.get("height", 0),
            })

    return pics, author_name, pub_time


def parse_and_download(session, url, save_dir):
    """解析单个URL并下载所有图片/视频"""
    page_url = url
    for _ in range(8):
        check_cancel()
        if common.platform_for(page_url) != 'bilibili':
            raise ValueError('哔哩哔哩作品跳转到了其他平台')
        parts = urllib.parse.urlsplit(page_url)
        if parts.hostname not in common.BILI_SHORT_HOSTS:
            video = re.fullmatch(r'/(?:video/)?(BV[a-zA-Z0-9]+)/?', parts.path)
            if video:
                return download_video(session, video[1], save_dir, page_url)
        if parts.hostname == 'm.bilibili.com' and parts.path.startswith('/opus/'):
            page_url = parts._replace(netloc='www.bilibili.com').geturl()
        resp = session.get(page_url, allow_redirects=False, timeout=15)
        try:
            if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get('Location'):
                page_url = urllib.parse.urljoin(page_url, resp.headers['Location'])
                continue
            id_match = re.match(r'/opus/(\d+)(?:/|$)', parts.path)
            if parts.hostname == 't.bilibili.com':
                id_match = id_match or re.match(r'/(\d+)(?:/|$)', parts.path)
            if not id_match:
                return []
            dynamic_id = id_match[1]
            html = resp.text
            break
        finally:
            resp.close()
    else:
        raise RuntimeError('哔哩哔哩作品重定向次数过多')
    pics, author_name, pub_time = extract_pics_from_html(html)

    # 5. 部分图地址缺失时也要补查。只有位置能对应，才可按序号填空。
    missing = not pics or any(not p.get('url') for p in pics)
    if missing or not publication_timestamp(pub_time) or author_name == '未知':
        api_pics, api_author, api_time = extract_pics_from_api(session, dynamic_id)
        if not pics:
            pics = api_pics
        elif missing and len(pics) == len(api_pics):
            for pic, other in zip(pics, api_pics):
                if not pic.get('url'):
                    pic['url'] = other.get('url')
                if not pic.get('live_url'):
                    pic['live_url'] = other.get('live_url')
        if api_author and api_author != '未知':
            author_name = api_author
        if publication_timestamp(api_time):
            pub_time = api_time

    # 6. 如果API也失败，使用HTML正则兜底提取
    if not pics:
        fallback = fallback_extract_images(html)
        if fallback:
            pics = fallback
            print(f"  [兜底] 从HTML正则提取到 {len(pics)} 张图片")

    if not pics:
        return []

    # 7. 构建文件名前缀和统一时间戳
    group_ts, pub_time, date_num = publication_time(pub_time)
    # 源链接用原始输入URL
    source_url = url
    # 文件名前缀: 作者-源链接-发布日期
    name_parts = [sanitize(author_name, max_len=30), sanitize(source_url, max_len=60)]
    if date_num:
        name_parts.append(date_num)
    prefix = "-".join(name_parts)

    # 创建作者子文件夹（已存在则不创建）
    author_dir = os.path.join(save_dir, sanitize(author_name, max_len=30))
    os.makedirs(author_dir, exist_ok=True)

    # 8. 下载图片（保存到作者子文件夹）
    results = []
    tasks = []
    missing_indices = []
    for i, pic in enumerate(pics):
        img_url = pic.get("url", "")
        live_url = pic.get("live_url", "")

        if img_url:
            ext = ".jpg"
            low = img_url.lower()
            if ".png" in low: ext = ".png"
            elif ".gif" in low: ext = ".gif"
            elif ".webp" in low: ext = ".webp"

            # 图片编号用 a 后缀，保证排在同号动图(l)前面
            filename = f"{prefix}-{i+1:02d}a{ext}"
            filepath = os.path.join(author_dir, filename)
            tasks.append((get_orig_url(img_url), filepath))
            results.append((filename, filepath))
        else:
            missing_indices.append(str(i + 1))

        if live_url:
            filename = f"{prefix}-{i+1:02d}b-live.mp4"
            filepath = os.path.join(author_dir, filename)
            tasks.append((live_url, filepath))
            results.append((filename, filepath))

    download_media_batch(session, tasks, timestamp=group_ts)
    if missing_indices:
        raise RuntimeError('图集未完整下载，以下序号缺少图片地址: ' + '、'.join(missing_indices))
    return results


# ─── 作者投稿批量下载 ────────────────────────────────────
class _LimitedVideos(list):
    """已满足用户上限，未遍历剩余视频。"""
    truncated = True


def fetch_author_videos(session, mid, wbi_keys, *, limit=0):
    """获取作者视频投稿，仅无日期筛选且明确按发布时间排序时允许提前结束。

    改进：使用多种排序方式(pubdate/click/stow)取并集，提高完整性
    每种排序最多覆盖约3000条，三种排序的并集可覆盖更多内容

    按页获取视频，按作品去重。请求受限时退避重试。
    """
    img_key, sub_key = wbi_keys
    all_videos = {}  # bvid -> video dict（去重）
    total = 0
    ordered = limit > 0
    latest_count = 0
    last_stamp = None

    # 多排序方式取并集
    for order_name, order_val in [("最新(pubdate)", "pubdate"), ("最多播放(click)", "click"), ("最多收藏(stow)", "stow")]:
        if order_val != 'pubdate':
            sleep(random.uniform(2.0, 4.0) if LOGIN_COOKIE else random.uniform(10.0, 20.0))
        order_videos = {}
        pn = 1
        ps = 50
        consecutive_dup = 0  # 连续重复页数

        print(f"  视频列表 [{order_name}] 开始获取...")

        while True:
            params = {
                'mid': mid,
                'ps': ps,
                'tid': 0,
                'pn': pn,
                'order': order_val,
                'platform': 'web',
                'order_avoided': 'true',
                'web_location': '1550101',
            }
            signed = _sign_wbi(params, img_key, sub_key)

            dd = None
            for attempt in range(8):
                try:
                    resp = session.get(
                        "https://api.bilibili.com/x/space/wbi/arc/search",
                        params=signed,
                        headers=SPACE_API_HEADERS,
                        timeout=15
                    )
                    dd = resp.json()
                    if dd.get("code") == 0:
                        break
                    elif dd.get("code") == -352:
                        wait = [8, 15, 30, 60, 90][min(attempt, 4)]
                        print(f"  视频列表风控(-352)，等待{wait}s重试...", end="\r")
                        sleep(wait)
                        signed = _sign_wbi(dict(params), img_key, sub_key)
                    elif dd.get("code") == -412:
                        # 风控拦截：退避重试最多2次，仍失败则放弃此排序（由其他排序并集兜底）
                        if attempt >= 2:
                            print(f"  视频列表被拦截(-412)连续{attempt+1}次，放弃此排序")
                            dd = None
                            break
                        wait = [60, 120][attempt]
                        print(f"  视频列表被拦截(-412)，等待{wait}s退避重试({attempt+1}/2)...", end="\r")
                        sleep(wait)
                        signed = _sign_wbi(dict(params), img_key, sub_key)
                    else:
                        print(f"  视频列表API错误: code={dd.get('code')}, msg={dd.get('message')}")
                        break
                except Exception as e:
                    print(f"  视频列表请求异常: {e}")
                    sleep(3)

            if not dd or dd.get("code") != 0:
                LIST_WARNINGS.append(f"视频列表 {order_name} 第 {pn} 页请求失败")
                print(f"  视频列表[{order_name}]放弃: 无法获取第{pn}页")
                break

            page_data = dd["data"]["page"]
            total = max(total, page_data["count"])
            vlist = dd["data"]["list"]["vlist"]

            new_in_page = 0
            for v in vlist:
                bvid = v["bvid"]
                if bvid not in all_videos:
                    if ordered and order_val == 'pubdate':
                        pinned = any(v.get(k) not in (None, False, 0, '', '0') for k in ('is_top', 'is_pinned', 'top'))
                        stamp = publication_timestamp(v.get('created'))
                        if not stamp or not re.fullmatch(r'BV[a-zA-Z0-9]+', bvid or ''):
                            ordered = False
                        elif not pinned:
                            if last_stamp is not None and stamp > last_stamp:
                                ordered = False
                            last_stamp = stamp
                            latest_count += 1
                    video_item = {
                        "type": "video",
                        "bvid": bvid,
                        "url": f"https://www.bilibili.com/video/{bvid}",
                        "title": v.get("title", ""),
                        "pub_ts": v.get("created", 0),
                    }
                    all_videos[bvid] = video_item
                    order_videos[bvid] = video_item
                    new_in_page += 1
                elif bvid not in order_videos:
                    order_videos[bvid] = all_videos[bvid]

            print(f"  视频列表[{order_name}]第{pn}页: {len(vlist)}条(新增{new_in_page})，本排序累计{len(order_videos)}/{total}")

            # 停止条件：已获取总数 >= total，或空列表
            if len(all_videos) >= total or not vlist:
                break
            if ordered and order_val == 'pubdate' and latest_count >= limit:
                print(f"  已取得 {latest_count} 条按发布时间排列的非置顶投稿，停止继续翻页")
                return _LimitedVideos(all_videos.values()), total
            # 连续2页无新内容（已全部覆盖此排序的范围）
            if new_in_page == 0:
                consecutive_dup += 1
                if consecutive_dup >= 2:
                    print(f"  视频列表[{order_name}]连续{consecutive_dup}页无新内容，停止此排序")
                    break
            else:
                consecutive_dup = 0

            pn += 1
            # 访客请求使用更长的翻页间隔。
            if LOGIN_COOKIE:
                sleep(random.uniform(3.0, 6.0))
            else:
                sleep(random.uniform(30.0, 45.0))

        print(f"  视频列表[{order_name}]完成: {len(order_videos)}条")
        if total > 0 and len(all_videos) >= total:
            break

    videos = list(all_videos.values())
    print(f"  视频列表汇总(去重): {len(videos)}/{total}")
    return videos, total


def fetch_author_opus(session, mid, wbi_keys):
    """获取作者所有图文投稿（opus feed API - 专用接口）
    比动态feed更可靠地获取图文内容，不受动态feed的翻页深度限制
    返回 [{type, url, title, pub_ts}, ...]
    """
    img_key, sub_key = wbi_keys
    submissions = []
    offset = ""
    page = 0
    seen_offsets = set()
    seen_ids = set()

    while True:
        params = {
            'host_mid': mid,
            'offset': offset,
            'type': 'all',
        }
        signed = _sign_wbi(params, img_key, sub_key)

        dd = None
        for attempt in range(5):
            try:
                resp = session.get(
                    "https://api.bilibili.com/x/polymer/web-dynamic/v1/opus/feed/space",
                    params=signed,
                    headers=SPACE_API_HEADERS,
                    timeout=15
                )
                dd = resp.json()
                if dd.get("code") == 0:
                    break
                elif dd.get("code") == -352:
                    wait = [5, 10, 15, 25, 40][min(attempt, 4)]
                    print(f"  图文风控(-352)，等待{wait}s重试...", end="\r")
                    sleep(wait)
                    signed = _sign_wbi(dict(params), img_key, sub_key)
                elif dd.get("code") == -412:
                    if attempt >= 2:
                        print(f"  图文被拦截(-412)连续{attempt+1}次，放弃")
                        dd = None
                        break
                    wait = [60, 120][attempt]
                    print(f"  图文被拦截(-412)，等待{wait}s退避重试({attempt+1}/2)...", end="\r")
                    sleep(wait)
                    signed = _sign_wbi(dict(params), img_key, sub_key)
                else:
                    print(f"  图文API错误: code={dd.get('code')}, msg={dd.get('message')}")
                    break
            except Exception as e:
                print(f"  图文请求异常: {e}")
                sleep(3)

        if not dd or dd.get("code") != 0:
            LIST_WARNINGS.append(f"图文列表第 {page + 1} 页请求失败")
            break

        items = dd["data"].get("items", [])
        has_more = dd["data"].get("has_more", 0)
        new_offset = dd["data"].get("offset", "")
        page += 1

        if not items:
            if has_more:
                LIST_WARNINGS.append("图文列表返回空页但标记仍有更多内容")
            print(f"  图文第{page}页: 空，停止")
            break

        for item in items:
            opus_id = item.get("opus_id", "")
            if opus_id and opus_id not in seen_ids:
                seen_ids.add(opus_id)
                submissions.append({
                    "type": "draw",
                    "id": opus_id,
                    "url": f"https://www.bilibili.com/opus/{opus_id}",
                    "title": "",
                    "pub_ts": item.get("pub_ts") or item.get("publish_time") or 0,
                })

        print(f"  图文第{page}页: 获取{len(items)}条，累计{len(submissions)}条")

        if not has_more:
            break
        if not new_offset or new_offset == offset or new_offset in seen_offsets:
            LIST_WARNINGS.append("图文列表分页未前进，历史内容可能不完整")
            break
        seen_offsets.add(offset)
        offset = new_offset
        sleep(random.uniform(3.0, 5.0))

    return submissions


def fetch_author_feed(session, mid, wbi_keys):
    """获取作者所有投稿（动态feed API + WBI签名 + 反风控参数）
    
    改进检测机制：用内容去重替代has_more判断
    - 跟踪所有已见item ID
    - 连续3页无新内容时停止（即使has_more=1）
    - 非空重复页仍按新游标翻页，游标停滞或循环时告警
    - has_more=0 时处理完当前页即停止
    
    返回 submissions=[{type, url, title, pub_ts}, ...]"""
    img_key, sub_key = wbi_keys
    submissions = []
    seen_ids = set()        # 已见item的id_str集合（内容去重核心）
    offset = ""
    page = 0
    no_new_pages = 0        # 连续无新内容的页数
    max_no_new = 3          # 连续3页无新内容则停止
    seen_offsets = set()

    while True:
        params = {
            'host_mid': mid,
            'offset': offset,
            'timezone_offset': -480,
            'web_location': '333.1387',
        }
        signed = _sign_wbi(params, img_key, sub_key)

        dd = None
        for attempt in range(8):
            try:
                resp = session.get(
                    "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space",
                    params=signed,
                    headers=SPACE_API_HEADERS,
                    timeout=15
                )
                dd = resp.json()
                if dd.get("code") == 0:
                    items_check = dd.get("data", {}).get("items", [])
                    if not items_check and dd['data'].get('has_more') and page == 0 and attempt < 4:
                        print(f"  动态首页返回空，重试({attempt+1}/4)...", end="\r")
                        sleep(8)
                        signed = _sign_wbi(dict(params), img_key, sub_key)
                        continue
                    break
                elif dd.get("code") == -352:
                    wait = [5, 10, 15, 25, 40, 60, 80, 120][min(attempt, 7)]
                    print(f"  动态风控(-352)，等待{wait}s重试...", end="\r")
                    sleep(wait)
                    signed = _sign_wbi(dict(params), img_key, sub_key)
                elif dd.get("code") == -412:
                    if attempt >= 2:
                        print(f"  动态被拦截(-412)连续{attempt+1}次，放弃")
                        dd = None
                        break
                    wait = [60, 120][attempt]
                    print(f"  动态被拦截(-412)，等待{wait}s退避重试({attempt+1}/2)...", end="\r")
                    sleep(wait)
                    signed = _sign_wbi(dict(params), img_key, sub_key)
                else:
                    print(f"  动态API错误: code={dd.get('code')}, msg={dd.get('message')}")
                    break
            except Exception as e:
                print(f"  动态请求异常: {e}")
                sleep(3)

        if not dd or dd.get("code") != 0:
            LIST_WARNINGS.append(f"动态列表第 {page + 1} 页请求失败")
            break

        items = dd["data"]["items"]
        has_more = dd["data"]["has_more"]
        new_offset = dd["data"].get("offset")
        page += 1

        # ── 空页处理 ──
        if not items:
            if not has_more:
                print(f"  动态第{page}页: 空且has_more=0，确认无更多内容")
                break
            # has_more=1但空页：等待后重试本页
            no_new_pages += 1
            if no_new_pages >= max_no_new:
                LIST_WARNINGS.append("动态列表连续空页但仍标记有更多内容")
                print(f"  动态第{page}页: 空，连续{no_new_pages}页无新内容，停止")
                break
            wait_time = 15 + no_new_pages * 10
            print(f"  动态第{page}页: 空(has_more=1)，等待{wait_time}s重试...", end="\r")
            sleep(wait_time)
            page -= 1  # 不推进页码，重试
            continue

        # ── 内容去重核心：统计新内容 ──
        new_count = 0
        for item in items:
            itype = item.get("type", "")
            modules = item.get("modules", {})
            major = modules.get("module_dynamic", {}).get("major", {})
            author_mod = modules.get("module_author", {})
            pub_ts = author_mod.get("pub_ts", 0)
            try:
                pub_ts = int(pub_ts) if pub_ts else 0
            except (ValueError, TypeError):
                pub_ts = 0

            # 用id_str作为唯一标识去重
            id_str = item.get("id_str", "")
            if not id_str:
                continue
            if id_str in seen_ids:
                continue
            seen_ids.add(id_str)
            new_count += 1

            if itype == "DYNAMIC_TYPE_AV":
                archive = major.get("archive", {})
                bvid = archive.get("bvid", "")
                if bvid:
                    submissions.append({
                        "type": "video",
                        "bvid": bvid,
                        "url": f"https://www.bilibili.com/video/{bvid}",
                        "title": archive.get("title", ""),
                        "pub_ts": pub_ts,
                    })
            elif itype == "DYNAMIC_TYPE_DRAW":
                submissions.append({
                    "type": "draw",
                    "id": id_str,
                    "url": f"https://www.bilibili.com/opus/{id_str}",
                    "title": "",
                    "pub_ts": pub_ts,
                })
            elif itype == "DYNAMIC_TYPE_WORD":
                submissions.append({
                    "type": "text",
                    "id": id_str,
                    "url": f"https://www.bilibili.com/opus/{id_str}",
                    "title": "",
                    "pub_ts": pub_ts,
                })
            elif itype == "DYNAMIC_TYPE_FORWARD":
                submissions.append({
                    "type": "forward",
                    "id": id_str,
                    "url": f"https://www.bilibili.com/opus/{id_str}",
                    "title": "",
                    "pub_ts": pub_ts,
                })
            else:
                submissions.append({
                    "type": "other",
                    "id": id_str,
                    "url": f"https://www.bilibili.com/opus/{id_str}",
                    "title": f"[{itype}]",
                    "pub_ts": pub_ts,
                })

        # 按类型统计
        type_counts = {}
        for s in submissions:
            t = s["type"]
            type_counts[t] = type_counts.get(t, 0) + 1
        type_str = ", ".join(f"{k}{v}" for k, v in sorted(type_counts.items()))
        print(f"  动态第{page}页: 新增{new_count}条，累计{len(submissions)}条 ({type_str})")

        if not has_more:
            break
        seen_offsets.add(str(offset))
        if not new_offset or str(new_offset) in seen_offsets:
            LIST_WARNINGS.append("动态分页游标未前进或循环，历史内容可能不完整")
            break
        no_new_pages = no_new_pages + 1 if new_count == 0 else 0
        if no_new_pages >= max_no_new:
            LIST_WARNINGS.append("动态列表连续重复，无法确认历史完整性")
            break
        offset = new_offset
        sleep(random.uniform(4.0, 7.0))

    return submissions


