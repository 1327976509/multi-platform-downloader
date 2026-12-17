"""画质选择仅使用本地构造的接口和网页数据。"""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import common
from engines.douyin.douyin_dl import DouyinDownloader

_exists = os.path.exists
with patch('os.path.exists', lambda path: False if str(path).endswith('sessdata.txt') else _exists(path)):
    from engines.bilibili import b23_dl as bili


CDN = 'https://example.invalid/'


class VideoQualityTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.dy = DouyinDownloader.__new__(DouyinDownloader)
        self.dy.session = Mock()
        self.dy.output_dir = self.folder
        printer = patch('builtins.print')
        self.output = printer.start()
        self.addCleanup(printer.stop)

    def test_dash_uses_resolution_before_bitrate_and_supports_backup_only(self):
        dash = {'video': [
            {'id': 127, 'baseUrl': 'not a URL'},
            {'id': 120, 'backupUrl': [None, CDN + '4k'], 'bandwidth': 100},
            {'id': 80, 'base_url': CDN + '1080', 'codecs': 'avc1.640028', 'bandwidth': '200'},
            {'id': 64, 'baseUrl': CDN + '720', 'bandwidth': 500},
            {'id': 32, 'baseUrl': CDN + '480', 'bandwidth': 900}]}
        for quality, expected in {'best': '4k', 'compatible': '1080', '2160': '4k',
                                  '1080': '1080', '720': '720', '480': '480'}.items():
            with self.subTest(quality=quality), patch.dict(os.environ, DOWNLOADER_QUALITY=quality):
                self.assertEqual(bili._select_dash(dash)['urls'], [CDN + expected])

    def test_dash_logs_lowest_valid_stream_if_no_match(self):
        dash = {'video': [{'id': 32, 'baseUrl': ''}, {'id': 80, 'baseUrl': CDN + '1080'},
                          {'id': 64, 'baseUrl': CDN + '720'}]}
        with patch.dict(os.environ, DOWNLOADER_QUALITY='480'):
            self.assertEqual(bili._select_dash(dash)['urls'], [CDN + '720'])
        self.assertIn('最低可用', str(self.output.call_args_list))

    def test_html5_requests_limit_when_dash_lacks_playable_addresses(self):
        play = {'code': 0, 'data': {'dash': {'video': [{'id': 120, 'baseUrl': None}]}}}
        fallback = {'code': 0, 'data': {'quality': 32, 'durl': [{'url': CDN + '480'}]}}
        with patch.dict(os.environ, DOWNLOADER_QUALITY='480'), patch.object(
                bili, 'api_get_with_retry', side_effect=[play, fallback]) as api, patch.object(
                bili, 'download_file') as save, patch.object(bili, '_video_results'):
            bili._download_video_stream(Mock(), 'BV123', 1, self.folder, 'test', '', '', 1700000000)
        self.assertEqual(api.call_args.kwargs['params']['qn'], 32)
        self.assertEqual(save.call_args.args[1], [CDN + '480'])

    def test_douyin_ssr_keeps_vertical_dimensions_codec_and_gear(self):
        video = DouyinDownloader._ssr_to_api_shape({'video': {
            'width': 2160, 'height': 3840, 'playAddr': [{'src': CDN + 'default'}],
            'bitRateList': [
                {'playAddr': {'urlList': [CDN + '1080'], 'width': 1080, 'height': 1920},
                 'bitRate': 200, 'isH265': True},
                {'playAddr': [{'src': CDN + '720'}], 'bitRate': 300, 'gearName': 'normal_720_0',
                 'codecType': 'h264'},
                {'playAddr': [{'src': ''}], 'gearName': 'normal_480_0', 'bitRate': 400}]}})['video']
        for quality, expected in [('best', '1080'), ('compatible', '720'), ('720', '720'), ('480', '720')]:
            with self.subTest(quality=quality), patch.dict(os.environ, DOWNLOADER_QUALITY=quality):
                self.assertEqual(self.dy.get_video_urls(video)[0], [CDN + expected])

    def test_douyin_api_h264_preference_and_live_photos_unchanged(self):
        video = {'bit_rate': [
            {'play_addr': {'url_list': [CDN + 'high'], 'width': 1920, 'height': 1080},
             'bit_rate': 500, 'is_h265': 1},
            {'play_addr': {'url_list': [CDN + 'low']}, 'gear_name': 'normal_480_0',
             'bit_rate': 200, 'is_h265': 0}]}
        with patch.dict(os.environ, DOWNLOADER_QUALITY='compatible'), patch(
                'engines.douyin.douyin_dl.download_media_batch') as save:
            self.assertEqual(self.dy.get_video_urls(video)[0], [CDN + 'low'])
            files = self.dy.download_post({'images': [{'url_list': [CDN + 'pic.jpg'], 'video': video}],
                                           'create_time': 1700000000}, 'https://www.douyin.com/video/123')
        self.assertEqual(save.call_args.args[1][1][0], [CDN + 'high'])
        self.assertTrue(all('-qcompatible-' not in name for name, _ in files))

    def test_video_and_cover_names_keep_publication_timestamp_per_quality(self):
        self.dy.download_file = Mock()
        info = {'code': 0, 'data': {'pic': CDN + 'cover.jpg', 'pubdate': 1700000000}}
        video = {'play_addr': {'url_list': [CDN + 'movie']}, 'cover': {'url_list': [CDN + 'cover']}}
        for quality in ('best', 'compatible', '720'):
            with self.subTest(quality=quality), patch.dict(os.environ, DOWNLOADER_QUALITY=quality), patch(
                    'engines.douyin.douyin_dl.set_file_time'), patch.object(bili, 'set_file_time'), patch.object(
                    bili, 'api_get_with_retry', return_value=info), patch.object(bili, 'download_file') as cover, patch.object(
                    bili, '_download_video_stream') as stream:
                files = self.dy.download_post({'video': video, 'create_time': 1700000000},
                                              'https://www.douyin.com/video/123')
                bili.download_video(Mock(), 'BV123', self.folder, 'https://www.bilibili.com/video/BV123?p=1')
                paths = [path for _, path in files] + [cover.call_args.args[2], stream.call_args.args[4] + '.mp4']
                self.assertEqual(len(paths), 4)
                for path in paths:
                    self.assertEqual(common.media_publication_timestamp(path), 1700000000)
                    self.assertEqual('-q' in Path(path).name, quality != 'best')
                    if quality != 'best':
                        self.assertIn('-q' + quality + '-2023', Path(path).name)
