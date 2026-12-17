"""Shared input parsing, cancellation and atomic media writes."""
import os
import re
import time
import json
import hashlib
import errno
import random
import threading
from contextlib import suppress, contextmanager
from contextvars import ContextVar, copy_context
from itertools import chain
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

BASE = Path(__file__).resolve().parent
# Keep browser driver downloads together instead of scattering them in the app root.
os.environ['SE_CACHE_PATH'] = str(BASE / 'runtime' / 'selenium')
PLATFORMS = {'bilibili': '哔哩哔哩', 'douyin': '抖音', 'weixin': '微信公众号'}
LOGIN_PLATFORMS = ('bilibili', 'douyin')
BILI_SHORT_HOSTS = ('b23.tv', 'www.b23.tv', 'bili2233.cn', 'www.bili2233.cn')
BEIJING = timezone(timedelta(hours=8))
QUALITIES = {'best': '最高可用', 'compatible': '兼容优先', '2160': '最高 2160P',
             '1080': '最高 1080P', '720': '最高 720P', '480': '最高 480P'}


def video_quality():
    key = os.environ.get('DOWNLOADER_QUALITY')
    return key if key in QUALITIES else 'best'


def publication_timestamp(value):
    try:
        stamp = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        try:
            text = str(value).replace('年', '-').replace('月', '-').replace('日', '').strip()
            if text.endswith('Z'):
                text = text[:-1] + '+00:00'
            try:
                parsed = datetime.fromisoformat(text)
            except ValueError:
                try:
                    parsed = datetime.strptime(text, '%Y-%m-%d %H:%M:%S')
                except ValueError:
                    parsed = datetime.strptime(text, '%Y-%m-%d %H:%M')
            stamp = int(parsed.replace(tzinfo=BEIJING).timestamp() if parsed.tzinfo is None else parsed.timestamp())
        except (ValueError, OverflowError, OSError):
            return 0
    try:
        datetime.fromtimestamp(stamp, BEIJING)
        return stamp if stamp > 0 else 0
    except (ValueError, OverflowError, OSError):
        return 0


def publication_time(value):
    stamp = publication_timestamp(value)
    if not stamp:
        raise RuntimeError('未取得真实发布时间，请稍后重试；不会用下载时间代替')
    published = datetime.fromtimestamp(stamp, BEIJING)
    return stamp, published.strftime('%Y-%m-%d %H:%M:%S'), published.strftime('%Y%m%d%H%M%S')


def numbering_issues(paths):
    """A standalone WeChat video may use NN b, only a live video requires NN a."""
    slots = {}
    for path in paths:
        match = re.search(r'-(\d{2,})([ab])(-live)?$', Path(path).stem)
        if match:
            slots.setdefault(int(match[1]), set()).add(match[2] + (match[3] or ''))
    previous = 0
    for number, kinds in sorted(slots.items()):
        if number > previous + 1:
            missing = str(previous + 1) if number == previous + 2 else f'{previous + 1}–{number - 1}'
            yield f'回执编号缺口 {missing}，需重新核对作品'
        if 'b-live' in kinds and 'a' not in kinds:
            yield f'第 {number} 项缺少实况静图记录'
        previous = number


def media_publication_timestamp(path):
    match = re.search(r'-(\d{14})(?:-(?:\d{2,}[ab](?:-live)?|cover))?\.[^.]+$', Path(path).name)
    if not match:
        return 0
    try:
        return int(datetime.strptime(match[1], '%Y%m%d%H%M%S').replace(tzinfo=BEIJING).timestamp())
    except (ValueError, OverflowError, OSError):
        return 0


