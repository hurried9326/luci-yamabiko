"""GitHub Actions release publisher. No upstream executable is run during packaging."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build

REPO = 'hurried9326/luci-yamabiko'
UPSTREAM = 'AFK-in-RL/yamabiko'
VERSION = re.compile(r'[0-9]{1,6}(?:\.[0-9]{1,6}){1,3}')
PREFIX = 'yamabiko-v'


def gh(*args):
    return subprocess.check_output(['gh', *args], text=True)


def digest(asset):
    value = asset.get('digest') or ''
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', value) or asset['state'] != 'uploaded':
        raise ValueError('Release asset without a verified SHA256')
    return value[7:]


def latest():
    release = json.loads(gh('api', f'repos/{UPSTREAM}/releases/latest'))
    tag = release['tag_name']
    v = tag.removeprefix('v')
    if not VERSION.fullmatch(v) or tag != 'v' + v or release['draft'] or release['prerelease']:
        raise ValueError('Unexpected upstream version')
    hashes = {}
    for cpu in sorted(set(build.ARCHES.values())):
        name = f'yamabiko-{v}-linux-{cpu}.tar.gz'
        asset, = (a for a in release['assets'] if a['name'] == name)
        if not 0 < asset['size'] <= 64 << 20:
            raise ValueError('Invalid upstream archive size')
        hashes[cpu] = digest(asset)
    return v, hashes


def releases():
    pages = json.loads(gh('api', '--paginate', '--slurp', f'repos/{REPO}/releases?per_page=100'))
    return {r['tag_name']: r for page in pages for r in page if not r['draft'] and not r['prerelease']}


def order(v):
    return (0,) if v == '1.0.0-rc.2.5' else tuple(map(int, v.split('.')))


def existing_pins(published):
    pins = {arch: {} for arch in build.ARCHES}
    for tag, r in published.items():
        v = tag.removeprefix(PREFIX)
        if tag != PREFIX + v or not (VERSION.fullmatch(v) or v in build.CORE_RELEASES):
            continue
        assets = {a['name']: a for a in r['assets']}
        for arch in pins:
            name = build.ipk_name('yamabiko', v + '-1', arch)
            if name in assets:
                pins[arch][v] = digest(assets[name])
    return {a: dict(sorted(items.items(), key=lambda item: order(item[0]))) for a, items in pins.items()}


def publish(tag, paths, notes, is_app, existing=None):
    # Backfill missing assets only. Never replace an IPK already pinned by a manager.
    present = {a['name']: a for a in existing['assets']} if existing else {}
    files = []
    for path in paths:
        if not 0 < path.stat().st_size <= 8 << 20 or path.name in present:
            raise ValueError(f'Invalid or already published package: {path.name}')
        checksum = hashlib.sha256(path.read_bytes()).hexdigest()
        sums = path.with_suffix('.ipk.sha256')
        sums.write_text(f'{checksum}  {path.name}\n', encoding='ascii', newline='\n')
        files.append(str(path))
        if sums.name not in present:
            files.append(str(sums))
        elif digest(present[sums.name]) != hashlib.sha256(sums.read_bytes()).hexdigest():
            raise ValueError('Previously uploaded checksum differs')
    print(f'Publishing {tag}: {files}', flush=True)
    if existing:
        gh('release', 'upload', tag, *files, '--repo', REPO)
    else:
        gh('release', 'create', tag, *files, '--repo', REPO, '--target', os.environ['GITHUB_SHA'],
           '--title', tag, '--notes', notes, '--latest=' + str(is_app).lower())


def main():
    if os.environ['GITHUB_REPOSITORY'] != REPO or os.environ['GITHUB_REF'] != 'refs/heads/main':
        raise SystemExit('Release publication restricted to main')
    published = releases()
    pins = existing_pins(published)
    sources = dict(build.CORE_RELEASES)
    version, hashes = latest()
    if version in sources and sources[version] != hashes:
        raise ValueError('Upstream replaced a pinned archive')
    sources[version] = hashes
    added = {}
    for v, upstream in sources.items():
        paths = []
        for arch, cpu in build.ARCHES.items():
            if v in pins[arch]:
                continue
            path = build.core(v, upstream[cpu], True, arch)
            paths.append(path)
            added[arch, v] = hashlib.sha256(path.read_bytes()).hexdigest()
        if paths:
            notes = (f'OpenWrt x86_64 / ARM64 · [yamabiko v{v}](https://github.com/{UPSTREAM}/releases/tag/v{v})\n\n'
                     'PolyForm Noncommercial 1.0.0. LICENSE and NOTICE included. Check server compatibility before switching.\n\n'
                     + '\n'.join(f'- Upstream {cpu} SHA256: `{sha}`' for cpu, sha in upstream.items()))
            publish(PREFIX + v, paths, notes, False, published.get(PREFIX + v))
    if added:
        pins = existing_pins(releases())
        for (arch, v), expected in added.items():
            if pins[arch].get(v) != expected:
                raise ValueError(f'Could not verify published {arch} IPK for {v}')
    marker = 'Core catalog: ' + hashlib.sha256(json.dumps(pins, sort_keys=True).encode()).hexdigest()
    apps = [r for tag, r in published.items() if tag.startswith('luci-v')]
    previous = max(apps, key=lambda a: a['published_at'], default={})
    if os.environ['GITHUB_EVENT_NAME'] == 'schedule' and marker in (previous.get('body') or ''):
        print('No new yamabiko version')
        return
    # Reserve revision 1 for local builds. A rerun never overwrites an existing release.
    app_version = build.APP_VERSION.split('-')[0] + '-' + str(int(os.environ['GITHUB_RUN_NUMBER']) + 1)
    tag = 'luci-v' + app_version
    if tag in published:
        return
    packages = [build.app(arch, version=app_version, catalog=catalog) for arch, catalog in pins.items()]
    if gh('api', f'repos/{REPO}/commits/main', '--jq', '.sha').strip() != os.environ['GITHUB_SHA']:
        raise SystemExit('Not publishing an obsolete commit as latest')
    versions = sorted(set().union(*pins.values()), key=order, reverse=True)
    notes = ('LuCI · OpenWrt / opkg · x86_64 + ARM64\n\n'
             '本版更新 LuCI 页面布局、图标和节点搜索，并支持按架构升级和回退核心。\n\n'
             '用 `opkg print-architecture` 查看架构，管理包和核心请选相同后缀。ARM64 尚未实机验证。\n\n'
             + ' / '.join(f'`{arch}`' for arch in pins) + '\n\nYamabiko IPKs:\n\n'
             + '\n'.join(f'- [{v}](https://github.com/{REPO}/releases/tag/{PREFIX}{v})' for v in versions))
    publish(tag, packages, notes + '\n\n' + marker, True)


if __name__ == '__main__':
    main()
