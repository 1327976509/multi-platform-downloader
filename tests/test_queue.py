"""Desktop resume queue tests. No browser, network or user state required."""
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock

import queue_store
import queue_ui


HOME = 'https://www.douyin.com/user/test'
ONE, TWO, THREE = [f'https://www.douyin.com/video/{i}' for i in range(1, 4)]


class QueueTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / 'state'
        self.session = self.state / 'first'
        self.options = dict(output=temp.name, limit=7, start_date='2026-10-24', quality='720',
                            incremental=True, show_browser=False, repairs={THREE: ['3.mp4']})

    def test_missing_state_is_read_only(self):
        self.assertEqual(queue_store.pending_count(self.state), 0)
        self.assertEqual(queue_store.list_pending(self.state), [])
        self.assertEqual(queue_store.load(self.state, 'first'), ([], {}))
        with closing(queue_store.Writer(None)) as writer:
            writer.finish_item(0, [])
        self.assertFalse(self.state.exists())

    def test_process_exit_recovers_committed_progress_and_untouched_input(self):
        queue_store.begin(self.session, [ONE, HOME, THREE], self.options)
        script = ('import os, sys, queue_store; writer = queue_store.Writer(sys.argv[1]); '
                  'writer.finish_item(0, []); writer.finish_item(1, sys.argv[2:]); os._exit(17)')
        process = subprocess.run([sys.executable, '-B', '-c', script, str(self.session), TWO, TWO],
                                 cwd=Path(queue_store.__file__).parent, timeout=30)
        self.assertEqual(process.returncode, 17)
        self.assertEqual(queue_store.load(self.state, 'first'), ([TWO, THREE], self.options))
        batches = queue_store.list_pending(self.state)
        self.assertEqual([(b['id'], b['count'], b['failed']) for b in batches], [('first', 2, 1)])
        with closing(sqlite3.connect(self.state / queue_store.DATABASE)) as db:
            self.assertEqual(db.execute('PRAGMA auto_vacuum').fetchone(), (2,))
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))

    def test_failure_to_save_rolls_back_whole_input(self):
        queue_store.begin(self.session, [HOME], self.options)
        with closing(queue_store.Writer(self.session)) as writer:
            with self.assertRaises(sqlite3.IntegrityError):
                writer.finish_item(0, [ONE, None])
            self.assertEqual(queue_store.load(self.state, 'first')[0], [HOME])
            writer.finish_item(0, [TWO, ONE])
            writer.finish_item(0, [])
        self.assertEqual(queue_store.load(self.state, 'first')[0], [TWO, ONE])

    def test_direct_success_resolves_failed_post_and_empty_queue_disappears(self):
        queue_store.begin(self.session, [HOME, ONE], self.options)
        with closing(queue_store.Writer(self.session)) as writer:
            writer.finish_item(0, [ONE])
            self.assertEqual(queue_store.load(self.state, 'first')[0], [ONE])
            writer.finish_item(1, [])
        self.assertEqual(queue_store.pending_count(self.state), 0)
        self.assertEqual(queue_store.list_pending(self.state), [])

    def test_selected_retry_transfers_only_started_links(self):
        queue_store.begin(self.session, [HOME], self.options)
        with closing(queue_store.Writer(self.session)) as writer:
            writer.finish_item(0, [ONE, TWO])
        queue_store.begin(self.state / 'second', [TWO], self.options)
        queue_store.consume(self.state, ['first'], [TWO])
        self.assertEqual(queue_store.pending_count(self.state), 2)
        self.assertEqual(queue_store.load(self.state, 'first')[0], [ONE])
        self.assertEqual(queue_store.load(self.state, 'second')[0], [TWO])
        queue_store.consume(self.state, ['first', 'second'], [ONE, TWO])
        self.assertEqual(queue_store.pending_count(self.state), 0)

    def test_manual_resume_keeps_old_batch_until_start_succeeds(self):
        queue_store.begin(self.session, [HOME, THREE], self.options)
        app = Mock()
        app.start.return_value = False
        self.assertFalse(queue_ui._resume(app, self.state, 'first'))
        self.assertEqual(queue_store.pending_count(self.state), 1)
        app.start.assert_called_once_with([HOME, THREE], resume=self.options)
        app.start.return_value = True
        self.assertTrue(queue_ui._resume(app, self.state, 'first'))
        self.assertEqual(queue_store.pending_count(self.state), 0)
        app.filter_date.set.assert_not_called()
        text = queue_ui._conditions(self.options)
        for phrase in ('720P', '2026-10-24', '7', '增量更新', '修复任务', self.options['output']):
            self.assertIn(phrase, text)