def media_modification_time_ns(filepath, timestamp):
    """发布同一秒内按原始编号降序排列：01a、01b、02a、02b。"""
    path = Path(filepath)
    match = re.search(r'-(\d{2,})([ab])(?:-live)?\.[^.]+$', path.name)
    if match and int(match[1]) > 0:
        rank = (int(match[1]) - 1) * 2 + (match[2] == 'b')
    else:
        rank = 0 if path.stem.endswith('-cover') else 1
    # 不依赖图集是否取全，重试和新增文件不会改变已经排好的顺序。
    offset = (1_000_000_000 // (rank + 2)) // 100 * 100
    return int(timestamp) * 1_000_000_000 + offset


def set_file_time(filepath, timestamp):
    """修改日期写入失败必须可重试，保留原访问时间。"""
    stat = Path(filepath).stat()
    desired = media_modification_time_ns(filepath, timestamp)
    os.utime(filepath, ns=(stat.st_atime_ns, desired))
    if abs(Path(filepath).stat().st_mtime_ns - desired) >= 100:
        raise OSError('保存目录未保留排序需要的修改日期精度: ' + str(filepath))


class Cancelled(BaseException):
    pass


class LoginCheckError(RuntimeError):
    """服务端登录状态暂时无法确认，不能据此要求重新登录。"""


def check_cancel():
    marker = os.environ.get('DOWNLOADER_STOP_FILE')
    if marker:
        stop = Path(marker)
        while True:
            if stop.exists():
                raise Cancelled('已停止下载')
            if not stop.with_name('pause').exists():
                return
            time.sleep(0.2)


def sleep(seconds):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        check_cancel()
        time.sleep(min(0.2, max(0, until - time.monotonic())))


def _host_platform(host):
    if host in BILI_SHORT_HOSTS:
        return 'bilibili'
    for platform, domains in [('bilibili', ('bilibili.com', 'b23.tv')),
                              ('douyin', ('douyin.com', 'iesdouyin.com'))]:
        if any(host == d or host.endswith('.' + d) for d in domains):
            return platform
    if host == 'mp.weixin.qq.com':
        return 'weixin'
    return None


def platform_for(url):
    parsed = urlsplit(url)
    if parsed.scheme not in ('http', 'https') or parsed.username or parsed.password:
        raise ValueError('只支持已接入平台的 HTTP/HTTPS 链接')
    platform = _host_platform(parsed.hostname or '')
    if platform:
        return platform
    raise ValueError('不支持此域名，请使用哔哩哔哩、抖音或微信公众号链接')


def extract_links(text):
    # A line may contain multiple links or a whole Chinese share message.
    # Some share messages escape the colon (https\://). Leave paths and queries intact.
    matches = re.findall(r'(https?)\\?://([^\s<>"\'，。；！？、（）【】《》\[\]{}]+)', text, re.I)
    links = [scheme.lower() + '://' + rest.rstrip('.,;!?:)') for scheme, rest in matches]
    return list(dict.fromkeys(links))


def safe_name(name, max_len=80):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', str(name))[:max_len].strip().rstrip('. ')
    if not value or value in ('.', '..'):
        return 'unnamed'
    if value.split('.')[0].upper() in {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))}:
        value = '_' + value
    return value


class MediaSlots:
    """Add a slot after sustained useful work, back off on stalls or transfer errors."""
    maximum = 4

    def __init__(self):
        self.condition = threading.Condition()
        self.active = 0
        self.limit = 2
        self.cooldown = 0
        self.samples = []
        self.baseline = 0

    def acquire(self):
        with self.condition:
            while self.active >= self.limit:
                self.condition.wait(0.2)
                check_cancel()
            self.active += 1
            return self.limit

    def release(self, level, elapsed, transferred):
        with self.condition:
            full = self.active >= self.limit
            self.active -= 1
            now = time.monotonic()
            old = self.limit
            if not transferred or (elapsed > 15 and transferred / elapsed < 65536):
                self.limit = max(1, self.limit // 2)
                self.cooldown, self.baseline = now + 30, 0
                self.samples.clear()
            elif full and level == self.limit and now >= self.cooldown:
                self.samples.append(transferred / max(elapsed, 0.001))
                if len(self.samples) >= max(4, self.limit * 2):
                    rate = self.limit * sum(self.samples) / len(self.samples)
                    self.samples.clear()
                    if self.baseline and rate < self.baseline * 0.9:
                        self.limit = max(1, self.limit - 1)
                        self.cooldown, self.baseline = now + 20, 0
                    elif self.limit < self.maximum:
                        self.limit += 1
                        self.baseline = rate
            self.condition.notify_all()
            if old != self.limit:
                print(f'[并发] 媒体并行上限 {old} → {self.limit}', flush=True)


_MEDIA_SLOTS = MediaSlots()
_PACER_LOCK = threading.Lock()
_NEXT_REQUEST = {}
_COOLDOWNS = {}


def network_wait(host, interval=0):
    while True:
        check_cancel()
        with _PACER_LOCK:
            now = time.monotonic()
            remaining = max(_COOLDOWNS.get(host, 0), _NEXT_REQUEST.get(host, 0)) - now
            if remaining <= 0:
                _NEXT_REQUEST[host] = now + interval
                return
        sleep(min(remaining, 0.5))


def network_backoff(host, retry_after=None):
    delay = 30.0
    if retry_after:
        try:
            delay = max(delay, float(retry_after))
        except (ValueError, TypeError):
            try:
                delay = max(delay, (parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)).total_seconds())
            except (ValueError, TypeError, OverflowError):
                pass
    with _PACER_LOCK:
        _COOLDOWNS[host] = max(_COOLDOWNS.get(host, 0), time.monotonic() + delay)
    print(f'[降速] 服务端限制请求，{host} 暂停至少 {delay:.0f} 秒。', flush=True)


