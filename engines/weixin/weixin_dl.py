"""微信公众号文章媒体解析。"""
import hashlib
import html as html_lib
import json
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse, parse_qs
import requests
from bs4 import BeautifulSoup
from common import (BASE, check_cancel, sleep, safe_name, publication_timestamp,
                    publication_time, download_media_batch, find_ffmpeg, publish_media)

WX_FMT_RE = re.compile(r"[?&]wx_fmt=([a-zA-Z0-9]+)")
GIF_MARK_RE = re.compile(r"\.gif($|[?&])", re.I)
WECHAT_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 MicroMessenger/8.0.40(0x1800282b) NetType/WIFI Language/zh_CN"
HEADERS = {'User-Agent': WECHAT_UA, 'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8', 'Accept-Language': 'zh-CN,zh;q=0.9'}


def js_object(text, start):
    """Read the complete live_photo object without crossing into the next image."""
    depth, quote, escaped = 0, '', False
    for index in range(start, len(text)):
        char = text[index]
        if quote:
            if escaped: escaped = False
            elif char == '\\': escaped = True
            elif char == quote: quote = ''
        elif char in ('"', "'"): quote = char
        elif char == '{': depth += 1
        elif char == '}':
            depth -= 1
            if depth == 0: return text[start:index + 1]
    return ''


def guess_ext_from_url(url: str) -> str:
    """根据 URL 推断文件扩展名。"""
    # 微信图片 URL 形如 .../0?wx_fmt=jpeg
    m = WX_FMT_RE.search(url)
    if m:
        fmt = m.group(1).lower()
        return "." + fmt

    path = urlparse(url).path
    # 去掉最后的 .f0 / .f10002 之类的微信分片标记
    base = re.sub(r"\.f\d+$", "", path)
    ext = os.path.splitext(base)[1].lower()
    if ext and ext in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp",
                       ".mp4", ".mov", ".webm", ".m4v", ".mkv"):
        return ext

    if ".mp4" in url or "bcvideo" in url:
        return ".mp4"
    return ".bin"


def is_gif(url: str) -> bool:
    """判断 URL 是否为 gif 动图。"""
    return bool(GIF_MARK_RE.search(url) or "wx_fmt=gif" in url)


def is_image_url(url: str) -> bool:
    """判断 URL 是否为可接受的微信图片链接。"""
    host = (urlparse(url).hostname or "").lower()
    if host in ("mmbiz.qpic.cn", "mmbiz.qlogo.cn"):
        return True
    # 排除音频/视频等多媒体链接
    if "wxapp.tc.qq.com" in host or "bcvideo" in host:
        return False
    return False


def to_original_image_url(url: str) -> str:
    """把微信图片 URL 转为原图(去掉缩放参数)。

    微信图片 URL 形如:
      https://mmbiz.qpic.cn/xxx/0?wx_fmt=jpeg     <- /0 为原图
      https://mmbiz.qpic.cn/xxx/640?wx_fmt=jpeg   <- /640 为宽度缩放
    将路径末端的数字(640/300/132 等)替换为 0 以获取原图。
    """
    # 只处理 mmbiz 图片域名
    if not is_image_url(url):
        return url
    # 匹配路径末尾的数字 + ? 参数(wx_fmt 等)
    m = re.search(r"/(\d{1,4})(\?|$)", url)
    if m and m.group(1) != "0":
        url = url[:m.start(1)] + "0" + url[m.end(1):]
    return url


def decode_js_str(s: str) -> str:
    """解码 JS 字符串字面量中的转义(\\x3c 等)以及 HTML 实体。"""
    # 处理 \xNN 转义
    s = re.sub(r"\\x([0-9a-fA-F]{2})",
               lambda m: chr(int(m.group(1), 16)), s)
    # 处理 \uXXXX 转义
    s = re.sub(r"\\u([0-9a-fA-F]{4})",
               lambda m: chr(int(m.group(1), 16)), s)
    # 反转义 HTML 实体
    s = html_lib.unescape(s)
    return s


