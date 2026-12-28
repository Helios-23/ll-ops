"""Read-only web0 runtime admission. Execute the staged binary without installing it."""
import base64
import grp
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import subprocess
import sys
import tempfile


CONFIG = Path('/etc/pharos/pharos.conf')
CONTRACT = 'data/contracts/database.json'
SOURCE = 'data/contracts/database.yml'


def setting(path, key):
    """Use the first active setting, matching Pharos configuration lookup."""
    for line in path.read_text().splitlines():
        name, _, value = line.partition('=')
        if name.strip() == key:
            return value.strip()
    return None


def ledger(path, app):
    document = json.loads(path.read_text())
    if document['schema']['app_id'] != app:
        raise ValueError('contract belongs to another app')
    rows = document['migrations']
    result = {row['id']: row['checksum'] for row in rows}
    if not result or len(rows) != len(result):
        raise ValueError('empty or ambiguous migration contract')
    return result


def verify(binary, root, app, installed, scratch, owner, group, backend):
    """Use the installed service account and credentials without exposing DB output."""
    command = [
        'systemd-run', '--quiet', '--wait', '--pipe', '--collect',
        f'--property=User={owner}', f'--property=Group={group}',
        f'--property=WorkingDirectory={installed}', '--property=ProtectSystem=strict',
        f'--property=ReadWritePaths={scratch}', '--property=RuntimeMaxSec=60',
        '--property=EnvironmentFile=-/etc/pharos/pharos.env',
        f'--setenv=PHAROS_CONFIG={CONFIG}', str(binary), 'migrate', 'verify', 'app', app,
        '--conf', str(CONFIG), '--app-dir', str(root), '--build-dir', str(scratch),
        '--backend', backend,
    ]
    if backend == 'sqlite':
        database = Path(setting(installed / 'app.conf', 'db_path') or setting(CONFIG, 'db_path') or '')
        if not database.is_absolute() or not database.is_file() or database.is_symlink() or database.parent == Path('/'):
            raise ValueError(f'{app}: missing absolute regular SQLite database input')
        # The native SQLite engine creates coordination files beside its database,
        # including during verify. Preserve strict protection everywhere else.
        command.insert(command.index(str(binary)), f'--property=ReadWritePaths={database.parent}')
    if backend == 'postgresql':
        command.insert(command.index(str(binary)), '--property=EnvironmentFile=/etc/pharos/db-qa-postgresql.env')
    result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=75)
    if result.returncode:
        return False
    report = json.loads(result.stdout)
    return (report.get('status') == 'verified' and report.get('app_id') == app
            and report.get('backend') == backend)


def check_apps(binary, sources, work, owner, group):
    """Verify both the installed contract and the candidate compiler's requirements."""
    apps = Path(setting(CONFIG, 'apps_dir') or '')
    if not apps.is_absolute():
        raise ValueError('missing absolute QA apps_dir')
    checked = []
    for installed in sorted(apps.iterdir()):
        manifest = installed / 'pharos.app.json'
        if not installed.is_dir():
            continue
        app = installed.name
        if not manifest.is_file():
            if (installed / CONTRACT).exists() or SOURCE in sources.get(app, {}):
                raise ValueError(f'{app}: missing installed manifest')
            continue
        declaration = json.loads(manifest.read_text())
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', app) or declaration['app_id'] != app:
            raise ValueError('invalid installed app identity')
        contract = (declaration.get('database') or {}).get('migration_contract')
        inputs = sources.get(app, {})
        if not contract and SOURCE not in inputs:
            continue
        if contract != CONTRACT or SOURCE not in inputs or 'pharos.app.yml' not in inputs:
            raise ValueError(f'{app}: missing installed or candidate migration declaration')
        config = installed / 'app.conf'
        backend = setting(config, 'db_backend') or setting(CONFIG, 'db_backend')
        if backend not in ('postgresql', 'sqlite'):
            raise ValueError(f'{app}: unsupported configured QA database backend')
        actual = ledger(installed / CONTRACT, app)
        root = work / 'source' / app
        root.mkdir(parents=True)
        for name in ('pharos.app.yml', SOURCE):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(inputs[name])
        # The native config reader rejects symlinks. Keep an exact private copy in
        # disposable source staging, read-only to the verification service.
        staged_config = root / 'app.conf'
        shutil.copyfile(config, staged_config)
        os.chown(staged_config, *service_ids(owner, group))
        staged_config.chmod(0o600)
        scratch = work / 'build' / app
        scratch.mkdir(parents=True)
        os.chown(scratch, *service_ids(owner, group))
        args = (app, installed, scratch, owner, group, backend)
        if not verify(binary, installed, *args):
            raise ValueError(f'{app}: installed database failed migration verification')
        # Source verification compiles the contract before checking the existing ledger.
        verified = verify(binary, root, *args)
        compiled = scratch / 'apps' / app / CONTRACT
        if not compiled.is_file():
            raise ValueError(f'{app}: candidate did not compile its migration contract')
        required = ledger(compiled, app)
        missing = [key for key, checksum in required.items() if actual.get(key) != checksum]
        if missing:
            raise ValueError(f'{app}: missing or changed migrations: {", ".join(missing)}')
        if not verified:
            raise ValueError(f'{app}: database does not satisfy the candidate migration ledger')
        checked.append(app)
    if not checked:
        raise ValueError('no installed database contracts found')
    return checked


def service_ids(owner, group):
    return pwd.getpwnam(owner).pw_uid, grp.getgrnam(group).gr_gid


def preflight(package, package_sha, sources_sha, owner, group, payload):
    """Require the exact leased inputs and clean all scratch files on every exit."""
    package_hash = hashlib.sha256()
    with Path(package).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            package_hash.update(block)
    if package_hash.hexdigest() != package_sha:
        raise ValueError('staged package differs from the coordinator lease')
    if hashlib.sha256(payload).hexdigest() != sources_sha:
        raise ValueError('migration sources differ from the coordinator lease')
    sources = json.loads(base64.b64decode(payload, validate=True))
    with tempfile.TemporaryDirectory(prefix='pharos-migration-check-', dir='/var/tmp') as temp:
        work = Path(temp)
        work.chmod(0o711)
        package_root = work / 'package'
        subprocess.run(['dpkg-deb', '-x', package, str(package_root)], check=True, capture_output=True)
        binary = package_root / 'usr/bin/pharos'
        if not binary.is_file() or binary.is_symlink():
            raise ValueError('candidate runtime binary unavailable')
        return check_apps(binary, sources, work, owner, group)


if __name__ == '__main__':
    try:
        apps = preflight(*sys.argv[1:], sys.stdin.buffer.read())
        print('Verified existing QA databases: ' + ', '.join(apps))
    except (KeyError, TypeError, OSError, subprocess.SubprocessError, ValueError) as error:
        message = str(error) if type(error) is ValueError else 'unavailable or invalid migration inputs'
        sys.exit('Runtime promotion blocked before service changes: ' + message)
