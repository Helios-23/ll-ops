"""Local render and lifecycle checks for the dedicated Keycloak stack."""
import json
from hashlib import sha256
import os
import runpy
import shutil
from pathlib import Path
import ssl
import subprocess
import tempfile
import time
import unittest
import urllib.parse
import urllib.request
import uuid
from zipfile import ZipFile
from unittest.mock import patch

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / 'roles/keycloak'


def render_stack(directory, **overrides):
    values = yaml.safe_load((ROLE / 'defaults/main.yml').read_text())
    values.update(keycloak_directory=str(directory), keycloak_tls_directory=str(directory / 'tls'),
                  keycloak_database_tls_directory=str(directory/'database-tls'),
                  keycloak_database_ca_directory=str(directory/'database-ca'),
                  keycloak_hostname='https://localhost:18443', keycloak_https_port=18443,
                  keycloak_admin_user='ll-admin',
                  keycloak_credentials={'admin_password': uuid.uuid4().hex,
                                        'database_password': uuid.uuid4().hex,
                                        'database_application_password': uuid.uuid4().hex+uuid.uuid4().hex})
    values.update(overrides)
    environment = jinja2.Environment(undefined=jinja2.StrictUndefined)
    environment.filters['to_json'] = json.dumps
    for template in (ROLE / 'templates').glob('*.j2'):
        (directory / template.name.removesuffix('.j2')).write_text(
            environment.from_string(template.read_text()).render(values))
    return values


def prepare_database_tls_inputs(directory, values):
    """Execute the role's exact certificate commands with disposable local paths."""
    environment=jinja2.Environment(undefined=jinja2.StrictUndefined)
    tasks=yaml.safe_load((ROLE/'tasks/database_tls.yml').read_text())
    def render(value, current=values):
        return environment.from_string(value).render(current)
    for task in tasks:
        copy=task.get('ansible.builtin.copy')
        if copy:
            target=Path(render(copy['dest']))
            if not target.is_relative_to(directory):raise RuntimeError('Database TLS test input escaped its stage')
            target.parent.mkdir(parents=True,exist_ok=True)
            if 'content' in copy:target.write_text(render(copy['content']))
            else:shutil.copyfile(render(copy['src']),target)
            target.chmod(int(copy['mode'],8))
        command=task.get('ansible.builtin.command',{})
        if command.get('argv',[None])[0]!='openssl':continue
        for item in task.get('loop',[None]):
            current=dict(values,item=render(item)) if isinstance(item,str) else values
            argv=[render(value,current) for value in command['argv']]
            for flag in ('-out','-keyout'):
                if flag in argv:Path(argv[argv.index(flag)+1]).parent.mkdir(parents=True,exist_ok=True)
            subprocess.run(argv,check=True,capture_output=True)
    # Certificate provisioning on macOS keeps host ownership. Stage those bytes as
    # the pinned image's own PostgreSQL UID inside this disposable container only.
    compose=yaml.safe_load((directory/'compose.yml').read_text())
    database=compose['services']['database']
    for mount in database['volumes']:
        if isinstance(mount,dict) and mount.get('target')=='/etc/postgresql/tls':
            mount['target']='/staged-database-tls'
    script='\n'.join((
        'mkdir -p /etc/postgresql/tls',
        'cp /staged-database-tls/server.key /staged-database-tls/server.crt /staged-database-tls/ca.crt /staged-database-tls/pg_hba.conf /staged-database-tls/pg_ident.conf /etc/postgresql/tls/',
        'chmod 700 /etc/postgresql/tls',
        'chmod 600 /etc/postgresql/tls/server.key',
        'chown -R postgres:postgres /etc/postgresql/tls',
        'exec /usr/local/bin/docker-entrypoint.sh "$@"'))
    database['entrypoint']=['sh','-ec',script,'database-certificate-stage']
    (directory/'compose.yml').write_text(yaml.safe_dump(compose,sort_keys=False))


