import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import publish as ci


def asset(name, sha):
    return {'name': name, 'state': 'uploaded', 'digest': 'sha256:' + sha, 'size': 2000}


class ReleaseTests(unittest.TestCase):
    def test_upstream(self):
        assets = [asset(f'yamabiko-320.01-linux-{cpu}.tar.gz', sha*64)
                  for cpu, sha in [('amd64', 'a'), ('arm64', 'b')]]
        r = {'tag_name': 'v320.01', 'assets': assets, 'draft': False, 'prerelease': False}
        with patch.object(ci, 'gh', side_effect=lambda *args: json.dumps(r)):
            self.assertEqual(ci.latest(), ('320.01', {'amd64': 'a'*64, 'arm64': 'b'*64}))
            for key, value in [('draft', True), ('prerelease', True), ('tag_name', 'v../bad'),
                               ('assets', assets[:1]), ('assets', assets + assets)]:
                with patch.dict(r, {key: value}), self.assertRaises(ValueError):
                    ci.latest()
            for item in assets:
                with patch.dict(item, digest=None), self.assertRaises(ValueError):
                    ci.latest()

    def test_wrong_elf(self):
        for cpu, arch in [(62, 'aarch64_generic'), (183, 'x86_64')]:
            with self.assertRaises(ValueError):
                ci.build.verify_elf(b'\x7fELF\x02\x01' + bytes(12) + bytes([cpu, 0]), arch)

    def test_upload_is_append_only(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(ci, 'gh') as gh:
            path = Path(folder) / 'arm.ipk'
            path.write_bytes(b'arm')
            old = {'assets': [asset('x86.ipk', 'a'*64)]}
            ci.publish('tag', [path], '', False, old)
            self.assertEqual(gh.call_args.args, ('release', 'upload', 'tag', str(path), str(path)+'.sha256', '--repo', ci.REPO))
            old['assets'].append(asset(path.name, 'b'*64))
            with self.assertRaises(ValueError):
                ci.publish('tag', [path], '', False, old)
            gh.assert_called_once()

    @patch.dict(os.environ, GITHUB_REPOSITORY=ci.REPO, GITHUB_REF='refs/heads/main', GITHUB_SHA='test',
                GITHUB_RUN_NUMBER='12', GITHUB_EVENT_NAME='push')
    def test_publish_and_skip_unchanged(self):
        base = ci.build.APP_VERSION.split('-')[0]
        old = asset('yamabiko_301.01-1_x86_64.ipk', 'c'*64)
        history = {'yamabiko-v301.01': {'assets': [old]}}
        calls = []
        latest = {'amd64': 'a'*64, 'arm64': 'b'*64}

        def publish(tag, paths, notes, is_app, existing=None):
            calls.append((tag, is_app))
            self.assertIs(existing, history.get(tag))
            r = history.setdefault(tag, {'assets': [], 'body': notes, 'published_at': 'test'})
            for p in paths:
                self.assertNotIn(p.name, {a['name'] for a in r['assets']})
                r['assets'].append(asset(p.name, hashlib.sha256(p.read_bytes()).hexdigest()))

        def core(v, sha, download, arch):
            sources = ci.build.CORE_RELEASES.get(v, latest)
            self.assertEqual(sha, sources[ci.build.ARCHES[arch]])
            p = Path(folder) / ci.build.ipk_name('yamabiko', v+'-1', arch)
            p.write_bytes(arch.encode())
            return p

        with tempfile.TemporaryDirectory() as folder, patch.object(ci, 'releases', return_value=history), \
                patch.object(ci, 'latest', return_value=('320.01', latest)), patch.object(ci, 'publish', side_effect=publish), \
                patch.object(ci, 'gh', return_value='test'), patch.object(ci.build, 'core', side_effect=core), \
                patch.object(ci.build, 'app', side_effect=lambda arch, **kw: Path(folder)/ci.build.ipk_name('yamabiko', '320.01-1', arch)) as app:
            ci.main()
            self.assertEqual(calls[-1], (f'luci-v{base}-13', True))
            self.assertIn(('yamabiko-v320.01', False), calls)
            self.assertEqual(app.call_count, len(ci.build.ARCHES))
            for call in app.call_args_list:
                arch, = call.args
                pins = call.kwargs['catalog']
                self.assertEqual(list(pins), [*ci.build.CORE_RELEASES, '320.01'])
                expected = hashlib.sha256(arch.encode()).hexdigest()
                self.assertEqual(pins['301.01'], 'c'*64 if arch == 'x86_64' else expected)
                self.assertEqual(pins['320.01'], expected)
            calls.clear()
            with patch.dict(os.environ, GITHUB_EVENT_NAME='schedule', GITHUB_RUN_NUMBER='13'):
                ci.main()
                self.assertEqual(calls, [])
            with patch.dict(os.environ, GITHUB_RUN_NUMBER='14'):
                ci.main()
                self.assertEqual(calls, [(f'luci-v{base}-15', True)])


if __name__ == '__main__':
    unittest.main()
