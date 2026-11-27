#!/usr/bin/env python3
"""Plan or cut over the dedicated Pharos QA PostgreSQL listener to verified TLS 1.3."""

import argparse
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import tempfile
import time
import urllib.request

PG = 'pharos-postgresql-database-1'
DATA = Path('/var/lib/pharos-postgresql')
CA = Path('/etc/pharos/postgresql-qa-ca.pem')
ARCHIVE = Path('/opt/pharos-services/postgresql/tls-cutover')
APPS = {'architect', 'commerce_spa', 'dynamic_app', 'menu_spa', 'proof_spa', 'todo_list', 'ucal'}
QA_DB = 'pharos085_preflight_'
PG_SECRET = b'PHAROS_QA085_PREFLIGHT_PASSWORD='
PG_SETTINGS = DATA / 'postgresql.auto.conf'
HBA = DATA / 'pg_hba.conf'
TLS = DATA / 'pharos-qa-tls'
LIVE = 'https://pharos.llight.io'
PROBES = ('/health', '/ready', '/architect/accounts/login/', '/beacon-beats/',
          '/todo-list/accounts/login/', '/ucal/accounts/login/', '/proof_spa/')


def command(*argv, value=None, timeout=30, required=True):
    proc = subprocess.run(argv, input=value, capture_output=True, timeout=timeout, check=False)
    if required and proc.returncode:
        raise RuntimeError(f'{argv[0]} {argv[1]} failed with exit {proc.returncode}')
    return proc


def sql(query):
    return command('docker', 'exec', '--user', 'postgres', PG, 'psql', '-XqAtw', '-v',
                   'ON_ERROR_STOP=1', '-d', 'postgres', '-c', query).stdout.decode().strip()


def read_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1024 * 1024:
        raise RuntimeError(f'Unexpected configuration file identity: {path}')
    return path.read_bytes(), info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)


def replace(path, raw, uid, gid, mode):
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.')
    try:
        with os.fdopen(fd, 'wb') as stream:
            os.fchown(stream.fileno(), uid, gid)
            os.fchmod(stream.fileno(), mode)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def inventory():
    selected = {}
    for path in sorted(Path('/srv/pharos/apps').glob('*/app.conf')):
        raw, *metadata = read_file(path)
        db = {}
        for key, val in re.findall(r'^\s*(db_[a-z0-9_]+)\s*=\s*(.*?)\s*$', raw.decode(), re.M):
            if key in db:
                raise RuntimeError(f'Duplicate database authority in {path}')
            db[key] = val
        if db.get('db_backend') != 'postgresql':
            continue
        app = path.parent.name
        keys = ('db_host', 'db_port', 'db_name', 'db_user', 'db_password_env', 'db_tls_mode')
        wanted = ('127.0.0.1', '55432', QA_DB + app, 'pharos085_preflight', PG_SECRET[:-1].decode(), 'disable')
        if app not in APPS or tuple(db.get(key) for key in keys) != wanted or any(db.get(k) for k in ('db_tls_root_cert', 'db_tls_cert', 'db_tls_key')):
            raise RuntimeError(f'Unexpected database authority in {path}')
        selected[app] = (path, raw, *metadata)
    if set(selected) != APPS:
        raise RuntimeError('The QA app cohort changed')
    for client in sql("SELECT DISTINCT datname || '|' || usename FROM pg_stat_activity WHERE client_addr IS NOT NULL").splitlines():
        if client not in {QA_DB + app + '|pharos085_preflight' for app in APPS}:
            raise RuntimeError('A TCP database client exists outside the cutover cohort')
    return selected


def preflight(retry):
    if os.geteuid() != 0 or socket.gethostname().split('.')[0] != 'pharos01':
        raise RuntimeError('Run as root on the pinned Pharos QA host only')
    if subprocess.run(('systemctl', 'is-active', '--quiet', 'pharos'), check=False).returncode:
        raise RuntimeError('Shared Pharos service is not active')
    paths = (CA, ARCHIVE, TLS)
    if sql('SHOW ssl') != 'off' or (not retry and any(os.path.lexists(p) for p in paths)) or (retry and not all(p.exists() and not p.is_symlink() for p in paths)):
        raise RuntimeError('TLS or custody does not match the selected initial or explicit rollback retry mode')
    records = json.loads(command('docker', 'inspect', PG).stdout)
    if len(records) != 1 or not any(m['Source'] == str(DATA) and m['Destination'] == '/var/lib/postgresql/data' and m['RW'] for m in records[0]['Mounts']):
        raise RuntimeError('Dedicated PostgreSQL custody mount changed')
    if sql('SHOW hba_file') != '/var/lib/postgresql/data/pg_hba.conf' or sql('SHOW config_file') != '/var/lib/postgresql/data/postgresql.conf':
        raise RuntimeError('PostgreSQL config locations changed')
    rows = sql("SELECT type || '|' || coalesce(auth_method,'') || '|' || coalesce(error,'') FROM pg_hba_file_rules ORDER BY line_number").splitlines()
    if rows.count('host|scram-sha-256|') != 5 or rows.count('local|peer|') != 2 or len(rows) != 7:
        raise RuntimeError('HBA rules differ from the locally rehearsed conversion')
    return inventory()


