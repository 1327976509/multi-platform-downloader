"""Local, read-only receipt checks and duplicate detection."""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from threading import Event

from common import PLATFORMS, find_ffmpeg, platform_for, numbering_issues


MEDIA = {'.jpg', '.jpeg', '.png', '.webp', '.bmp', '.gif', '.avif', '.mp4', '.mov', '.mkv', '.webm'}
OK, DEEP, BAD, EXTERNAL, ERROR, DUP = '大小相符', '解码通过', '需补下', '目录外', '未核实', '重复文件'


@dataclass
class Record:
    url: str
    files: list[Path]
    status: str = OK
    platform: str = ''
    saved: str = ''
    quality: str = ''
    notes: list[str] = field(default_factory=list)
    damaged: list[str] = field(default_factory=list)
    size: int = 0
    receipt_id: str = ''

    def problem(self, reason, path=None):
        self.status = BAD
        self.notes.append(reason)
        if path is not None:
            self.damaged.append(str(path))


class ScanCancelled(Exception):
    pass


def _check(stop):
    if stop.is_set():
        raise ScanCancelled


def _local(root, path):
    # Reject old absolute roots before resolving them (they may be offline shares).
    return (path.is_absolute() and path.is_relative_to(root) and '..' not in path.parts
            and path.resolve().is_relative_to(root))