def pace_session(session, platform):
    """Pace extraction separately from media transfers."""
    original_get = session.get
    def get(url, **kwargs):
        host = (urlsplit(url).hostname or '').lower()
        extraction = _host_platform(host) == platform
        if extraction:
            network_wait(platform, random.uniform(1.2, 2.0))
        response = original_get(url, **kwargs)
        if extraction and not kwargs.get('stream'):
            limited = response.status_code in (403, 412, 429)
            if not limited and 'json' in response.headers.get('Content-Type', ''):
                try:
                    limited = response.json().get('code') in (-352, -412)
                except (ValueError, AttributeError):
                    pass
            if limited:
                network_backoff(platform, response.headers.get('Retry-After'))
        return response
    session.get = get
    return session


def media_event(path, written, total, speed, finished=False, failed=False):
    print('@@MEDIA ' + json.dumps({'file': Path(path).name, 'bytes': written,
          'total': total, 'speed': speed, 'finished': finished, 'failed': failed,
          'at': time.monotonic()}, ensure_ascii=False), flush=True)


_receipt_sizes = ContextVar('receipt_sizes', default={})


@contextmanager
def media_receipt(files):
    token = _receipt_sizes.set({Path(p): n for p, n in files})
    try:
        yield
    finally:
        _receipt_sizes.reset(token)


def _proof(path):
    return Path(str(path) + '.verified')


def remember_media(path):
    # A partial album may be retried in a new process before it has a full receipt.
    _proof(path).write_text(str(Path(path).stat().st_size), encoding='ascii')


def forget_media(path):
    with suppress(OSError):
        _proof(path).unlink(missing_ok=True)


def reusable_file(path, expected_size=None):
    path = Path(path)
    try:
        actual = path.stat().st_size
        if actual <= 0 or not path.is_file() or (expected_size and actual != expected_size):
            return False
        expected = _receipt_sizes.get().get(path.resolve())
        if expected == actual:
            return True
        return actual == int(_proof(path).read_text(encoding='ascii'))
    except (OSError, ValueError):
        return False


def publish_media(temp, final):
    final = Path(final)
    if not Path(temp).stat().st_size:
        raise RuntimeError('空文件不能标记完成')
    # Preserve an unverified original until a complete replacement is available.
    if final.exists():
        backup = final.with_name(final.name + f'.original-{time.time_ns()}')
        os.rename(final, backup)
        try:
            os.replace(temp, final)
        except BaseException:
            os.rename(backup, final)
            raise
        print('[保留原文件] ' + backup.name, flush=True)
    else:
        os.replace(temp, final)
    remember_media(final)


def remove_staging(path):
    Path(path).unlink(missing_ok=True)
    forget_media(path)


def download_media_batch(session, tasks, timestamp=None, postprocess=None):
    """Reuse one connection pool per worker; cookie jars stay independent."""
    local, workers = threading.local(), []
    def fetch(task):
        import requests
        urls, path = task
        if not hasattr(local, 'session'):
            if getattr(session, 'impersonate', None):
                from curl_cffi import requests as curl_requests
                worker = curl_requests.Session(impersonate=session.impersonate)
            else:
                worker = requests.Session()
            workers.append(worker)
            local.session = worker
            worker.headers.update(dict(session.headers))
            worker.verify = session.verify
            worker.trust_env = session.trust_env
            for cookie in getattr(session.cookies, 'jar', session.cookies):
                if hasattr(cookie, 'name'):
                    worker.cookies.set(cookie.name, cookie.value, domain=cookie.domain, path=cookie.path)
        download_file(local.session, urls, path)
        if timestamp is not None:
            set_file_time(path, timestamp)
        if postprocess:
            original = Path(path)
            try:
                path = postprocess(original)
            except Exception:
                forget_media(original)
                raise
            if path != original:
                forget_media(original)
            remember_media(path)
            if timestamp is not None:
                set_file_time(path, timestamp)
        return Path(path)
    try:
        with ThreadPoolExecutor(max_workers=_MEDIA_SLOTS.maximum) as pool:
            futures = [pool.submit(copy_context().run, fetch, task) for task in tasks]
            errors, paths = [], []
            for future in futures:
                try:
                    paths.append(future.result())
                except Exception as exc:
                    errors.append(str(exc))
            if errors:
                raise RuntimeError('媒体未完整下载: ' + '; '.join(errors))
            return paths
    finally:
        for worker in workers:
            worker.close()


