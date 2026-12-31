#!/usr/bin/env python3
"""Plan or update the two dedicated QA PostgreSQL password-storage profiles."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import socket
import re
import subprocess
import time

ITERATIONS = 600000
APPLICATION = 'pharos-postgresql-database-1'
ISSUER = 'keycloak-database-1'


def command(argv, value=None):
    """Keep secret-bearing inputs and failure output out of operator diagnostics."""
    result = subprocess.run(argv, input=value, capture_output=True, timeout=45)
    if result.returncode:
        raise RuntimeError(f'{argv[0]} operation failed with exit {result.returncode}')
    return result.stdout


def sql(container, administrator, query):
    """Submit SQL over stdin without placing credentials in process arguments."""
    return command(['docker', 'exec', '-i', '--user', 'postgres', container, 'psql',
                    '-XqAtw', '-v', 'ON_ERROR_STOP=1', '-U', administrator,
                    '-d', 'postgres'], query.encode()).decode().strip()


def inventory(container, administrator):
    """Return role names and iteration counts without returning stored verifiers."""
    return json.loads(sql(container, administrator, """
        SELECT json_build_object('configured',current_setting('password_encryption'),
          'iterations',current_setting('scram_iterations')::int,
          'roles',coalesce((SELECT json_object_agg(rolname,
            CASE WHEN rolpassword LIKE 'SCRAM-SHA-256$%'
            THEN split_part(split_part(rolpassword,'$',2),':',1)::int ELSE 0 END)
            FROM pg_authid WHERE rolcanlogin AND rolpassword IS NOT NULL),'{}'::json));
    """))


def authenticate(container, role, secret):
    """Check application credentials over TCP and the issuer's local peer maintenance boundary."""
    if not secret or any(c in secret for c in '\r\n\0'):
        raise ValueError('Unsupported retained database credential')
    if container == ISSUER and role == 'keycloak':
        if sql(container, role, 'SELECT 1;') != '1':
            raise RuntimeError('Issuer peer maintenance admission failed')
        return
    connection = ('host=database dbname=keycloak sslmode=verify-full '
                  'sslrootcert=/etc/postgresql/tls/ca.crt connect_timeout=5'
                  if container == ISSUER else 'host=127.0.0.1 dbname=postgres connect_timeout=5')
    # This shell only transfers an existing secret from stdin to libpq's environment.
    transfer = 'IFS= read -r PGPASSWORD || exit 64; export PGPASSWORD; exec psql "$@"'
    result = command(['docker', 'exec', '-i', '--user', 'postgres', container,
        'sh', '-c', transfer, 'psql', '-XqAtw', '-U', role,
        '-d', connection, '-c', 'SELECT 1'],
        (secret+'\n').encode())
    if result.strip() != b'1':
        raise RuntimeError('Retained database credential did not authenticate')


def update(container, administrator, passwords):
    """Increase new-password settings and transactionally re-set only stale role passwords."""
    before = inventory(container, administrator)
    if set(before['roles']) != set(passwords):
        raise ValueError('Password-bearing database role inventory changed')
    if before['iterations'] > ITERATIONS or any(n > ITERATIONS for n in before['roles'].values()):
        raise ValueError('Refusing to lower an existing password-storage profile')
    if before['configured'] != 'scram-sha-256':
        sql(container, administrator, "ALTER SYSTEM SET password_encryption = 'scram-sha-256';")
    if before['iterations'] != ITERATIONS:
        sql(container, administrator, f'ALTER SYSTEM SET scram_iterations = {ITERATIONS};')
    sql(container, administrator, 'SELECT pg_reload_conf();')
    for _ in range(20):
        current = inventory(container, administrator)
        if current['configured'] == 'scram-sha-256' and current['iterations'] == ITERATIONS:
            break
        time.sleep(0.1)
    else:
        raise RuntimeError('Password-storage settings did not reload')
    statements = ["SET standard_conforming_strings = on; SET log_statement = 'none'; SET log_min_duration_statement = -1;",
        "SET log_min_duration_sample = -1; SET log_statement_sample_rate = 0;",
        f"SET password_encryption = 'scram-sha-256'; SET scram_iterations = {ITERATIONS}; BEGIN;"]
    for role, secret in passwords.items():
        if before['roles'][role] == ITERATIONS:
            continue
        identifier = '"'+role.replace('"', '""')+'"'
        literal = "'"+secret.replace("'", "''")+"'"
        statements.append(f'ALTER ROLE {identifier} PASSWORD {literal};')
    statements.append('COMMIT;')
    sql(container, administrator, '\n'.join(statements))
    after = inventory(container, administrator)
    if after['roles'] != {role: ITERATIONS for role in passwords}:
        raise RuntimeError('Stored password profile verification failed')
    for role, secret in passwords.items():
        authenticate(container, role, secret)
    return after


