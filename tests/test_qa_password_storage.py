"""Exercise password-storage maintenance against an isolated, locally cached PostgreSQL image."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import time
import tempfile
import unittest
import uuid
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('qa_password_storage', Path(__file__).resolve().parents[1] / 'bin/qa_password_storage.py')
storage = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(storage)


class PasswordStorage(unittest.TestCase):
    def test_issuer_maintenance_and_application_admission_use_their_own_transport(self):
        with patch.object(storage, 'command', return_value=b'1') as command:
            storage.authenticate(storage.ISSUER, 'keycloak', 'local-check-only')
            self.assertNotIn('host=database', str(command.call_args))
            self.assertEqual(command.call_args.args[1], b'SELECT 1;')
            storage.authenticate(storage.ISSUER, 'keycloak_app', 'local-check-only')
            argv, supplied = command.call_args.args
            connection = argv[argv.index('-d')+1]
            self.assertIn('dbname=keycloak', connection)
            self.assertIn('sslmode=verify-full', connection)
            self.assertIn('sslrootcert=/etc/postgresql/tls/ca.crt', connection)
            self.assertEqual(supplied, b'local-check-only\n')
            self.assertNotIn('local-check-only', argv)

    def test_apply_requires_a_validated_runtime_before_reading_credentials(self):
        with patch.object(storage.os, 'geteuid', return_value=0), \
             patch.object(storage.socket, 'gethostname', return_value='pharos01'), \
             patch('sys.argv', ['qa_password_storage.py', '--apply']), \
             patch.object(storage, 'retained_passwords') as credentials:
            with self.assertRaisesRegex(ValueError, 'validated-runtime-sha256'):
                storage.main()
            credentials.assert_not_called()

    def test_recovery_attempts_every_store_when_one_restore_fails(self):
        stores = {'application': ('postgres', {'postgres': 'local-test'}),
                  'issuer': ('keycloak', {'keycloak': 'local-test'})}
        records = [dict(configured='scram-sha-256', iterations=4096, roles={role:4096})
                   for role in ('postgres', 'keycloak')]
        with patch.object(storage, 'inventory', side_effect=records), \
             patch.object(storage, 'update', return_value={}), \
             patch.object(storage, 'restore', side_effect=[RuntimeError('unavailable'), None]) as restore:
            def rejected_client():
                raise RuntimeError('client refused the profile')
            with self.assertRaisesRegex(RuntimeError, 'recovery requires attention for application'):
                storage.apply(stores, rejected_client)
            self.assertEqual([call.args[0] for call in restore.call_args_list], ['application', 'issuer'])

    def test_rehash_preserves_authentication_and_refuses_unexpected_roles_or_downgrades(self):
        container = 'pharos-kdf-test-' + uuid.uuid4().hex[:12]
        passwords = {'postgres': 'Local-admin-a9!', 'application': "Local-quote'back\\slash-a9!"}
        try:
            storage.command(['docker', 'run', '--rm', '-d', '--pull=never', '--name', container,
                '-p', '127.0.0.1::5432',
                '-e', 'POSTGRES_PASSWORD='+passwords['postgres'],
                '-e', 'POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256', 'pharos-qa-postgres:16.14-krb5-1.22.4-r0'])
            for _ in range(90):
                ready = subprocess.run(['docker', 'exec', container, 'pg_isready', '-h', '127.0.0.1', '-U', 'postgres'], capture_output=True)
                if ready.returncode == 0:
                    try:
                        storage.sql(container, 'postgres', 'SELECT 1;')
                        break
                    except RuntimeError:
                        pass
                time.sleep(1)
            else:
                self.fail('Isolated PostgreSQL did not become ready')
            secret = passwords['application'].replace("'", "''")
            storage.sql(container, 'postgres', f"SET standard_conforming_strings=on; CREATE ROLE application LOGIN PASSWORD '{secret}';")
            before = storage.inventory(container, 'postgres')
            self.assertEqual(before['iterations'], 4096)
            self.assertEqual(before['roles'], {role:4096 for role in passwords})
            for role, password in passwords.items():
                storage.authenticate(container, role, password)
            with self.assertRaises(ValueError):
                storage.update(container, 'postgres', {'postgres': passwords['postgres']})
            def rejected_client():
                raise RuntimeError('Injected actual-client failure')
            with self.assertRaisesRegex(RuntimeError, 'previous database password profiles were restored'):
                storage.apply({container: ('postgres', passwords)}, rejected_client)
            self.assertEqual(storage.inventory(container, 'postgres'), before)
            for role, password in passwords.items():
                storage.authenticate(container, role, password)
            after = storage.update(container, 'postgres', passwords)
            self.assertEqual(after['iterations'], 600000)
            self.assertEqual(after['roles'], {role:600000 for role in passwords})
            self.assertEqual(storage.update(container, 'postgres', passwords), after)
            if source := os.environ.get('PHAROS_SCRAM_RUNTIME_SOURCE'):
                port = storage.command(['docker', 'port', container, '5432/tcp']).decode().strip().rsplit(':', 1)[1]
                environment = dict(os.environ, PHAROS_TEST_SCRAM_PORT=port,
                    PHAROS_TEST_SCRAM_PASSWORD=passwords['postgres'], PHAROS_TEST_SCRAM_WRONG_PASSWORD='wrong-password')
                subprocess.run([str(Path.home()/'.cargo/bin/cargo'), 'test', '--offline', '--locked',
                    '-p', 'pharos_runtime_postgresql', '--test', 'password_storage',
                    'published_scram_storage_profile_supports_fresh_connections', '--', '--ignored', '--exact',
                    '--test-threads=1'], cwd=source, env=environment, check=True)
                java_home = Path(os.environ['JAVA_HOME'])
                jdbc_container = container+'-jdbc'
                with tempfile.TemporaryDirectory(prefix='pharos-jdbc-') as temporary:
                    stage = Path(temporary)
                    try:
                        storage.command(['docker', 'create', '--pull=never', '--name', jdbc_container,
                            '--entrypoint', '/bin/true', 'pharos-keycloak:latest'])
                        storage.command(['docker', 'cp', jdbc_container+':/opt/keycloak/lib/lib/main', str(stage/'lib')])
                        jdbc_source = Path(__file__).with_name('QaPasswordStorageJdbcTest.java')
                        subprocess.run([str(java_home/'bin/javac'), '--release', '21', '-Xlint:all', '-Werror',
                            '-d', str(stage), str(jdbc_source)], check=True)
                        environment['PHAROS_TEST_JDBC_URL'] = 'jdbc:postgresql://127.0.0.1:'+port+'/postgres?scramMaxIterations=600000'
                        subprocess.run([str(java_home/'bin/java'), '-cp', str(stage)+os.pathsep+str(stage/'lib/*'),
                            'QaPasswordStorageJdbcTest'], env=environment, check=True)
                    finally:
                        subprocess.run(['docker', 'rm', '-f', jdbc_container], capture_output=True, check=False)
            with self.assertRaises(RuntimeError):
                storage.authenticate(container, 'application', 'wrong-password')
            storage.sql(container, 'postgres', 'ALTER SYSTEM SET scram_iterations=600001;')
            storage.sql(container, 'postgres', 'SELECT pg_reload_conf();')
            for _ in range(20):
                if storage.inventory(container, 'postgres')['iterations'] == 600001:
                    break
                time.sleep(0.1)
            with self.assertRaises(ValueError):
                storage.update(container, 'postgres', passwords)
        finally:
            subprocess.run(['docker', 'rm', '-f', container], capture_output=True, check=False)
            remaining = json.loads(storage.command(['docker', 'ps', '-a', '--filter', 'name=^/'+container+'$', '--format', 'json']) or b'null')
            self.assertIsNone(remaining, 'Disposable PostgreSQL container was retained')


if __name__ == '__main__':
    unittest.main()