def prepare_database_application(command, values, before_reconcile=None):
    """Apply the exact restricted-role SQL before starting the disposable issuer."""
    result=subprocess.run([*command,'up','-d','--wait','--wait-timeout','120','--pull','never','database'],
        capture_output=True,text=True,timeout=150)
    if result.returncode:raise RuntimeError('The disposable issuer database did not become ready')
    if before_reconcile is not None:before_reconcile()
    result=subprocess.run([*command,'exec','-T','--env','PHAROS_KEYCLOAK_APPLICATION_PASSWORD',
        'database','psql','-X','-U','keycloak','-d','keycloak','-v','ON_ERROR_STOP=1'],
        input=(ROLE/'files/database_application.sql').read_text(),capture_output=True,text=True,timeout=30,
        env=dict(os.environ,PHAROS_KEYCLOAK_APPLICATION_PASSWORD=values['keycloak_credentials']['database_application_password']))
    if result.returncode:raise RuntimeError('The exact issuer application identity SQL failed')
    return 'CREATE ROLE' in result.stdout or 'ALTER ' in result.stdout


class KeycloakRoleTests(unittest.TestCase):
    def test_login_metrics_correlate_one_scrape_and_keep_realm_totals(self):
        parse = runpy.run_path(str(ROOT / 'tests/check_keycloak_live.py'))['login_metrics']
        raw = '''# TYPE keycloak_user_events_total counter
keycloak_user_events_total{event="login",error="",realm="qa",} 4.0
keycloak_user_events_total{event="login",error="invalid_user_credentials",realm="qa",} 2.0
keycloak_user_events_total{event="login",error="user_disabled",realm="qa",} 1.0
keycloak_user_events_total{event="login",error="",realm="master",} 1.0
keycloak_user_events_total{event="logout",error="",realm="qa",} 9.0
'''
        result = parse(raw)
        self.assertEqual(result['realms'], {'qa': {'accepted': 4, 'rejected': 3},
                                            'master': {'accepted': 1, 'rejected': 0}})
        self.assertRegex(result['correlation_id'], r'^[a-f0-9]{32}$')
        self.assertNotEqual(result['correlation_id'], parse(raw)['correlation_id'])
        with self.assertRaises(ValueError):
            parse(raw.replace('error=""', 'unrelated=""'))

    def test_rsa_profile_bounds_and_retirement_are_scoped(self):
        import re
        environment=jinja2.Environment(undefined=jinja2.StrictUndefined)
        environment.tests['match']=lambda value,pattern: bool(re.match(pattern,value))
        environment.filters['bool']=bool
        key_tasks=yaml.safe_load((ROOT/'roles/pharos_access/tasks/qa_issuer_rsa_key.yml').read_text())
        assertions=next(task['ansible.builtin.assert']['that'] for task in key_tasks if 'ansible.builtin.assert' in task)
        profile=dict(name='pharos-rsa-signing-3072',provider='rsa-generated',algorithm='RS256')
        for size,expected in ((3072,True),(3071,False),(4096,True),(4097,False)):
            current=dict(providerId='rsa-generated',config=dict(algorithm=['RS256'],keySize=[str(size)],active=['true'],enabled=['true']))
            values=dict(pharos_access_rsa_profile=profile,pharos_access_rsa_existing=[current])
            with self.subTest(size=size):
                self.assertEqual(all(environment.compile_expression(expr)(**values) for expr in assertions),expected)
        values['pharos_access_rsa_existing']=[current,current]
        self.assertFalse(all(environment.compile_expression(expr)(**values) for expr in assertions))
        values['pharos_access_rsa_existing']=[]
        self.assertTrue(all(environment.compile_expression(expr)(**values) for expr in assertions))

        tasks=yaml.safe_load((ROOT/'roles/pharos_access/tasks/qa_issuer_crypto.yml').read_text())
        retire=next(task for task in tasks if task.get('ansible.builtin.include_tasks')=='qa_issuer_rsa_retire.yml')
        for provider,size,enabled,expected in (
            ('rsa-generated',2048,'true',True),('rsa-generated',3072,'true',False),
            ('rsa-enc-generated',2048,'false',False),('aes-generated',2048,'true',False)):
            values=dict(pharos_access_issuer_crypto_apply=True,
                pharos_access_rsa_previous=dict(providerId=provider,config=dict(keySize=[str(size)],enabled=[enabled])))
            with self.subTest(provider=provider,size=size,enabled=enabled):
                self.assertEqual(all(environment.compile_expression(expr)(**values) for expr in retire['when']),expected)

    def test_response_guard_registration_preserves_other_installed_entries(self):
        builder=runpy.run_path(str(ROOT/'bin/build_keycloak_qa_provider.py'))
        resources=ROLE/'provider/resources'
        descriptor=builder['RESPONSE_DESCRIPTOR']
        registration=(resources/descriptor).read_bytes()
        for previous in (b'',b'other.ExecutorFactory\n',registration):
            with self.subTest(previous=bool(previous)),tempfile.TemporaryDirectory() as temporary:
                baseline=Path(temporary)/'baseline.jar';candidate=Path(temporary)/'candidate.jar'
                entries={builder['PROTOCOL_DESCRIPTOR']:(resources/builder['PROTOCOL_DESCRIPTOR']).read_bytes(),
                    builder['PROTOCOL_CLASS']+'.class':b'owned prior protocol','audit.class':b'unchanged audit'}
                if previous:entries[descriptor]=previous
                with ZipFile(baseline,'w') as archive:
                    for name,data in entries.items():archive.writestr(name,data)
                with ZipFile(candidate,'w') as archive:
                    builder['retain_provider_entries'](archive,baseline,resources,response_guard=True)
                with ZipFile(candidate) as archive:
                    self.assertEqual(archive.read('audit.class'),entries['audit.class'])
                    actual=archive.read(descriptor).splitlines()
                    self.assertEqual(actual.count(registration.strip()),1)
                    self.assertEqual(archive.read(builder['DISCOVERY_DESCRIPTOR']),
                                     (resources/builder['DISCOVERY_DESCRIPTOR']).read_bytes())
                    if previous==b'other.ExecutorFactory\n':self.assertIn(b'other.ExecutorFactory',actual)

    def test_provisioner_scope_reconciliation_preserves_only_its_declared_assignment(self):
        tasks=yaml.safe_load((ROOT/'roles/pharos_access/tasks/qa_provisioner_scopes.yml').read_text())
        remove=next(task for task in tasks if task.get('ansible.builtin.uri',{}).get('method')=='DELETE')
        assign=next(task for task in tasks if task.get('ansible.builtin.uri',{}).get('method')=='PUT')
        environment=jinja2.Environment(undefined=jinja2.StrictUndefined)
        role=dict(id=str(uuid.uuid4()),name='roles')
        profile=dict(id=str(uuid.uuid4()),name='profile')
        client=str(uuid.uuid4())
        for defaults,optional,expected in (([role],[],[]),([role,profile],[role],['DELETE','DELETE']),([],[],['PUT'])):
            with self.subTest(defaults=[row['name'] for row in defaults],optional=[row['name'] for row in optional]):
                results=[dict(item='default-client-scopes',json=defaults),dict(item='optional-client-scopes',json=optional)]
                values=dict(pharos_access_qa_client=dict(json=[dict(id=client)]),
                    pharos_access_provisioner_role_scope=[role],pharos_access_provisioner_scopes=dict(results=results))
                actions=[]
                for result in results:
                    for scope in result['json']:
                        current=dict(values,item=(result,scope))
                        if environment.compile_expression(remove['when'])(**current):
                            actions.append(('DELETE',environment.from_string(remove['ansible.builtin.uri']['url']).render(current)))
                if environment.compile_expression(assign['when'])(**values):
                    actions.append(('PUT',environment.from_string(assign['ansible.builtin.uri']['url']).render(values)))
                self.assertEqual([method for method,_ in actions],expected)
                for _,url in actions:
                    self.assertTrue(url.startswith('https://auth.llight.io/admin/realms/pharos-access-qa/clients/'+client+'/'))
                self.assertNotIn(('DELETE','https://auth.llight.io/admin/realms/pharos-access-qa/clients/'+client+'/default-client-scopes/'+role['id']),actions)

    def test_hosted_issuer_policy_does_not_require_development_realm(self):
        play, = yaml.safe_load((ROOT / 'keycloak_issuer_policy.yml').read_text())
        reconciliation = [task for task in play['tasks'] if 'ansible.builtin.include_role' in task]
        self.assertEqual(len(reconciliation), 1)
        self.assertEqual(reconciliation[0]['loop'], ['master', 'pharos-access-qa'])
        self.assertFalse((ROOT / 'keycloak_application.yml').exists())
        self.assertFalse((ROOT / 'roles/keycloak_application').exists())

    def test_qa_provider_mount_requires_opt_in_and_is_read_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            mount_target = '/opt/keycloak/providers/pharos-qa-password-reauth.jar'
            render_stack(directory)
            server = yaml.safe_load((directory / 'compose.yml').read_text())['services']['keycloak']
            self.assertNotIn(mount_target, [mount['target'] for mount in server['volumes']])
            render_stack(directory, keycloak_qa_provider_digest='a' * 64)
            server = yaml.safe_load((directory / 'compose.yml').read_text())['services']['keycloak']
            provider, = (mount for mount in server['volumes'] if mount['target'] == mount_target)
            self.assertEqual(provider, dict(type='bind', target=mount_target, read_only=True,
                                           source=str(directory/'pharos-qa-providers/pharos-qa-password-reauth.jar'),
                                           bind=dict(create_host_path=False)))

    def test_successor_provider_preserves_unrelated_installed_entries(self):
        builder = runpy.run_path(str(ROOT / 'bin/build_keycloak_qa_provider.py'))
        owned = builder['PROTOCOL_CLASS']
        descriptor = builder['PROTOCOL_DESCRIPTOR']
        resources = ROLE / 'provider/resources'
        preserved = {descriptor: (resources / descriptor).read_bytes(), 'other.class': b'retained'}
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            baseline = directory / 'baseline.jar'
            candidate = directory / 'candidate.jar'
            with ZipFile(baseline, 'w') as archive:
                for name, data in preserved.items():
                    archive.writestr(name, data)
                archive.writestr(owned + '.class', b'old factory')
                archive.writestr(owned + '$Protocol.class', b'old nested class')
            with ZipFile(candidate, 'w') as archive:
                builder['retain_provider_entries'](archive, baseline, resources)
            with ZipFile(candidate) as archive:
                self.assertEqual({name: archive.read(name) for name in archive.namelist()}, preserved)

    def test_audit_listener_retains_installed_protocol_and_grant_components(self):
        builder = runpy.run_path(str(ROOT / 'bin/build_keycloak_qa_provider.py'))
        resources = ROLE / 'provider/resources'
        descriptor = builder['AUDIT_DESCRIPTOR']
        retained = {descriptor: (resources / descriptor).read_bytes(),
                    builder['PROTOCOL_CLASS'] + '.class': b'installed protocol',
                    'QaAuthorizationCodeAuditFactory.class': b'installed grant'}
        with tempfile.TemporaryDirectory() as temporary:
            baseline = Path(temporary) / 'baseline.jar'
            candidate = Path(temporary) / 'candidate.jar'
            with ZipFile(baseline, 'w') as archive:
                for name, data in retained.items():
                    archive.writestr(name, data)
                archive.writestr(builder['AUDIT_CLASS'] + '.class', b'old listener')
                archive.writestr(builder['AUDIT_CLASS'] + '$1.class', b'old nested listener')
            with ZipFile(candidate, 'w') as archive:
                builder['retain_provider_entries'](archive, baseline, resources, audit_listener=True)
            with ZipFile(candidate) as archive:
                self.assertEqual({name: archive.read(name) for name in archive.namelist()}, retained)

    def test_development_build_keeps_every_provider_component(self):
        builder = runpy.run_path(str(ROOT / 'bin/build_keycloak_qa_provider.py'))
        build = builder['build']
        expected = sorted((ROLE / 'provider/src').rglob('*.java'))
        original = {source: source.read_bytes() for source in expected}
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            main = directory / 'lib/main'
            main.mkdir(parents=True)
            (main / builder['SERVICES']).write_bytes(b'local-sdk-test-input')
            build.__globals__['SERVICES_SHA256'] = sha256(b'local-sdk-test-input').hexdigest()
            def compile_sources(argv, **unused):
                sources = [Path(value) for value in argv if str(value).endswith('.java')]
                self.assertEqual(sorted(path.name for path in sources), sorted(path.name for path in expected))
                protocol = next(path for path in sources if path.name == 'QaPasswordReauthenticationFactory.java')
                self.assertIn(builder['DEVELOPMENT_SCOPE'], protocol.read_text())
                self.assertNotIn(builder['QA_SCOPE'], protocol.read_text())
                self.assertNotIn(protocol, expected)
                classes = Path(argv[argv.index('-d') + 1])
                for source in sources:
                    (classes / (source.stem + '.class')).write_bytes(b'compiled-test-input')
            with patch('subprocess.run', side_effect=compile_sources):
                build(directory, 'javac', directory / 'provider.jar', development=True)
            self.assertEqual({source: source.read_bytes() for source in expected}, original)

    def test_baseline_build_compiles_only_the_owned_protocol_component(self):
        builder = runpy.run_path(str(ROOT / 'bin/build_keycloak_qa_provider.py'))
        build = builder['build']
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            main = directory / 'lib/main'
            main.mkdir(parents=True)
            (main / builder['SERVICES']).write_bytes(b'local-sdk-test-input')
            build.__globals__['SERVICES_SHA256'] = sha256(b'local-sdk-test-input').hexdigest()
            baseline = directory / 'baseline.jar'
            descriptor = builder['PROTOCOL_DESCRIPTOR']
            owned = builder['PROTOCOL_CLASS'] + '.class'
            with ZipFile(baseline, 'w') as archive:
                archive.writestr(descriptor, (ROLE / 'provider/resources' / descriptor).read_bytes())
                archive.writestr(owned, b'previous-protocol')
                archive.writestr('audit.class', b'preserved-audit')
            def compile_sources(argv, **unused):
                sources = [Path(value) for value in argv if str(value).endswith('.java')]
                self.assertEqual([path.name for path in sources], ['QaPasswordReauthenticationFactory.java'])
                classes = Path(argv[argv.index('-d') + 1])
                output = classes / owned
                output.parent.mkdir(parents=True)
                output.write_bytes(b'updated-protocol')
            output = directory / 'successor.jar'
            with patch('subprocess.run', side_effect=compile_sources):
                build(directory, 'javac', output, baseline=baseline, baseline_digest=sha256(baseline.read_bytes()).hexdigest())
            with ZipFile(output) as archive:
                self.assertEqual(archive.read('audit.class'), b'preserved-audit')
                self.assertEqual(archive.read(owned), b'updated-protocol')
                self.assertEqual(len(archive.namelist()), len(set(archive.namelist())))

    def test_secure_render_and_service_lifecycle_contract(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            values = render_stack(directory)
            stack = yaml.safe_load((directory / 'compose.yml').read_text())
            database = stack['services']['database']
            self.assertEqual(database['command'], ['postgres', '-c', 'password_encryption=scram-sha-256',
                '-c', 'scram_iterations=600000', '-c', 'ssl=on', '-c', 'ssl_min_protocol_version=TLSv1.3', '-c', 'ssl_max_protocol_version=TLSv1.3',
                '-c', 'ssl_prefer_server_ciphers=on', '-c', 'ssl_cert_file=/etc/postgresql/tls/server.crt',
                '-c', 'ssl_key_file=/etc/postgresql/tls/server.key', '-c', 'hba_file=/etc/postgresql/tls/pg_hba.conf',
                '-c', 'ident_file=/etc/postgresql/tls/pg_ident.conf'])
            server = stack['services']['keycloak']
            self.assertEqual(database['mem_limit'], '512m')
            self.assertEqual(server['mem_limit'], '1536m')
            self.assertNotIn('ports', database)
            self.assertTrue(stack['networks']['database']['internal'])
            self.assertEqual(server['ports'], ['127.0.0.1:18443:8443', '127.0.0.1:9000:9000'])
            env = (directory / 'keycloak.env').read_text().splitlines()
            for option in ('KC_METRICS_ENABLED=true', 'KC_EVENT_METRICS_USER_ENABLED=true',
                           'KC_EVENT_METRICS_USER_EVENTS=login', 'KC_EVENT_METRICS_USER_TAGS=realm'):
                self.assertIn(option, env)
            for service in stack['services'].values():
                self.assertEqual(service['pull_policy'], 'never')
                self.assertRegex(service['image'], r'^(?:.+@)?sha256:[a-f0-9]{64}$')
            self.assertEqual(server['depends_on']['database']['condition'], 'service_healthy')
            self.assertIn('KC_BOOTSTRAP_ADMIN_USERNAME=ll-admin', (directory / 'keycloak.env').read_text())
            environment=(directory/'keycloak.env').read_text()
            self.assertTrue('KC_DB_USERNAME=keycloak_app' in environment)
            self.assertTrue('sslmode=verify-full' in environment and 'scramMaxIterations=600000' in environment)
            self.assertNotIn(values['keycloak_credentials']['admin_password'],
                             (directory / 'postgres.env').read_text())
            unit = (directory / 'keycloak.service').read_text()
            self.assertIn('WantedBy=multi-user.target', unit)
            self.assertIn('--wait --wait-timeout', unit)
            self.assertIn(' down --timeout', unit)
            self.assertNotIn('--volumes', unit)
            subprocess.run(['docker', 'compose', '-f', str(directory / 'compose.yml'),
                            'config', '--quiet'], check=True)

    @unittest.skipUnless(shutil.which('ansible-playbook'), 'Requires the existing Ansible environment')
    def test_vault_preflight_rejects_unsafe_passwords_without_logging_values(self):
        (ROOT / 'dist').mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='keycloak-vault-check-', dir=ROOT / 'dist') as temporary:
            directory = Path(temporary).resolve()
            inventory = directory / 'inventory.yml'
            inventory.write_text(yaml.safe_dump({'all': {'hosts': {
                'keycloak_preflight_local': {'ansible_connection': 'local'}}}}))
            play = directory / 'preflight.yml'
            play.write_text(yaml.safe_dump([{'hosts': 'all', 'gather_facts': False, 'become': False,
                'tasks': [{'ansible.builtin.include_role': {
                    'name': str(ROLE), 'tasks_from': 'preflight'}}]}]))
            password = uuid.uuid4().hex + uuid.uuid4().hex
            cases = [('valid', password, uuid.uuid4().hex, 0),
                     ('missing', '', uuid.uuid4().hex, 2),
                     ('same', password, password, 2),
                     ('interpolation', password, '${UNSAFE}' * 8, 2)]
            for label, admin, database, expected in cases:
                with self.subTest(label=label):
                    values = directory / 'values.yml'
                    values.write_text(yaml.safe_dump({
                        'keycloak_hostname': 'https://identity.qa.example.com:8443',
                        'keycloak_qa_provider_digest': 'a'*64,
                        'keycloak_admin_password': admin, 'keycloak_database_password': database}))
                    values.chmod(0o600)
                    result = subprocess.run(['ansible-playbook', str(play), '-i', str(inventory),
                                             '--check', '-e', '@' + str(values)],
                                            capture_output=True, text=True, cwd=ROOT)
                    self.assertEqual(result.returncode, expected, 'Unexpected password validation result')
                    for secret in (admin, database):
                        if secret:
                            self.assertNotIn(secret, result.stdout + result.stderr)

    @unittest.skipUnless(os.environ.get('KEYCLOAK_DOCKER_TEST') == '1',
                         'Set KEYCLOAK_DOCKER_TEST=1 for real local container acceptance')
    def test_https_admin_account_survives_compose_stop_start(self):
        work = ROOT / 'dist'
        work.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='keycloak-check-', dir=work) as temporary:
            directory = Path(temporary).resolve()
            directory.chmod(0o755)
            (directory / 'pharos-password-blacklists').mkdir(mode=0o755)
            provider = os.environ.get('KEYCLOAK_QA_PROVIDER')
            if not provider:raise RuntimeError('KEYCLOAK_QA_PROVIDER must name the locally validated TLS readiness provider')
            if provider:
                archive = Path(provider)
                mounted = directory / 'pharos-qa-providers/pharos-qa-password-reauth.jar'
                mounted.parent.mkdir(mode=0o755)
                shutil.copyfile(archive, mounted)
                mounted.chmod(0o444)
            values = render_stack(directory, keycloak_qa_provider_digest=(
                sha256(archive.read_bytes()).hexdigest() if provider else ''))
            prepare_database_tls_inputs(directory,values)
            tls = directory / 'tls'
            tls.mkdir()
            subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:4096', '-nodes',
                            '-keyout', str(tls / 'privkey.pem'), '-out', str(tls / 'fullchain.pem'),
                            '-days', '1', '-subj', '/CN=localhost', '-addext', 'subjectAltName=DNS:localhost'],
                           check=True, capture_output=True)
            # Test-only ephemeral key, readable by the container UID. Never used on QA.
            (tls / 'privkey.pem').chmod(0o644)
            project = 'keycloak-check-' + uuid.uuid4().hex[:10]
            command = ['docker', 'compose', '-p', project, '-f', str(directory / 'compose.yml')]
            context = ssl.create_default_context(cafile=str(tls / 'fullchain.pem'))

            def request(path, data=None, token=None, method=None):
                headers = {'Authorization': 'Bearer ' + token} if token else {}
                if isinstance(data, dict):
                    data = json.dumps(data).encode()
                    headers['Content-Type'] = 'application/json'
                req = urllib.request.Request('https://localhost:18443' + path, data=data,
                                             headers=headers, method=method)
                with urllib.request.urlopen(req, context=context, timeout=15) as response:
                    content = response.read()
                    return json.loads(content) if content else None

            def login():
                return request('/realms/master/protocol/openid-connect/token', urllib.parse.urlencode({
                    'client_id': 'admin-cli', 'grant_type': 'password', 'username': values['keycloak_admin_user'],
                    'password': values['keycloak_credentials']['admin_password']}).encode())['access_token']

            try:
                prepare_database_application(command, values)
                subprocess.run(command + ['up', '-d', '--wait', '--wait-timeout', '240', '--pull', 'never'], check=True)
                for _ in range(2):
                    discovery = request('/realms/master/.well-known/openid-configuration')
                    self.assertEqual(discovery['issuer'], 'https://localhost:18443/realms/master')
                    time.sleep(1)
                token = login()
                if provider:
                    listeners = request('/admin/serverinfo', token=token)['providers']['eventsListener']['providers']
                    self.assertIn('pharos-qa-grant-audit-events', listeners)
                request('/admin/realms', {'realm': 'persistence-check', 'enabled': True}, token)
                request('/admin/realms/persistence-check/users',
                        {'username': 'persistent-user', 'enabled': True}, token)
                subprocess.run(command + ['down', '--timeout', '60'], check=True)
                subprocess.run(command + ['up', '-d', '--wait', '--wait-timeout', '240', '--pull', 'never'], check=True)
                users = request('/admin/realms/persistence-check/users?username=persistent-user', token=login())
                self.assertEqual([user['username'] for user in users], ['persistent-user'])
            finally:
                # Only this uniquely named test project owns these disposable volumes.
                subprocess.run(command + ['down', '--volumes', '--timeout', '60'], check=True)


if __name__ == '__main__':
    unittest.main()