def parse_publish_ts(create_time, ori_create_time=None):
    if ori_create_time and str(ori_create_time).isdigit():
        value = int(ori_create_time)
        return publication_timestamp(value // 1000 if value > 10**12 else value)
    return publication_timestamp(create_time)


def parse_page_html(html_text: str) -> dict:
    """
    从微信文章页面 HTML 中解析:
      - author        作者名
      - publish_time  发布时间字符串
      - publish_ts    发布时间时间戳
      - title         文章标题
      - link_id       文章链接 ID(URL 中 /s/ 后面的部分)
      - content_html  正文 HTML
      - videos        [{url, ext, size, ...}]
      - pictures      [{url, ext, is_gif, order}]
    """
    result = {
        "author": "",
        "publish_time": "",
        "publish_ts": None,
        "title": "",
        "link_id": "",
        "content_html": "",
        "videos": [],
        "pictures": [],
    }

    # --- 1. 尝试从 cgiDataNew(新版页面,JS 数据)提取 ---
    nick, ct, ori_ct, title, content_html = "", "", None, "", ""

    # nick_name
    m = re.search(r"nick_name\s*:\s*['\"]([^'\"]*)['\"]", html_text)
    if m:
        nick = m.group(1)
    # create_time
    m = re.search(r"create_time\s*:\s*['\"]([^'\"]*)['\"]", html_text)
    if m:
        ct = m.group(1)
    # ori_create_time
    m = re.search(r"ori_create_time\s*:\s*['\"](\d+)['\"]", html_text)
    if m:
        ori_ct = m.group(1)
    if not ori_ct:
        m = re.search(r"\b(?:ori_create_time|ct)\s*[:=]\s*['\"]?(\d{10,13})\b", html_text)
        if m:
            ori_ct = m.group(1)
    if not ct:
        m = re.search(r"\b(?:create_time|publish_time)\s*[:=]\s*['\"]([^'\"]+)['\"]", html_text)
        if m:
            ct = m.group(1)
    # title
    m = re.search(r"msg_title\s*=\s*(?:window\.title\s*=\s*)?['\"]([^'\"]*)['\"]", html_text)
    if m:
        title = m.group(1)
    if not title:
        m = re.search(r"<meta property=\"og:title\" content=\"([^\"]*)\"", html_text)
        if m:
            title = html_lib.unescape(m.group(1))

    # content_noencode 或 content 字段(正文 HTML)
    for key in ("content_noencode", "content"):
        m = re.search(key + r"\s*:\s*['\"](.*?)['\"]\s*,\s*create_time",
                      html_text, re.S)
        if m:
            content_html = decode_js_str(m.group(1))
            if content_html.strip():
                break

    # --- 2. 兜底:直接从页面 HTML 中找 js_content 正文 ---
    if not content_html.strip():
        content = BeautifulSoup(html_text, 'html.parser').find(id='js_content')
        if content:
            content_html = content.decode_contents()

    # --- 3. 作者兜底 ---
    if not nick:
        m = re.search(r'<a[^>]*id="js_name"[^>]*>([^<]*)</a>', html_text)
        if m:
            nick = m.group(1).strip()
    if not nick:
        m = re.search(r'var nickname\s*=\s*["\']([^"\']*)["\']', html_text)
        if m:
            nick = m.group(1)
    if not nick:
        m = re.search(r'"nickname"\s*:\s*"([^"]*)"', html_text)
        if m:
            nick = m.group(1)

    result["author"] = decode_js_str(nick).strip()
    result["publish_time"] = ct
    result["publish_ts"] = parse_publish_ts(ct, ori_ct)
    result["title"] = title
    result["content_html"] = content_html

    # --- 4. 提取图片(正文中) ---
    pictures = []
    seen = set()
    soup = BeautifulSoup(content_html, "html.parser")
    for img in soup.find_all("img"):
        url = (img.get("data-src") or img.get("data-original")
               or img.get("src") or "")
        if not url or url.startswith("data:"):
            continue
        url = url.strip()
        # 清理可能的 \x26amp; 残留
        url = url.replace("\\x26amp;", "&").replace("&amp;", "&")
        if not url.startswith("http"):
            continue
        if not is_image_url(url):
            continue
        # 转为原图(去掉缩放参数)
        url = to_original_image_url(url)
        # 去重(同一个 URL 只保留第一次)
        key = url.split("?")[0]
        if key in seen:
            continue
        seen.add(key)
        ext = guess_ext_from_url(url)
        pictures.append({
            "url": url,
            "ext": ext,
            "is_gif": is_gif(url) or ext == ".gif",
            "live_url": "",
            "order": len(pictures),
            "pos": 0,  # 正文图片优先
        })

    # --- 5. 提取 picture_page_info_list(新版"图片/实况"页面) ---
    #    只匹配"cdn_url 后紧跟 width"的图片项,排除 watermark_info 水印图等
    #    并提取同项的 live_photo 实况视频(配对)
    image_matches = list(re.finditer(
            r"cdn_url\s*:\s*['\"]([^'\"]+)['\"]\s*,\s*\n?\s*width\s*:",
            html_text))
    for image_index, m in enumerate(image_matches):
        url = m.group(1).replace("\\x26amp;", "&").replace("&amp;", "&")
        if not url.startswith("http"):
            continue
        if not is_image_url(url):
            continue
        url = to_original_image_url(url)
        key = url.split("?")[0]
        existing = next((p for p in pictures if p["url"].split("?")[0] == key), None)
        seen.add(key)
        ext = guess_ext_from_url(url)
        # 每张图只查找自己的完整 live_photo 块，避免配到下一张图。
        live_url = ""
        end = image_matches[image_index + 1].start() if image_index + 1 < len(image_matches) else len(html_text)
        seg_after = html_text[m.end():end]
        lm = re.search(
            r"live_photo\s*:\s*\{[^}]*?vid\s*:\s*['\"]([^'\"]+)['\"]",
            seg_after, re.S)
        if lm:
            # 在 live_photo 块内找 format_info 中文件最大的 url
            lseg = js_object(seg_after, seg_after.index("{", lm.start()))
            best_live = None
            for fm in re.finditer(
                    r"url\s*:\s*['\"]([^'\"]+\.mp4[^'\"]*)['\"]\s*,\s*"
                    r"file_size\s*:\s*'(\d+)'", lseg):
                u2 = fm.group(1).replace("\\x26amp;", "&").replace("&amp;", "&")
                try:
                    fs = int(fm.group(2))
                except ValueError:
                    fs = 0
                if best_live is None or fs > best_live[1]:
                    best_live = (u2, fs)
            if best_live:
                live_url = best_live[0]
        if existing:
            existing["live_url"] = live_url or existing["live_url"]
            continue
        pictures.append({
            "url": url,
            "ext": ext,
            "is_gif": is_gif(url) or ext == ".gif",
            "live_url": live_url,
            "order": len(pictures),
            "pos": m.start(),
        })

    # 统一按页面出现位置排序(正文在前,图片列表按位置)
    pictures.sort(key=lambda p: p["pos"])

    # --- 6. 提取视频(format_info 中 url,选每个 vid 文件最大的清晰度) ---
    videos = []
    # 按 format 块匹配: { url: '...mp4...', file_size: '...', ... }
    # 从每个视频块中提取 url 和 file_size,同一 vid 取文件最大的
    best_by_vid = {}

    # 匹配一个 format 对象块(可能有多行,包含 url 和 file_size)
    # 兼容 format_id: '0' * 1 的写法
    fmt_block_re = re.compile(
        r"\{\s*format_id\s*:\s*'(\d+)'\s*(?:\*\s*\d+\s*)?,\s*"
        r"url\s*:\s*['\"]([^'\"]+\.mp4[^'\"]*)['\"]\s*,\s*"
        r"file_size\s*:\s*'(\d+)'", re.S)

    for m in fmt_block_re.finditer(html_text):
        url = m.group(2).replace("\\x26amp;", "&").replace("&amp;", "&")
        try:
            fsize = int(m.group(3))
        except ValueError:
            fsize = 0
        mm = re.search(r"/([^/]+?)(?:\.f\d+)?\.mp4", url)
        vid_key = mm.group(1) if mm else url.split("?")[0]
        cur = best_by_vid.get(vid_key)
        if cur is None or fsize > cur["file_size"]:
            best_by_vid[vid_key] = {
                "url": url, "file_size": fsize, "ext": ".mp4"}

    # 补充:通用 mp4 字段(非 format_info 结构,如 mmbiz 视频)
    for m in re.finditer(r"url\s*:\s*['\"](https://[^'\"]*?\.mp4[^'\"]*)['\"]",
                         html_text):
        url = m.group(1).replace("\\x26amp;", "&").replace("&amp;", "&")
        if any(v["url"] == url for v in best_by_vid.values()):
            continue
        mm = re.search(r"/([^/]+?)(?:\.f\d+)?\.mp4", url)
        vid_key = mm.group(1) if mm else url.split("?")[0]
        if vid_key not in best_by_vid:
            best_by_vid[vid_key] = {
                "url": url, "file_size": 0, "ext": ".mp4"}

    videos = list(best_by_vid.values())

    # --- 7. 补充: 正文中的 <video> 标签 / mpvideo 视频 ---
    if content_html:
        for tag in soup.find_all(["video", "mpvideo"]):
            url = (tag.get("data-src") or tag.get("src")
                   or tag.get("data-url") or tag.get("url") or "")
            if not url:
                continue
            url = url.strip().replace("\\x26amp;", "&").replace("&amp;", "&")
            if not url.startswith("http"):
                continue
            if any(v["url"] == url for v in videos):
                continue
            mm = re.search(r"/([^/]+?)(?:\.f\d+)?\.mp4", url)
            vid_key = mm.group(1) if mm else url.split("?")[0]
            if vid_key not in best_by_vid:
                best_by_vid[vid_key] = {
                    "url": url, "file_size": 0, "ext": ".mp4"}
        videos = list(best_by_vid.values())

    result["videos"] = videos
    result["pictures"] = pictures
    return result


def needs_verification(page):
    return bool(re.search(r'secitptpage/verify\.html|captcha\.gtimg\.com/TCaptcha|环境异常.*验证', page, re.S))


def probe_video(path):
    executable = Path(find_ffmpeg()).with_name('ffprobe.exe' if os.name == 'nt' else 'ffprobe')
    if not executable.is_file():
        raise RuntimeError('缺少 ffprobe，无法检查微信视频，请检查 ffmpeg 文件夹')
    result = subprocess.run([str(executable), '-v', 'error', '-show_streams', '-of', 'json', str(path)],
        capture_output=True, encoding='utf-8', errors='replace', timeout=60,
        creationflags=0x08000000 if os.name == 'nt' else 0)
    if result.returncode:
        raise RuntimeError('微信视频检查失败: ' + result.stderr.strip()[:300])
    streams = json.loads(result.stdout).get('streams', [])
    if not any(s.get('codec_type') == 'video' for s in streams):
        raise RuntimeError('微信媒体没有可播放的视频流')
    return streams


def finish_media(path):
    """Use actual image extensions; retain video quality while fixing PCM audio."""
    if path.suffix == '.mp4':
        streams = probe_video(path)
        audio = [s for s in streams if s.get('codec_type') == 'audio']
        if audio and any(s.get('codec_name') != 'aac' for s in audio):
            print('[兼容处理] 保留视频画质，将音轨转换为 AAC: ' + path.name, flush=True)
            temp = path.with_name(path.stem + '.compat.mp4')
            command = [find_ffmpeg(), '-nostdin', '-y', '-v', 'error', '-i', str(path),
                       '-map', '0:v:0', '-map', '0:a:0?', '-c:v', 'copy', '-c:a', 'aac',
                       '-b:a', '192k', '-movflags', '+faststart', str(temp)]
            process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                creationflags=0x08000000 if os.name == 'nt' else 0)
            try:
                while True:
                    check_cancel()
                    try:
                        _, error = process.communicate(timeout=0.2)
                        break
                    except subprocess.TimeoutExpired:
                        pass
                if process.returncode:
                    raise RuntimeError('微信视频兼容处理失败: ' + error.decode('utf-8', 'replace')[-400:])
                fixed = probe_video(temp)
                if any(s.get('codec_type') == 'audio' and s.get('codec_name') != 'aac' for s in fixed):
                    raise RuntimeError('微信视频音轨未转换成功')
                os.replace(temp, path)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()
                temp.unlink(missing_ok=True)
        return path
    with path.open('rb') as file:
        head = file.read(16)
    if head.startswith(b'\xff\xd8\xff'): ext = '.jpg'
    elif head.startswith(b'\x89PNG\r\n\x1a\n'): ext = '.png'
    elif head[:6] in (b'GIF87a', b'GIF89a'): ext = '.gif'
    elif head[:4] == b'RIFF' and head[8:12] == b'WEBP': ext = '.webp'
    elif head[:2] == b'BM': ext = '.bmp'
    else:
        raise RuntimeError('微信图片格式无法识别，未标记完成: ' + path.name)
    actual = path.with_suffix(ext)
    if actual != path:
        publish_media(path, actual)
    return actual


