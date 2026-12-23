"""Build OpenWrt 24.10 opkg archives on Windows or Linux without an SDK."""
import argparse
import gzip
import hashlib
import io
import os
from pathlib import Path, PurePosixPath
import subprocess
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parent
DIST = ROOT / 'dist'
APP_VERSION = '0.5.3-1'
# opkg distinguishes CPU profiles even when the upstream ELF is identical.
ARCHES = {'x86_64': 'amd64', 'aarch64_generic': 'arm64', 'aarch64_cortex-a53': 'arm64',
          'aarch64_cortex-a72': 'arm64', 'aarch64_cortex-a76': 'arm64'}
CORE_RELEASES = {
    '1.0.0-rc.2.5': {'amd64': 'c7831c600b3a5249d3f09dcf43e831deebcd3ec9501155a55fe0f0d55af15639',
                     'arm64': 'af8a55cf7b8e378b5b9dada296bed7bb0bcab375470c2eead6edec2a503e8bf0'},
    '301.01': {'amd64': 'e704a4a0efd5deaefc78bfa07a96b0a82385dc956b71562e9b429457c824a298',
               'arm64': 'befe014d1e7db1bb7b51e5b173298b7f0f960edbdde643832fd2836224eb4261'},
    '310.29': {'amd64': 'eabb12d65c5f786bcd0372c85f9f6fad30993620010c9803cc29981799b071b5',
               'arm64': 'bb0856f1613292828a5ac7b94675ad4c324d102eaac9db296aa95238f6938232'},
    '310.30': {'amd64': '8844918055db05bac7fd50e9095e55c628032dc2f5ad3217aa9f4331880166cf',
               'arm64': '87c6eec5d394ad71145a57337d0d825aefcdf15f590ca248c3c4fa43b625f0b1'},
    '310.34': {'amd64': '22bccc34b1a248f51e61197b3fb5535a24cc15762bea4b65c825f2a6f17d92ad',
               'arm64': '4f4c5a6ebe949172ccf3976f0f8ec9bf37c2eef3d6d0b08168e87840392ecce4'},
}


def ipk_name(name, version, arch):
    return f'{name}_{version}_{arch}.ipk'


def verify_elf(data, arch):
    machine = {'amd64': 62, 'arm64': 183}[ARCHES[arch]]
    if data[:6] != b'\x7fELF\x02\x01' or int.from_bytes(data[18:20], 'little') != machine:
        raise ValueError(f'Expected a Linux 64-bit {arch} executable')


def archive(entries):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w', format=tarfile.GNU_FORMAT) as tar:
        # A fresh image need not have /usr/libexec/rpcd or our LuCI directory.
        dirs = {d for path in entries for d in PurePosixPath(path).parents if d.parts}
        for directory in sorted(dirs):
            member = tarfile.TarInfo('./' + str(directory) + '/')
            member.type, member.mode = tarfile.DIRTYPE, 0o755
            tar.addfile(member)
        for path, (data, mode) in entries.items():
            member = tarfile.TarInfo('./' + path)
            member.mode, member.size = mode, len(data)
            tar.addfile(member, io.BytesIO(data))
    # Python 3.11/3.12 can use zlib's host-dependent gzip OS byte.
    data = gzip.compress(buf.getvalue(), compresslevel=9, mtime=0)
    return data[:9] + b'\xff' + data[10:]


def package(name, version, fields, files, scripts, arch):
    payload = archive(files)
    control = (f'Package: {name}\nVersion: {version}\nArchitecture: {arch}\n'
               f'Maintainer: Tsubasa\nInstalled-Size: {len(gzip.decompress(payload))}\n{fields}\n')
    metadata = {'control': (control.encode(), 0o644)}
    for key, filename in scripts.items():
        metadata[key] = ((ROOT / 'packaging' / filename).read_text(encoding='utf8').encode(), 0o755)
    ipk = archive({'debian-binary': (b'2.0\n', 0o644), 'data.tar.gz': (payload, 0o644),
                   'control.tar.gz': (archive(metadata), 0o644)})
    DIST.mkdir(exist_ok=True)
    path = DIST / ipk_name(name, version, arch)
    if not 0 < len(ipk) <= 8 << 20:
        raise ValueError('Package outside updater size limits')
    path.write_bytes(ipk)
    print(hashlib.sha256(ipk).hexdigest(), path.name)
    return path