def certificates():
    with tempfile.TemporaryDirectory(dir=ARCHIVE, prefix='pki-') as temp:
        stage = Path(temp)
        ca_key = ARCHIVE / 'qa-ca.key'
        ca_cert = ARCHIVE / 'qa-ca.pem'
        command('openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1', '-nodes',
                '-sha256', '-days', '3650', '-subj', '/CN=Pharos QA loopback PostgreSQL CA',
                '-addext', 'basicConstraints=critical,CA:TRUE,pathlen:0', '-addext', 'keyUsage=critical,keyCertSign,cRLSign',
                '-keyout', str(ca_key), '-out', str(ca_cert))
        command('openssl', 'req', '-new', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1', '-nodes',
                '-subj', '/CN=Pharos QA loopback PostgreSQL', '-keyout', str(stage/'server.key'), '-out', str(stage/'server.csr'))
        fields = stage/'extensions.cnf'
        fields.write_text('basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\nsubjectAltName=IP:127.0.0.1\n')
        command('openssl', 'x509', '-req', '-sha256', '-days', '365', '-in', str(stage/'server.csr'), '-CA', str(ca_cert),
                '-CAkey', str(ca_key), '-CAcreateserial', '-extfile', str(fields), '-out', str(stage/'server.crt'))
        command('openssl', 'verify', '-verify_ip', '127.0.0.1', '-CAfile', str(ca_cert), str(stage/'server.crt'))
        TLS.mkdir(mode=0o700)
        os.chown(TLS, 70, 70)
        for name in ('server.key', 'server.crt'):
            replace(TLS/name, (stage/name).read_bytes(), 70, 70, 0o600)
        replace(TLS/'ca.pem', ca_cert.read_bytes(), 70, 70, 0o600)
        replace(CA, ca_cert.read_bytes(), 0, 0, 0o644)


def heartbeat():
    for _ in range(2):
        for path in PROBES:
            with urllib.request.urlopen(LIVE + path, timeout=8) as response:
                if response.status != 200 or not response.url.startswith(LIVE+'/'):
                    raise RuntimeError(f'QA health or route check failed for {path}')
        time.sleep(1)


def restart_and_wait():
    command('systemctl', 'restart', 'pharos', timeout=40)
    for _ in range(20):
        try:
            with urllib.request.urlopen(LIVE+'/ready', timeout=2) as response:
                if response.status == 200:
                    break
        except OSError:
            time.sleep(1)
    else:
        raise RuntimeError('Pharos did not become ready after restart')
    heartbeat()


def runtime_password():
    pid = int(command('systemctl', 'show', 'pharos', '--property=MainPID', '--value').stdout)
    values = [line[len(PG_SECRET):] for line in Path(f'/proc/{pid}/environ').read_bytes().split(b'\0') if line.startswith(PG_SECRET)]
    if len(values) != 1 or not values[0] or b'\n' in values[0]:
        raise RuntimeError('Runtime PostgreSQL environment is unavailable')
    return values[0] + b'\n'


def tcp_probe(db, mode, secret):
    # The existing password stays on this host and is passed over stdin, not in the command line.
    shell = 'IFS= read -r PGPASSWORD || exit 64; export PGPASSWORD; exec psql "$@"'
    connection = f'host=127.0.0.1 dbname={db} user=pharos085_preflight sslmode={mode} sslrootcert=/var/lib/postgresql/data/pharos-qa-tls/ca.pem connect_timeout=3'
    return command('docker', 'exec', '-i', '--user', 'postgres', PG, 'sh', '-c', shell, 'psql', '-XqAtw',
                   connection, '-c', 'SELECT ssl, version FROM pg_stat_ssl WHERE pid = pg_backend_pid()', value=secret, required=False)


