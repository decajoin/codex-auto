#!/usr/bin/env python3
"""Local Codex multi-account scheduler. Python 3.11+, standard library only."""
import argparse
import asyncio
import base64
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import tomllib
import uuid

ROOT = Path(__file__).resolve().parent
PRIME_PROMPT = "Do not use any tools. Reply only OK."


def resolve_path(raw, *, base=ROOT):
    if not raw:
        return ''
    text = os.path.expandvars(os.path.expanduser(str(raw)))
    p = Path(text)
    if not p.is_absolute():
        p = (base / p).resolve()
    return str(p)


def normalize_config(raw, *, base=ROOT):
    cfg = dict(raw)
    if not isinstance(cfg.get('accounts'), dict) or not cfg['accounts']:
        raise ValueError('settings.json 必须至少配置一个 accounts 账号。')
    binary = str(cfg.get('binary', 'codex'))
    cfg['binary'] = resolve_path(binary, base=base) if ('/' in binary or binary.startswith('~')) else binary
    if cfg.get('sqlite_home'):
        cfg['sqlite_home'] = resolve_path(cfg['sqlite_home'], base=base)
    cfg.setdefault('model', 'gpt-6.1-sol')
    cfg.setdefault('effort', 'medium')
    cfg.setdefault('min_remaining_percent', 5)
    cfg.setdefault('refresh_priority_minutes', 60)
    cfg.setdefault('busy_penalty', 20)
    cfg.setdefault('query_timeout_seconds', 30)

    accounts = {}
    for name, acct in cfg['accounts'].items():
        if not isinstance(acct, dict) or not acct.get('home'):
            raise ValueError(f'账号 {name} 缺少 home 路径配置。')
        item = dict(acct)
        item['home'] = resolve_path(acct['home'], base=base)
        item.setdefault('weight', 1.0)
        accounts[name] = item
    cfg['accounts'] = accounts
    return cfg


def load_settings(path):
    cfg_path = Path(path)
    if not cfg_path.is_file():
        raise ValueError(
            f'未找到配置文件 {cfg_path}；请先复制 settings.example.json 为 settings.json 并填写账号配置。'
        )
    return normalize_config(json.loads(cfg_path.read_text(encoding='utf-8')), base=cfg_path.resolve().parent)


def display_account(name, cfg=None):
    if not name:
        return ''
    if cfg and name in cfg.get('accounts', {}):
        label = cfg['accounts'][name].get('label')
        if label:
            return str(label)
    return name


def resolve_account_name(raw, cfg):
    if not raw:
        return None
    accounts = cfg.get('accounts', {})
    if raw in accounts:
        return raw
    for name, acct in accounts.items():
        if acct.get('label') == raw:
            return name
        if raw in (acct.get('aliases') or []):
            return name
    return raw


def environment(home):
    env = dict(os.environ, CODEX_HOME=home)
    for key in ('OPENAI_API_KEY', 'CODEX_API_KEY', 'OPENAI_BASE_URL'):
        env.pop(key, None)
    return env


def fingerprint(account, user):
    return hashlib.sha256(json.dumps([account, user]).encode()).hexdigest()[:16]


def identity(home):
    auth = json.loads((Path(home) / 'auth.json').read_text())
    if auth.get('auth_mode') != 'chatgpt':
        raise ValueError('需要 ChatGPT 登录')
    account = (auth.get('tokens') or {}).get('account_id')
    if not account:
        raise ValueError('缺少账号标识')
    # Decode locally only for identity matching, never as authentication verification.
    token = auth['tokens']['id_token'].split('.')[1]
    claims = json.loads(base64.urlsafe_b64decode(token + '=' * (-len(token) % 4)))
    user = claims.get('https://api.openai.com/auth', {}).get('chatgpt_user_id')
    if not user:
        raise ValueError('缺少用户标识')
    return fingerprint(account, user)


async def app_request(cfg, home, method, params=None, overrides=()):
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            cfg['binary'], 'app-server', '--stdio', *overrides,
            env=environment(home), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)

        async def send(value):
            proc.stdin.write((json.dumps(value) + '\n').encode())
            await proc.stdin.drain()

        async def request(ident, method, params=None):
            msg = dict(id=ident, method=method)
            if params is not None:
                msg['params'] = params
            await send(msg)
            while True:
                line = await proc.stdout.readline()
                if not line:
                    raise RuntimeError('App Server 提前退出')
                reply = json.loads(line)
                if reply.get('id') == ident:
                    if 'error' in reply:
                        raise RuntimeError('接口错误 ' + str(reply['error'].get('code')))
                    return reply['result']

        async with asyncio.timeout(cfg['query_timeout_seconds']):
            await request(1, 'initialize', {'clientInfo': {'name': 'codex_auto', 'version': '0.1.0'}})
            await send({'method': 'initialized'})
            return await request(2, method, params)
    finally:
        if proc and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 3)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()


