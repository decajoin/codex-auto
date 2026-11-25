#!/usr/bin/env python3
"""Config-driven Codex account window priming scheduler. No catch-up or account reservation."""
import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

import codex_auto as app

DEFAULT_TIMEZONE = 'Asia/Shanghai'


def parse_slot_time(raw):
    """Parse an integer hour (e.g. 7) or 'HH:MM' string (e.g. '08:30') into (hour, minute)."""
    if isinstance(raw, int):
        hour, minute = raw, 0
    elif isinstance(raw, str):
        text = raw.strip()
        if ':' in text:
            h_str, m_str = text.split(':', 1)
            hour, minute = int(h_str), int(m_str)
        else:
            hour, minute = int(text), 0
    else:
        raise ValueError(f'无效的定时槽位格式：{raw!r}')
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f'定时槽位超出范围：{raw!r}')
    return hour, minute


def load_schedule_config(cfg):
    sched = cfg.get('schedule') or {}
    zone = ZoneInfo(str(sched.get('timezone') or DEFAULT_TIMEZONE))
    raw_slots = sched.get('slots') or {}
    slots = {}
    for raw_name, times in raw_slots.items():
        name = app.resolve_account_name(raw_name, cfg)
        if name not in cfg['accounts']:
            raise ValueError(f'schedule.slots 中包含未在 accounts 定义的账号：{raw_name}')
        parsed = tuple(sorted({parse_slot_time(t) for t in (times or [])}))
        if parsed:
            slots[name] = parsed
    return zone, slots


def format_slots(slots):
    return {name: [f'{h:02d}:{m:02d}' for h, m in times] for name, times in slots.items()}


def due_slots(now, zone, slots):
    now = now.astimezone(zone)
    return [
        (name, f'{now:%Y-%m-%d}/{hour:02d}:{minute:02d}/{name}')
        for name, times in slots.items()
        for hour, minute in times
        if (hour, minute) == (now.hour, now.minute)
    ]


def upcoming(now, zone, slots, limit=8):
    now = now.astimezone(zone)
    items = []
    for day in (now.date(), now.date() + dt.timedelta(days=1)):
        for name, times in slots.items():
            for hour, minute in times:
                at = dt.datetime.combine(day, dt.time(hour, minute), zone)
                if at > now:
                    items.append(dict(account=name, at=at.isoformat()))
    return sorted(items, key=lambda s: s['at'])[:limit]


def invoke(name, store, settings_path):
    command = [sys.executable, str(app.ROOT / 'codex_auto.py'), 'prime',
               '--account', name, '--settings', str(Path(settings_path).resolve()),
               '--state-dir', str(store.path.resolve())]
    proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=180)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
        return dict(exit_code=124, reason='操作超时；不补跑、不重试')
    try:
        result = json.loads(out)
        reason = result['reason']
    except (ValueError, KeyError):
        reason = '命令未返回有效状态；不补跑、不重试'
    return dict(exit_code=proc.returncode, reason=reason)


def tick(now, store, *, zone, slots, settings_path=app.ROOT / 'settings.json', runner=None):
    results = []
    for name, slot in due_slots(now, zone, slots):
        # Claim before launching, so crashes and repeated ticks cannot resend.
        with store.transaction() as data:
            ledger = data.setdefault('schedule_slots', {})
            if slot in ledger:
                continue
            cutoff = (now.astimezone(zone).date() - dt.timedelta(days=14)).isoformat()
            data['schedule_slots'] = {k: v for k, v in ledger.items() if k[:10] >= cutoff}
            data['schedule_slots'][slot] = dict(status='attempted', account=name)
        try:
            result = runner(name, store) if runner is not None else invoke(name, store, settings_path)
        except Exception as exc:
            result = dict(exit_code=2, reason='执行异常：' + type(exc).__name__)
        with store.transaction() as data:
            data['schedule_slots'][slot].update(status='finished', **result)
        event = dict(event='schedule_slot', slot=slot, account=name, **result)
        store.log(event)
        results.append(event)
    return results


def process_info(store):
    try:
        info = json.loads((store.path / 'schedule-process.json').read_text())
        key = app.process_key(info['pid'])
        return info if key is not None and key == info['process_key'] else None
    except (OSError, ValueError, KeyError):
        return None


def run(store, settings_path):
    cfg = app.load_settings(settings_path)
    zone, slots = load_schedule_config(cfg)
    with (store.path / 'schedule-daemon.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('定时进程已运行') from None
        stopping = False

        def stop(*_):
            nonlocal stopping
            stopping = True

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        info = dict(pid=os.getpid(), process_key=app.process_key(os.getpid()),
                    started_at=dt.datetime.now(zone).isoformat(),
                    settings=str(Path(settings_path).resolve()))
        path = store.path / 'schedule-process.json'
        temp = path.with_suffix('.tmp')
        temp.write_text(json.dumps(info))
        temp.chmod(0o600)
        os.replace(temp, path)
        store.log(dict(event='schedule_started', **info))
        try:
            while not stopping:
                with contextlib.suppress(ValueError, OSError):
                    cfg = app.load_settings(settings_path)
                    zone, slots = load_schedule_config(cfg)
                tick(dt.datetime.now(zone), store, zone=zone, slots=slots, settings_path=settings_path)
                time.sleep(5)
        finally:
            path.unlink(missing_ok=True)
            store.log(dict(event='schedule_stopped', pid=os.getpid()))


def main():
    parser = argparse.ArgumentParser(description='按 settings.json 固定时间启动 Codex 多账号窗口，不补跑。')
    parser.add_argument('command', choices=['start', 'stop', 'status', 'run', 'check'])
    parser.add_argument('--settings', default=str(app.ROOT / 'settings.json'))
    parser.add_argument('--state-dir', default=str(app.ROOT / '.state'))
    args = parser.parse_args()
    store = app.Store(args.state_dir)
    if args.command == 'run':
        run(store, args.settings)
        return
    cfg = app.load_settings(args.settings)
    zone, slots = load_schedule_config(cfg)
    info = process_info(store)
    if args.command == 'start' and not info:
        with (store.path / 'schedule-daemon.log').open('ab') as log:
            proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'run',
                                     '--settings', str(Path(args.settings).resolve()),
                                     '--state-dir', str(store.path.resolve())],
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                    start_new_session=True, close_fds=True)
        for _ in range(40):
            info = process_info(store)
            if info:
                break
            if proc.poll() is not None:
                raise ValueError('定时进程启动失败，请查看 schedule-daemon.log')
            time.sleep(0.05)
        if not info:
            raise ValueError('定时进程未报告就绪，请查看日志')
    elif args.command == 'stop' and info:
        os.kill(info['pid'], signal.SIGTERM)
        print('已请求停止；若当前正在发请求，将等待该操作结束。')
        return
    now = dt.datetime.now(zone)
    with store.transaction() as data:
        recent = dict(sorted(data.get('schedule_slots', {}).items())[-11:])
    print(json.dumps(dict(running=bool(info), process=info, timezone=str(zone),
                          schedule=format_slots(slots), next=upcoming(now, zone, slots), recent=recent,
                          due_now=due_slots(now, zone, slots),
                          note='check/status 只查看；修改 settings.json 的 schedule.slots 即可增删账号或调整时点'),
                     ensure_ascii=False, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError) as exc:
        print('codex-window-schedule：' + str(exc), file=sys.stderr)
        sys.exit(2)
