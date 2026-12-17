"""Read-only history tests. All receipts and media are synthetic and temporary."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from common import find_ffmpeg
from library_ui import LibraryWindow, repair_plan
from media_library import BAD, DEEP, DUP, ERROR, EXTERNAL, OK, ScanCancelled, scan


URL = 'https://www.douyin.com/video/123456'


class LibraryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.folder = self.root / '.completed'
        self.folder.mkdir()

    def receipt(self, files, url=URL, **options):
        name = hashlib.sha256((url + options.get('quality', '')).encode()).hexdigest()
        path = self.folder / (name + '.json')
        path.write_text(json.dumps({'url': url, 'files': [(str(p), n) for p, n in files],
                                    **options}), encoding='utf-8')
        return path.stem

    def test_old_and_new_receipts_selection_and_size(self):
        a = self.root / 'a.jpg'
        a.write_bytes(b'example')
        first = self.receipt([(a, 7)])
        second = self.receipt([(a, 9)], quality='1080', saved_at=1700000000)
        [old] = scan(self.root, selected={first})
        self.assertEqual(old.status, OK)
        self.assertTrue(old.saved)
        [new] = scan(self.root, selected={second})
        self.assertEqual(new.status, BAD)
        self.assertIn('2023', new.saved)
        self.assertEqual(repair_plan([old, new]), ({URL: [str(a)]}, '1080'))

    def test_missing_live_and_still_pair(self):
        a = self.root / 'post-01a.jpg'
        live = self.root / 'post-01b-live.mp4'
        orphan = self.root / 'post-03b-live.mp4'
        a.write_bytes(b'x')
        orphan.write_bytes(b'old')
        self.receipt([(a, 1), (live, 1024), (orphan, 3)])
        [record] = scan(self.root)
        self.assertEqual(record.status, BAD)
        self.assertEqual(record.damaged, [str(live)])
        for hint in ['缺少实况视频', '编号缺口 2', '实况静图']:
            self.assertIn(hint, '\n'.join(record.notes))

    def test_gap_only_requires_relisting(self):
        img = self.root / 'post-02a.jpg'
        img.write_bytes(b'old')
        self.receipt([(img, 3)])
        self.assertEqual(repair_plan(list(scan(self.root))), ({URL: []}, 'best'))

    def test_external_and_broken_records_never_repair(self):
        self.receipt([(self.root.parent / 'elsewhere.jpg', 1)])
        (self.folder / 'invalid.json').write_text('{', encoding='utf-8')
        with patch('media_library._decode', side_effect=AssertionError('outside root')):
            records = list(scan(self.root, 'deep'))
        self.assertEqual({r.status for r in records}, {EXTERNAL, ERROR})
        with self.assertRaises(ValueError):
            repair_plan(records)

    def test_different_qualities_require_separate_batches(self):
        self.receipt([(self.root / 'a.jpg', 7)])
        self.receipt([(self.root / 'b.jpg', 7)], quality='720')
        with self.assertRaisesRegex(ValueError, '相同画质'):
            repair_plan(list(scan(self.root)))

    def test_changing_output_directory_blocks_old_repairs(self):
        window = LibraryWindow.__new__(LibraryWindow)
        window.running = False
        window.app, window.message = Mock(process=None), Mock()
        window.directory = self.root
        window.app.output.get.return_value = str(self.root / 'new_location')
        window.repair_selected()
        window.app.start.assert_not_called()
        self.assertIn('变更', window.message.set.call_args.args[0])

    def test_duplicate_report_includes_renames_only_if_bytes_match(self):
        original = self.root / 'a.jpg'
        second = self.root / 'sub' / 'renamed.png'
        second.parent.mkdir()
        original.write_bytes(b'abc')
        second.write_bytes(b'abc')
        (self.root / 'unrelated.jpg').write_bytes(b'xyz')
        (self.root / 'incomplete.jpg.part').write_bytes(b'abc')
        self.receipt([(original, 3)])
        [group] = scan(self.root, 'duplicates')
        self.assertEqual(group.status, DUP)
        self.assertEqual(set(group.files), {original, second})
        self.assertEqual(original.read_bytes(), second.read_bytes())

    def test_deep_decode_detects_same_size_damage(self):
        ff = find_ffmpeg()
        if not ff:
            self.skipTest('ffmpeg unavailable')
        video = self.root / 'sample.mp4'
        subprocess.run([ff, '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                        'color=c=red:s=32x32:r=10:d=0.5', '-c:v', 'libx264', str(video)],
                       check=True, capture_output=True, timeout=25,
                       creationflags=0x08000000 if os.name == 'nt' else 0)
        size = video.stat().st_size
        self.receipt([(video, size)])
        [r] = scan(self.root, 'deep')
        self.assertEqual(r.status, DEEP, r.notes)
        video.write_bytes(bytes(size))
        self.assertEqual(next(scan(self.root)).status, OK)
        [r] = scan(self.root, 'deep')
        self.assertEqual(r.status, BAD)
        self.assertEqual(repair_plan([r]), ({URL: [str(video)]}, 'best'))

    def test_cancellation(self):
        stop = threading.Event()
        stop.set()
        with self.assertRaises(ScanCancelled):
            list(scan(self.root, 'duplicates', stop))