def apply(apps, retry):
    heartbeat()
    secret = runtime_password()
    sources = {PG_SETTINGS:read_file(PG_SETTINGS), HBA:read_file(HBA)}
    sources.update({path:(raw, uid, gid, mode) for path, raw, uid, gid, mode in apps.values()})
    retained = {str(path):dict(file=f'{i}-{path.name}', uid=uid, gid=gid, mode=mode)
                for i, (path, (_, uid, gid, mode)) in enumerate(sources.items())}
    if retry:
        manifest = read_file(ARCHIVE/'rollback.json')
        if manifest[1:] != (0,0,0o600) or json.loads(manifest[0]) != retained:
            raise RuntimeError('Retained rollback manifest does not match current targets')
        for path, (raw, _, _, _) in sources.items():
            if read_file(ARCHIVE/retained[str(path)]['file']) != (raw,0,0,0o600):
                raise RuntimeError(f'Current configuration differs from rollback: {path}')
        if read_file(CA)[0] != read_file(TLS/'ca.pem')[0]:
            raise RuntimeError('Client and server CA anchors differ')
        command('openssl','verify','-verify_ip','127.0.0.1','-CAfile',str(CA),str(TLS/'server.crt'))
    else:
        ARCHIVE.mkdir(mode=0o700)
        for path,(raw,_,_,_) in sources.items():
            replace(ARCHIVE/retained[str(path)]['file'], raw, 0, 0, 0o600)
        replace(ARCHIVE/'rollback.json', json.dumps(retained, indent=2).encode(), 0, 0, 0o600)
    changed_clients = False
    try:
        if not retry:
            certificates()
        for name, value in {'ssl_cert_file':'pharos-qa-tls/server.crt', 'ssl_key_file':'pharos-qa-tls/server.key',
                            'ssl_min_protocol_version':'TLSv1.3', 'ssl':'on'}.items():
            sql(f"ALTER SYSTEM SET {name} TO '{value}'")
        sql('SELECT pg_reload_conf()')
        time.sleep(1)
        if sql('SHOW ssl; SHOW ssl_min_protocol_version;') != 'on\nTLSv1.3':
            raise RuntimeError('Server did not enable TLS 1.3')
        for app in sorted(apps):
            probe = tcp_probe(QA_DB + app, 'verify-full', secret)
            if probe.returncode or probe.stdout.strip() != b't|TLSv1.3':
                raise RuntimeError(f'Verified TLS probe failed for {app}')
        changed_clients = True
        for path, raw, uid, gid, mode in apps.values():
            body, count = re.subn(rb'^\s*db_tls_mode\s*=\s*disable[ \t]*$', b'db_tls_mode=verify-full', raw, flags=re.M)
            if count != 1:
                raise RuntimeError('Cannot replace exactly one explicit client TLS setting')
            body = re.sub(rb'^\s*db_tls_root_cert[ \t]*=[ \t]*$', b'', body, flags=re.M)
            replace(path, body.rstrip(b'\n')+f'\ndb_tls_root_cert={CA}\n'.encode(), uid, gid, mode)
        restart_and_wait()
        current, uid, gid, mode = sources[HBA]
        secured, count = re.subn(rb'^(\s*)host(?=[ \t])', rb'\1hostssl', current, flags=re.M)
        if count != 5:
            raise RuntimeError('Unexpected number of PostgreSQL TCP admission rules')
        replace(HBA, secured, uid, gid, mode)
        if sql('SELECT count(*) FROM pg_hba_file_rules WHERE error IS NOT NULL') != '0':
            raise RuntimeError('PostgreSQL rejected the new admission configuration')
        sql('SELECT pg_reload_conf()')
        time.sleep(1)
        if tcp_probe(QA_DB+'ucal', 'disable', secret).returncode == 0:
            raise RuntimeError('Plaintext TCP remained available')
        for app in sorted(apps):
            probe = tcp_probe(QA_DB + app, 'verify-full', secret)
            if probe.returncode or probe.stdout.strip() != b't|TLSv1.3':
                raise RuntimeError(f'Enforced TLS probe failed for {app}')
        heartbeat()
        if sql("SELECT count(*) FROM pg_stat_activity a JOIN pg_stat_ssl s USING(pid) WHERE a.client_addr IS NOT NULL AND (NOT s.ssl OR s.version IS DISTINCT FROM 'TLSv1.3')") != '0':
            raise RuntimeError('A remaining TCP session is not using TLS 1.3')
    except BaseException:
        for path, values in sources.items():
            replace(path, *values)
        sql('SELECT pg_reload_conf()')
        if changed_clients:
            restart_and_wait()
        else:
            heartbeat()
        print(f'Rolled back QA database and app configuration; retained custody at {ARCHIVE}', flush=True)
        raise
    print(f'Enforced verified TLS 1.3 for {len(apps)} QA apps. Config rollback and CA custody: {ARCHIVE}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--retry-rolled-back', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    apps = preflight(args.retry_rolled_back)
    print(f'QA plan: {", ".join(sorted(apps))}. Pin the loopback CA, set verify-full, verify TLS 1.3, then require hostssl. Retain peer socket recovery.', flush=True)
    if args.apply:
        apply(apps, args.retry_rolled_back)


if __name__ == '__main__':
    main()
