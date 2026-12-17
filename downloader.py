"""Unified CLI/GUI worker. Platform-specific parsing lives in engines/."""
import argparse
import hashlib
import json
import os
import re
import sys
import time
import queue_store
from common import media_receipt, forget_media, QUALITIES, video_quality, numbering_issues
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from common import BASE, BILI_SHORT_HOSTS, PLATFORMS, Cancelled, check_cancel, extract_links, platform_for, sleep, pace_session, publication_timestamp, media_publication_timestamp, media_modification_time_ns, set_file_time


class IncompleteAuthorError(RuntimeError):
    """主页列表尚未取全，重试时重新枚举并跳过已有完整文件。"""


def date_cutoff(value):
    if not value:
        return 0
    return int(datetime.strptime(value, '%Y-%m-%d').replace(tzinfo=timezone(timedelta(hours=8))).timestamp())


def event(**data):
    print('@@EVENT ' + json.dumps(data, ensure_ascii=False), flush=True)


def canonical_url(url):
    """Remove tracking params while retaining Bilibili's selected part."""
    parts = urlsplit(url)
    platform = platform_for(url)
    query = parse_qs(parts.query)
    if platform == 'bilibili':
        match = re.search(r'/video/(BV[a-zA-Z0-9]+)', parts.path)
        if match:
            page = int(query.get('p', ['1'])[0])
            if page < 1:
                raise ValueError('视频分 P 编号必须大于 0')
            suffix = '?' + urlencode({'p': page})
            return 'https://www.bilibili.com/video/' + match[1] + suffix
    elif platform == 'douyin':
        match = re.search(r'/(?:share/)?(?:video|note|slides|gallery)/(\d+)', parts.path)
        if match:
            return 'https://www.douyin.com/video/' + match[1]
        if query.get('modal_id', [''])[0].isdigit():
            return 'https://www.douyin.com/video/' + query['modal_id'][0]
        user = re.search(r'/(?:share/)?user/([A-Za-z0-9_-]+)', parts.path)
        if user:
            return 'https://www.douyin.com/user/' + user[1]
    if platform == 'weixin':
        if re.fullmatch(r'/s/[A-Za-z0-9_-]+/?', parts.path):
            return 'https://mp.weixin.qq.com' + parts.path.rstrip('/')
        identity = {key: query[key][0] for key in ('__biz', 'mid', 'idx', 'sn', 'chksm') if key in query}
        if parts.path == '/s' and identity:
            return 'https://mp.weixin.qq.com/s?' + urlencode(identity)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ''))


def bili_space_match(url):
    parts = urlsplit(url)
    if parts.hostname == 'space.bilibili.com':
        return re.match(r'/([0-9]+)(?:/|$)', parts.path)
    if parts.hostname in ('m.bilibili.com', 'www.bilibili.com', 'bilibili.com'):
        return re.match(r'/space/([0-9]+)(?:/|$)', parts.path)
    return None


def resolve_url(session, url, platform):
    """Resolve only short links; validate every redirect before the next request."""
    if urlsplit(url).hostname not in (*BILI_SHORT_HOSTS, 'v.douyin.com'):
        return canonical_url(url)
    from urllib.parse import urljoin
    for _ in range(8):
        check_cancel()
        if platform_for(url) != platform:
            raise ValueError('短链接跳转到了其他平台')
        # A verified space redirect already gives us the UID. No HTML request needed.
        if platform == 'bilibili' and (space := bili_space_match(url)):
            return 'https://space.bilibili.com/' + space[1]
        if (platform == 'bilibili' and urlsplit(url).hostname in
                ('www.bilibili.com', 'm.bilibili.com', 'bilibili.com')
                and re.fullmatch(r'/(?:video/BV[a-zA-Z0-9]+|opus/\d+)/?', urlsplit(url).path)):
            return canonical_url(url)
        response = session.get(url, allow_redirects=False, timeout=20)
        try:
            response.raise_for_status()
            location = response.headers.get('Location')
            if response.status_code in (301, 302, 303, 307, 308) and location:
                url = urljoin(url, location)
                continue
            return canonical_url(url)
        finally:
            response.close()
    raise RuntimeError('短链接重定向次数过多')