async def query(name, account, cfg):
    try:
        fp = identity(account['home'])
        limits = await app_request(cfg, account['home'], 'account/rateLimits/read')
        # Only retain quota fields; never persist credentials or account email.
        bucket = (limits.get('rateLimitsByLimitId') or {}).get('codex') or limits.get('rateLimits') or {}
        now = time.time()
        windows = []
        for key in ('primary', 'secondary'):
            w = bucket.get(key)
            if not w or not isinstance(w.get('usedPercent'), (int, float)):
                continue
            reset = w.get('resetsAt')
            windows.append(dict(window=key, remaining=max(0, 100 - w['usedPercent']),
                                duration_mins=w.get('windowDurationMins'), resets_at=reset,
                                reset_in_mins=(reset - now) / 60 if reset else None))
        eligible = bool(windows) and all(w['remaining'] > cfg['min_remaining_percent'] for w in windows)
        # An expired snapshot is not proof that the server restored the allowance.
        stale = any(w['reset_in_mins'] is not None and w['reset_in_mins'] < 0 for w in windows)
        eligible = eligible and not stale and not bucket.get('rateLimitReachedType')
        return dict(account=name, display_name=display_account(name, cfg), fingerprint=fp, ok=True, plan=bucket.get('planType'),
                    windows=windows, eligible=eligible,
                    reason='可用' if eligible else '额度不足、数据过期或服务端已标记限额')
    except Exception as exc:
        # Avoid logging arbitrary exception messages containing server data.
        return dict(account=name, display_name=display_account(name, cfg), ok=False, eligible=False, windows=[], reason='查询失败：' + type(exc).__name__)


async def query_all(cfg):
    return await asyncio.gather(*(query(n, a, cfg) for n, a in cfg['accounts'].items()))


