"""Generic archival integration tests; SSH is simulated, tar content is verified for real."""
import copy
import hashlib
import io
import json
from pathlib import Path
import stat
import tarfile
import unittest
from unittest.mock import patch

import studio_archive
import test_studio_lifecycle as fixtures

lifecycle = fixtures.lifecycle
OLD, CURRENT, HOST = fixtures.OLD, fixtures.CURRENT, fixtures.HOST


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.LifecycleTests('test_default_retire_does_not_mutate')
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.home = self.fixture.home
        self.destination = self.home / 'offsite'
        self.config = {'host': HOST, 'archive_release': [OLD], 'directory': str(self.destination)}
        value, _ = self.fixture.archive()
        self.source = {key: value[key] for key in ('releases', 'manifest', 'treeSha256')}
        self.tar_bytes = Path(value['archive']).read_bytes()
        self.processes = []
        self.return_code = 0
        self.remote_hash = None

    def popen(self, args, stdin, stdout, stderr):
        owner = self
        class Input(io.BytesIO):
            def close(self):
                self.payload = self.getvalue()
                super().close()
        class Process:
            def __init__(self):
                self.stdin = Input()
                self.stdout = io.BytesIO(owner.tar_bytes)
                self.returncode = None
                marker = {'sha256': owner.remote_hash or hashlib.sha256(owner.tar_bytes).hexdigest(),
                          'bytes': len(owner.tar_bytes)}
                stderr.write(('STUDIO_ARCHIVE_STREAM ' + json.dumps(marker) + '\n').encode())
            def wait(self):
                self.returncode = owner.return_code
                return self.returncode
            def poll(self):
                return self.returncode
            def terminate(self):
                self.returncode = -15
        process = Process()
        self.processes.append((args, process))
        return process

    def run_archive(self, after=None):
        states = [self.source, self.source if after is None else after]
        with patch.object(studio_archive, 'read_manifest', side_effect=states), \
                patch.object(studio_archive.subprocess, 'Popen', side_effect=self.popen):
            return studio_archive.archive_releases(self.config, lifecycle)

    def test_valid_stream_produces_reusable_verified_receipt_and_private_files(self):
        result = self.run_archive()
        receipt = Path(result['receipt'])
        archive = Path(result['archive'])
        value = lifecycle.verify_archive(receipt, HOST)
        self.assertTrue(result['verified'])
        self.assertEqual(value['releases'], [OLD])
        self.assertEqual(value['manifest'], self.source['manifest'])
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(receipt.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(archive.parent.stat().st_mode), 0o700)
        command, process = self.processes[0]
        self.assertEqual(command[0], 'ssh')
        self.assertIn('StrictHostKeyChecking=yes', command)
        sent = json.loads(process.stdin.payload)
        self.assertEqual(sent['config']['releases'], [OLD])
        self.assertIn("'--hard-dereference'", sent['script'])
        self.assertEqual(self.fixture.mutations(), [])

    def test_explicit_multiple_releases_share_one_verified_archive(self):
        names = sorted([OLD, fixtures.PREVIOUS])
        value, _ = self.fixture.archive(tuple(names))
        self.source = {key: value[key] for key in ('releases', 'manifest', 'treeSha256')}
        self.tar_bytes = Path(value['archive']).read_bytes()
        self.config['archive_release'] = list(reversed(names))
        result = self.run_archive()
        self.assertEqual(result['releases'], names)
        self.assertEqual(lifecycle.verify_archive(result['receipt'], HOST)['releases'], names)

    def test_existing_destination_permissions_and_files_are_preserved(self):
        self.destination.mkdir(mode=0o755)
        self.destination.chmod(0o755)
        sentinel = self.destination / 'existing.txt'
        sentinel.write_text('existing shared material')
        result = self.run_archive()
        self.assertEqual(stat.S_IMODE(self.destination.stat().st_mode), 0o755)
        self.assertEqual(sentinel.read_text(), 'existing shared material')
        self.assertNotEqual(Path(result['archive']).parent, self.destination)
        self.assertEqual(stat.S_IMODE(Path(result['archive']).parent.stat().st_mode), 0o700)

    def test_remote_and_local_stream_checksum_mismatch_publishes_no_receipt(self):
        self.remote_hash = '0' * 64
        with self.assertRaisesRegex(RuntimeError, 'streams differ'):
            self.run_archive()
        self.assertFalse(list(self.destination.rglob('*.receipt.json')))
        self.assertTrue(list(self.destination.rglob('*.partial')))

    def test_truncated_tar_with_matching_stream_hash_is_not_a_verified_archive(self):
        self.tar_bytes = self.tar_bytes[:100]
        with self.assertRaises((RuntimeError, EOFError, tarfile.TarError)):
            self.run_archive()
        self.assertFalse(list(self.destination.rglob('*.receipt.json')))

    def test_source_changes_during_transfer_publish_no_verified_receipt(self):
        changed = copy.deepcopy(self.source)
        row = next(value for value in changed['manifest'].values() if value['kind'] == 'file')
        row['sha256'] = '0' * 64
        with self.assertRaisesRegex(RuntimeError, 'source changed'):
            self.run_archive(after=changed)
        self.assertFalse(list(self.destination.rglob('*.receipt.json')))
        self.assertTrue(list(self.destination.rglob('*.unverified')))

    def test_nonzero_remote_exit_retains_only_private_partial(self):
        self.return_code = 1
        with self.assertRaisesRegex(RuntimeError, 'stream failed'):
            self.run_archive()
        partial = next(self.destination.rglob('*.partial'))
        self.assertEqual(stat.S_IMODE(partial.stat().st_mode), 0o600)
        self.assertFalse(list(self.destination.rglob('*.receipt.json')))

    def test_release_traversal_and_shell_injection_are_rejected_before_ssh(self):
        with patch.object(studio_archive, 'read_manifest') as remote:
            for name in ('../other', 'unrelated-service', OLD + ';echo bad'):
                with self.assertRaisesRegex(RuntimeError, 'Studio IDs'):
                    studio_archive.archive_releases({**self.config, 'archive_release': [name]}, lifecycle)
            remote.assert_not_called()

    def test_destination_symlink_is_rejected_without_chmod_or_write(self):
        outside = self.home / 'shared-outside'
        outside.mkdir(mode=0o755)
        outside.chmod(0o755)
        self.destination.symlink_to(outside)
        with self.assertRaisesRegex(RuntimeError, 'symlinks'):
            self.run_archive()
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o755)
        self.assertEqual(list(outside.iterdir()), [])

    def remote_functions(self):
        namespace = lifecycle.__dict__.copy()
        exec(studio_archive.REMOTE, namespace)
        return namespace

    def test_remote_guard_rejects_online_or_routed_studio(self):
        function = self.remote_functions()['archive_guard']
        with self.assertRaisesRegex(RuntimeError, 'Stop selected'):
            function({'releases': [OLD]})
        self.fixture.rows[2]['pm2_env']['status'] = 'stopped'
        self.fixture.site.write_text(self.fixture.site.read_text() + '\nalias ' + str(self.fixture.base / OLD) + '/;')
        with self.assertRaisesRegex(RuntimeError, 'Nginx path'):
            function({'releases': [OLD]})
        self.assertEqual(self.fixture.mutations(), [])

    def test_remote_guard_and_manifest_only_read_selected_stopped_releases(self):
        self.fixture.rows[2]['pm2_env']['status'] = 'stopped'
        namespace = self.remote_functions()
        self.assertEqual(namespace['archive_guard']({'releases': [OLD]}), [OLD])
        with patch('sys.stdout', new_callable=io.StringIO) as output:
            namespace['archive_manifest']({'releases': [OLD]})
        result = json.loads(output.getvalue())
        self.assertEqual(result, self.source)
        self.assertTrue(all(name.startswith(OLD + '/') or name == OLD for name in result['manifest']))
        self.assertEqual(self.fixture.mutations(), [])

    def test_remote_guard_rejects_unsupported_release_before_supervisor_access(self):
        before = len(self.fixture.calls)
        with self.assertRaisesRegex(RuntimeError, 'Invalid Studio'):
            self.remote_functions()['archive_guard']({'releases': ['other-20261119-01']})
        self.assertEqual(len(self.fixture.calls), before)


if __name__ == '__main__':
    unittest.main()