def core(version, upstream_hash, download, arch):
    name = f'yamabiko-{version}-linux-{ARCHES[arch]}'
    source = ROOT / '.cache' / (name + '.tar.gz')
    if download and not source.exists():
        source.parent.mkdir(exist_ok=True)
        url = f'https://github.com/AFK-in-RL/yamabiko/releases/download/v{version}/{source.name}'
        subprocess.run(['curl', '-fsSL', '--max-time', '120', '-o', str(source), url], check=True)
    if not source.exists():
        raise SystemExit(f'Missing {source}; pass --download or supply the pinned archive')
    raw = source.read_bytes()
    if hashlib.sha256(raw).hexdigest() != upstream_hash:
        raise SystemExit('Unexpected upstream SHA256; refusing to package')
    files = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode='r:gz') as tar:
        for item in ['yamabiko', 'LICENSE', 'NOTICE', 'THIRD-PARTY-LICENSES.txt']:
            member = tar.getmember(name + '/' + item)
            if not member.isfile() or not 0 < member.size <= 64 << 20:
                raise SystemExit('Unexpected upstream archive entry')
            exe = item == 'yamabiko'
            dest = 'usr/bin/' if exe else 'usr/share/doc/yamabiko/'
            files[dest + item] = (tar.extractfile(member).read(), 0o755 if exe else 0o644)
    verify_elf(files['usr/bin/yamabiko'][0], arch)
    return package('yamabiko', version + '-1', 'Section: net\nLicense: PolyForm-Noncommercial-1.0.0\n'
            'Description: Official yamabiko client', files, {'prerm': 'core-prerm', 'postinst': 'core-postinst'}, arch)


def app(arch, core_url=None, version=APP_VERSION, catalog=None):
    files = {}
    for path in sorted((ROOT / 'root').rglob('*')):
        if path.is_file():
            name = path.relative_to(ROOT / 'root').as_posix()
            executable = name.startswith(('etc/init.d/', 'usr/libexec/'))
            files[name] = (path.read_text(encoding='utf8').encode(), 0o755 if executable else 0o644)
    if core_url:
        import re
        if not re.fullmatch(r'https://[a-zA-Z0-9.-]+(?::443)?(?:/[a-zA-Z0-9._~/-]*)?', core_url):
            raise SystemExit('--core-url requires an HTTPS directory, without credentials, query or fragment')
        files['usr/share/tsubasa/core-source'] = ((core_url.rstrip('/') + '\n').encode(), 0o644)
    with tempfile.TemporaryDirectory() as temp:
        exe = Path(temp) / 'tsubasa'
        env = dict(os.environ, CGO_ENABLED='0', GOOS='linux', GOARCH=ARCHES[arch], GOAMD64='v1', GOARM64='v8.0')
        flags = f'-s -w -X main.appVersion={version} -X main.packageArch={arch}'
        if catalog:
            flags += ' -X main.releasePins=' + ','.join(f'{v}:{d}' for v, d in catalog.items())
        subprocess.run(['go', 'build', '-trimpath', '-buildvcs=false', '-ldflags=' + flags,
                        '-o', str(exe), './backend'], cwd=ROOT, env=env, check=True)
        files['usr/libexec/rpcd/tsubasa'] = (exe.read_bytes(), 0o755)
    verify_elf(files['usr/libexec/rpcd/tsubasa'][0], arch)
    return package('luci-app-tsubasa', version, 'Section: luci\nDepends: luci-base, rpcd, uci, ubus, procd\n'
            'Require-User: tsubasa:tsubasa\nDescription: LuCI standalone yamabiko manager',
            files, {k: k for k in ['postinst', 'prerm', 'postrm']}, arch)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('target', choices=['app', 'core', 'all'], default='all', nargs='?')
    parser.add_argument('--download', action='store_true', help='download the pinned archive if missing')
    parser.add_argument('--core-url', help='HTTPS directory publishing both pinned core IPKs')
    parser.add_argument('--arch', choices=[*ARCHES, 'all'], default='x86_64', help='opkg package architecture')
    args = parser.parse_args()
    names = []
    for arch in ARCHES if args.arch == 'all' else [args.arch]:
        pins = {}
        if args.target != 'app':
            for version, digests in CORE_RELEASES.items():
                path = core(version, digests[ARCHES[arch]], args.download, arch)
                pins[version] = hashlib.sha256(path.read_bytes()).hexdigest()
        if args.target != 'core':
            app(arch, args.core_url, catalog=pins)
        names.append(ipk_name('luci-app-tsubasa', APP_VERSION, arch))
        names.extend(ipk_name('yamabiko', version + '-1', arch) for version in CORE_RELEASES)
    sums = ''.join(f'{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n'
                   for path in (DIST / n for n in names) if path.is_file())
    (DIST / 'SHA256SUMS').write_text(sums, encoding='ascii', newline='\n')
