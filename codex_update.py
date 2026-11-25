"""Update standalone Codex packages across all configured accounts without changing account configuration."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.error
import urllib.request
import uuid

from codex_auto import display_account

RELEASES = 'https://github.com/openai/codex/releases'


def version_of(binary):
    result = subprocess.run([str(binary), '--version'], check=True,
                            capture_output=True, text=True, timeout=30)
    match = re.fullmatch(r'codex-cli (\S+)\s*', result.stdout)
    if not match:
        raise ValueError('无法识别 Codex 版本：' + str(binary))
    return match[1]


def selector_for(home):
    selector = Path(home).absolute() / 'packages/standalone/current'
    seen = set()
    while selector.is_symlink():
        if selector in seen:
            raise ValueError('安装入口存在循环链接：' + str(selector))
        seen.add(selector)
        target = Path(os.readlink(selector))
        target = Path(os.path.abspath(selector.parent / target))
        if target.name != 'current':
            return selector
        selector = target
    raise ValueError('需要 standalone 的 current 软链接：' + str(selector))


def installations(cfg):
    groups = {}
    for name, account in cfg['accounts'].items():
        selector = selector_for(account['home'])
        release = selector.resolve(strict=True)
        manifest = json.loads((release / 'codex-package.json').read_text())
        target = manifest['target']
        if not re.fullmatch(r'[A-Za-z0-9_-]+', target):
            raise ValueError('无效的 Codex 平台标识')
        if manifest.get('entrypoint') != 'bin/codex':
            raise ValueError('不支持的 Codex 包结构')
        if selector not in groups:
            groups[selector] = dict(selector=selector, accounts=[], target=target,
                                    before=version_of(release / 'bin/codex'))
        groups[selector]['accounts'].append(name)
    binaries = {(g['selector'].resolve() / 'bin/codex').resolve() for g in groups.values()}
    if Path(cfg['binary']).resolve() not in binaries:
        raise ValueError('settings.binary 不属于已配置账号的 standalone 安装')
    return list(groups.values())


def release_version(requested):
    if requested:
        value = requested
    else:
        with urllib.request.urlopen(RELEASES + '/latest', timeout=30) as response:
            value = response.url.rsplit('/rust-v', 1)[-1]
    if not re.fullmatch(r'\d+\.\d+\.\d+', value):
        raise ValueError('仅支持稳定版版本号，例如 0.167.2')
    return value


def replace_link(selector, target):
    temporary = selector.with_name('.current-' + uuid.uuid4().hex)
    try:
        temporary.symlink_to(target)
        os.replace(temporary, selector)
    finally:
        temporary.unlink(missing_ok=True)


def download_package(url, destination):
    with urllib.request.urlopen(url, timeout=120) as source, destination.open('wb') as out:
        shutil.copyfileobj(source, out)


def prepare_package(archive, destination, version, target):
    with tarfile.open(archive, 'r:gz') as package:
        # data_filter rejects traversal, escaping links and device files.
        if not hasattr(tarfile, 'data_filter'):
            raise ValueError('安全解包需要 Python 3.11.8 或以上版本')
        package.extractall(destination, filter='data')
    manifests = list(destination.rglob('codex-package.json'))
    if len(manifests) != 1:
        raise ValueError('下载包缺少唯一的 codex-package.json')
    root = manifests[0].parent
    manifest = json.loads(manifests[0].read_text())
    if (manifest.get('version'), manifest.get('target'), manifest.get('entrypoint')) != (
            version, target, 'bin/codex'):
        raise ValueError('下载包的版本、平台或入口不匹配')
    if version_of(root / 'bin/codex') != version:
        raise ValueError('下载程序的实际版本不匹配')
    return root


def update(args, cfg, extra):
    if (extra or args.account or args.session or args.last or args.exec_mode
            or args.model or args.effort or args.cwd or args.json):
        raise ValueError('update 仅支持 --dry-run、--version、--settings、--state-dir')
    try:
        return perform_update(args, cfg)
    except (urllib.error.URLError, subprocess.SubprocessError, tarfile.TarError) as exc:
        raise ValueError('更新失败，旧入口已保留或恢复：' + str(exc)) from exc


def perform_update(args, cfg):
    groups = installations(cfg)
    if args.dry_run:
        version = release_version(args.version) if args.version else 'latest'
        for group in groups:
            names = ', '.join(display_account(n, cfg) for n in group['accounts'])
            print(f"{names}: {group['before']} -> {version}")
            print('  安装入口：' + str(group['selector']))
            print(f"  下载：{RELEASES}/download/rust-v{version}/codex-package-{group['target']}.tar.gz"
                  if version != 'latest' else '  执行时从 GitHub 查询最新稳定版；预览不访问网络')
        print(f'共 {len(cfg["accounts"])} 个账号，{len(groups)} 份程序；预览未修改安装。')
        return 0
    # Acquire all installation locks in a stable order before downloading anything.
    with contextlib.ExitStack() as stack:
        for group in sorted(groups, key=lambda g: str(g['selector'])):
            lock = stack.enter_context((group['selector'].parent / 'install.lock').open('a'))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError('另一个更新正在进行，请稍后重试') from exc
        groups = installations(cfg)
        version = release_version(args.version)
        prepared = []
        for group in groups:
            selector, target = group['selector'], group['target']
            if group['before'] == version:
                continue
            names = ', '.join(display_account(n, cfg) for n in group['accounts'])
            print(f"准备 {names}: {group['before']} -> {version}", flush=True)
            releases = selector.parent / 'releases'
            releases.mkdir(exist_ok=True)
            staging = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='.update-', dir=releases)))
            archive = staging / 'package.tar.gz'
            url = f'{RELEASES}/download/rust-v{version}/codex-package-{target}.tar.gz'
            download_package(url, archive)
            package = prepare_package(archive, staging / 'unpacked', version, target)
            destination = releases / f'{version}-{target}-{uuid.uuid4().hex[:8]}'
            shutil.move(str(package), destination)
            prepared.append((selector, os.readlink(selector), destination))
        switched = []
        try:
            for selector, old, destination in prepared:
                replace_link(selector, destination)
                switched.append((selector, old))
            for name, account in cfg['accounts'].items():
                actual = version_of(selector_for(account['home']) / 'bin/codex')
                if actual != version:
                    raise ValueError(f'{display_account(name, cfg)} 更新后版本不一致：{actual}')
                print(f'{display_account(name, cfg)}: {actual}')
            if version_of(cfg['binary']) != version:
                raise ValueError('统一入口更新后版本不一致')
        except BaseException:
            for selector, old in reversed(switched):
                replace_link(selector, old)
            raise
    print(f'全部 {len(cfg["accounts"])} 个账号更新完成；已运行的客户端请退出后重新启动。')
    return 0