def retained_passwords():
    """Read existing QA credentials in host custody without exporting their values."""
    pid = int(command(['systemctl', 'show', 'pharos', '--property=MainPID', '--value']))
    if pid <= 0:
        raise RuntimeError('Pharos is not running')
    environment = dict(item.split(b'=', 1) for item in Path(f'/proc/{pid}/environ').read_bytes().split(b'\0') if b'=' in item)
    issuer = json.loads(command(['docker', 'inspect', ISSUER]))[0]
    issuer_env = dict(item.split('=', 1) for item in issuer['Config']['Env'])
    issuer_passwords = {'keycloak': issuer_env['POSTGRES_PASSWORD']}
    service = json.loads(command(['docker', 'inspect', 'keycloak-keycloak-1']))[0]
    service_env = dict(item.split('=', 1) for item in service['Config']['Env'])
    if service_env.get('KC_DB_USERNAME') == 'keycloak_app':
        secret = service_env.get('KC_DB_PASSWORD')
        if not secret or secret == issuer_passwords['keycloak']:
            raise ValueError('The issuer application credential is missing or not separated')
        issuer_passwords['keycloak_app'] = secret
    elif service_env.get('KC_DB_USERNAME') != 'keycloak':
        raise ValueError('The issuer application database identity is unrecognized')
    return {
        APPLICATION: ('postgres', {'postgres': Path('/opt/pharos-services/postgresql/secrets/bootstrap').read_text().rstrip('\n'),
            'pharos085_preflight': environment[b'PHAROS_QA085_PREFLIGHT_PASSWORD'].decode()}),
        ISSUER: ('keycloak', issuer_passwords),
    }


def validate_clients(expected_binary):
    """Require the exact locally validated runtime and an active bounded JDBC configuration."""
    if not expected_binary or not re.fullmatch(r'[a-f0-9]{64}', expected_binary):
        raise ValueError('Apply requires --validated-runtime-sha256 from the successful local client validation')
    with Path('/usr/bin/pharos').open('rb') as binary:
        if hashlib.file_digest(binary, 'sha256').hexdigest() != expected_binary:
            raise ValueError('Installed runtime differs from the locally validated client artifact')
    pid = int(command(['systemctl', 'show', 'pharos', '--property=MainPID', '--value']))
    if pid <= 0:
        raise RuntimeError('The validated runtime is not running')
    with Path(f'/proc/{pid}/exe').open('rb') as binary:
        if hashlib.file_digest(binary, 'sha256').hexdigest() != expected_binary:
            raise ValueError('Running runtime differs from the locally validated client artifact')
    issuer = json.loads(command(['docker', 'inspect', 'keycloak-keycloak-1']))[0]
    environment = dict(item.split('=', 1) for item in issuer['Config']['Env'])
    if 'scramMaxIterations=600000' not in environment.get('KC_DB_URL', '').split('?', 1)[-1].split('&'):
        raise ValueError('The active Keycloak JDBC URL must select scramMaxIterations=600000')


