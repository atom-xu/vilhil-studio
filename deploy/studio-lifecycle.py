#!/usr/bin/env python3
"""Studio-only release lifecycle. Mutations require --apply; archives stay off-server.

Run locally with --host root@HOST. `seal` prepares a complete release before upload.
`archive` streams stopped releases directly to a private local directory and verifies them.
`retire`/`activate` accept an offsite receipt verified against its local tar archive.
No database migrations, application data operations, or other-app commands are run.
"""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request

BASE = Path('/var/www/vilhil-studio-releases')
SITE = Path('/etc/nginx/sites-enabled/studio.vilhil.cn')
ORIGIN = 'https://studio.vilhil.cn'
STORAGE = '/var/lib/vilhil-studio/demos'
RELEASE = re.compile(r'studio-[a-z0-9][a-z0-9-]*-\d{8}-\d+')
ASSETS = 'lifecycle-assets.json'


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def digest(path):
    h = hashlib.sha256()
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def command(*args):
    result = subprocess.run(args, capture_output=True, text=True, timeout=120)
    require(result.returncode == 0, 'Command failed: ' + ' '.join(args[:2]))
    return result.stdout


def release_path(name):
    require(isinstance(name, str) and RELEASE.fullmatch(name), 'Invalid Studio release ID')
    require(BASE.resolve() == BASE and not BASE.is_symlink(), 'Release base must be a real directory')
    path = BASE / name
    require(path.is_dir() and not path.is_symlink() and path.resolve() == path,
            'Release must be a direct real child of the Studio release base')
    return path


def app_path(name):
    root = release_path(name)
    manifest_file = root / 'release-manifest.json'
    require(manifest_file.is_file() and not manifest_file.is_symlink(), 'Release manifest must be a regular local file')
    manifest = json.loads(manifest_file.read_text())
    relative = manifest.get('appRelative', 'apps/editor')
    require(isinstance(relative, str) and not Path(relative).is_absolute()
            and '..' not in Path(relative).parts, 'Unsafe appRelative')
    app = root / 'standalone' / relative
    require(app.resolve().is_relative_to(root) and (app / 'server.js').is_file()
            and (app / 'server.js').resolve().is_relative_to(root), 'Missing self-contained standalone app')
    return app


def inventory():
    rows = json.loads(command('pm2', 'jlist'))
    studio = []
    for row in rows:
        name = row.get('name', '')
        if not name.startswith('vilhil-studio-'):
            continue
        release = name.removeprefix('vilhil-')
        require(RELEASE.fullmatch(release), 'Unrecognized Studio PM2 process: ' + name)
        env = row.get('pm2_env', {})
        script = Path(env.get('pm_exec_path', ''))
        require(script == app_path(release) / 'server.js', 'Studio PM2 script does not match its release')
        port = int(env.get('PORT', 0))
        require(1024 < port < 65536, 'Invalid Studio port')
        require(env.get('HOSTNAME') == '127.0.0.1', 'Studio must listen on loopback')
        studio.append({'release': release, 'id': row['pm_id'], 'name': name, 'port': port,
                       'status': env.get('status'), 'pid': row.get('pid'), 'env': env})
    legacy = [r for r in rows if r.get('name') == 'vilhil-studio']
    require(all(r.get('pm2_env', {}).get('status') != 'online' for r in legacy),
            'Legacy Studio is online; inspect it before continuing')
    return rows, studio


def unrelated_signature(rows):
    # Hash opaque shared-supervisor metadata; never inspect other apps' files or APIs.
    fields = ('pm_exec_path', 'pm_cwd', 'exec_interpreter', 'args', 'exec_mode', 'env',
              'status', 'restart_time', 'instances', 'autorestart')
    return hashlib.sha256(canonical([
        {'id': r.get('pm_id'), 'name': r.get('name'), 'pid': r.get('pid'),
         'config': {k: r.get('pm2_env', {}).get(k) for k in fields}}
        for r in rows if not r.get('name', '').startswith('vilhil-studio')
    ])).hexdigest()


def public_rows(rows):
    return [{k: v for k, v in row.items() if k != 'env'} for row in rows]


