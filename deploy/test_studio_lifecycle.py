"""Safety tests use isolated fake releases and a fake process supervisor."""
import copy
import contextlib
import http.server
import threading
import hashlib
import importlib.util
import json
from pathlib import Path
import stat
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('studio_lifecycle', Path(__file__).with_name('studio-lifecycle.py'))
lifecycle = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lifecycle)
CURRENT = 'studio-generic-remote-20261119-27'
PREVIOUS = 'studio-generic-remote-20261119-26'
OLD = 'studio-resumable-upload-20261117-25'
CANDIDATE = 'studio-test-20261120-28'
HOST = 'root@test-studio-host'


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name).resolve()
        self.base = self.home / 'releases'
        self.base.mkdir()
        self.site = self.home / 'studio.nginx'
        self.patches = [patch.object(lifecycle, 'BASE', self.base), patch.object(lifecycle, 'SITE', self.site)]
        for item in self.patches:
            item.start()
        for name in (CURRENT, PREVIOUS, OLD):
            self.make_release(name)
        self.rows = [self.process(CURRENT, 27, 13027), self.process(PREVIOUS, 26, 13026),
                     self.process(OLD, 25, 13025),
                     {'name': 'unrelated-worker', 'pm_id': 90, 'pid': 900,
                      'pm2_env': {'status': 'online', 'pm_exec_path': '/unrelated/worker',
                                  'env': {'OPAQUE_SETTING': 'untouched'}, 'restart_time': 0}}]
        self.site.write_text(f'server_name studio.vilhil.cn;\nproxy_pass http://127.0.0.1:13027;\nalias {self.app(CURRENT)}/public/icons/;\n')
        self.connections = ''
        self.mounts = '/\n'
        self.calls = []
        self.stop_hook = lambda: None
        self.extra = [patch.object(lifecycle, 'command', side_effect=self.command),
                      patch.object(lifecycle, 'health'),
                      patch.object(lifecycle, 'verify_public', return_value='test-build'),
                      patch.object(lifecycle.time, 'sleep')]
        for item in self.extra:
            item.start()

    def tearDown(self):
        for item in reversed(self.extra + self.patches):
            item.stop()
        self.temp.cleanup()

    def app(self, name):
        return self.base / name / 'standalone/apps/editor'

    def make_release(self, name):
        root, app = self.base / name, self.app(name)
        (app / '.next/static').mkdir(parents=True)
        (app / 'public').mkdir()
        (app / 'server.js').write_text('// standalone server')
        (app / '.next/static/native.css').write_text(name)
        (app / '.next/BUILD_ID').write_text(name)
        (app / 'public/complete.txt').write_text('complete public ' + name)
        (app / '.env.local').write_text('STUDIO_SETTING=unchanged\n')
        (root / 'release-manifest.json').write_text(json.dumps({'appRelative': 'apps/editor'}))
        (root / 'ecosystem.private.json').write_text('{}')
        return root

    def process(self, name, ident, port):
        return {'name': 'vilhil-' + name, 'pm_id': ident, 'pid': 1000 + ident,
                'pm2_env': {'status': 'online', 'pm_exec_path': str(self.app(name) / 'server.js'),
                            'PORT': str(port), 'HOSTNAME': '127.0.0.1', 'exec_interpreter': '/usr/bin/node'}}

    def command(self, *args):
        self.calls.append(args)
        if args == ('pm2', 'jlist'):
            return json.dumps(self.rows)
        if args == ('nginx', '-T'):
            return self.site.read_text()
        if args == ('findmnt', '-rn', '-o', 'TARGET'):
            return self.mounts
        if args == ('ss', '-tnp', 'state', 'established'):
            return self.connections
        if args == ('ss', '-ltn'):
            return ''
        if args[:2] in [('pm2', 'stop'), ('pm2', 'delete'), ('pm2', 'restart')]:
            row = next(r for r in self.rows if str(r['pm_id']) == args[2])
            if args[1] == 'restart':
                row['pm2_env']['status'] = 'online'
                row['pid'] = 2000 + row['pm_id']
            elif args[1] == 'stop':
                row['pm2_env']['status'] = 'stopped'
                row['pid'] = None
                self.stop_hook()
            else:
                self.rows.remove(row)
            return ''
        if args[:2] == ('pm2', 'start'):
            definition = json.loads(Path(args[2]).read_text())['apps'][0]
            release = definition['name'].removeprefix('vilhil-')
            row = self.process(release, 28, int(definition['env']['PORT']))
            row['pm2_env'].update(definition['env'])
            self.rows.append(row)
            return ''
        if args[:2] in [('pm2', 'save'), ('nginx', '-t'), ('systemctl', 'reload')]:
            return ''
        raise AssertionError('Unexpected command ' + repr(args))

    def archive(self, names=(OLD,)):
        manifest = lifecycle.tree_manifest(names)
        archive = self.home / ('archive-' + '-'.join(n[-2:] for n in names) + '.tar.gz')
        with tarfile.open(archive, 'w:gz', dereference=False) as stream:
            for name in names:
                stream.add(self.base / name, arcname=name)
        receipt = {'schemaVersion': 1, 'host': HOST, 'base': str(self.base), 'archive': str(archive),
                   'archiveBytes': archive.stat().st_size, 'archiveSha256': lifecycle.digest(archive),
                   'releases': list(names), 'manifest': manifest,
                   'treeSha256': hashlib.sha256(lifecycle.canonical(manifest)).hexdigest()}
        receipt_file = self.home / 'receipt.json'
        receipt_file.write_text(json.dumps(receipt))
        verified = lifecycle.verify_archive(receipt_file, HOST)
        verified['offsiteVerified'] = True
        return verified, receipt_file

    def config(self, apply=True, receipt=None):
        return {'current': CURRENT, 'previous': PREVIOUS, 'apply': apply, 'receipt': receipt}

    def mutations(self):
        return [x for x in self.calls if x[:2] in [('pm2', 'stop'), ('pm2', 'delete'), ('pm2', 'save'), ('pm2', 'start')]]

    def remove_old_fixture(self):
        import shutil
        self.rows = [r for r in self.rows if r.get('pm_id') != 25]
        shutil.rmtree(self.base / OLD)
        self.rows[1]['pm2_env']['status'] = 'stopped'
        self.rows[1]['pid'] = None

    def prepare_candidate(self, online=False):
        self.remove_old_fixture()
        root = self.make_release(CANDIDATE)
        if not online:
            (root / 'ecosystem.private.json').unlink()
        lifecycle.seal(root, 'apps/editor')
        lifecycle.seal(self.base / CURRENT, 'apps/editor')
        if online:
            self.rows.append(self.process(CANDIDATE, 28, 13028))
        return root

    def test_default_retire_does_not_mutate(self):
        receipt, _ = self.archive()
        result = lifecycle.retire(self.config(apply=False, receipt=receipt))
        self.assertEqual(result['old'], [OLD])
        self.assertEqual(self.mutations(), [])
        self.assertTrue((self.base / OLD).exists())

    def test_retire_stops_only_studio_and_keeps_current_and_standby(self):
        receipt, _ = self.archive()
        unrelated = copy.deepcopy(self.rows[-1])
        result = lifecycle.retire(self.config(receipt=receipt))
        self.assertEqual(result['removed'], [OLD])
        self.assertFalse((self.base / OLD).exists())
        self.assertTrue((self.base / CURRENT).exists())
        self.assertTrue((self.base / PREVIOUS).exists())
        self.assertEqual(self.rows[-1], unrelated)
        self.assertEqual(self.rows[0]['pm2_env']['status'], 'online')
        self.assertEqual(self.rows[1]['pm2_env']['status'], 'stopped')
        self.assertEqual([c for c in self.calls if c[:2] == ('pm2', 'save')], [('pm2', 'save'), ('pm2', 'save')])
        self.assertTrue(all('all' not in c for c in self.mutations()))

    def test_apply_hashes_retiring_sources_once_after_stop(self):
        receipt, _ = self.archive()
        original = lifecycle.tree_manifest
        with patch.object(lifecycle, 'tree_manifest', wraps=original) as tree:
            lifecycle.retire(self.config(receipt=receipt))
        self.assertEqual(tree.call_count, 1)

    def test_missing_offsite_receipt_blocks_stop_and_delete(self):
        with self.assertRaisesRegex(RuntimeError, 'offsite archive'):
            lifecycle.retire(self.config())
        self.assertEqual(self.mutations(), [])

    def test_changed_archive_source_blocks_delete(self):
        receipt, _ = self.archive()
        (self.app(OLD) / 'server.js').write_text('changed after archive')
        with self.assertRaisesRegex(RuntimeError, 'changed after archive'):
            lifecycle.retire(self.config(receipt=receipt))
        self.assertTrue((self.base / OLD).exists())
        self.assertFalse(any(c[:2] == ('pm2', 'delete') for c in self.calls))

    def test_source_changed_during_stop_is_preserved(self):
        receipt, _ = self.archive()
        self.stop_hook = lambda: (self.app(OLD) / 'server.js').write_text('changed during stop')
        with self.assertRaisesRegex(RuntimeError, 'changed after archive'):
            lifecycle.retire(self.config(receipt=receipt))
        self.assertTrue((self.base / OLD).exists())
        self.assertFalse(any(c[:2] == ('pm2', 'delete') for c in self.calls))

    def test_old_port_reference_blocks_even_when_process_is_stopped(self):
        self.rows[2]['pm2_env']['status'] = 'stopped'
        self.site.write_text(self.site.read_text() + '\nproxy_pass http://127.0.0.1:13025;')
        with self.assertRaisesRegex(RuntimeError, 'upstream|port reference'):
            lifecycle.retirement_plan(CURRENT, PREVIOUS)
        self.assertEqual(self.mutations(), [])

    def test_established_old_connection_blocks_retirement(self):
        self.connections = '127.0.0.1:13026 127.0.0.1:55555'
        with self.assertRaisesRegex(RuntimeError, 'connections remain'):
            lifecycle.retirement_plan(CURRENT, PREVIOUS)

    def test_retained_symlink_to_old_release_blocks_removal(self):
        (self.app(CURRENT) / 'linked-dependency').symlink_to(self.app(OLD) / 'server.js')
        with self.assertRaisesRegex(RuntimeError, 'links to a retiring'):
            lifecycle.retirement_plan(CURRENT, PREVIOUS)

    def test_mount_inside_old_release_blocks_removal(self):
        self.mounts += str(self.app(OLD)) + '\n'
        with self.assertRaisesRegex(RuntimeError, 'Mounted directory'):
            lifecycle.retirement_plan(CURRENT, PREVIOUS)

    def test_cross_service_or_traversal_release_is_rejected(self):
        for name in ('../unrelated', 'unrelated-20261119-27', 'studio-good/../../other'):
            with self.assertRaisesRegex(RuntimeError, 'Invalid Studio'):
                lifecycle.release_path(name)

    def test_pm2_name_cannot_authorize_an_unrelated_script(self):
        self.rows[2]['pm2_env']['pm_exec_path'] = '/unrelated/worker'
        with self.assertRaisesRegex(RuntimeError, 'does not match'):
            lifecycle.inventory()

    def test_pm2_identity_is_rechecked_before_targeted_mutation(self):
        row = {'id': 25, 'release': PREVIOUS}
        with self.assertRaisesRegex(RuntimeError, 'identity changed'):
            lifecycle.pm2_target('stop', row)
        self.assertEqual(self.mutations(), [])

    def test_unrelated_process_change_prevents_save_and_directory_removal(self):
        receipt, _ = self.archive()
        self.stop_hook = lambda: self.rows[-1].update(pid=999)
        with self.assertRaisesRegex(RuntimeError, 'Unrelated PM2'):
            lifecycle.retire(self.config(receipt=receipt))
        self.assertTrue((self.base / OLD).exists())
        self.assertFalse(any(c[:2] == ('pm2', 'save') for c in self.calls))

    def test_archive_hash_and_host_must_match(self):
        _, file = self.archive()
        with self.assertRaisesRegex(RuntimeError, 'another host'):
            lifecycle.verify_archive(file, 'root@other-host')
        value = json.loads(file.read_text())
        Path(value['archive']).write_bytes(b'corrupted')
        with self.assertRaisesRegex(RuntimeError, 'archive hash differs'):
            lifecycle.verify_archive(file, HOST)

    def zstd_receipt(self):
        _, receipt_file = self.archive()
        value = json.loads(receipt_file.read_text())
        tar_path, zstd_path = self.home / 'releases.tar', self.home / 'releases.tar.zst'
        with tarfile.open(tar_path, 'w', dereference=False) as stream:
            stream.add(self.base / OLD, arcname=OLD)
        with open(zstd_path, 'wb') as output:
            subprocess.run([shutil.which('zstd'), '-q', '-T1', '-3', '--long=28', '-c', '--', str(tar_path)],
                           stdout=output, check=True)
        value.update(archive=str(zstd_path), archiveBytes=zstd_path.stat().st_size,
                     archiveSha256=lifecycle.digest(zstd_path))
        receipt_file.write_text(json.dumps(value))
        return receipt_file, zstd_path

    @unittest.skipUnless(shutil.which('zstd'), 'zstd CLI is required for actual format roundtrip')
    def test_zstd_archive_roundtrip_checks_all_members_and_symlink(self):
        (self.app(OLD) / 'server-link').symlink_to('server.js')
        receipt_file, archive = self.zstd_receipt()
        verified = lifecycle.verify_archive(receipt_file, HOST)
        self.assertEqual(verified['archive'], str(archive))
        self.assertEqual(verified['manifest'], lifecycle.tree_manifest([OLD]))
        self.assertTrue(any(row['kind'] == 'symlink' for row in verified['manifest'].values()))

    @unittest.skipUnless(shutil.which('zstd'), 'zstd CLI is required for actual corrupted format verification')
    def test_zstd_truncated_footer_is_rejected_after_tar_members_are_read(self):
        receipt_file, archive = self.zstd_receipt()
        archive.write_bytes(archive.read_bytes()[:-3])
        value = json.loads(receipt_file.read_text())
        value.update(archiveBytes=archive.stat().st_size, archiveSha256=lifecycle.digest(archive))
        receipt_file.write_text(json.dumps(value))
        with self.assertRaisesRegex(RuntimeError, 'decompression failed'):
            lifecycle.verify_archive(receipt_file, HOST)

    @unittest.skipUnless(shutil.which('zstd'), 'zstd CLI is required for actual decoder exit-code verification')
    def test_zstd_nonzero_decoder_exit_is_rejected_even_after_valid_tar_frame(self):
        receipt_file, archive = self.zstd_receipt()
        with open(archive, 'ab') as stream:
            stream.write(b'this trailing frame is corrupt')
        value = json.loads(receipt_file.read_text())
        value.update(archiveBytes=archive.stat().st_size, archiveSha256=lifecycle.digest(archive))
        receipt_file.write_text(json.dumps(value))
        with self.assertRaisesRegex(RuntimeError, 'decompression failed'):
            lifecycle.verify_archive(receipt_file, HOST)

    def test_archive_must_include_all_manifest_entries(self):
        _, file = self.archive()
        receipt = json.loads(file.read_text())
        archive = Path(receipt['archive'])
        with tarfile.open(archive, 'w:gz'):
            pass
        receipt['archiveBytes'] = archive.stat().st_size
        receipt['archiveSha256'] = lifecycle.digest(archive)
        file.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(RuntimeError, 'incomplete'):
            lifecycle.verify_archive(file, HOST)

    def test_seal_refuses_asset_symlinks_and_resealing(self):
        link = self.app(OLD) / 'public/outside'
        link.symlink_to('/unrelated/file')
        with self.assertRaisesRegex(RuntimeError, 'symlink'):
            lifecycle.seal(self.base / OLD, 'apps/editor')
        link.unlink()
        lifecycle.seal(self.base / OLD, 'apps/editor')
        with self.assertRaisesRegex(RuntimeError, 'already sealed'):
            lifecycle.seal(self.base / OLD, 'apps/editor')

    def test_stage_copies_only_previous_native_static_not_inherited_history(self):
        self.prepare_candidate()
        (self.app(CURRENT) / '.next/static/inherited-from-ancient.css').write_text('older history')
        # Collision-free content hashes normally produce distinct names.
        native = self.app(CANDIDATE) / '.next/static/native.css'
        native.rename(native.with_name('candidate.css'))
        (self.base / CANDIDATE / lifecycle.ASSETS).unlink()
        lifecycle.seal(self.base / CANDIDATE, 'apps/editor')
        result = lifecycle.stage({**self.config(), 'release': CANDIDATE, 'port': 13028})
        self.assertEqual(result['onlineStudioLimit'], 2)
        self.assertTrue((self.app(CANDIDATE) / '.next/static/native.css').is_file())
        self.assertFalse((self.app(CANDIDATE) / '.next/static/inherited-from-ancient.css').exists())
        self.assertEqual((self.app(CANDIDATE) / 'public/complete.txt').read_text(), 'complete public ' + CANDIDATE)
        self.assertEqual(stat.S_IMODE((self.app(CANDIDATE) / '.env.local').stat().st_mode), 0o600)
        self.assertEqual(len([r for r in self.rows if r['name'].startswith('vilhil-studio') and r['pm2_env']['status'] == 'online']), 2)

    def test_stage_missing_manifest_does_not_start_candidate(self):
        self.prepare_candidate()
        (self.base / CANDIDATE / lifecycle.ASSETS).unlink()
        with self.assertRaisesRegex(RuntimeError, 'manifest'):
            lifecycle.stage({**self.config(), 'release': CANDIDATE, 'port': 13028})
        self.assertEqual(self.mutations(), [])

    def test_stage_rejects_third_online_version(self):
        self.prepare_candidate()
        self.rows[1]['pm2_env']['status'] = 'online'
        with self.assertRaisesRegex(RuntimeError, 'Only the current'):
            lifecycle.stage({**self.config(), 'release': CANDIDATE, 'port': 13028})

    def test_activate_failure_restores_exact_site_and_stops_candidate(self):
        self.prepare_candidate(online=True)
        receipt, _ = self.archive((PREVIOUS,))
        before = self.site.read_bytes()
        def verify(name):
            if name == CANDIDATE:
                raise RuntimeError('bad candidate build')
            return 'current-build'
        with patch.object(lifecycle, 'atomic_site', side_effect=lambda text, mode: self.site.write_text(text)), \
                patch.object(lifecycle, 'verify_public', side_effect=verify):
            with self.assertRaisesRegex(RuntimeError, 'bad candidate build'):
                lifecycle.activate({'current': CURRENT, 'release': CANDIDATE, 'receipt': receipt, 'apply': True})
        self.assertEqual(self.site.read_bytes(), before)
        self.assertEqual(self.rows[0]['pm2_env']['status'], 'online')
        self.assertEqual(next(r for r in self.rows if r['pm_id'] == 28)['pm2_env']['status'], 'stopped')
        self.assertTrue((self.base / PREVIOUS).exists())

    def test_successful_activation_archives_old_standby_and_cools_previous_current(self):
        self.prepare_candidate(online=True)
        receipt, _ = self.archive((PREVIOUS,))
        with patch.object(lifecycle, 'atomic_site', side_effect=lambda text, mode: self.site.write_text(text)):
            result = lifecycle.activate({'current': CURRENT, 'release': CANDIDATE, 'receipt': receipt, 'apply': True})
        self.assertEqual(result['active'], CANDIDATE)
        self.assertEqual(result['coldStandby'], CURRENT)
        self.assertFalse((self.base / PREVIOUS).exists())
        self.assertTrue((self.base / CURRENT).exists())
        self.assertTrue((self.base / CANDIDATE).exists())
        self.assertEqual(self.rows[0]['pm2_env']['status'], 'stopped')
        self.assertEqual(next(r for r in self.rows if r['pm_id'] == 28)['pm2_env']['status'], 'online')

    def test_stage_env_symlink_cannot_overwrite_external_file(self):
        self.prepare_candidate()
        sentinel = self.home / 'outside-environment'
        sentinel.write_text('untouched outside sentinel')
        target = self.app(CANDIDATE) / '.env.local'
        target.unlink()
        target.symlink_to(sentinel)
        with self.assertRaisesRegex(RuntimeError, 'symlink escapes'):
            lifecycle.stage({**self.config(), 'release': CANDIDATE, 'port': 13028})
        self.assertEqual(sentinel.read_text(), 'untouched outside sentinel')
        self.assertEqual(self.mutations(), [])

    def test_seal_rejects_dependency_link_outside_release(self):
        outside = self.home / 'outside-dependency'
        outside.write_text('do not read or package')
        (self.app(OLD) / 'node_modules').symlink_to(outside)
        with self.assertRaisesRegex(RuntimeError, 'symlink escapes'):
            lifecycle.seal(self.base / OLD, 'apps/editor')
        self.assertFalse((self.base / OLD / lifecycle.ASSETS).exists())

    def test_activate_drain_timeout_rolls_back_without_stopping_old_connection(self):
        self.prepare_candidate(online=True)
        receipt, _ = self.archive((PREVIOUS,))
        before = self.site.read_bytes()
        self.connections = '127.0.0.1:13027 127.0.0.1:55555'
        with patch.object(lifecycle, 'atomic_site', side_effect=lambda text, mode: self.site.write_text(text)):
            with self.assertRaisesRegex(RuntimeError, 'did not drain'):
                lifecycle.activate({'current': CURRENT, 'release': CANDIDATE, 'receipt': receipt, 'apply': True})
        self.assertEqual(self.site.read_bytes(), before)
        self.assertEqual(self.rows[0]['pm2_env']['status'], 'online')
        self.assertEqual(next(r for r in self.rows if r['pm_id'] == 28)['pm2_env']['status'], 'stopped')
        self.assertNotIn(('pm2', 'stop', '27'), self.calls)

    def test_retirement_failure_restarts_old_current_with_startup_health_retry(self):
        self.prepare_candidate(online=True)
        receipt, _ = self.archive((PREVIOUS,))
        before = self.site.read_bytes()
        failures = [0]
        def fail_retirement(config):
            old = next(r for r in lifecycle.inventory()[1] if r['release'] == CURRENT)
            lifecycle.pm2_target('stop', old)
            raise RuntimeError('retirement could not complete')
        def delayed_health(port):
            if port == 13027 and ('pm2', 'restart', '27') in self.calls and failures[0] == 0:
                failures[0] += 1
                raise ConnectionRefusedError('server still starting')
        with patch.object(lifecycle, 'atomic_site', side_effect=lambda text, mode: self.site.write_text(text)), \
                patch.object(lifecycle, 'retire', side_effect=fail_retirement), \
                patch.object(lifecycle, 'health', side_effect=delayed_health):
            with self.assertRaisesRegex(RuntimeError, 'retirement could not complete'):
                lifecycle.activate({'current': CURRENT, 'release': CANDIDATE, 'receipt': receipt, 'apply': True})
        self.assertEqual(failures[0], 1)
        self.assertIn(('pm2', 'restart', '27'), self.calls)
        self.assertEqual(self.site.read_bytes(), before)
        self.assertEqual(self.rows[0]['pm2_env']['status'], 'online')
        self.assertEqual(next(r for r in self.rows if r['pm_id'] == 28)['pm2_env']['status'], 'stopped')

    @contextlib.contextmanager
    def http_fixture(self, redirects):
        visited = []
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                visited.append(self.path)
                if self.path in redirects:
                    self.send_response(302)
                    self.send_header('Location', redirects[self.path])
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'trusted fixture')
            def log_message(self, *args):
                pass
        server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
        thread.start()
        try:
            yield 'http://127.0.0.1:' + str(server.server_port), visited
        finally:
            server.shutdown()
            thread.join(timeout=2)
            server.server_close()

    def test_external_redirect_is_rejected_before_target_is_contacted(self):
        with self.http_fixture({}) as (trap, contacted):
            with self.http_fixture({'/login': trap + '/login'}) as (origin, visited):
                with patch.object(lifecycle, 'ORIGIN', origin):
                    with self.assertRaisesRegex(RuntimeError, 'stay on Studio'):
                        lifecycle.request('/login')
                self.assertEqual(visited, ['/login'])
            self.assertEqual(contacted, [])

    def test_each_redirect_hop_rejects_same_origin_auth_callback_before_contact(self):
        redirects = {'/login': '/_next/static/redirect.css',
                     '/_next/static/redirect.css': '/api/auth/crm-callback?code=must-not-run'}
        with self.http_fixture(redirects) as (origin, visited):
            with patch.object(lifecycle, 'ORIGIN', origin):
                with self.assertRaisesRegex(RuntimeError, 'read-only Studio'):
                    lifecycle.request('/login')
            self.assertEqual(visited, ['/login', '/_next/static/redirect.css'])

    def test_real_turbopack_stylesheet_name_is_readable(self):
        stylesheet = '/_next/static/chunks/044~t4iwbsbjd.css'
        with self.http_fixture({}) as (origin, visited):
            with patch.object(lifecycle, 'ORIGIN', origin):
                self.assertEqual(lifecycle.request(stylesheet), b'trusted fixture')
        self.assertEqual(visited, [stylesheet])

    def test_direct_auth_probe_and_encoded_traversal_never_open_network(self):
        with patch.object(lifecycle.urllib.request, 'build_opener') as opener:
            for path in ('/api/auth/crm-callback', '/_next/static/%2e%2e/api/auth/crm-start', '/login/team'):
                with self.assertRaisesRegex(RuntimeError, 'read-only|Unsafe'):
                    lifecycle.request(path)
            opener.assert_not_called()


if __name__ == '__main__':
    unittest.main()