def _resume_info(part, metadata, source):
    try:
        info = json.loads(metadata.read_text(encoding='utf-8'))
        offset = part.stat().st_size
        if (info['source'] == source and 0 < offset < info['total']
                and info['validator_header'] in ('ETag', 'Last-Modified') and info['validator']):
            return offset, info
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return 0, {}


def download_file(session, url, filepath, max_retries=3, timeout=30, headers=None, expected_size=None):
    """Publish only complete responses; a failed/aborted transfer stays .part."""
    if not isinstance(url, str):
        candidates = list(dict.fromkeys(u for u in url if u))
        error = None
        for index, candidate in enumerate(candidates):
            if index:
                print('[备用地址] 正在尝试其他媒体地址。', flush=True)
            try:
                return download_file(session, candidate, filepath, max_retries if len(candidates) == 1 else 1,
                                     timeout, headers, expected_size)
            except Exception as exc:
                error = exc
        raise error or RuntimeError('未提供有效媒体地址')
    path = Path(filepath)
    check_cancel()
    if reusable_file(path, expected_size):
        print(f'  [跳过] {path.name}', flush=True)
        return path.stat().st_size
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + '.part')
    metadata = part.with_name(part.name + '.json')
    source = hashlib.sha256(url.encode()).hexdigest()
    host = urlsplit(url).hostname or 'media'
    for attempt in range(max_retries):
        check_cancel()
        response = None
        level = transferred = 0
        try:
            network_wait(host)
            level = _MEDIA_SLOTS.acquire()
            started = time.monotonic()
            network_wait(host)
            offset, previous = _resume_info(part, metadata, source)
            request_headers = dict(headers or {})
            request_headers['Accept-Encoding'] = 'identity'
            if offset:
                request_headers.update(Range=f'bytes={offset}-', **{'If-Range': previous['validator']})
            started = time.monotonic()
            response = session.get(url, stream=True, timeout=timeout, headers=request_headers)
            if offset and response.status_code == 416:
                response.close()
                offset = 0
                with suppress(OSError):
                    metadata.unlink(missing_ok=True)
                request_headers.pop('Range')
                request_headers.pop('If-Range')
                response = session.get(url, stream=True, timeout=timeout, headers=request_headers)
            if response.status_code in (403, 412, 429):
                network_backoff(host, response.headers.get('Retry-After'))
            response.raise_for_status()
            if response.status_code not in (200, 206):
                raise RuntimeError(f'下载响应异常: HTTP {response.status_code}')
            encoded = response.headers.get('Content-Encoding', '').lower() not in ('', 'identity')
            size = int(response.headers.get('Content-Length', 0))
            endpoint = size if not encoded else 0
            if response.status_code == 206:
                match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', response.headers.get('Content-Range', ''), re.I)
                valid = match and int(match[1]) == offset and offset <= int(match[2]) < int(match[3])
                if offset and valid:
                    validator = response.headers.get(previous['validator_header'])
                    valid = int(match[3]) == previous['total'] and (not validator or validator == previous['validator'])
                if encoded or not valid:
                    with suppress(OSError):
                        metadata.unlink(missing_ok=True)
                    raise RuntimeError('服务器续传范围或文件版本不匹配，未拼接文件')
                size, endpoint = int(match[3]), int(match[2]) + 1
                if offset:
                    print(f'  [续传] {path.name}: 从 {offset / 1048576:.2f} MB 继续。', flush=True)
            else:
                if offset:
                    print(f'  [重新下载] {path.name}: 服务端未接受续传，重新获取完整文件。', flush=True)
                offset = 0
                if encoded:
                    size = 0
            content_type = response.headers.get('Content-Type', '').split(';')[0].lower()
            media_event(path, offset, size, 0)
            chunks = response.iter_content(512 * 1024)
            first = next(chunks, b'')
            if not offset and content_type in ('text/html', 'application/json'):
                # Some Bilibili CDNs label real MP4 streams as application/json.
                binary_media = (first[4:8] in (b'ftyp', b'styp', b'moof')
                                or first.startswith((b'\xff\xd8\xff', b'\x89PNG\r\n\x1a\n', b'GIF87a', b'GIF89a'))
                                or first[:4] == b'RIFF' and first[8:12] == b'WEBP')
                if not binary_media:
                    raise RuntimeError('媒体地址返回了网页或接口错误，未保存为媒体文件')
            written = offset
            last_report = time.monotonic()
            with part.open('ab' if offset else 'wb') as output:
                etag = response.headers.get('ETag', '')
                validator_header = 'ETag' if etag and not etag.startswith('W/') else 'Last-Modified'
                validator = response.headers.get(validator_header, '')
                if offset and not validator:
                    validator_header = previous['validator_header']
                    validator = previous['validator']
                if validator and size and not encoded:
                    metadata.write_text(json.dumps({'source': source, 'total': size,
                        'validator_header': validator_header, 'validator': validator}), encoding='utf-8')
                else:
                    with suppress(OSError):
                        metadata.unlink(missing_ok=True)
                for chunk in chain((first,), chunks):
                    check_cancel()
                    if chunk:
                        if endpoint and written + len(chunk) > endpoint:
                            raise RuntimeError('服务器返回的媒体数据超过声明范围，未发布文件')
                        output.write(chunk)
                        written += len(chunk)
                    if time.monotonic() - last_report > 1:
                        progress = f'{written / size:.0%}' if size else f'{written / 1048576:.1f} MB'
                        print(f'  [下载] {path.name}: {progress}', flush=True)
                        media_event(path, written, size, (written - offset) / max(0.01, time.monotonic() - started))
                        last_report = time.monotonic()
            if written == 0 or (size and not encoded and written != size):
                raise RuntimeError(f'文件不完整: {written}/{size} 字节')
            check_cancel()
            if expected_size and written != expected_size:
                raise RuntimeError(f'文件大小不符: {written}/{expected_size} 字节')
            publish_media(part, path)
            transferred = written - offset
            with suppress(OSError):
                metadata.unlink(missing_ok=True)
            media_event(path, written, size, (written - offset) / max(0.01, time.monotonic() - started), True)
            return written
        except Exception as exc:
            if getattr(exc, 'errno', None) in (errno.ENOSPC, errno.EACCES, errno.EROFS, errno.ENOENT):
                raise
            if response is not None and response.status_code in (400, 401, 403, 404, 405, 410):
                raise
            if attempt + 1 == max_retries:
                raise
        finally:
            if level and not transferred:
                media_event(path, 0, 0, 0, True, failed=True)
            if response is not None:
                response.close()
            if level:
                _MEDIA_SLOTS.release(level, time.monotonic() - started, transferred)
        sleep(2 ** attempt)