def nginx_text():
    return command('nginx', '-T')


def assert_active(text, row):
    matches = re.findall(r'proxy_pass\s+http://127\.0\.0\.1:(\d+)\s*;', SITE.read_text())
    require(matches and set(matches) == {str(row['port'])}, 'Studio site upstream is not the expected current version')
    require(row['status'] == 'online', 'Current Studio is not online')
    require(str(app_path(row['release'])) in text, 'Current release is not referenced by Nginx')


def connected(ports):
    lines = command('ss', '-tnp', 'state', 'established').splitlines()
    return [line for line in lines if any(re.search(r':' + str(p) + r'\b', line) for p in ports)]


def check_paths(keep, old):
    roots = [release_path(name) for name in old]
    mounts = command('findmnt', '-rn', '-o', 'TARGET').splitlines()
    for root in roots:
        require(not any(Path(m) == root or Path(m).is_relative_to(root) for m in mounts),
                'Mounted directory inside a retiring release')
    for name in keep:
        root = release_path(name)
        for directory, dirs, files in os.walk(root, followlinks=False):
            for entry in dirs + files:
                path = Path(directory) / entry
                if path.is_symlink():
                    target = path.resolve()
                    require(not any(target == old_root or target.is_relative_to(old_root) for old_root in roots),
                            'Retained release links to a retiring release: ' + str(path))


def retirement_plan(current, previous):
    require(current != previous, 'Current and cold standby must differ')
    release_path(current); release_path(previous)
    rows, studio = inventory()
    by_name = {r['release']: r for r in studio}
    require(current in by_name and previous in by_name, 'Current and standby PM2 definitions are required')
    text = nginx_text()
    assert_active(text, by_name[current])
    old = sorted(p.name for p in BASE.iterdir() if p.is_dir() and RELEASE.fullmatch(p.name)
                 and p.name not in (current, previous))
    for name in old:
        require(str(BASE / name) not in text, 'A retiring release still has an Nginx path reference')
    stop = [r for r in studio if r['release'] != current and r['status'] == 'online']
    for row in [r for r in studio if r['release'] != current]:
        require(not re.search(r'(?<!\d)' + str(row['port']) + r'(?!\d)', text),
                'A retiring process still has an Nginx port reference')
    require(not connected([r['port'] for r in stop]), 'Old Studio connections remain; retry after they drain')
    check_paths([current, previous], old)
    return {'current': current, 'previous': previous, 'old': old,
            'stop': public_rows(stop), 'studio': public_rows(studio)}, unrelated_signature(rows)


def health(port):
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            raise RuntimeError('Studio health must not redirect')
    opener = urllib.request.build_opener(NoRedirect())
    with opener.open(f'http://127.0.0.1:{port}/api/health', timeout=10) as response:
        value = json.load(response)
        require(response.status == 200 and value.get('status') == value.get('db') == 'ok', 'Studio health failed')


def wait_health(port):
    for attempt in range(15):
        try:
            health(port)
            return
        except Exception:
            if attempt == 14:
                raise
            time.sleep(1)


def validate_probe_url(url):
    target, origin = urllib.parse.urlsplit(url), urllib.parse.urlsplit(ORIGIN)
    require((target.scheme, target.hostname, target.port) == (origin.scheme, origin.hostname, origin.port)
            and target.username is None and target.password is None, 'Probe redirect must stay on Studio')
    path = target.path
    require('%' not in path and '\\' not in path and '..' not in path.split('/'), 'Unsafe Studio probe path')
    allowed = (path in ('/login', '/api/health')
               or re.fullmatch(r'/(?:_next/static|brand|skills|demos)/[A-Za-z0-9/_.,@+~-]+', path)
               or re.fullmatch(r'/(?:api/report/share|api/share|share)/[A-Za-z0-9_\-]+(?:/document)?', path))
    require(allowed, 'Probe path is not an approved read-only Studio endpoint')


class StudioRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_probe_url(urllib.parse.urljoin(req.full_url, newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def request(path):
    require(path.startswith('/') and not path.startswith('//'), 'Probe must be an origin-relative path')
    validate_probe_url(ORIGIN + path)
    req = urllib.request.Request(ORIGIN + path, headers={'Cache-Control': 'no-cache', 'Connection': 'close'}, method='GET')
    opener = urllib.request.build_opener(StudioRedirect())
    with opener.open(req, timeout=15) as response:
        validate_probe_url(response.geturl())
        require(response.status == 200, 'Studio HTTPS probe failed')
        return response.read()


def verify_public(release):
    build = (app_path(release) / '.next/BUILD_ID').read_text().strip()
    html = request('/login').decode()
    require(build in html, 'Formal site is not serving the expected build')
    styles = re.findall(r'href="([^"<>]+\.css(?:\?[^"<>]*)?)"', html)
    require(styles, 'Formal login page has no stylesheet')
    style = urllib.parse.urlsplit(styles[0])
    require(not style.netloc and not style.scheme, 'Stylesheet must come from Studio')
    request(styles[0])
    return build


def pm2_target(action, row):
    _, current = inventory()
    found = next((r for r in current if r['id'] == row['id']), None)
    require(found and found['release'] == row['release'], 'PM2 identity changed before mutation')
    command('pm2', action, str(row['id']))


def save_preserving_others(signature):
    require(unrelated_signature(inventory()[0]) == signature, 'Unrelated PM2 metadata changed; refusing save')
    # PM2 maintains dump.pm2.bak; save twice so neither saved list resurrects retired versions.
    command('pm2', 'save')
    command('pm2', 'save')
    require(unrelated_signature(inventory()[0]) == signature, 'Unrelated PM2 metadata changed')


def tree_manifest(names):
    manifest = {}
    for name in names:
        root = release_path(name)
        for directory, dirs, files in os.walk(root, followlinks=False):
            for item in [Path(directory)] + [Path(directory) / n for n in files + dirs
                                             if (Path(directory) / n).is_symlink() or n in files]:
                info = item.lstat()
                row = {'mode': stat.S_IMODE(info.st_mode)}
                if item.is_symlink():
                    row.update(kind='symlink', target=os.readlink(item))
                elif item.is_dir():
                    row.update(kind='dir')
                else:
                    require(stat.S_ISREG(info.st_mode), 'Unsupported file in release archive')
                    row.update(kind='file', size=info.st_size, sha256=digest(item))
                manifest[str(item.relative_to(BASE))] = row
    return manifest


@contextlib.contextmanager
def open_release_archive(path):
    if not str(path).endswith('.tar.zst'):
        with tarfile.open(path, 'r:*') as stream:
            yield stream
        return
    decoder = shutil.which('zstd')
    require(decoder, 'zstd is required to verify a .tar.zst archive')
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen([decoder, '-d', '-q', '--long=28', '-c', '--', str(path)],
                                   stdout=subprocess.PIPE, stderr=errors)
        try:
            with tarfile.open(fileobj=process.stdout, mode='r|') as stream:
                yield stream
            # Tar ends before its decoder necessarily reaches the compressed footer.
            # Drain output so footer corruption/nonzero status cannot pass verification.
            for _ in iter(lambda: process.stdout.read(1024 * 1024), b''):
                pass
            require(process.wait() == 0, 'Zstandard archive decompression failed')
        finally:
            process.stdout.close()
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def verify_archive(receipt_path, host):
    receipt = json.loads(Path(receipt_path).read_text())
    require(receipt.get('schemaVersion') == 1 and receipt.get('base') == str(BASE), 'Unsupported archive receipt')
    require(receipt.get('host') == host, 'Offsite archive belongs to another host')
    names = receipt.get('releases', [])
    require(names and len(names) == len(set(names)) and all(RELEASE.fullmatch(n) for n in names), 'Invalid archive release list')
    archive = Path(receipt['archive'])
    require(archive.is_absolute() and archive.is_file(), 'Offsite archive is missing')
    require(archive.stat().st_size == receipt['archiveBytes'] and digest(archive) == receipt['archiveSha256'], 'Offsite archive hash differs')
    manifest = receipt['manifest']
    require(hashlib.sha256(canonical(manifest)).hexdigest() == receipt['treeSha256'], 'Manifest hash differs')
    seen = set()
    with open_release_archive(archive) as stream:
        for entry in stream:
            name = entry.name.removeprefix('./').rstrip('/')
            require(name not in seen and name in manifest, 'Unexpected or duplicate archive entry')
            require(not Path(name).is_absolute() and '..' not in Path(name).parts
                    and name.split('/')[0] in names, 'Unsafe archive path')
            row = manifest[name]
            require(stat.S_IMODE(entry.mode) == row['mode'], 'Archive permissions differ')
            if row['kind'] == 'file':
                require(entry.isfile() and entry.size == row['size'], 'Archive file metadata differs')
                h = hashlib.sha256()
                with stream.extractfile(entry) as file:
                    for chunk in iter(lambda: file.read(1024 * 1024), b''):
                        h.update(chunk)
                require(h.hexdigest() == row['sha256'], 'Archive file hash differs')
            elif row['kind'] == 'symlink':
                require(entry.issym() and entry.linkname == row['target'], 'Archive symlink differs')
            else:
                require(row['kind'] == 'dir' and entry.isdir(), 'Archive directory differs')
            seen.add(name)
    require(seen == set(manifest), 'Archive is incomplete')
    return receipt


def verify_receipt_scope(receipt, old):
    require(receipt and receipt.get('offsiteVerified') is True, 'Verified local offsite archive is required')
    require(set(receipt['releases']) == set(old), 'Archive must cover exactly the retiring releases')


def verify_receipt_source(receipt, old):
    verify_receipt_scope(receipt, old)
    require(tree_manifest(old) == receipt['manifest'], 'Release changed after archive verification')


def retire(config):
    plan, signature = retirement_plan(config['current'], config['previous'])
    health(next(r['port'] for r in plan['studio'] if r['release'] == config['current']))
    verify_public(config['current'])
    if plan['old']:
        if config['apply']:
            verify_receipt_scope(config.get('receipt'), plan['old'])
        else:
            verify_receipt_source(config.get('receipt'), plan['old'])
    if not config['apply']:
        return plan
    for row in plan['stop']:
        pm2_target('stop', row)
    # Recheck after stop; never remove a path on evidence from an earlier plan alone.
    fresh, _ = retirement_plan(config['current'], config['previous'])
    if fresh['old']:
        verify_receipt_source(config.get('receipt'), fresh['old'])
    _, studio = inventory()
    for row in studio:
        if row['release'] in fresh['old']:
            pm2_target('delete', row)
    save_preserving_others(signature)
    for name in fresh['old']:
        root = release_path(name)
        require(not root.is_symlink(), 'Retiring path became a symlink')
        shutil.rmtree(root)
    health(next(r['port'] for r in plan['studio'] if r['release'] == config['current']))
    verify_public(config['current'])
    return {'applied': True, 'removed': fresh['old'], 'coldStandby': config['previous'],
            'active': config['current'], 'stopped': [r['release'] for r in plan['stop']]}


def asset_files(directory):
    result = {}
    require(directory.is_dir() and not directory.is_symlink(), 'Missing complete asset directory')
    for current, dirs, files in os.walk(directory, followlinks=False):
        for name in dirs + files:
            path = Path(current) / name
            require(not path.is_symlink(), 'Asset symlinks are not allowed')
        for name in files:
            path = Path(current) / name
            require(path.is_file(), 'Asset is not a regular file')
            result[str(path.relative_to(directory))] = digest(path)
    require(result, 'Asset directory is empty')
    return result


def self_contained(root):
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            file = Path(directory) / name
            require(not file.is_symlink() or file.resolve().is_relative_to(root), 'Package symlink escapes its release')


def write_private(path, data, root):
    require(path.parent.resolve().is_relative_to(root) and not path.is_symlink(), 'Unsafe private-file destination')
    with tempfile.NamedTemporaryFile(mode='wb', dir=path.parent, prefix='.studio-private-', delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def seal(directory, relative):
    root = Path(directory).resolve()
    app = root / 'standalone' / relative
    require(not Path(relative).is_absolute() and '..' not in Path(relative).parts
            and app.resolve().is_relative_to(root), 'Unsafe app path')
    self_contained(root)
    require((app / 'server.js').is_file(), 'Missing standalone server')
    target = root / ASSETS
    require(not target.exists(), 'Assets were already sealed; do not seal an inherited deployment')
    value = {'schemaVersion': 1, 'appRelative': relative,
             'static': asset_files(app / '.next/static'), 'public': asset_files(app / 'public')}
    target.write_text(json.dumps(value, indent=2) + '\n')
    return {'manifest': str(target), 'nativeStaticFiles': len(value['static']), 'publicFiles': len(value['public'])}


def load_assets(name):
    root, app = release_path(name), app_path(name)
    self_contained(root)
    require((root / ASSETS).is_file() and not (root / ASSETS).is_symlink(), 'Native asset manifest must be a regular local file')
    value = json.loads((root / ASSETS).read_text())
    require(value.get('schemaVersion') == 1, 'Unsupported native asset manifest')
    require(value['public'] == asset_files(app / 'public'), 'Complete public assets differ from sealed package')
    for key, expected in value['static'].items():
        require(not Path(key).is_absolute() and '..' not in Path(key).parts, 'Unsafe static asset path')
        file = app / '.next/static' / key
        require(file.is_file() and not file.is_symlink() and digest(file) == expected, 'Native static asset differs')
    return value


def stage(config):
    current, candidate = config['current'], config['release']
    plan, signature = retirement_plan(current, config['previous'])
    require(candidate != current and candidate != config['previous'], 'Candidate must be a new release')
    require(not [r for r in plan['studio'] if r['release'] != current and r['status'] == 'online'],
            'Only the current Studio may be online before staging')
    require(not plan['old'] or plan['old'] == [candidate], 'Retire existing old releases before staging')
    root, app = release_path(candidate), app_path(candidate)
    require(not (root / 'ecosystem.private.json').exists(), 'Candidate was already staged')
    self_contained(root)
    native, prior = load_assets(candidate), load_assets(current)
    require(set(asset_files(app / '.next/static')) == set(native['static']), 'Candidate already contains inherited static files')
    _, studio = inventory()
    port = config['port']
    require(1024 < port < 65536 and port not in [r['port'] for r in studio], 'Candidate port is already assigned')
    require(not re.search(r':' + str(port) + r'\b', command('ss', '-ltn')), 'Candidate port is already listening')
    if not config['apply']:
        return {'stage': candidate, 'port': port, 'inheritNativeStaticOnlyFrom': current}
    source = next(r for r in inventory()[1] if r['release'] == current)
    for key, expected in prior['static'].items():
        origin, destination = app_path(current) / '.next/static' / key, app / '.next/static' / key
        if destination.exists():
            require(digest(destination) == expected, 'Static hash collision')
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(origin, destination)
    source_env = app_path(current) / '.env.local'
    require(source_env.is_file() and not source_env.is_symlink()
            and source_env.resolve().is_relative_to(release_path(current)), 'Unsafe source environment file')
    write_private(app / '.env.local', source_env.read_bytes(), root)
    allowed = ('POSTGRES_URL', 'BETTER_AUTH_SECRET', 'NEXT_PUBLIC_APP_URL', 'RESEND_API_KEY',
               'SENTRY_DSN', 'NEXT_PUBLIC_SENTRY_DSN', 'NEXT_PUBLIC_GOOGLE_MAPS_API_KEY',
               'STUDIO_CRM_CLIENT_SECRET', 'STUDIO_CRM_URL', 'STUDIO_PUBLIC_REGISTRATION')
    env = {key: source['env'][key] for key in allowed if key in source['env']}
    env.update(NODE_ENV='production', PORT=str(port), HOSTNAME='127.0.0.1', STUDIO_DEMO_STORAGE=STORAGE)
    ecosystem = {'apps': [{'name': 'vilhil-' + candidate, 'script': str(app / 'server.js'),
                           'cwd': str(root / 'standalone'), 'interpreter': source['env']['exec_interpreter'],
                           'env': env, 'autorestart': True, 'kill_timeout': 10000, 'time': True}]}
    config_path = root / 'ecosystem.private.json'
    with open(config_path, 'x', opener=lambda p, f: os.open(p, f, 0o600)) as stream:
        json.dump(ecosystem, stream)
    try:
        command('pm2', 'start', str(config_path))
        wait_health(port)
        require(next(r for r in inventory()[1] if r['release'] == candidate)['status'] == 'online', 'Candidate PM2 is not online')
        save_preserving_others(signature)
    except Exception:
        row = next((r for r in inventory()[1] if r['release'] == candidate), None)
        if row:
            pm2_target('stop', row)
        save_preserving_others(signature)
        raise
    return {'staged': candidate, 'port': port, 'onlineStudioLimit': 2}


def atomic_site(text, mode):
    target = SITE.resolve()
    require(target.parent in (Path('/etc/nginx/sites-available'), Path('/etc/nginx/sites-enabled'))
            and 'studio' in target.name, 'Unexpected Studio site target')
    with tempfile.NamedTemporaryFile(mode='w', dir=target.parent, prefix='.studio-', delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        os.chmod(temporary, mode)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def activate(config):
    current, candidate = config['current'], config['release']
    require(current != candidate, 'Candidate and current must differ')
    rows, studio = inventory()
    signature = unrelated_signature(rows)
    by_name = {r['release']: r for r in studio}
    require(current in by_name and candidate in by_name, 'Both current and candidate processes must exist')
    require({r['release'] for r in studio if r['status'] == 'online'} == {current, candidate}, 'Expected exactly current and candidate online')
    assert_active(nginx_text(), by_name[current])
    health(by_name[current]['port']); health(by_name[candidate]['port'])
    load_assets(candidate)
    require((app_path(current) / '.env.local').read_bytes() == (app_path(candidate) / '.env.local').read_bytes(), 'Production environment differs')
    old = sorted(p.name for p in BASE.iterdir() if p.is_dir() and RELEASE.fullmatch(p.name)
                 and p.name not in (current, candidate))
    check_paths([current, candidate], old)
    if old:
        verify_receipt_source(config.get('receipt'), old)
    probes = {path: hashlib.sha256(request(path)).hexdigest() for path in config.get('probe', [])}
    before, mode = SITE.read_text(), stat.S_IMODE(SITE.stat().st_mode)
    old_proxy = f'proxy_pass http://127.0.0.1:{by_name[current]["port"]};'
    new_proxy = f'proxy_pass http://127.0.0.1:{by_name[candidate]["port"]};'
    require(old_proxy in before, 'Unexpected current proxy syntax')
    after = before.replace(old_proxy, new_proxy).replace(str(app_path(current)), str(app_path(candidate)))
    if not config['apply']:
        return {'activate': candidate, 'coldStandby': current, 'archiveThenRemove': old}
    backup = release_path(candidate) / 'nginx-before.conf'
    require(not backup.exists(), 'Candidate was already activated; inspect its recorded state')
    backup.write_text(before); os.chmod(backup, 0o600)
    try:
        atomic_site(after, mode)
        command('nginx', '-t'); command('systemctl', 'reload', 'nginx')
        for attempt in range(10):
            try:
                verify_public(candidate)
                break
            except Exception:
                if attempt == 9:
                    raise
                time.sleep(0.5)
        require(all(hashlib.sha256(request(path)).hexdigest() == expected for path, expected in probes.items()), 'Studio business probe changed')
        # Keep the previous process until existing requests drain. Never force an SSE disconnect.
        for attempt in range(30):
            if not connected([by_name[current]['port']]):
                break
            time.sleep(1)
        else:
            raise RuntimeError('Previous Studio connections did not drain within 30 seconds')
        result = retire({**config, 'current': candidate, 'previous': current})
        result['buildId'] = verify_public(candidate)
        return result
    except Exception as failure:
        try:
            fresh = {r['release']: r for r in inventory()[1]}
            require(current in fresh and candidate in fresh, 'Rollback process definitions are missing')
            if fresh[current]['status'] != 'online':
                pm2_target('restart', fresh[current])
            wait_health(fresh[current]['port'])
            atomic_site(before, mode)
            command('nginx', '-t'); command('systemctl', 'reload', 'nginx')
            verify_public(current)
            pm2_target('stop', fresh[candidate])
            save_preserving_others(signature)
        except Exception as rollback_failure:
            raise RuntimeError('Activation failed; rollback needs attention: ' + str(rollback_failure)) from failure
        raise


def worker(config):
    require(sys.platform.startswith('linux'), 'Server operations require Linux')
    if config.get('apply') and not config.get('_locked'):
        with open('/var/lock/vilhil-studio-release.lock', 'a') as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return worker({**config, '_locked': True})
    action = config['action']
    if action == 'plan':
        result = retirement_plan(config['current'], config['previous'])[0]
    elif action == 'retire':
        result = retire(config)
    elif action == 'stage':
        result = stage(config)
    elif action == 'activate':
        result = activate(config)
    else:
        raise RuntimeError('Unsupported server action')
    print(json.dumps(result, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['plan', 'archive', 'seal', 'verify-receipt', 'retire', 'stage', 'activate'])
    parser.add_argument('--host', help='SSH destination; known host key and batch authentication required')
    parser.add_argument('--current')
    parser.add_argument('--previous')
    parser.add_argument('--release')
    parser.add_argument('--port', type=int)
    parser.add_argument('--directory')
    parser.add_argument('--archive-release', action='append', default=[], help='Stopped Studio release to archive offsite; repeat for multiple releases')
    parser.add_argument('--app-relative', default='apps/editor')
    parser.add_argument('--receipt')
    parser.add_argument('--probe', action='append', default=[], help='Studio origin-relative immutable GET to compare before/after activation')
    parser.add_argument('--apply', action='store_true', help='Apply server mutations (otherwise only validate and plan)')
    args = parser.parse_args()
    config = vars(args).copy()
    if args.action == 'archive':
        from studio_archive import archive_releases
        print(json.dumps(archive_releases(config, sys.modules[__name__]), ensure_ascii=False))
        return
    if args.action == 'seal':
        require(args.directory, '--directory is required')
        print(json.dumps(seal(args.directory, args.app_relative)))
        return
    require(args.host and re.fullmatch(r'[A-Za-z0-9_.@:-]+', args.host) and not args.host.startswith('-'), 'A valid --host is required')
    if args.receipt:
        receipt = verify_archive(args.receipt, args.host)
        receipt['offsiteVerified'] = True
        config['receipt'] = receipt
    if args.action == 'verify-receipt':
        require(args.receipt, '--receipt is required')
        print(json.dumps({'verified': True, 'archive': receipt['archive'], 'releases': receipt['releases']}))
        return
    require(args.current, '--current is required')
    if args.action in ('plan', 'retire', 'stage'):
        require(args.previous, '--previous is required')
    if args.action in ('stage', 'activate'):
        require(args.release, '--release is required')
    if args.action == 'stage':
        require(args.port, '--port is required')
    bootstrap = 'import json,sys;p=json.load(sys.stdin);n={"__name__":"studio_lifecycle_worker"};exec(p["script"],n);n["worker"](p["config"])'
    command_line = ['ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
                    '-o', 'ConnectTimeout=10', '-o', 'ClearAllForwardings=yes', args.host,
                    'python3 -c ' + shlex.quote(bootstrap)]
    payload = {'script': Path(__file__).read_text(), 'config': config}
    result = subprocess.run(command_line, input=json.dumps(payload).encode(), capture_output=True)
    sys.stdout.buffer.write(result.stdout)
    if result.returncode:
        # Exceptions report bounded action errors; no PM2 env or archive data is emitted.
        sys.stderr.buffer.write(result.stderr[-6000:])
        raise SystemExit(result.returncode)


if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, OSError, ValueError, KeyError, EOFError, tarfile.TarError) as error:
        print('Studio lifecycle: ' + str(error), file=sys.stderr)
        raise SystemExit(1)
