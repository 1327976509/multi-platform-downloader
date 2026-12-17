"""离线验证界面与命令行共用的分享文本解析、跳转和任务分派。"""
import unittest
from unittest.mock import Mock

from common import extract_links, platform_for
from downloader import Downloader, resolve_url


SHORT = 'https://bili2233.cn/example'
SHARE = r'【示例账号的个人空间-哔哩哔哩】 https\://bili2233.cn/example，'


def redirect_session(target):
    session = Mock()
    session.get.side_effect = [
        Mock(status_code=302, headers={'Location': target}),
        Mock(status_code=200, headers={}),
    ]
    return session


class ShareLinkTests(unittest.TestCase):
    def test_extract_and_deduplicate(self):
        self.assertEqual(extract_links(SHARE), [SHORT])
        self.assertEqual(extract_links(SHARE + '\n' + SHORT), [SHORT])

    def test_mobile_space_routes_to_author(self):
        session = redirect_session('https://m.bilibili.com/space/123?share_from=space')
        worker = Mock(spec=Downloader)
        worker.engine.return_value = session
        Downloader.run(worker, SHORT)
        worker.author.assert_called_once_with('bilibili', '123')
        worker.post.assert_not_called()
        session.get.assert_called_once_with(SHORT, allow_redirects=False, timeout=20)

    def test_direct_space_urls_need_no_redirect(self):
        for url in ('https://space.bilibili.com/123/video',
                    'https://m.bilibili.com/space/123?share_from=space'):
            with self.subTest(url=url):
                worker = Mock(spec=Downloader)
                Downloader.run(worker, url)
                worker.engine.return_value.get.assert_not_called()
                worker.author.assert_called_once_with('bilibili', '123')

    def test_relative_redirect_then_desktop_space(self):
        session = Mock()
        session.get.side_effect = [
            Mock(status_code=301, headers={'Location': '/next'}),
            Mock(status_code=302, headers={'Location': '//space.bilibili.com/123/?from=copy'}),
        ]
        self.assertEqual(resolve_url(session, SHORT, 'bilibili'), 'https://space.bilibili.com/123')
        self.assertEqual(session.get.call_args.args[0], 'https://bili2233.cn/next')

    def test_b23_preserves_video_part(self):
        video = 'https://www.bilibili.com/video/BV0000000000?p=3'
        session = redirect_session(video + '&share_from=copy')
        self.assertEqual(resolve_url(session, 'https://b23.tv/example', 'bilibili'), video)

    def test_reject_cross_platform_redirect_before_request(self):
        session = redirect_session('https://www.douyin.com/user/example')
        with self.assertRaises(ValueError):
            resolve_url(session, SHORT, 'bilibili')
        self.assertEqual(session.get.call_count, 1)
        self.assertFalse(session.get.call_args.kwargs['allow_redirects'])

    def test_platform_domains(self):
        for url, expected in [
            (SHORT, 'bilibili'),
            ('https://space.bilibili.com/123', 'bilibili'),
            ('https://v.douyin.com/example', 'douyin'),
            ('https://mp.weixin.qq.com/s/example', 'weixin'),
        ]:
            with self.subTest(url=url):
                self.assertEqual(platform_for(url), expected)
        with self.assertRaises(ValueError):
            platform_for('https://bili2233.cn.example.org/fake')