def find_ffmpeg():
    import shutil
    for local in (BASE / 'ffmpeg' / 'ffmpeg.exe', BASE / 'ffmpeg.exe'):
        if local.is_file():
            return str(local)
    executable = shutil.which('ffmpeg')
    if executable:
        return executable
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        return ''


def stream_number(value):
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def video_stream(urls, *, width=None, height=None, resolution=None, avc=False, bitrate=None, rank=0):
    """统一两种平台的清晰度字段。竖屏用短边，缺尺寸时再用平台档位。"""
    valid = []
    for url in urls:
        if not isinstance(url, str) or not url.strip():
            continue
        url = url.strip()
        if url.startswith('//'):
            url = 'https:' + url
        try:
            parts = urlsplit(url)
            if parts.scheme in ('http', 'https') and parts.hostname and url not in valid:
                valid.append(url)
        except ValueError:
            continue
    width, height = stream_number(width), stream_number(height)
    pixels = min(width, height) or stream_number(resolution) or height or width
    return {'urls': valid, 'resolution': pixels, 'avc': avc, 'bitrate': stream_number(bitrate),
            'rank': stream_number(rank)}


def choose_video_stream(streams, quality):
    """仅从有播放地址的流里选择，分辨率优先于同档的码率。"""
    choices = [s for s in streams if s['urls']]
    if not choices:
        return None
    if quality == 'compatible':
        compatible = [s for s in choices if s['avc']]
        if not compatible:
            print('  [画质] 未识别到可用的 H.264 流，选择最高可用画质。')
        else:
            choices = compatible
    elif quality.isdigit():
        known = [s for s in choices if s['resolution']]
        within = [s for s in known if s['resolution'] <= int(quality)]
        if within:
            choices = within
        elif known:
            lowest = min(s['resolution'] for s in known)
            print(f'  [画质] 没有 {quality}P 及以下的可用流，改用最低可用的 {lowest}P。')
            choices = [s for s in known if s['resolution'] == lowest]
        else:
            print(f'  [画质] 无法确认 {quality}P 上限，分辨率未知，按可用码率选择。')
    best = max(choices, key=lambda s: (s['resolution'], s['rank'], s['bitrate'], s.get('size', 0)))
    label = str(best['resolution']) + 'P' if best['resolution'] else '分辨率未知'
    print('  [画质] 已选择 ' + label + (' H.264' if best['avc'] else ''))
    return best
