"""Offsite-only Studio release archival; the remote side never creates an archive file."""
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import uuid


# Executed with the lifecycle module's functions in the same namespace.
REMOTE = r'''
def archive_guard(config):
    names = config['releases']
    require(names and len(names) == len(set(names)), 'Archive release IDs must be nonempty and unique')
    for name in names:
        release_path(name)
    _, studio = inventory()
    selected = [row for row in studio if row['release'] in names]
    require(all(row['status'] == 'stopped' for row in selected), 'Stop selected Studio versions before archiving')
    routes = nginx_text()
    for name in names:
        require(str(BASE / name) not in routes, 'Archived release still has an Nginx path reference')
    for row in selected:
        require(not re.search(r'(?<!\d)' + str(row['port']) + r'(?!\d)', routes), 'Archived release still has an Nginx port reference')
    require(not connected([row['port'] for row in selected]), 'Archived release has established connections')
    check_paths([], names)
    return names


def archive_manifest(config):
    names = archive_guard(config)
    manifest = tree_manifest(names)
    print(json.dumps({'releases': names, 'manifest': manifest,
                      'treeSha256': hashlib.sha256(canonical(manifest)).hexdigest()}, separators=(',', ':')))


def archive_stream(config):
    names = archive_guard(config)
    args = ['nice', '-n', '15', 'ionice', '-c', '3', 'tar', '--hard-dereference',
            '--acls', '--xattrs', '--numeric-owner', '--use-compress-program=gzip -1',
            '-C', str(BASE), '-cpf', '-', '--'] + names
    child = subprocess.Popen(args, stdout=subprocess.PIPE)
    checksum, size = hashlib.sha256(), 0
    try:
        while True:
            chunk = child.stdout.read(1024 * 1024)
            if not chunk:
                break
            checksum.update(chunk)
            size += len(chunk)
            sys.stdout.buffer.write(chunk)
        sys.stdout.buffer.flush()
        require(child.wait() == 0, 'Remote archive tar failed')
    finally:
        child.stdout.close()
        if child.poll() is None:
            child.terminate()
            child.wait()
    print('STUDIO_ARCHIVE_STREAM ' + json.dumps({'sha256': checksum.hexdigest(), 'bytes': size}),
          file=sys.stderr, flush=True)
'''


def ssh_command(host):
    return ['ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
            '-o', 'ConnectTimeout=20', '-o', 'ClearAllForwardings=yes',
            '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=3', host]


def remote_payload(lifecycle, names, action):
    bootstrap = ('import json,sys;p=json.load(sys.stdin);n={"__name__":"studio_archive_worker"};'
                 'exec(p["script"],n);n[p["action"]](p["config"])')
    payload = {'script': Path(lifecycle.__file__).read_text() + '\n' + REMOTE,
               'action': action, 'config': {'releases': names}}
    return 'python3 -c ' + shlex.quote(bootstrap), json.dumps(payload).encode()


def read_manifest(host, names, lifecycle):
    remote, payload = remote_payload(lifecycle, names, 'archive_manifest')
    result = subprocess.run(ssh_command(host) + [remote], input=payload,
                            capture_output=True, timeout=1800)
    lifecycle.require(result.returncode == 0, 'Remote Studio archive inventory failed')
    value = json.loads(result.stdout)
    lifecycle.require(value.get('releases') == names, 'Remote archive release list differs')
    lifecycle.require(hashlib.sha256(lifecycle.canonical(value['manifest'])).hexdigest()
                      == value.get('treeSha256'), 'Remote archive manifest hash differs')
    return value


def stream_archive(host, names, partial, lifecycle):
    remote, payload = remote_payload(lifecycle, names, 'archive_stream')
    local_hash, size = hashlib.sha256(), 0
    # Stderr is bounded in memory and private on disk; tar writes archive bytes only to stdout.
    with tempfile.TemporaryFile(dir=partial.parent) as errors:
        process = subprocess.Popen(ssh_command(host) + [remote], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=errors)
        try:
            process.stdin.write(payload)
            process.stdin.close()
            with open(partial, 'xb', opener=lambda path, flags: os.open(path, flags, 0o600)) as output:
                for chunk in iter(lambda: process.stdout.read(1024 * 1024), b''):
                    output.write(chunk)
                    local_hash.update(chunk)
                    size += len(chunk)
                output.flush()
                os.fsync(output.fileno())
            lifecycle.require(process.wait() == 0, 'Studio archive stream failed; private partial retained')
        finally:
            if process.stdin and not process.stdin.closed:
                process.stdin.close()
            process.stdout.close()
            if process.poll() is None:
                process.terminate()
                process.wait()
        errors.seek(max(0, errors.seek(0, os.SEEK_END) - 65536))
        lines = errors.read().decode(errors='replace').splitlines()
    markers = [line.removeprefix('STUDIO_ARCHIVE_STREAM ') for line in lines
               if line.startswith('STUDIO_ARCHIVE_STREAM ')]
    lifecycle.require(len(markers) == 1, 'Remote archive checksum is missing or ambiguous')
    remote_sum = json.loads(markers[0])
    lifecycle.require(remote_sum == {'sha256': local_hash.hexdigest(), 'bytes': size},
                      'Remote and local archive streams differ')
    return remote_sum


def archive_releases(config, lifecycle):
    host, names = config.get('host'), config.get('archive_release') or []
    lifecycle.require(isinstance(host, str) and re.fullmatch(r'[A-Za-z0-9_.@:-]+', host)
                      and not host.startswith('-'), 'A valid --host is required')
    lifecycle.require(names and len(names) == len(set(names))
                      and all(isinstance(name, str) and lifecycle.RELEASE.fullmatch(name) for name in names),
                      'Provide unique --archive-release Studio IDs')
    names = sorted(names)
    lifecycle.require(config.get('directory'), '--directory is required for the local offsite archive')
    directory = Path(config['directory']).expanduser()
    lifecycle.require(directory.is_absolute() and '..' not in directory.parts and not directory.is_symlink(),
                      'Archive destination must be an absolute local directory, without traversal or symlinks')
    previous_umask = os.umask(0o077)
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = directory.resolve()
        lifecycle.require(directory.is_dir(), 'Archive destination is not a directory')
        label = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
        # Preserve permissions and contents of any existing destination container.
        directory = directory / ('studio-archive-' + label)
        directory.mkdir(mode=0o700)
        archive = directory / ('studio-releases-' + label + '.tar.gz')
        partial = archive.with_name(archive.name + '.partial')
        receipt_file = archive.with_name(archive.name + '.receipt.json')
        pending = receipt_file.with_name(receipt_file.name + '.unverified')
        before = read_manifest(host, names, lifecycle)
        checksum = stream_archive(host, names, partial, lifecycle)
        lifecycle.require(not archive.exists(), 'Archive output already exists')
        partial.rename(archive)
        receipt = {'schemaVersion': 1, 'host': host, 'base': str(lifecycle.BASE),
                   'archive': str(archive), 'archiveBytes': checksum['bytes'],
                   'archiveSha256': checksum['sha256'], **before}
        with open(pending, 'x', opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
            json.dump(receipt, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        lifecycle.verify_archive(pending, host)
        after = read_manifest(host, names, lifecycle)
        lifecycle.require(after == before, 'Remote source changed during archive; no verified receipt was published')
        pending.rename(receipt_file)
        return {'verified': True, 'archive': str(archive), 'receipt': str(receipt_file),
                'releases': names, 'entries': len(before['manifest']),
                'archiveBytes': checksum['bytes'], 'archiveSha256': checksum['sha256']}
    finally:
        os.umask(previous_umask)
