"""Estimate the active transfers separately from the remaining work in the queue."""
import time


def duration_text(seconds):
    seconds = max(1, round(seconds))
    if seconds < 60:
        return f'{seconds} 秒'
    if seconds < 3600:
        return f'{seconds // 60} 分 {seconds % 60} 秒'
    return f'{seconds // 3600} 时 {seconds // 60 % 60} 分'


class TransferMeter:
    def __init__(self):
        self.active = {}
        self.started = time.monotonic()
        self.paused_at = None
        self.index = self.total = 0
        self.fraction = 0

    def pause(self, value):
        now = time.monotonic()
        if value and self.paused_at is None:
            self.paused_at = now
        elif not value and self.paused_at is not None:
            self.started += now - self.paused_at
            self.paused_at = None

    def next_link(self, index, total):
        self.index, self.total = index, total
        self.active.clear()
        self.fraction = 0

    def author(self, stats):
        if stats.get('total_known') and stats['total'] and not stats.get('limited'):
            done = stats['processed'] + stats['excluded'] + stats.get('known', 0)
            self.fraction = min(1, done / stats['total'])

    def update(self, event):
        name = event['file']
        now = event.get('at', time.monotonic())
        if event.get('finished'):
            self.active.pop(name, None)
        else:
            self.active[name] = event
        live = list(self.active.values())
        speed = sum(e['speed'] for e in live if now - e.get('at', now) < 6)
        if not live:
            parts = ['本次传输中断' if event.get('failed') else '文件已传完']
        else:
            parts = [f'{len(live)} 个传输 · 合计 {speed / 1048576:.2f} MB/s']
            if all(e['total'] for e in live):
                total = sum(e['total'] for e in live)
                done = sum(e['bytes'] for e in live)
                parts.append(f'在传文件 {done/total:.0%}')
                if speed and done < total:
                    parts.append('在传剩余约 ' + duration_text((total - done) / speed))
        progress = self.index + self.fraction
        elapsed = (self.paused_at or time.monotonic()) - self.started
        if 0 < progress < self.total and elapsed >= 3:
            parts.append('队列预计剩余 ' + duration_text(elapsed * (self.total - progress) / progress))
        parts.append(name[:38])
        return ' · '.join(parts)