def verify_native_connection():
    """Exercise the installed runtime through a fresh, unprivileged native inspector process."""
    pid = int(command(['systemctl', 'show', 'pharos', '--property=MainPID', '--value']))
    process = Path('/proc') / str(pid)
    status = (process/'status').read_text()
    uid = int(re.search(r'(?m)^Uid:\s+\d+\s+(\d+)', status)[1])
    gid = int(re.search(r'(?m)^Gid:\s+\d+\s+(\d+)', status)[1])
    groups = [int(value) for value in re.search(r'(?m)^Groups:[ \t]*([0-9 ]*)', status)[1].split()]
    if uid == 0:
        raise ValueError('The runtime inspector requires the unprivileged service identity')
    environment = dict(row.split(b'=', 1) for row in (process/'environ').read_bytes().split(b'\0') if b'=' in row)
    result = subprocess.run(['/usr/bin/pharos', 'inspect', 'password-storage', 'app', 'architect',
        '--app-dir', '/srv/pharos/apps/architect', '--conf', '/etc/pharos/pharos.conf'],
        env=environment, user=uid, group=gid, extra_groups=groups, capture_output=True, timeout=30)
    if result.returncode:
        raise RuntimeError('The installed runtime failed fresh database authentication')
    observed = json.loads(result.stdout)
    if observed.get('credential_values_retained') is not False or observed.get('source_preconditions_verified') is not True:
        raise RuntimeError('Native password metadata validation did not complete')


def restore(container, administrator, passwords, before):
    """Restore prior SCRAM settings and password profiles after a failed client validation."""
    sql(container, administrator, f"ALTER SYSTEM SET scram_iterations = {before['iterations']};")
    sql(container, administrator, 'SELECT pg_reload_conf();')
    statements = ["SET standard_conforming_strings=on; SET log_statement=none; SET log_min_duration_statement=-1;",
                  "SET log_min_duration_sample=-1; SET log_statement_sample_rate=0; BEGIN;"]
    for role, secret in passwords.items():
        identifier = '"'+role.replace('"', '""')+'"'
        literal = "'"+secret.replace("'", "''")+"'"
        statements.append(f"SET password_encryption='scram-sha-256'; SET scram_iterations={before['roles'][role]};")
        statements.append(f'ALTER ROLE {identifier} PASSWORD {literal};')
    statements.append('COMMIT;')
    sql(container, administrator, '\n'.join(statements))
    for role, secret in passwords.items():
        authenticate(container, role, secret)


def apply(stores, verifier):
    """Update the scoped stores and restore their previous profiles if an actual client fails."""
    before = {container: inventory(container, administrator)
              for container, (administrator, _) in stores.items()}
    if any(record['configured'] != 'scram-sha-256' or not record['roles']
           or any(not 1 <= count <= ITERATIONS for count in record['roles'].values())
           or record['iterations'] > ITERATIONS for record in before.values()):
        raise ValueError('Maintenance requires recognized SCRAM profiles and refuses downgrades')
    try:
        after = {container: update(container, administrator, passwords)
                 for container, (administrator, passwords) in stores.items()}
        verifier()
        return after
    except Exception:
        failures = []
        for container, (administrator, passwords) in stores.items():
            try:
                restore(container, administrator, passwords, before[container])
            except Exception:
                failures.append(container)
        if failures:
            raise RuntimeError('Client validation failed; database profile recovery requires attention for '+', '.join(failures)) from None
        raise RuntimeError('Client validation failed; previous database password profiles were restored') from None


def main():
    """Require an explicit apply after validating every existing credential and role population."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--validated-runtime-sha256')
    args = parser.parse_args()
    if os.geteuid() != 0 or socket.gethostname().split('.')[0] != 'pharos01':
        raise RuntimeError('Run as root on the pinned QA host')
    if args.apply:
        validate_clients(args.validated_runtime_sha256)
    stores = retained_passwords()
    before = {}
    for container, (administrator, passwords) in stores.items():
        before[container] = inventory(container, administrator)
        if set(before[container]['roles']) != set(passwords):
            raise ValueError('Unexpected password-bearing database roles')
        for role, secret in passwords.items():
            authenticate(container, role, secret)
    print(json.dumps({'mode': 'apply' if args.apply else 'plan', 'iterations': ITERATIONS, 'before': before}), flush=True)
    if args.apply:
        after = apply(stores, verify_native_connection)
        print(json.dumps({'after': after, 'existing_passwords_preserved': True}), flush=True)


if __name__ == '__main__':
    main()