def _decode(path, ffmpeg, stop):
    # Force a media-only demuxer allowlist. Do not accept remote URLs/playlists.
    command = [ffmpeg, '-nostdin', '-v', 'error', '-xerror', '-abort_on', 'empty_output',
               '-protocol_whitelist', 'file', '-format_whitelist',
               'mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,image2,jpeg_pipe,png_pipe,bmp_pipe,webp_pipe,gif',
               '-threads', '2', '-i', str(path), '-map', '0:v:0', '-map', '0:a?', '-f', 'null', '-']
    with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                          creationflags=0x08000000 if os.name == 'nt' else 0) as proc:
        try:
            while True:
                _check(stop)
                try:
                    _, error = proc.communicate(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
    if proc.returncode or error.strip():
        return error.decode('utf-8', 'replace').strip()[-180:] or '无法解码'
    return ''


def read_record(root, receipt, stop, ffmpeg=''):
    try:
        if not _local(root, receipt):
            return Record('', [], EXTERNAL, notes=['回执指向目录外，未读取'])
        data = json.loads(receipt.read_text(encoding='utf-8'))
        url = data['url']
        if not isinstance(url, str) or re.search(r'\s', url):
            raise ValueError('作品链接不正确')
        platform = PLATFORMS[platform_for(url)]
        files = data['files']
        if not isinstance(files, list) or not files:
            raise ValueError('缺少媒体记录')
        paths = []
        for name, size in files:
            if not isinstance(name, str) or type(size) is not int or size < 0:
                raise ValueError('媒体路径或大小不正确')
            paths.append(Path(name))
        timestamp = data.get('saved_at') or receipt.stat().st_mtime
        saved = datetime.fromtimestamp(float(timestamp)).strftime('%Y-%m-%d %H:%M')
        record = Record(url, paths, platform=platform, saved=saved, quality=str(data.get('quality') or ''))
        record.size = sum(n for _, n in files)
        if not all(_local(root, path) for path in paths):
            record.status = EXTERNAL
            record.notes.append('可能已迁移，原路径在当前目录外，未检查文件')
            return record
        for reason in numbering_issues(record.files):
            record.problem(reason)
        for path, (_, expected) in zip(paths, files):
            _check(stop)
            try:
                info = path.stat()
                if not stat.S_ISREG(info.st_mode):
                    raise OSError('不是普通文件')
                if not info.st_size or info.st_size != expected:
                    record.problem(f'大小异常 {path.name}（实际 {info.st_size}，记录 {expected} 字节）', path)
                elif ffmpeg and (error := _decode(path, ffmpeg, stop)):
                    record.problem(f'解码异常 {path.name} · {error}', path)
            except FileNotFoundError:
                kind = '实况视频' if path.stem.endswith('-live') else '封面' if path.stem.endswith('-cover') else '文件'
                record.problem(f'缺少{kind} {path.name}', path)
            except OSError as exc:
                record.notes.append(f'无法检查 {path.name} · {exc}')
                if record.status == OK:
                    record.status = ERROR
        if ffmpeg and record.status == OK:
            record.status = DEEP
        return record
    except (KeyError, OSError, TypeError, ValueError, OverflowError, RuntimeError) as exc:
        return Record('', [], ERROR, notes=[f'回执异常 {receipt.name} · {exc}'])


def _hash(path, stop):
    digest = hashlib.sha256()
    with path.open('rb') as f:
        while chunk := f.read(1024 * 1024):
            _check(stop)
            digest.update(chunk)
    return digest.digest()


def duplicate_groups(root, stop, progress):
    """Size shortlist, then stream SHA-256 for candidates only. Never move or delete media."""
    sizes = defaultdict(list)
    errors = []

    def failed(exc):
        errors.append(str(exc))

    for folder, dirs, names in os.walk(root, onerror=failed):
        _check(stop)
        base = Path(folder)
        for name in dirs[:]:
            child = base / name
            try:
                attrs = getattr(child.lstat(), 'st_file_attributes', 0)
                if (name == '.completed' or child.is_symlink() or
                        attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT or not _local(root, child)):
                    dirs.remove(name)
            except OSError as exc:
                dirs.remove(name)
                failed(exc)
        for name in names:
            _check(stop)
            path = base / name
            if path.suffix.lower() not in MEDIA or name.endswith(('.merging.mp4', '.compat.mp4')):
                continue
            try:
                if path.is_symlink() or not _local(root, path):
                    continue
                s = path.stat()
                if stat.S_ISREG(s.st_mode) and s.st_size:
                    sizes[s.st_size].append(path)
            except OSError as exc:
                failed(exc)
    total = sum(len(paths) for paths in sizes.values() if len(paths) > 1)
    current = 0
    for size, candidates in sizes.items():
        if len(candidates) < 2:
            continue
        groups = defaultdict(list)
        for p in candidates:
            _check(stop)
            current += 1
            progress(f'比对文件内容 {current}/{total} · {p.name}')
            try:
                groups[_hash(p, stop)].append(p)
            except OSError as exc:
                failed(exc)
        for digest, paths in groups.items():
            if len(paths) > 1:
                yield Record('', paths, DUP, platform='相同内容', size=size,
                             notes=[f'每份 {size:,} 字节 · SHA-256 {digest.hex()}'])
    if errors:
        yield Record('', [], ERROR, notes=[f'{len(errors)} 处无法读取', *errors[:20]])


def scan(directory, mode='quick', stop=None, progress=lambda _: None, selected=None):
    root = Path(directory).expanduser().resolve()
    stop = stop or Event()
    _check(stop)
    if mode == 'duplicates':
        progress('正在按大小筛选媒体文件…')
        yield from duplicate_groups(root, stop, progress)
        return
    folder = root / '.completed'
    if not _local(root, folder):
        raise ValueError('记录目录指向当前保存位置以外')
    ffmpeg = find_ffmpeg() if mode == 'deep' else ''
    if mode == 'deep' and not ffmpeg:
        raise RuntimeError('未找到 ffmpeg，无法解码检查')
    items = [p for p in folder.glob('*.json') if selected is None or p.stem in selected]
    for i, receipt in enumerate(items, 1):
        _check(stop)
        progress(f'{"解码检查" if ffmpeg else "核对记录"} {i}/{len(items)}')
        row = read_record(root, receipt, stop, ffmpeg)
        row.receipt_id = receipt.stem
        yield row