class Downloader:
    def __init__(self, output_dir, max_posts=0, browser=True, show_browser=False, start_date='',
                 incremental=False, repairs=None):
        self.output = Path(output_dir).resolve()
        self.output.mkdir(parents=True, exist_ok=True)
        self.max_posts = max_posts
        self.browser = browser
        self.show_browser = show_browser
        self.cutoff = date_cutoff(start_date)
        self.incremental = incremental
        self.repairs = repairs or {}
        self.quality = video_quality()
        self.bili = self.bili_session = self.douyin = self.weixin = None
        self.failed_posts = []
        self.author_stats = None
        # Receipts contain all expected media paths; partial albums never get receipts.
        self.receipts = self.output / '.completed'
        self.receipts.mkdir(exist_ok=True)

    def close(self):
        if self.bili_session:
            self.bili_session.close()
        if self.douyin:
            self.douyin.close_browser()
            self.douyin.session.close()

        if self.weixin:
            self.weixin.close()

    def engine(self, platform):
        check_cancel()
        if platform == 'bilibili':
            if self.bili is None:
                from engines.bilibili import b23_dl
                self.bili_session = pace_session(b23_dl.init_session(), platform)
                self.bili = b23_dl
            return self.bili_session
        if platform == 'weixin':
            if self.weixin is None:
                from engines.weixin.weixin_dl import WechatDownloader
                self.weixin = WechatDownloader(self.output / PLATFORMS[platform], browser=self.browser)
                pace_session(self.weixin.session, platform)
            return self.weixin.session
        if self.douyin is None:
            from engines.douyin.douyin_dl import DouyinDownloader
            self.douyin = DouyinDownloader(str(self.output / PLATFORMS['douyin']))
            self.douyin.browser_fallback = self.browser
            self.douyin.show_browser = self.show_browser
            pace_session(self.douyin.session, platform)
        return self.douyin.session

    def receipt(self, url, *, video=None):
        def key(text):
            return self.receipts / (hashlib.sha256(text.encode()).hexdigest() + '.json')
        if self.quality == 'best' or video is False or platform_for(url) == 'weixin':
            return key(url)
        # Albums and articles are independent of the selected video stream.
        if video is None and key(url).is_file():
            try:
                originals = json.loads(key(url).read_text(encoding='utf-8'))['files']
                if originals and not any(re.search(r'-\d{14}\.mp4$', p, re.I) for p, _ in originals):
                    return key(url)
            except (OSError, ValueError, TypeError, KeyError):
                pass
        return key(url + '\n' + self.quality)

    def known_post(self, url):
        # Incremental mode respects archived downloads even after they are moved.
        try:
            data = json.loads(self.receipt(url).read_text(encoding='utf-8'))
            return (data.get('url') == url and bool(data.get('files')) and
                    all(isinstance(p, str) and isinstance(n, int) and n > 0 for p, n in data['files']))
        except (OSError, ValueError, TypeError, AttributeError):
            return False

    def receipt_files(self, url):
        try:
            data = json.loads(self.receipt(url).read_text(encoding='utf-8'))
            if data['url'] != url:
                return []
            files = data['files']
            if not all(type(size) is int and size > 0 and Path(p).is_relative_to(self.output)
                       and '..' not in Path(p).parts and Path(p).resolve().is_relative_to(self.output)
                       for p, size in files):
                return []
            return files
        except (OSError, ValueError, KeyError, TypeError):
            return []

    def completed(self, url, files=None):
        try:
            files = self.receipt_files(url) if files is None else files
            if not files or not all(Path(p).is_file() and Path(p).stat().st_size == size for p, size in files):
                return False
            stamps = [media_publication_timestamp(p) for p, _ in files]
            if not all(stamps) or any(numbering_issues(p for p, _ in files)):
                return False
            for (path, _), stamp in zip(files, stamps):
                if abs(Path(path).stat().st_mtime_ns - media_modification_time_ns(path, stamp)) >= 100:
                    set_file_time(path, stamp)
            return True
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def save_receipt(self, url, results):
        files = []
        for _, p in results:
            if not p or not Path(p).is_file() or not Path(p).stat().st_size:
                raise RuntimeError('预期媒体缺失或为空，不能标记完成: ' + str(p))
            files.append((str(Path(p).resolve()), Path(p).stat().st_size))
        if not files:
            raise RuntimeError('没有下载到媒体文件，可能是纯文字、链接失效或平台限制')
        issues = list(numbering_issues(p for p, _ in files))
        if issues:
            raise RuntimeError('、'.join(issues))
        for path, _ in files:
            stamp = media_publication_timestamp(path)
            if not stamp:
                raise RuntimeError('文件名缺少真实发布时间，不能标记为下载完成: ' + path)
            if abs(Path(path).stat().st_mtime_ns - media_modification_time_ns(path, stamp)) >= 100:
                set_file_time(path, stamp)
        video = platform_for(url) != 'weixin' and any(re.search(r'-\d{14}\.mp4$', p, re.I) for p, _ in files)
        record = self.receipt(url, video=video)
        temp = record.with_suffix('.part')
        temp.write_text(json.dumps({'url': url, 'files': files, 'saved_at': time.time(),
                                    'quality': self.quality if video else 'best'}, ensure_ascii=False), encoding='utf-8')
        os.replace(temp, record)
        for path, _ in files:
            forget_media(path)

    def post(self, platform, url, detail=None):
        check_cancel()
        files = self.receipt_files(url)
        if url not in self.repairs and self.completed(url, files):
            print('[跳过] 所有媒体文件已完整保存: ' + url, flush=True)
            return 'skipped'
        damaged = set(self.repairs.get(url, []))
        trusted = [(p, n) for p, n in files if p not in damaged]
        for p, _ in files:
            if p in damaged:
                forget_media(p)
        with media_receipt(trusted):
            results = self.download_post(platform, url, detail)
        # A transiently shorter response cannot certify a previously longer album.
        def slot(path):
            match = re.search(r'-(\d{14})(-\d{2,}[ab](?:-live)?|-cover)?$', Path(path).stem)
            return (match[2] or 'video') if match else None
        missing = {slot(p) for p, _ in files} - {slot(p) for _, p in results if p}
        if missing - {None}:
            raise RuntimeError('本次返回的媒体少于原记录，未覆盖完成记录，请稍后重试')
        self.save_receipt(url, results)
        return 'done'

    def download_post(self, platform, url, detail):
        if platform == 'bilibili':
            results = self.bili.parse_and_download(self.bili_session, url, str(self.output / PLATFORMS[platform]))
        elif platform == 'weixin':
            results = self.weixin.download_post(url)
        else:
            aid = self.douyin.extract_aweme_id(url)
            detail = detail or self.douyin.fetch_detail(aid)
            results = self.douyin.download_post(detail, url)
        return results

    def retry_urls(self, url):
        stats = self.author_stats
        if (stats and (stats['complete'] or stats['limited']) and self.failed_posts
                and len(self.failed_posts) == stats['failed'] and not stats.get('incomplete')):
            return list(dict.fromkeys(self.failed_posts))
        return [url]

    def author(self, platform, identifier):
        failures, processed, skipped, excluded = [], 0, 0, 0
        known = 0
        failed_posts = 0
        incomplete = False
        truncated = False
        total = 0
        self.author_stats = {'total': 0, 'listed': 0, 'processed': 0, 'success': 0,
                             'homepage': ('https://space.bilibili.com/' if platform == 'bilibili'
                                          else 'https://www.douyin.com/user/') + str(identifier),
                             'downloaded': 0, 'skipped': 0, 'failed': 0, 'excluded': 0,
                             'complete': False, 'limited': False, 'total_known': False,
                             'missing': 0, 'rechecked': False, 'recovered': 0}
        def report(complete=False, limited=False):
            listed = len(items) if platform == 'bilibili' else self.author_seen
            self.author_stats.update(total=max(total, listed), listed=listed, processed=processed,
                success=processed-failed_posts, downloaded=processed-failed_posts-skipped,
                skipped=skipped, failed=failed_posts, excluded=excluded, known=known,
                complete=complete, limited=limited,
                total_known=complete or (not incomplete and not truncated if platform == 'bilibili' else bool(self.author_expected)))
            event(status='author_progress', platform=platform, **self.author_stats)
        if platform == 'bilibili':
            self.bili.LIST_WARNINGS.clear()
            keys = self.bili._get_wbi_keys(self.bili_session)
            if not keys or not keys[0]:
                raise RuntimeError('未获取到 B站 WBI 参数，请稍后重试或登录')
            print('[作者] 正在枚举视频、图文、动态；平台限制时翻页可能较慢。', flush=True)
            videos, expected = self.bili.fetch_author_videos(self.bili_session, int(identifier), keys,
                                                             limit=0 if self.cutoff or self.incremental else self.max_posts)
            truncated = getattr(videos, 'truncated', False)
            check_cancel()
            pictures = self.bili.fetch_author_opus(self.bili_session, int(identifier), keys)
            feed = self.bili.fetch_author_feed(self.bili_session, int(identifier), keys)
            failures.extend(self.bili.LIST_WARNINGS)
            incomplete = bool(self.bili.LIST_WARNINGS)
            items = {}
            for item in videos + pictures + feed:
                if item.get('type') not in ('video', 'draw'):
                    continue
                url = canonical_url(item['url'])
                if url not in items:
                    items[url] = dict(item)
                elif not publication_timestamp(items[url].get('pub_ts')):
                    items[url]['pub_ts'] = item.get('pub_ts') or 0
            ordered = sorted(items, key=lambda u: publication_timestamp(items[u].get('pub_ts')), reverse=True)
            total = len(items)
            if expected and len(videos) < expected and not truncated:
                failures.append(f'视频列表仅取得 {len(videos)}/{expected}，请稍后重新运行')
                incomplete = True
            # No author-list cache: each run discovers newly published posts.
            batches = [[(url, None) for url in ordered]]
        else:
            profile = self.douyin.fetch_user_profile(identifier)
            self.author_expected = int(profile.get('aweme_count') or 0)
            total = self.author_expected
            self.author_seen = 0
            batches = self.douyin_pages(identifier)
        report()
        for batch in batches:
            for url, detail in batch:
                check_cancel()
                if self.max_posts and processed >= self.max_posts:
                    break
                status = None
                timestamp = 0
                counted = False
                try:
                    if self.incremental and self.known_post(url):
                        known += 1
                        event(status='post_result', platform=platform, url=url, result='known')
                        report()
                        continue
                    if self.cutoff:
                        if platform == 'bilibili':
                            timestamp = publication_timestamp(items[url].get('pub_ts'))
                            if not timestamp:
                                match = re.search(r'/opus/(\d+)', url)
                                if match:
                                    info = self.bili.api_get_with_retry(self.bili_session,
                                        'https://api.bilibili.com/x/polymer/web-dynamic/v1/detail',
                                        {'id': match[1], 'features': 'itemOpusStyle,opusBigCover'})
                                    timestamp = publication_timestamp((info or {}).get('data', {}).get('item', {}).get('modules', {}).get('module_author', {}).get('pub_ts'))
                        else:
                            timestamp = publication_timestamp((detail or {}).get('create_time'))
                            if not timestamp:
                                detail = self.douyin.fetch_detail(self.douyin.extract_aweme_id(url))
                                timestamp = publication_timestamp(detail.get('create_time'))
                        if not timestamp:
                            raise RuntimeError('无法确认作品发布时间，未将其混入日期筛选结果')
                        if timestamp < self.cutoff:
                            excluded += 1
                            event(status='post_result', platform=platform, url=url, result='filtered')
                            report()
                            continue
                    processed += 1
                    counted = True
                    # The list can carry just the first image. Keep its date for filtering,
                    # but defer the full album request until after the receipt check.
                    if platform == 'douyin' and detail and detail.get('_list_album'):
                        detail = None
                    status = self.post(platform, url, detail)
                    skipped += status == 'skipped'
                    event(status='post_result', platform=platform, url=url, result=status)
                    print(f'[作品 {processed}] {status}: {url}', flush=True)
                except Exception as exc:
                    if not counted:
                        processed += 1
                    failed_posts += 1
                    failures.append(url)
                    print(f'[作品失败] {url}: {exc}', flush=True)
                    retryable = not self.cutoff or timestamp >= self.cutoff
                    if retryable:
                        self.failed_posts.append(url)
                    event(status='post_failed', platform=platform, url=url, error=str(exc), retryable=retryable)
                report()
                if status != 'skipped':
                    sleep(0.8)
            if self.max_posts and processed >= self.max_posts:
                break
        limited = bool(self.max_posts and processed >= self.max_posts)
        if truncated and not limited:
            incomplete = True
            failures.append('视频列表提前结束但未满足数量上限，请重新运行')
        if platform == 'douyin' and not limited and self.author_expected > self.author_seen:
            missing = self.author_expected - self.author_seen
            self.author_stats['missing'] = missing
            failures.insert(0, f'主页标注 {self.author_expected} 个作品，复核后取得 {self.author_seen} 个不同的作品链接，'
                               f'相差 {missing} 个。平台未返回对应链接，无法确定发布时间或可见性。')
            incomplete = True
        self.author_stats['incomplete'] = incomplete
        report(complete=not incomplete and not limited, limited=limited)
        if incomplete:
            raise IncompleteAuthorError(f'主页未取全（已处理 {processed}，跳过 {skipped}）: ' + '\n'.join(failures[:10]))
        if processed == 0 and not excluded and not known:
            raise RuntimeError('没有取得可下载作品，可能为空主页或登录/访问受限')
        if failures:
            raise RuntimeError(f'主页部分失败（已处理 {processed}，跳过 {skipped}）: ' + '\n'.join(failures[:10]))
        reason = '已达设置上限' if limited else '已遍历到接口返回的末页'
        print(f'[作者] 已处理 {processed} 个作品，已存在 {skipped}，日期范围外 {excluded}，{reason}。', flush=True)
        return 'done' if processed or known else 'filtered'

    def douyin_pages(self, sec_uid):
        seen_ids = set()
        try:
            yield from self._douyin_scan(sec_uid, 50, seen_ids)
            if self.author_expected <= self.author_seen:
                return
            # The browser caps the first pass at 20. Change page boundaries once,
            # keeping the same account, filters and set of already processed IDs.
            print(f'[复核] 主页列出 {self.author_seen}/{self.author_expected} 个作品，换用每页 16 条复核。', flush=True)
            sleep(3.0)
            self.author_stats['rechecked'] = True
            yield from self._douyin_scan(sec_uid, 16, seen_ids)
            print(f"[复核] 新找到 {self.author_stats['recovered']} 个作品链接，合计 {self.author_seen} 个。", flush=True)
        except IncompleteAuthorError:
            self.author_stats['missing'] = max(0, self.author_expected - self.author_seen)
            raise

    def _douyin_scan(self, sec_uid, count, seen_ids):
        cursor, seen_cursors, pass_ids = 0, set(), set()
        repeated = returned = 0
        while True:
            check_cancel()
            try:
                posts, has_more, next_cursor = self.douyin.fetch_user_posts(sec_uid, cursor, count)
            except Exception as exc:
                raise IncompleteAuthorError('抖音主页分页未完成: ' + str(exc)) from exc
            returned += len(posts)
            if not posts:
                if has_more:
                    raise IncompleteAuthorError('抖音分页返回空数据但仍标记有更多作品，请稍后重试')
                break
            previous = len(pass_ids)
            batch = []
            for post in posts:
                aid = str(post.get('aweme_id') or '')
                if not aid.isdigit():
                    continue
                pass_ids.add(aid)
                if aid in seen_ids:
                    continue
                seen_ids.add(aid)
                self.author_seen = len(seen_ids)
                detail = ({'_list_album': True, 'create_time': post.get('create_time')}
                          if post.get('images') or post.get('aweme_type') in (68, 55) else post)
                batch.append(('https://www.douyin.com/video/' + aid, detail))
            if self.author_stats['rechecked']:
                self.author_stats['recovered'] += len(batch)
                event(status='rechecking', page=len(seen_cursors)+1, listed=self.author_seen,
                      total=self.author_expected, recovered=self.author_stats['recovered'])
            if batch:
                yield batch
            if not has_more:
                break
            repeated = repeated + 1 if len(pass_ids) == previous else 0
            seen_cursors.add(str(cursor))
            if repeated >= 3 or next_cursor is None or str(next_cursor) in seen_cursors:
                raise IncompleteAuthorError('抖音分页未前进，已停止以避免重复下载')
            cursor = next_cursor
            sleep(3.0)
        print(f'[列表] 已到末页，本轮共 {len(seen_cursors) + 1} 页，返回 {returned} 条，'
              f'有效且不同的作品 ID 共 {len(pass_ids)} 个。', flush=True)

    def run(self, url):
        self.author_stats = None
        self.failed_posts = []
        self.post_url = None
        platform = platform_for(url)
        short = urlsplit(url).hostname in (*BILI_SHORT_HOSTS, 'v.douyin.com')
        url = resolve_url(self.engine(platform) if short else None, url, platform)
        check_cancel()
        if platform == 'bilibili':
            match = bili_space_match(url)
        elif platform == 'douyin':
            match = re.search(r'/(?:share/)?user/([A-Za-z0-9_-]+)', urlsplit(url).path)
        else:
            match = None
        if match:
            self.engine(platform)
            return self.author(platform, match[1])
        self.post_url = url
        if not short and url not in self.repairs and self.receipt(url).is_file() and self.completed(url):
            print('[跳过] 所有媒体文件已完整保存: ' + url, flush=True)
            return 'skipped'
        self.engine(platform)
        return self.post(platform, url)