def process_key(pid):
    try:
        # PID reuse must not leave a stale task reservation looking alive.
        stat = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        if stat[0] == 'Z':
            return None
        return stat[19]
    except (OSError, IndexError):
        return None


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)

    @contextlib.contextmanager
    def transaction(self):
        with (self.path / 'state.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            p = self.path / 'state.json'
            data = json.loads(p.read_text()) if p.exists() else dict(sessions={}, active={})
            data.setdefault('sessions', {})
            data.setdefault('active', {})
            data['active'] = {
                k: v for k, v in data['active'].items()
                if (process_key(v['pid']) is not None and process_key(v['pid']) == v['process_key'])
                or (v.get('child_pid') and process_key(v['child_pid']) is not None
                    and process_key(v['child_pid']) == v.get('child_key'))
            }
            yield data
            temp = self.path / ('state.' + uuid.uuid4().hex + '.tmp')
            temp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
            temp.chmod(0o600)
            os.replace(temp, p)

    def log(self, event):
        # One append under the same state lock; no prompt or model response is logged.
        with (self.path / 'state.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with (self.path / 'events.jsonl').open('a') as out:
                out.write(json.dumps(dict(time=dt.datetime.now().astimezone().isoformat(), **event), ensure_ascii=False) + '\n')


def choose(rows, cfg, active, preferred=None, exclude=None, forced=None):
    candidates = []
    for row in rows:
        if not row['eligible'] or row['account'] == exclude:
            continue
        if forced and row['account'] != forced:
            continue
        headroom = min(w['remaining'] for w in row['windows'])
        horizon = cfg['refresh_priority_minutes']
        urgency = max((w['remaining'] * (1 - w['reset_in_mins'] / horizon)
                       for w in row['windows'] if w['reset_in_mins'] is not None
                       and 0 < w['reset_in_mins'] < horizon), default=0)
        busy = sum(a['account'] == row['account'] for a in active.values())
        # Weight is user configurable; no invented Plus/Team capacity conversion.
        score = (headroom + urgency) * cfg['accounts'][row['account']].get('weight', 1) - busy * cfg['busy_penalty']
        candidates.append(dict(row, score=round(score, 2), busy=busy, urgency=round(urgency, 2)))
    if not candidates:
        raise ValueError('没有可用账号；运行 codex-auto status 查看额度和刷新时间。')
    retained = next((r for r in candidates if r['account'] == preferred), None)
    selected = retained or max(candidates, key=lambda r: r['score'])
    if forced:
        reason = '手动指定账号，已确认额度可用'
    elif retained:
        reason = '原账号额度充足，保留会话归属'
    else:
        reason = f"综合评分 {selected['score']}，刷新优先分 {selected['urgency']}，运行任务 {selected['busy']}"
    return selected, reason


def threads(cfg, *, titles=False):
    db = Path(cfg['sqlite_home']) / 'state_5.sqlite'
    with sqlite3.connect(db.as_uri() + '?mode=ro', uri=True, timeout=3) as conn:
        conn.row_factory = sqlite3.Row
        title = ",coalesce(nullif(name,''),title) AS title" if titles else ''
        visible = " AND lower(trim(coalesce(nullif(name,''),title,''))) != lower(?)" if titles else ""
        return {r['id']: dict(r) for r in conn.execute(
            f'SELECT id,cwd,model,reasoning_effort,updated_at,creator_account_id,creator_user_id{title} FROM threads WHERE archived=0{visible}',
            (PRIME_PROMPT,) if titles else ())}


def format_quota_row(row, cfg=None, width=8):
    windows = []
    for w in row['windows']:
        reset = dt.datetime.fromtimestamp(w['resets_at']).astimezone().strftime('%m-%d %H:%M') if w['resets_at'] else '?'
        windows.append(f"{w['duration_mins']} 分钟窗：剩余 {w['remaining']:g}%，刷新 {reset}")
    return f"{display_account(row['account'], cfg):{width}} {row.get('plan') or '?':5} {'；'.join(windows)} [{row['reason']}]"


def print_quota_rows(rows, file, cfg=None):
    width = max((len(display_account(r['account'], cfg)) for r in rows), default=8)
    width = max(width, 8)
    for row in rows:
        print(format_quota_row(row, cfg=cfg, width=width), file=file)


_PICK_EOF = object()


def _account_row_tags(row, *, current_account, suggested_account, active):
    acct = row['account']
    tags = []
    if acct == current_account:
        tags.append('当前')
    if acct == suggested_account:
        tags.append('建议换号' if current_account and acct != current_account else '推荐')
    busy = sum(a.get('account') == acct for a in active.values())
    if busy:
        tags.append(f'运行中 {busy}')
    return (' ' + ' '.join(f'[{t}]' for t in tags)) if tags else ''


def pick_account(quotas, cfg, active, *, current_account=None, session_title='', use_fzf=False, status_view=False):
    row_by_account = {r['account']: r for r in quotas}
    eligible_accounts = [r['account'] for r in quotas if r.get('ok', True) and r.get('eligible')]
    width = max((len(display_account(r['account'], cfg)) for r in quotas), default=8)
    width = max(width, 8)
    suggested_account = None
    if current_account:
        with contextlib.suppress(ValueError):
            suggested_account = choose(quotas, cfg, active, exclude=current_account)[0]['account']
    else:
        with contextlib.suppress(ValueError):
            suggested_account = choose(quotas, cfg, active)[0]['account']

    if use_fzf and not status_view:
        if not eligible_accounts:
            print_quota_rows(quotas, sys.stderr, cfg)
            print('暂无可用账号。', file=sys.stderr)
            print('按回车返回会话列表', file=sys.stderr, flush=True)
            return _PICK_EOF if not sys.stdin.readline() else None

        candidates = []
        for row in quotas:
            label = format_quota_row(row, cfg=cfg, width=width) + _account_row_tags(
                row, current_account=current_account, suggested_account=suggested_account, active=active)
            clean_label = ''.join(c if c.isprintable() else ' ' for c in label)
            candidates.append(f"{clean_label}\t{row['account']}")

        title_short = ' '.join((session_title or '无标题').split())[:40]
        cur_disp = display_account(current_account, cfg) or '未知'
        header = (f'选择恢复账号（当前：{cur_disp}）｜ {title_short}\n'
                  '↑↓ 选择   Enter 确认恢复   Esc 返回会话列表')
        prompt = '选择账号 › '
        while True:
            result = subprocess.run([
                'fzf', '--sync', '--layout=reverse', '--border=rounded', '--info=inline',
                '--prompt=' + prompt, '--pointer=▸', '--no-sort', '--no-multi',
                '--delimiter=\t', '--with-nth=1', "--preview=printf '%s\\n' {1}",
                '--preview-window=down,3,wrap', '--header=' + header,
            ], input='\n'.join(candidates), stdout=subprocess.PIPE, text=True,
                env={**os.environ, 'FZF_DEFAULT_OPTS': '', 'SHELL': '/bin/sh'})
            if result.returncode == 130:
                return None
            if result.returncode not in (0, 1):
                raise ValueError(f'账号选择器退出，状态码 {result.returncode}')
            selected = result.stdout.strip().splitlines()[0] if result.stdout.strip() else ''
            if not selected:
                return None
            acct = selected.rsplit('\t', 1)[1]
            row = row_by_account[acct]
            if row.get('ok', True) and row.get('eligible'):
                return acct
            prompt = f"{display_account(acct, cfg)} 不可用（{row.get('reason', '不可用')}），请重选 › "

    for idx, row in enumerate(quotas, 1):
        line = format_quota_row(row, cfg=cfg, width=width) + _account_row_tags(
            row, current_account=current_account, suggested_account=suggested_account, active=active)
        print(f'{idx}. {line}', file=sys.stderr)
    if current_account:
        if suggested_account:
            print(f"建议换号：{display_account(current_account, cfg)} → {display_account(suggested_account, cfg)}", file=sys.stderr)
        else:
            print('暂无其他可用账号。', file=sys.stderr)
    if not eligible_accounts:
        print('暂无可用账号。按回车返回会话列表', file=sys.stderr, flush=True)
        return _PICK_EOF if not sys.stdin.readline() else None

    while True:
        print('输入编号或账号名直接恢复，回车返回会话列表：', end='', file=sys.stderr, flush=True)
        raw = sys.stdin.readline()
        if not raw:
            return _PICK_EOF
        ans = raw.strip()
        if not ans or ans == 'q':
            return None
        acct = None
        if ans.isdigit() and 1 <= int(ans) <= len(quotas):
            acct = quotas[int(ans) - 1]['account']
        else:
            resolved = resolve_account_name(ans, cfg)
            if resolved in row_by_account:
                acct = resolved
        if not acct:
            print(f'未知账号：{ans}；请输入 1-{len(quotas)} 或账号名。', file=sys.stderr)
            continue
        row = row_by_account[acct]
        if not (row.get('ok', True) and row.get('eligible')):
            print(f"{display_account(acct, cfg)} 当前不可用（{row.get('reason', '不可用')}），请重新选择。", file=sys.stderr)
            continue
        return acct


def pick_session(rows, tracked, cfg, cwd, *, store, dry_run=False):
    if not rows:
        print('共享历史里没有可恢复的会话。', file=sys.stderr)
        return None
    if not sys.stdin.isatty():
        raise ValueError('请选择终端交互运行，或指定会话 UUID / --last。')
    aliases = {}
    for name, account in cfg['accounts'].items():
        with contextlib.suppress(ValueError, OSError, KeyError, IndexError, TypeError):
            aliases[identity(account['home'])] = name

    def current_session_account(sid):
        row = rows[sid]
        creator = aliases.get(fingerprint(row['creator_account_id'], row['creator_user_id']))
        return tracked.get(sid, {}).get('account') or creator

    entries = []
    for row in sorted(rows.values(), key=lambda r: (r['cwd'] != cwd, -r['updated_at'], r['id'])):
        sid = row['id']
        account = tracked.get(sid, {}).get('account')
        account = display_account(account, cfg)
        if not account:
            creator = aliases.get(fingerprint(row['creator_account_id'], row['creator_user_id']))
            account = '创建于 ' + display_account(creator, cfg) if creator else '账号未知'
        title = ' '.join((row['title'] or '无标题').split())
        folder = row['cwd'] or ''
        updated = dt.datetime.fromtimestamp(row['updated_at']).strftime('%m-%d %H:%M')
        fields = [updated, account, title, folder, sid]
        entries.append('\t'.join(''.join(c if c.isprintable() else ' ' for c in field)
                                 for field in fields))
    size = os.get_terminal_size(sys.stdin.fileno())
    if (shutil.which('fzf') is None or not sys.stderr.isatty()
            or os.environ.get('TERM', 'dumb') == 'dumb'
            or size.columns < 36 or size.lines < 8):
        matches = entries
        page = 0
        while True:
            visible = matches[page:page + 8]
            print(f'共享会话 · {len(matches)} 条', file=sys.stderr)
            for index, line in enumerate(visible, 1):
                updated, account, title, _, _ = line.split('\t')
                print(f'{index}. {updated}  {account}  {title[:48]}', file=sys.stderr)
            print('回车选第一条，或输入编号（加 @ 选账号，如 1@ 或 1@acc2）、/关键词、> 下一页、< 上一页、q 退出：',
                  end='', file=sys.stderr, flush=True)
            raw = sys.stdin.readline()
            answer = raw.strip()
            if not raw or answer == 'q':
                return None
            if answer == '>' and page + 8 < len(matches):
                page += 8
            elif answer == '<':
                page = max(0, page - 8)
            elif answer.startswith('/'):
                matches = [line for line in entries if answer[1:].casefold() in line.casefold()]
                page = 0
            elif visible and '@' in answer:
                idx_part, acct_part = answer.split('@', 1)
                idx_part = idx_part.strip() or '1'
                acct_part = acct_part.strip()
                if idx_part not in map(str, range(1, len(visible) + 1)):
                    print('无效编号，请重新输入。', file=sys.stderr)
                    continue
                sid = visible[int(idx_part) - 1].rsplit('\t', 1)[1]
                if acct_part:
                    resolved = resolve_account_name(acct_part, cfg)
                    if resolved not in cfg['accounts']:
                        print(f'未知账号：{acct_part}', file=sys.stderr)
                        continue
                    return 'resume', sid, resolved, None
                account = current_session_account(sid)
                print('正在查询账号状态…', file=sys.stderr, flush=True)
                quotas = asyncio.run(query_all(cfg))
                queried_at = time.monotonic()
                with store.transaction() as data:
                    active = dict(data['active'])
                chosen = pick_account(quotas, cfg, active, current_account=account,
                                      session_title=rows[sid].get('title', ''), use_fzf=False, status_view=False)
                if chosen is _PICK_EOF:
                    return None
                if chosen:
                    return 'resume', sid, chosen, (quotas, queried_at)
            elif visible and (not answer or answer in map(str, range(1, len(visible) + 1))):
                return 'resume', visible[int(answer or '1') - 1].rsplit('\t', 1)[1], None, None
    candidates = []
    for line in entries:
        updated, account, title, folder, sid = line.split('\t')
        alias = account.removeprefix('创建于 ')
        label = f'{updated}  {alias:7}  {title}'
        candidates.append(f'{label:<{size.columns}}\t{title}\t{account}\t{folder}\t{sid}')
    preview = "printf '%s\\n' {2} '账号'\\ {3} '目录'\\ {4} 'ID'\\ {5}"
    compact = size.columns < 75 or size.lines < 18
    header = '↑↓ 选择  Tab 详情  Enter 恢复' if compact else '↑↓ 选择   ←→ 翻页   Tab 详情   Enter 恢复   Esc 退出'
    command = [
        'fzf', '--sync', '--layout=reverse', '--border=rounded', '--info=inline',
        '--prompt=搜索会话 › ', '--pointer=▸', '--no-sort', '--no-multi', '--no-hscroll',
        '--print-query', '--delimiter=\t', '--preview=' + preview,
        '--preview-window=down,5,wrap' + (',hidden' if compact else ''),
        '--bind=tab:toggle-preview,left:page-up,right:page-down,<:page-up,>:page-down',
    ]
    keys = 'ctrl-a,ctrl-s' if dry_run else 'ctrl-a,ctrl-s,ctrl-r,ctrl-y,ctrl-z'
    actions = 'Ctrl-A 选账号  Ctrl-S 状态' if dry_run else 'Ctrl-A 选账号  Ctrl-S 状态  Ctrl-R 改名  Ctrl-Y 归档  Ctrl-Z 撤销'
    command.extend(['--expect=' + keys, '--header=' + actions + '\n' + header])
    query_text = ''
    notice = ''
    undo = []
    while candidates or undo:
        result = subprocess.run([*command, '--query', query_text, '--prompt=' + (notice or '搜索会话 › ')],
                                input='\n'.join(candidates), stdout=subprocess.PIPE, text=True,
                                env={**os.environ, 'FZF_DEFAULT_OPTS': '', 'SHELL': '/bin/sh'})
        if result.returncode == 130:
            return None
        if result.returncode not in (0, 1):
            raise ValueError(f'会话选择器退出，状态码 {result.returncode}')
        lines = result.stdout.split('\n')
        query_text = lines[0]
        key = lines[1] if len(lines) > 1 else ''
        selected = lines[2] if len(lines) > 2 else ''
        if key == 'ctrl-z':
            if not undo:
                notice = '本次没有可撤销的归档 › '
                continue
            position, selected, home = undo[-1]
            sid = selected.rsplit('\t', 1)[1]
            action = 'unarchive'
        else:
            if not selected:
                continue
            sid = selected.rsplit('\t', 1)[1]
            if key not in ('ctrl-a', 'ctrl-y', 'ctrl-r', 'ctrl-s'):
                return 'resume', sid, None, None
            account = current_session_account(sid)
            if key in ('ctrl-a', 'ctrl-s'):
                print('正在查询账号状态…', file=sys.stderr, flush=True)
                quotas = asyncio.run(query_all(cfg))
                queried_at = time.monotonic()
                with store.transaction() as data:
                    active = dict(data['active'])
                chosen = pick_account(
                    quotas, cfg, active, current_account=account,
                    session_title=rows[sid].get('title', ''),
                    use_fzf=(key == 'ctrl-a'), status_view=(key == 'ctrl-s'))
                if chosen is _PICK_EOF:
                    return None
                if chosen:
                    return 'resume', sid, chosen, (quotas, queried_at)
                continue
            home = cfg['accounts'].get(account, next(iter(cfg['accounts'].values())))['home']
            if key == 'ctrl-r':
                previous_label, previous_title, account_label, folder, _ = selected.split('\t')
                print(f'当前标题：{previous_title}\n新标题（留空取消）：', end='', file=sys.stderr, flush=True)
                new_title = sys.stdin.readline().strip()
                if not new_title:
                    continue
                if not new_title.isprintable():
                    notice = '标题含控制字符 › '
                    continue
                try:
                    asyncio.run(app_request(cfg, home, 'thread/name/set', dict(threadId=sid, name=new_title),
                                            ('-c', 'sqlite_home=' + json.dumps(cfg['sqlite_home']))))
                except (RuntimeError, OSError, TimeoutError) as exc:
                    notice = f'改名失败 {exc} › '
                    continue
                rows[sid]['title'] = new_title
                prefix = previous_label.rstrip()[:-len(previous_title)] if previous_title else previous_label.rstrip()
                label = prefix + new_title
                candidates[candidates.index(selected)] = f'{label:<{size.columns}}\t{new_title}\t{account_label}\t{folder}\t{sid}'
                notice = '已改名 › '
                continue
            action = 'archive'
        op = subprocess.run([cfg['binary'], '--no-daemon', '-c', 'sqlite_home=' + json.dumps(cfg['sqlite_home']),
                             action, sid], env=environment(home))
        if op.returncode or (sid in threads(cfg)) != (action == 'unarchive'):
            notice = '操作未完成 › '
        elif action == 'archive':
            undo.append((candidates.index(selected), selected, home))
            candidates.remove(selected)
            notice = '已归档 › '
        else:
            undo.pop()
            candidates.insert(position, selected)
            notice = '已撤销归档 › '
    return None


def validate_extra(extra):
    # These options would silently bypass the account isolation guaranteed here.
    forbidden = ('--remote', '--remote-auth-token-env', '--oss', '--local-provider', '--ephemeral', '--worktree',
                 '--model', '-m', '--cd', '-C', '--profile', '-p')
    for arg in extra:
        if (arg.startswith('-m') and not arg.startswith('--')) or (arg.startswith('-C') and not arg.startswith('--')) or (arg.startswith('-p') and not arg.startswith('--')):
            raise ValueError('模型和目录请使用统一入口的 --model、--cwd 参数，暂不支持 profile')
        if any(arg == x or arg.startswith(x + '=') for x in forbidden):
            raise ValueError('统一入口暂不支持 ' + arg)
        compact = arg.replace(' ', '')
        if any(x in compact for x in ('sqlite_home=', 'model_provider=', 'chatgpt_base_url=', 'forced_login_method=', 'model_reasoning_effort=', 'model=')):
            raise ValueError('请勿覆盖账号路由或共享数据库配置')


def tool_signature(home):
    path = Path(home) / 'config.toml'
    if not path.is_file():
        return {}
    cfg = tomllib.loads(path.read_text())
    return {k: cfg.get(k) for k in ('mcp_servers', 'plugins', 'features', 'skills')}


def run_child(command, env, cwd, session, mode, store, launch_id, lock):
    def remember(sid):
        nonlocal session
        if session and session != sid:
            raise ValueError('客户端返回了不同的会话 ID')
        session = sid
        with store.transaction() as data:
            reservation = data['active'][launch_id]
            data['sessions'][sid] = {k: reservation[k] for k in ('account', 'fingerprint', 'cwd', 'model', 'effort')}
            reservation['session'] = sid
        if not locks:
            acquire_session_lock(store, sid, locks)

    locks = []
    if lock:
        locks.append(lock)
    proc = subprocess.Popen(command, env=env, cwd=cwd,
                            stdout=subprocess.PIPE if mode == 'exec' else None,
                            pass_fds=tuple(f.fileno() for f in locks))
    with store.transaction() as data:
        data['active'][launch_id].update(child_pid=proc.pid, child_key=process_key(proc.pid))
    try:
        if mode == 'exec':
            for line in proc.stdout:
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get('type') == 'thread.started':
                    remember(str(uuid.UUID(event['thread_id'])))
        return proc.wait(), session
    except BaseException:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        raise
    finally:
        for held in locks:
            held.close()


def acquire_session_lock(store, sid, holders):
    file = (store.path / (sid + '.lock')).open('a')
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        file.close()
        raise ValueError('此会话已由另一个 codex-auto 进程使用；先退出旧客户端。')
    holders.append(file)
    return file


def prime_decision(row, now, previous=None, busy=False):
    """Conservatively identify an apparently idle five-hour window, not a guarantee."""
    if not row.get('eligible'):
        return False, '账号查询失败或额度不足'
    if busy:
        return False, '统一入口仍有该账号的运行任务'
    window = next((w for w in row['windows'] if w.get('duration_mins') == 300), None)
    if not window or not window.get('resets_at'):
        return False, '没有可确认的 5 小时窗口'
    if previous and previous.get('resets_at', 0) > now:
        return False, '本工具已请求启动此账号，等待已记录的窗口结束'
    if window['remaining'] < 100 or abs(window['resets_at'] - now - 5 * 3600) > 15:
        return False, '现有窗口仍在运行，不能修改起算时间'
    return True, '疑似空闲窗口，可发送一次实际请求；是否启动需查询验证'


def prime(args, cfg, store, extra):
    if not args.account or args.session or args.last or args.exec_mode or extra or args.cwd:
        raise ValueError('用法：codex-auto prime --account <账号名> [--dry-run]；不接受会话或透传参数')
    lock = (store.path / ('prime-' + args.account + '.lock')).open('a')
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('此账号已有启动窗口操作正在执行') from None
        row = asyncio.run(query(args.account, cfg['accounts'][args.account], cfg))
        with store.transaction() as data:
            previous = data.get('primes', {}).get(row.get('fingerprint'))
            busy = any(v['account'] == args.account for v in data['active'].values())
        allowed, reason = prime_decision(row, time.time(), previous, busy)
        result = dict(account=args.account, allowed=allowed, reason=reason,
                      dry_run=args.dry_run, before=row.get('windows', []))
        if not allowed or args.dry_run:
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if allowed else 2
        work = store.path.resolve() / 'prime-work'
        work.mkdir(mode=0o700, exist_ok=True)
        command = [sys.executable, str(ROOT / 'codex_auto.py'), 'exec',
                   '--account', args.account, '--settings', str(Path(args.settings).resolve()),
                   '--state-dir', str(store.path.resolve()), '--cwd', str(work),
                   '--model', args.model or cfg['model'], '--effort', args.effort or 'low',
                   '--', '--ignore-user-config', '--ignore-rules', '--skip-git-repo-check',
                   '-c', 'sandbox_mode="read-only"', '-c', 'project_doc_max_bytes=0',
                   PRIME_PROMPT]
        sent_at = time.time()
        record = dict(sent_at=sent_at, resets_at=sent_at + 5 * 3600, status='attempted')
        with store.transaction() as data:
            data.setdefault('primes', {})[row['fingerprint']] = record
        proc = subprocess.Popen(command, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True,
                                pass_fds=(lock.fileno(),))
        try:
            code = proc.wait(timeout=120)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            raise ValueError('启动请求中断；可能已启动窗口，请查询额度，不自动重试') from None
        after = asyncio.run(query(args.account, cfg['accounts'][args.account], cfg))
        window = next((w for w in after['windows'] if w.get('duration_mins') == 300), {})
        same_identity = after.get('fingerprint') == row['fingerprint']
        record.update(status='request_completed' if code == 0 and same_identity else 'unconfirmed',
                      exit_code=code, observed_resets_at=window.get('resets_at'))
        with store.transaction() as data:
            data.setdefault('primes', {})[row['fingerprint']] = record
        store.log(dict(event='prime', account=args.account, **record))
        result.update(exit_code=code, sent_at=sent_at, after=after['windows'],
                      reason='请求已完成；请稍后用 status 确认重置时间固定'
                      if code == 0 and same_identity else '请求失败或登录身份变化，窗口状态未确认；不自动重试')
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if code == 0 and same_identity else 2
    finally:
        lock.close()


def main():
    # Everything after -- is passed verbatim to Codex; wrapper options stay unambiguous.
    argv = sys.argv[1:]
    extra = []
    if '--' in argv:
        index = argv.index('--')
        argv, extra = argv[:index], argv[index + 1:]
    parser = argparse.ArgumentParser(description='Codex 多账号统一入口；Codex 参数放在 -- 之后。')
    parser.add_argument('command', nargs='?', choices=['status', 'resume', 'switch', 'exec', 'sessions', 'prime', 'update'], default=None)
    parser.add_argument('session', nargs='?')
    parser.add_argument('--account', help='指定账号名、label 或 alias')
    parser.add_argument('--last', action='store_true')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--version', help='update 指定稳定版版本号；默认最新稳定版')
    parser.add_argument('--json', action='store_true', help='status 以 JSON 输出；exec 始终输出 JSONL')
    parser.add_argument('--exec', dest='exec_mode', action='store_true', help='resume/switch 使用非交互模式')
    parser.add_argument('--model')
    parser.add_argument('--effort', choices=['low', 'medium', 'high', 'xhigh'])
    parser.add_argument('--cwd')
    parser.add_argument('--settings', default=str(ROOT / 'settings.json'))
    parser.add_argument('--state-dir', default=str(ROOT / '.state'))
    args = parser.parse_args(argv)
    cfg = load_settings(args.settings)
    if args.command == 'update':
        from codex_update import update
        return update(args, cfg, extra)
    if args.version:
        parser.error('--version 仅适用于 update')
    if args.account:
        resolved = resolve_account_name(args.account, cfg)
        if resolved not in cfg['accounts']:
            parser.error('未知账号 ' + args.account)
        args.account = resolved
    if cfg['refresh_priority_minutes'] <= 0 or cfg['query_timeout_seconds'] <= 0:
        raise ValueError('刷新优先时长和查询超时必须大于 0')
    store = Store(args.state_dir)
    if args.command == 'prime':
        return prime(args, cfg, store, extra)
    if args.command == 'sessions':
        with store.transaction() as data:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    validate_extra(extra)
    sid = None
    old = {}
    dbthreads = {}
    held = []
    prefetched_quotas = None
    if args.command in ('resume', 'switch'):
        picking = args.command == 'resume' and not args.session and not args.last
        dbthreads = threads(cfg, titles=True) if picking else threads(cfg)
        if picking:
            with store.transaction() as data:
                tracked = dict(data['sessions'])
            choice = pick_session(dbthreads, tracked, cfg, str(Path(args.cwd or os.getcwd()).resolve()), store=store, dry_run=args.dry_run)
            if choice is None:
                return 0
            args.command, sid, chosen_account, prefetched_quotas = choice
            if chosen_account:
                args.account = chosen_account
            if prefetched_quotas is None:
                print('已选择会话，正在查询账号额度…', file=sys.stderr, flush=True)
        with store.transaction() as data:
            if args.last:
                last_cwd = str(Path(args.cwd or os.getcwd()).resolve())
                matching = [k for k, v in dbthreads.items() if v['cwd'] == last_cwd]
                sid = max(matching, key=lambda k: dbthreads[k]['updated_at'], default=None)
            elif args.session:
                sid = str(uuid.UUID(args.session))
            if not sid or sid not in dbthreads:
                raise ValueError('未找到会话；请指定会话 UUID，或使用 --last。')
            old = dict(data['sessions'].get(sid) or {})
        meta = dbthreads[sid]
        if not old.get('account') and meta.get('creator_account_id') and meta.get('creator_user_id'):
            fp = fingerprint(meta['creator_account_id'], meta['creator_user_id'])
            for name, account in cfg['accounts'].items():
                with contextlib.suppress(ValueError, OSError, KeyError):
                    if identity(account['home']) == fp:
                        old.update(account=name, fingerprint=fp)
        if args.command == 'switch' and not old.get('account'):
            raise ValueError('无法确定旧账号，不能保证换到不同账号；请先用 resume --account 指定归属。')
        if not args.dry_run:
            acquire_session_lock(store, sid, held)
    elif args.session or args.last or args.exec_mode:
        raise ValueError('会话 ID、--last 和 --exec 仅适用于 resume/switch')
    if prefetched_quotas is not None and time.monotonic() - prefetched_quotas[1] <= 30:
        rows = prefetched_quotas[0]
    else:
        rows = asyncio.run(query_all(cfg))
    if args.command == 'status':
        with store.transaction() as data:
            active = dict(data['active'])
        try:
            selected, reason = choose(rows, cfg, active, forced=args.account)
            recommendation = selected['account']
        except ValueError as exc:
            recommendation, reason = None, str(exc)
        if args.json:
            print(json.dumps(dict(accounts=rows, recommended=recommendation, reason=reason, active=list(active.values())), ensure_ascii=False, indent=2))
        else:
            print_quota_rows(rows, sys.stdout, cfg)
            print(f'推荐：{display_account(recommendation, cfg) or "无"}；{reason}')
        return 0 if recommendation else 2
    meta = dbthreads.get(sid, {})
    cwd = str(Path(args.cwd or old.get('cwd') or meta.get('cwd') or os.getcwd()).resolve())
    model = args.model or old.get('model') or meta.get('model') or cfg['model']
    effort = args.effort or old.get('effort') or meta.get('reasoning_effort') or cfg['effort']
    mode = 'exec' if args.command == 'exec' or args.exec_mode else 'interactive'
    launch_id = uuid.uuid4().hex
    with store.transaction() as data:
        preferred = old.get('account') if args.command == 'resume' else None
        if preferred and old.get('fingerprint') and not any(r.get('fingerprint') == old['fingerprint'] and r['account'] == preferred for r in rows):
            preferred = None
        selected, reason = choose(rows, cfg, data['active'], preferred=preferred,
                                  exclude=old.get('account') if args.command == 'switch' else None, forced=args.account)
        if not args.dry_run:
            data['active'][launch_id] = dict(pid=os.getpid(), process_key=process_key(os.getpid()),
                                             account=selected['account'], fingerprint=selected['fingerprint'], cwd=cwd,
                                             model=model, effort=effort, session=sid, started_at=time.time())
    common = ['-m', model, '-c', 'model_reasoning_effort=' + json.dumps(effort),
              '-c', 'sqlite_home=' + json.dumps(cfg['sqlite_home']),
              '-c', 'sandbox_mode="danger-full-access"', '-c', 'approval_policy="never"']
    if mode == 'exec':
        command = [cfg['binary'], 'exec', *common, '--json']
        if sid:
            command += ['resume', sid]
    else:
        command = [cfg['binary'], '--no-daemon', *common]
        if sid:
            command += ['resume', sid]
    command += extra
    if old.get('account') and old['account'] != selected['account']:
        window = next((w for w in selected['windows'] if w['duration_mins'] == 300), None)
        quota = '5h 额度未知'
        if window:
            reset = window.get('resets_at')
            refresh = dt.datetime.fromtimestamp(reset).strftime('%m-%d %H:%M') if reset else '时间未知'
            quota = f"5h 剩余 {window['remaining']:g}%｜刷新 {refresh}"
        print(f"{display_account(old['account'], cfg)} → {display_account(selected['account'], cfg)}｜{quota}", file=sys.stderr, flush=True)
    if args.dry_run:
        print(json.dumps(dict(account=selected['account'], reason=reason, cwd=cwd,
                             command=command, session=sid), ensure_ascii=False, indent=2))
        return 0
    print(f"选择 {display_account(selected['account'], cfg)}：{reason}；模型 {model} / {effort}", file=sys.stderr)
    if old.get('account') and old['account'] != selected['account'] and '--ignore-user-config' not in extra:
        previous = cfg['accounts'][old['account']]['home']
        target = cfg['accounts'][selected['account']]['home']
        if tool_signature(previous) != tool_signature(target):
            print('两个账号的工具/插件配置不同，恢复后缓存命中率可能变化。', file=sys.stderr)
    before = set(threads(cfg)) if not sid and mode == 'interactive' else set()
    store.log(dict(event='start', launch=launch_id, account=selected['account'], session=sid, reason=reason))
    try:
        code, actual = run_child(command, environment(cfg['accounts'][selected['account']]['home']),
                                 cwd, sid, mode, store, launch_id, held[0] if held else None)
        if mode == 'interactive' and not sid:
            found = [r for k, r in threads(cfg).items() if k not in before and r['cwd'] == cwd
                     and r.get('creator_account_id') and r.get('creator_user_id')
                     and fingerprint(r['creator_account_id'], r['creator_user_id']) == selected['fingerprint']]
            if len(found) == 1:
                actual = found[0]['id']
        if actual:
            with store.transaction() as data:
                reservation = data['active'][launch_id]
                data['sessions'][actual] = {k: reservation[k] for k in ('account', 'fingerprint', 'cwd', 'model', 'effort')}
            print('会话：' + actual, file=sys.stderr)
        store.log(dict(event='exit', launch=launch_id, account=selected['account'], session=actual, exit_code=code))
        return code
    finally:
        with store.transaction() as data:
            data['active'].pop(launch_id, None)
        for file in held:
            file.close()


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except (ValueError, OSError, sqlite3.Error) as exc:
        print('codex-auto：' + str(exc), file=sys.stderr)
        sys.exit(2)
