"""离线验证 B 站图集、封面、视频分段和动态列表，所有产物仅写入临时目录。"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import common
from downloader import Downloader

# 引擎在导入时检查可选登录文件。离线测试禁止打开它。
_exists = os.path.exists
with patch('os.path.exists', lambda path: False if str(path).endswith('sessdata.txt') else _exists(path)):
    from engines.bilibili import b23_dl as bili


def response(data):
    item = Mock(status_code=200, headers={'Content-Length': str(len(data))})
    item.iter_content.return_value = iter([data])
    return item


class BiliReliabilityTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.output = Path(folder.name)
        self.worker = Downloader(folder.name, browser=False)
        self.session = self.worker.bili_session = Mock()
        self.worker.bili = bili
        for method in ['common.network_wait', 'common.sleep', 'common.media_event',
                       'engines.bilibili.b23_dl.sleep', 'builtins.print']:
            p = patch(method)
            p.start()
            self.addCleanup(p.stop)

    def test_album_missing_picture_retries_until_complete(self):
        url = 'https://www.bilibili.com/opus/123'
        pics = [{'url': 'one.jpg'}, {'url': '', 'live_url': 'two.mp4'}, {'url': 'three.jpg'}]
        modules = [{'module_type': 'MODULE_TYPE_AUTHOR',
                    'module_author': {'name': '作者', 'pub_ts': 1700000000}},
                   {'module_type': 'MODULE_TYPE_CONTENT',
                    'module_content': {'paragraphs': [{'pic': {'pics': pics}}]}}]
        html = 'window.__INITIAL_STATE__=' + json.dumps({'detail': {'modules': modules}}) + ';\n'
        self.session.get.return_value = Mock(status_code=200, text=html)
        requested = []

        def batch(session, tasks, timestamp):
            for source, path in tasks:
                if not common.reusable_file(path):
                    requested.append(source)
                    Path(path).write_bytes(b'media')
                    common.remember_media(path)

        repaired = [pics[0], {'url': 'two.jpg'}, pics[2]]
        with patch.object(bili, 'download_media_batch', batch), patch.object(
                bili, 'extract_pics_from_api', side_effect=[([], '作者', 0), (repaired, '作者', 0)]) as api:
            with self.assertRaisesRegex(RuntimeError, '缺少图片地址: 2'):
                self.worker.post('bilibili', url)
            self.assertFalse(self.worker.receipt(url).exists())
            self.assertEqual(requested, ['one.jpg', 'two.mp4', 'three.jpg'])
            self.assertEqual(self.worker.post('bilibili', url), 'done')
            self.assertEqual(api.call_count, 2)
            self.assertEqual(self.session.get.call_count, 2)  # 每次尝试只取一次正文
            self.assertEqual(requested, ['one.jpg', 'two.mp4', 'three.jpg', 'two.jpg'])
            self.assertEqual(len(self.worker.receipt_files(url)), 4)

    def test_cover_failure_preserves_video_and_retry_only_fetches_cover(self):
        url = 'https://www.bilibili.com/video/BV123?p=1'
        info = {'code': 0, 'data': {'pic': 'cover.jpg', 'pubdate': 1700000000}}
        play = {'code': 0, 'data': {'durl': [{'url': 'video.mp4', 'size': 5}]}}
        self.session.get.side_effect = [PermissionError(13, 'cover'), response(b'video'), response(b'cover')]
        with patch.object(bili, 'api_get_with_retry', side_effect=[info, play, play, info]) as api:
            with self.assertRaisesRegex(RuntimeError, '封面下载失败'):
                self.worker.post('bilibili', url)
            self.assertFalse(self.worker.receipt(url).exists())
            self.assertEqual(next(self.output.rglob('*.mp4')).read_bytes(), b'video')
            self.assertEqual(self.worker.post('bilibili', url), 'done')
            self.assertTrue(self.worker.completed(url))
            self.assertEqual(len(self.worker.receipt_files(url)), 2)
            self.assertEqual(api.call_count, 4)
            self.assertEqual([c.args[0] for c in self.session.get.call_args_list],
                             ['cover.jpg', 'video.mp4', 'cover.jpg'])

    def test_short_link_follows_validated_redirects_and_preserves_part(self):
        self.session.get.side_effect = [
            Mock(status_code=302, headers={'Location': '/redirect'}),
            Mock(status_code=301, headers={'Location': '//www.bilibili.com/video/BV123?p=4'})]
        with patch.object(bili, 'download_video') as video:
            bili.parse_and_download(self.session, 'https://b23.tv/BV123', self.output)
            video.assert_called_once_with(self.session, 'BV123', self.output,
                                          'https://www.bilibili.com/video/BV123?p=4')
        self.assertEqual(self.session.get.call_count, 2)
        self.assertTrue(all(not c.kwargs['allow_redirects'] for c in self.session.get.call_args_list))

    def test_opus_rejects_cross_platform_redirect_before_request(self):
        self.session.get.return_value = Mock(status_code=302, headers={'Location': '//www.douyin.com/video/1'})
        with self.assertRaisesRegex(ValueError, '其他平台'):
            bili.parse_and_download(self.session, 'https://www.bilibili.com/opus/1', self.output)
        self.assertEqual(self.session.get.call_count, 1)

    def videos(self, total, pages, limit=0):
        responses = []
        for page in pages:
            resp = Mock()
            resp.json.return_value = {'code': 0, 'data': {'page': {'count': total}, 'list': {'vlist': page}}}
            responses.append(resp)
        self.session.get.side_effect = responses
        items, expected = bili.fetch_author_videos(self.session, 123, ('a' * 32, 'b' * 32), limit=limit)
        self.assertEqual(expected, total)
        return items

    def test_video_limit_excludes_pins_and_duplicates_before_stopping(self):
        first = {'bvid': 'BV1', 'created': 1700000000}
        items = self.videos(100, [
            [{'bvid': 'BV0', 'created': 1600000000, 'is_top': True}, first, first],
            [{'bvid': 'BV2', 'created': 1699999999}]], limit=2)
        self.assertTrue(items.truncated)
        self.assertEqual([v['bvid'] for v in items], ['BV0', 'BV1', 'BV2'])
        self.assertEqual(self.session.get.call_count, 2)
        self.assertEqual(bili.sleep.call_count, 1)

    def test_missing_timestamp_forces_full_listing(self):
        items = self.videos(3, [[{'bvid': 'BV1', 'created': 1700000000}, {'bvid': 'BV2'}],
                                [{'bvid': 'BV3', 'created': 1699999999}]], limit=1)
        self.assertEqual(len(items), 3)
        self.assertFalse(getattr(items, 'truncated', False))

    def test_unordered_video_page_forces_full_listing(self):
        items = self.videos(3, [[{'bvid': 'BV1', 'created': 1700000000}, {'bvid': 'BV2', 'created': 1700000001}],
                                [{'bvid': 'BV3', 'created': 1700000002}]], limit=1)
        self.assertEqual(len(items), 3)
        self.assertFalse(getattr(items, 'truncated', False))

    def test_completed_listing_has_no_extra_sort_delay(self):
        items = self.videos(1, [[{'bvid': 'BV1', 'created': 1700000000}]])
        self.assertEqual(len(items), 1)
        bili.sleep.assert_not_called()
        self.assertEqual(self.session.get.call_count, 1)

    def test_dash_does_not_trust_nonempty_video_without_proof(self):
        original = self.output / 'movie.mp4'
        original.write_bytes(b'broken')
        with patch.object(bili, 'find_ffmpeg', return_value='ffmpeg'), patch.object(
                bili, 'download_media_batch', side_effect=RuntimeError('重新下载')):
            with self.assertRaisesRegex(RuntimeError, '重新下载'):
                bili._download_dash(self.session, {'video': [{'baseUrl': 'https://example.invalid/source'}]},
                                    self.output, 'movie', '', '', 1700000000)
        self.assertEqual(original.read_bytes(), b'broken')

    def test_html5_parts_are_joined_in_order_after_interrupted_transfer(self):
        ff = common.find_ffmpeg()
        if not ff:
            self.skipTest('缺少 ffmpeg')

        def run(*args):
            return subprocess.run([ff, '-nostdin', '-v', 'error', *args], check=True,
                                  capture_output=True, timeout=30,
                                  creationflags=0x08000000 if os.name == 'nt' else 0).stdout

        def clip(color):
            path = self.output / (color + '.mp4')
            run('-f', 'lavfi', '-i', f'color=c={color}:s=32x32:r=10:d=0.5',
                '-f', 'lavfi', '-i', 'sine=duration=0.5', '-c:v', 'libx264', '-c:a', 'aac', str(path))
            return path.read_bytes()

        red, blue = clip('red'), clip('blue')
        durl = [{'order': 2, 'url': 'b', 'size': len(blue)}, {'order': 1, 'url': 'r', 'size': len(red)}]
        self.session.get.side_effect = [response(red), PermissionError(13, 'stop'), response(blue)]
        target = self.output / 'movie.mp4'

        def download():
            return bili._download_html5(self.session, 'BV123', 1, self.output, 'movie', '', '', 1700000000)

        with patch.object(bili, 'api_get_with_retry', return_value={'code': 0, 'data': {'durl': durl}}):
            with self.assertRaises(PermissionError):
                download()
            self.assertFalse(target.exists())
            self.assertEqual(download(), [('video', str(target))])
            self.assertTrue(common.reusable_file(target))
            self.assertEqual([c.args[0] for c in self.session.get.call_args_list], ['r', 'b', 'b'])
            self.assertFalse(list(self.output.glob('*_000*.mp4*')))
            pixels = run('-i', str(target), '-vf', 'scale=1:1', '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-')
            self.assertGreater(pixels[0], pixels[2])
            self.assertGreater(pixels[-1], pixels[-3])

    def test_bad_join_is_not_published_and_original_parts_remain(self):
        target = self.output / 'movie.mp4'
        self.session.get.side_effect = [response(b'a'), response(b'b')]
        info = ([('video', 'h264')], 5, 0.5)
        with patch.object(bili, '_segment_info', return_value=info), patch.object(
                bili.subprocess, 'run', return_value=Mock(returncode=0, stderr=b'')):
            with self.assertRaisesRegex(RuntimeError, '拼接后'):
                bili._join_html5_segments(self.session, [{'url': 'a'}, {'url': 'b'}], target)
        self.assertFalse(target.exists())
        self.assertEqual(len(list(self.output.glob('*_000*.mp4'))), 2)

    def feed(self, pages):
        responses = []
        for ids, cursor, more in pages:
            items = [{'id_str': i, 'type': 'DYNAMIC_TYPE_DRAW'} for i in ids]
            resp = Mock()
            resp.json.return_value = {'code': 0, 'data': {'items': items, 'offset': cursor, 'has_more': more}}
            responses.append(resp)
        self.session.get.side_effect = responses
        with patch.object(bili, 'LIST_WARNINGS', []) as warnings:
            items = bili.fetch_author_feed(self.session, 123, ('a' * 32, 'b' * 32))
        self.assertEqual([call.kwargs['params']['offset'] for call in self.session.get.call_args_list],
                         [''] + [p[1] for p in pages[:-1]])
        return [i['id'] for i in items], warnings

    def test_duplicate_feed_page_advances_and_duplicate_last_page_finishes(self):
        self.assertEqual(self.feed([('1', 'a', True), ('1', 'b', True),
                                    ('2', 'c', True), ('2', 'c', False)]), (['1', '2'], []))

    def test_feed_cycle_keeps_new_posts_and_warns(self):
        ids, warnings = self.feed([('1', 'a', True), ('2', 'b', True), ('3', 'a', True)])
        self.assertEqual(ids, ['1', '2', '3'])
        self.assertIn('循环', warnings[0])

    def test_feed_repetition_limit_still_applies(self):
        ids, warnings = self.feed([('1', c, True) for c in 'abcd'])
        self.assertEqual(ids, ['1'])
        self.assertIn('连续重复', warnings[0])