class WechatDownloader:
    def __init__(self, output_dir, browser=True):
        self.output = Path(output_dir)
        self.browser = browser
        self.driver = None
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update(HEADERS)

    def close(self):
        try:
            if self.driver:
                self.driver.quit()
        finally:
            self.driver = None
            self.session.close()

    def browser_page(self, url):
        if not self.browser:
            raise RuntimeError('微信要求手动完成官方验证码；请在页面中重试此链接并完成浏览器验证')
        from selenium import webdriver
        from engines.douyin.douyin_browser import find_browser, ensure_localhost_no_proxy
        executable, kind = find_browser()
        if not executable:
            raise RuntimeError('微信要求验证码，但未找到 Chrome 或 Edge；请安装浏览器后重试')
        if self.driver is None:
            ensure_localhost_no_proxy()
            options = webdriver.ChromeOptions() if kind == 'chrome' else webdriver.EdgeOptions()
            options.binary_location = executable
            options.add_argument('--user-data-dir=' + str(Path(__file__).parent / '.chrome_profile'))
            options.add_argument('--no-first-run')
            options.add_argument('--no-default-browser-check')
            self.driver = webdriver.Chrome(options=options) if kind == 'chrome' else webdriver.Edge(options=options)
            self.driver.set_page_load_timeout(45)
        print('[微信验证] 请在已打开的官方页面手动完成验证码，完成后会继续下载。', flush=True)
        self.driver.get(url)
        until = time.monotonic() + 300
        while time.monotonic() < until:
            check_cancel()
            page = self.driver.page_source
            if not needs_verification(page):
                parsed = parse_page_html(page)
                if parsed['publish_ts'] and parsed['author']:
                    for cookie in self.driver.get_cookies():
                        self.session.cookies.set(cookie['name'], cookie['value'],
                            domain=cookie.get('domain', 'mp.weixin.qq.com'), path=cookie.get('path', '/'))
                    return page
                if re.search(r'该内容已被发布者删除|此内容因违规无法查看|该内容无法查看', page):
                    raise RuntimeError('微信文章已删除或不可用')
            sleep(2)
        raise RuntimeError('微信验证码未完成，请手动验证后重试此链接')

    def fetch_page(self, url):
        parts = urlparse(url)
        if parts.hostname != 'mp.weixin.qq.com' or not (
                re.fullmatch(r'/s/[A-Za-z0-9_-]+/?', parts.path)
                or parts.path == '/s' and {'__biz', 'mid', 'idx', 'sn'} <= parse_qs(parts.query).keys()):
            raise ValueError('微信公众号目前支持文章链接，请粘贴 mp.weixin.qq.com/s/…')
        for attempt in range(3):
            check_cancel()
            try:
                with self.session.get(url, timeout=30) as response:
                    response.raise_for_status()
                    response.encoding = 'utf-8'
                    page = response.text
                break
            except requests.RequestException as exc:
                status = exc.response.status_code if exc.response is not None else None
                if status in (400, 401, 403, 404, 410) or attempt == 2:
                    raise
                sleep(2 ** attempt)
        if needs_verification(page):
            return self.browser_page(url)
        return page

    def download_post(self, url):
        info = parse_page_html(self.fetch_page(url))
        if not info['author']:
            raise RuntimeError('未取得微信文章信息，文章可能已删除、受限或需要官方验证')
        stamp, published, date = publication_time(info['publish_ts'])
        print(f"[微信公众号] {info['author']} · {published} · {info['title']}", flush=True)
        folder = self.output / safe_name(info['author'], 40)
        source = safe_name(url, 60)
        if len(url) > 60:
            source = safe_name(url, 47) + '_' + hashlib.sha256(url.encode()).hexdigest()[:12]
        prefix = folder / (safe_name(info['author'], 40) + '-' + source + '-' + date)
        tasks = []
        live_urls = {p['live_url'] for p in info['pictures'] if p.get('live_url')}
        for index, picture in enumerate(info['pictures'], 1):
            ext = picture['ext'] if picture['ext'] in ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp') else '.bin'
            path = Path(f'{prefix}-{index:02d}a{ext}')
            # A previous attempt may already have corrected the extension.
            if not path.exists():
                candidates = [path.with_suffix(x) for x in ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp')]
                path = next((p for p in candidates if p.is_file() and p.stat().st_size > 0), path)
            tasks.append((picture['url'], path))
            if picture.get('live_url'):
                tasks.append((picture['live_url'], Path(f'{prefix}-{index:02d}b-live.mp4')))
        videos = [v for v in info['videos'] if v['url'] not in live_urls]
        for index, video in enumerate(videos, len(info['pictures']) + 1):
            suffix = '.mp4' if len(videos) == 1 and not info['pictures'] else f'-{index:02d}b.mp4'
            tasks.append((video['url'], Path(str(prefix) + suffix)))
        if not tasks:
            raise RuntimeError('微信文章未取得可下载媒体；纯文字文章不会标记为媒体下载成功')
        print(f'[文章媒体] 图片 {len(info["pictures"])} · 实况 {len(live_urls)} · 视频 {len(videos)}', flush=True)
        self.session.headers['Referer'] = url
        paths = download_media_batch(self.session, tasks, stamp, finish_media)
        return [(media_url, str(path)) for (media_url, _), path in zip(tasks, paths)]