def main(argv=None):
    parser = argparse.ArgumentParser(description='哔哩哔哩 + 抖音 + 微信公众号多平台下载器')
    parser.add_argument('input', nargs='*', help='链接、分享文本或 TXT 文件路径')
    parser.add_argument('-o', '--output-dir', default=str(BASE / 'downloads'))
    parser.add_argument('--max-posts', type=int, default=0, help='每个主页最多处理的作品数，0 为不限')
    parser.add_argument('--no-browser', action='store_true')
    parser.add_argument('--show-browser', action='store_true')
    parser.add_argument('--quality', choices=QUALITIES, default='best', help='视频画质，默认最高可用')
    parser.add_argument('--incremental', action='store_true', help='仅下载主页中没有完成记录的作品')
    parser.add_argument('--session', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--start-date', default='', help='仅筛选作者主页，从此日期开始（含当天，YYYY-MM-DD，北京时间）')
    parser.add_argument('--check', action='store_true', help='检查运行依赖，不联网')
    args = parser.parse_args(argv)
    if args.check:
        from bootstrap import check
        return check()
    if args.max_posts < 0:
        parser.error('--max-posts 不能为负数')
    try:
        date_cutoff(args.start_date)
    except ValueError:
        parser.error('--start-date 必须是有效日期，格式 YYYY-MM-DD')
    chunks = []
    for item in args.input:
        try:
            is_file = '://' not in item and Path(item).is_file()
        except OSError:
            is_file = False
        chunks.append(Path(item).read_text(encoding='utf-8-sig') if is_file else item)
    if not args.input:
        print('粘贴多平台链接或分享文本，空行开始下载：')
        while True:
            try:
                line = input()
            except EOFError:
                break
            if not line.strip():
                break
            chunks.append(line)
    links = extract_links('\n'.join(chunks))
    if not links:
        print('没有找到链接。')
        return 1
    failures, pending = [], {}
    os.environ['DOWNLOADER_QUALITY'] = args.quality
    repairs = {}
    if args.session:
        repair_file = args.session / 'repairs.json'
        if repair_file.exists():
            repairs = json.loads(repair_file.read_text(encoding='utf-8'))
    downloader = Downloader(args.output_dir, args.max_posts, not args.no_browser, args.show_browser,
                            args.start_date, args.incremental, repairs)
    writer = queue_store.Writer(args.session)
    try:
        for index, url in enumerate(links):
            check_cancel()
            event(index=index, url=url, status='running')
            retries = []
            try:
                status = downloader.run(url)
                pending.pop(url, None)
                if downloader.post_url:
                    pending.pop(downloader.post_url, None)
                event(index=index, url=url, status=status, author=downloader.author_stats)
            except Exception as exc:
                failures.append(url)
                retries = downloader.retry_urls(url)
                pending.update(dict.fromkeys(retries))
                print(f'[失败] {url}: {exc}', flush=True)
                event(index=index, url=url, status='partial' if isinstance(exc, IncompleteAuthorError) else 'failed',
                      error=str(exc), author=downloader.author_stats, post_url=downloader.post_url, retry_urls=retries)
            if args.session:
                try:
                    writer.finish_item(index, retries)
                except Exception as exc:
                    print(f'[恢复队列] 保存进度失败，恢复时可能重复检查此链接: {exc}', flush=True)
    except (Cancelled, KeyboardInterrupt):
        pending.update(dict.fromkeys(links[index:]))
        print('[停止] 下载已取消，完整文件已保留，下次可继续补下。', flush=True)
        event(status='cancelled')
        return 130
    finally:
        writer.close()
        downloader.close()
        retry_urls = list(pending)
        if retry_urls:
            state = BASE / 'state'
            state.mkdir(exist_ok=True)
            filename = state / ('failed-' + str(time.time_ns()) + '.txt')
            filename.write_text('\n'.join(retry_urls), encoding='utf-8')
            print('失败链接已保存: ' + str(filename), flush=True)
    event(status='finished', total=len(links), failed=len(failures))
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
