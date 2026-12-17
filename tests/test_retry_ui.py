"""离线回放工作进程事件，验证桌面重试任务和状态。"""
import io
import json
import queue
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app import App


HOME = 'https://www.douyin.com/user/test'
ONE = 'https://www.douyin.com/video/1'
TWO = 'https://www.douyin.com/video/2'


class Table:
    def __init__(self):
        self.rows = {}
        self.selected = []

    def insert(self, *args, values, **kwargs):
        row = str(len(self.rows))
        self.item(row, values=values)
        return row

    def item(self, row, values=None, **kwargs):
        if values:
            self.rows[row] = dict(zip(('platform', 'url', 'status', 'detail'), values))

    def set(self, row, key, value=None):
        if value is not None:
            self.rows[row][key] = value
        return self.rows[row][key]

    def get_children(self):
        return list(self.rows)

    def delete(self, *rows):
        for row in rows:
            del self.rows[row]

    def selection(self):
        return self.selected


class RetryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        base = patch('app.BASE', self.base)
        base.start()
        self.addCleanup(base.stop)
        ui = self.ui = App.__new__(App)
        ui.table = Table()
        ui.messages = queue.Queue()
        ui.process = ui.retry_scope = None
        ui.closing = False
        for key in ('url_rows', 'row_stats', 'row_errors', 'row_parent', 'parent_failed_urls',
                    'row_retry_urls', 'author_retry_urls', 'failed_works'):
            setattr(ui, key, {})
        for key in ('limit', 'start_date', 'filter_date', 'output', 'show_browser', 'launch',
                    'summary', 'transfer', 'status', 'root', 'append_log', 'copy_failures_button',
                    'set_busy', 'empty'):
            setattr(ui, key, Mock())
        ui.progress = Mock()
        ui.progress.__getitem__ = Mock(return_value=0)
        ui.limit.get.return_value = '10'
        ui.filter_date.get.return_value = True
        ui.start_date.get.return_value = '2026-10-24'
        ui.output.get.return_value = str(self.base)
        ui.show_browser.get.return_value = False
        ui.incremental = Mock()
        ui.incremental.get.return_value = False
        ui.quality = Mock()
        ui.quality.get.return_value = '最高可用'
        ui.start([HOME])

    def send(self, status, url=HOME, **fields):
        data = dict(status=status, url=url, **fields)
        if not status.startswith('post_'):
            data['index'] = self.ui.links.index(url)
        self.ui.messages.put(('line', '@@EVENT ' + json.dumps(data)))

    def finish(self, code=1):
        self.ui.messages.put(('exit', code))
        while not self.ui.messages.empty():
            self.ui.poll()

    def fail_home(self, retries=None, missing=0, unknown=False):
        self.send('running')
        self.send('post_failed', ONE, platform='douyin', retryable=True, error='timeout')
        self.send('post_failed', TWO, platform='douyin', retryable=not unknown, error='unknown')
        stats = dict(total=3 + missing, listed=3, processed=3, success=1, downloaded=0,
                     skipped=1, failed=2, excluded=0, complete=not missing, missing=missing)
        extra = {} if retries is None else {'retry_urls': retries}
        self.send('partial' if missing else 'failed', author=stats, error='failed', **extra)
        self.finish()

    def test_complete_author_and_selected_children_retry_only_failed_posts(self):
        self.fail_home([ONE, TWO])
        ui = self.ui
        self.assertEqual(ui.failed, [ONE, TWO])
        self.assertEqual(ui.retry_plan(['0']), [ONE, TWO])
        self.assertEqual(ui.retry_plan(['2', '0', '1']), [TWO, ONE])
        ui.table.selected = ['1']
        ui.retry_selected()
        self.assertEqual(ui.links, [ONE])
        self.send('running', ONE)
        self.send('skipped', ONE)
        self.finish(0)
        self.assertEqual(ui.failed, [TWO])
        self.assertEqual(ui.failed_links('0'), [TWO])
        self.assertEqual(ui.row_stats['0']['skipped'], 2)
        ui.table.selected = ['0', '2']
        ui.retry_selected()
        self.assertEqual(ui.links, [TWO])
        self.send('running', TWO)
        self.send('done', TWO)
        self.finish(0)
        self.assertEqual(ui.table.set('0', 'status'), '已完成')
        self.assertEqual(ui.row_stats['0']['downloaded'], 1)
        self.assertEqual(ui.row_stats['0']['failed'], 0)
        self.assertFalse(ui.failed or ui.failed_works)

    def test_partial_rescans_once_and_keeps_unseen_failures(self):
        self.fail_home([HOME], missing=1)
        ui = self.ui
        self.assertEqual(ui.failed, [HOME])
        self.assertEqual(ui.retry_plan(['1', '0']), [HOME])
        self.assertEqual(ui.retry_plan(['1']), [ONE])
        ui.retry()
        self.assertEqual(ui.links, [HOME])
        self.send('running')
        self.send('post_result', ONE, result='skipped')
        self.send('done', author=dict(total=1, listed=1, processed=1, success=1, downloaded=0,
                                      skipped=1, failed=0, excluded=0, complete=True))
        self.finish(0)
        self.assertEqual(ui.failed_links(), [TWO])
        self.assertEqual(ui.failed, [TWO])

    def test_date_unknown_retains_scope_and_warns_on_copy(self):
        self.fail_home([HOME], unknown=True)
        ui = self.ui
        self.assertEqual(ui.failed, [HOME])
        ui.copy_failed_links()
        self.assertIn('日期未明', ui.transfer.set.call_args.args[0])
        ui.table.selected = ['2']
        ui.copy_selected_link()
        ui.root.clipboard_append.assert_called_with(TWO)
        self.assertIn('日期未明', ui.transfer.set.call_args.args[0])
        ui.filter_date.get.return_value = False
        ui.limit.get.return_value = '2'
        ui.retry_selected()
        self.assertEqual(ui.links, [HOME])
        args = ui.launch.call_args.args[0]
        self.assertEqual(args[args.index('--start-date') + 1], '2026-10-24')
        self.assertEqual(args[args.index('--max-posts') + 1], '10')
        self.send('running')
        self.send('post_result', TWO, result='filtered')
        self.finish(130)
        self.assertEqual(ui.failed_links(), [ONE])
        self.assertEqual(ui.failed, [HOME])
        ui.copy_failed_links()
        self.assertNotIn('日期未明', ui.transfer.set.call_args.args[0])

    def test_old_complete_event_and_stopped_child_retry(self):
        self.fail_home()
        ui = self.ui
        ui.retry()
        self.assertEqual(ui.links, [ONE, TWO])
        self.send('running', ONE)
        self.finish(130)
        self.assertEqual(ui.failed_links(), [ONE, TWO])
        self.assertEqual(ui.failed, [ONE, TWO])

    def test_old_date_unknown_event(self):
        self.fail_home(unknown=True)
        self.assertEqual(self.ui.failed, [HOME])

    def test_old_incomplete_event(self):
        self.fail_home(missing=1)
        self.assertEqual(self.ui.failed, [HOME])

    def test_previous_unknown_post_still_requires_a_single_rescan(self):
        self.fail_home([HOME], unknown=True)
        ui = self.ui
        ui.retry()
        self.send('running')
        self.send('post_failed', ONE, platform='douyin', retryable=True, error='timeout')
        self.send('failed', author=dict(total=1, listed=1, processed=1, success=0, downloaded=0,
                                        skipped=0, failed=1, excluded=0, complete=True),
                  error='failed', retry_urls=[ONE])
        self.finish()
        self.assertEqual(ui.failed, [HOME])
        self.assertEqual(ui.failed_links(), [ONE, TWO])

    def test_retry_keeps_independent_links_and_drops_resolved_children(self):
        direct = 'https://www.douyin.com/video/3'
        ui = self.ui
        ui.start([HOME, direct])
        self.send('running')
        self.send('post_failed', ONE, platform='douyin', retryable=True, error='timeout')
        self.send('failed', author=dict(total=1, listed=1, processed=1, success=0, downloaded=0,
                                        skipped=0, failed=1, excluded=0, complete=True),
                  error='failed', retry_urls=[ONE])
        self.send('running', direct)
        self.send('failed', direct, post_url=direct, error='timeout')
        self.finish()
        self.assertEqual(ui.failed, [ONE, direct])
        ui.table.selected = ['0']
        ui.retry_selected()
        self.send('running', ONE)
        self.send('done', ONE)
        self.finish(0)
        self.assertEqual(ui.failed, [direct])

    def test_large_start_and_post_events_do_not_scan_for_urls(self):
        ui = self.ui
        links = [f'https://www.douyin.com/video/{i}' for i in range(1000)]
        with patch.object(ui.table, 'set', wraps=ui.table.set) as read:
            ui.start(links)
            self.assertEqual(list(ui.url_rows), links)
            self.assertNotIn(HOME, ui.url_rows)
            self.assertEqual(list(ui.url_rows.values()), list(ui.event_items.values()))
            ui.start([HOME])
            self.send('running')
            for url in links:
                self.send('post_result', url, result='skipped')
            self.send('post_failed', ONE, platform='douyin', retryable=True, error='timeout')
            self.send('post_result', ONE, result='skipped')
            while not ui.messages.empty():
                ui.poll()
            self.assertFalse(any(call.args[1] == 'url' for call in read.call_args_list))
        self.assertEqual(list(ui.url_rows), [HOME, ONE])
        self.assertEqual(ui.table.set(ui.url_rows[ONE], 'status'), '已存在')
        self.assertFalse(ui.failed_works)

    def test_burst_logs_and_terminal_events_preserved(self):
        ui = self.ui
        ui.start([ONE, TWO])
        lines = [f'line {n}\n' for n in range(2500)]
        events = ['@@EVENT ' + json.dumps(dict(index=i, url=url, status=status)) + '\n'
                  for i, url in enumerate([ONE, TWO]) for status in ('running', 'done')]
        media = '@@MEDIA {"file":"file","bytes":1,"total":1,"speed":1}\n'
        data = ''.join(lines + events + [media])
        process = Mock(stdout=io.StringIO(data))
        process.wait.return_value = 0
        with patch('app.subprocess.Popen', return_value=process), patch('app.threading.Thread') as thread:
            App.launch(ui, ['downloader.py'])
            thread.call_args.kwargs['target']()
        self.assertEqual((ui.session_dir / 'run.log').read_text(encoding='utf-8'), data)
        with patch('app.time.monotonic', return_value=0):
            ui.poll()
            self.assertEqual(ui.root.after.call_args.args[0], 1)
            self.assertIs(ui.process, process)
            ui.poll()
            ui.poll()
        self.assertTrue(ui.messages.empty())
        self.assertEqual(ui.append_log.call_count, 3)
        self.assertEqual(''.join(c.args[0] for c in ui.append_log.call_args_list), ''.join(lines))
        self.assertIsNone(ui.process)
        self.assertEqual([row['status'] for row in ui.table.rows.values()], ['已完成', '已完成'])
        ui.progress.configure.assert_called_with(value=2)
        self.assertIn('日志已保存', ui.transfer.set.call_args.args[0])
