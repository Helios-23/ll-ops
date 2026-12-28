"""Exercise the actual scoped Proof app-config deployment tasks locally."""
from contextlib import ExitStack
import grp
import http.server
import threading
import json
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import tempfile
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which('ansible-playbook'), 'requires local Ansible')
class ProofIdleTimeoutTests(unittest.TestCase):
    def test_minutes_override_preserves_operator_values_and_refuses_invalid_scope(self):
        tasks = yaml.safe_load((ROOT/'roles/pharos_app_deploy/tasks/main.yml').read_text())
        selected = [task for task in tasks if task.get('name') in (
            'Validate an explicitly requested Proof inactivity policy',
            'Set the requested inactivity policy in the preserved Proof app configuration')]
        self.assertEqual(len(selected), 2)
        with tempfile.TemporaryDirectory(prefix='proof-idle-policy-') as folder:
            root = Path(folder)
            conf = root/'app.conf'
            original = 'db_backend=sqlite\noperator_value=retained\nidle_timeout=5\n'
            config = root/'ansible.cfg'
            config.write_text('[defaults]\nstdout_callback=default\nretry_files_enabled=False\n')
            for app, value, accepted in [('proof_spa',30,True),('proof_spa',None,True),
                                         ('proof_spa',0,False),('proof_spa',61,False),
                                         ('proof_spa',1800,False),('proof_spa','1.5',False),
                                         ('ucal',30,False)]:
                with self.subTest(app=app,value=value):
                    conf.write_text(original)
                    variables = {'app_id':app,'pharos_app_deploy_idle_timeout_minutes':value,
                                 'pharos_app_deploy_staged_config':{'stat':{'exists':True}},
                                 'pharos_app_deploy_remote_stage_dir':str(root),
                                 'pharos_app_deploy_owner':pwd.getpwuid(os.getuid()).pw_name,
                                 'pharos_app_deploy_group':grp.getgrgid(os.getgid()).gr_name}
                    play = root/'play.yml'
                    play.write_text(yaml.safe_dump([{'hosts':'localhost','connection':'local','gather_facts':False,
                                                     'vars':variables,'tasks':selected}]))
                    result = subprocess.run(['ansible-playbook','-i','localhost,',str(play)],
                                            env=dict(os.environ,ANSIBLE_CONFIG=str(config)),capture_output=True,timeout=40)
                    self.assertEqual(result.returncode==0,accepted,result.stdout.decode()[-2000:])
                    expected = original.replace('idle_timeout=5','idle_timeout=30') if accepted and value==30 else original
                    self.assertEqual(conf.read_text(),expected)

    def test_qa_realm_aligns_only_after_matching_approval(self):
        changes = []
        realm = dict(realm='pharos-access-qa', ssoSessionIdleTimeout=900, ssoSessionMaxLifespan=3600,
                     accessTokenLifespan=300, accessCodeLifespan=60)

        class Issuer(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != '/admin/realms/pharos-access-qa':
                    self.send_error(404)
                    return
                data = json.dumps(realm).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(data)

            def do_PUT(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                changes.append((self.path, body))
                realm.update(body)
                self.send_response(204)
                self.end_headers()

            def log_message(self, *args):
                pass

        with ExitStack() as cleanup:
            folder = cleanup.enter_context(tempfile.TemporaryDirectory(prefix='proof-issuer-policy-'))
            server = cleanup.enter_context(http.server.HTTPServer(('127.0.0.1', 0), Issuer))
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            cleanup.callback(worker.join, 2)
            cleanup.callback(server.shutdown)
            root = Path(folder)
            conf = root / 'app.conf'
            config = root / 'ansible.cfg'
            config.write_text('[defaults]\nstdout_callback=default\nretry_files_enabled=False\n')
            tasks = yaml.safe_load((ROOT / 'roles/keycloak/tasks/qa_idle_from_proof.yml').read_text())
            tasks[0]['ansible.builtin.command']['argv'][-1] = str(conf)
            play = root / 'play.yml'
            for setting, apply, approved, accepted, writes in [
                    ('idle_timeout=30', False, None, True, 0),
                    ('idle_timeout=45', True, 30, False, 0),
                    ('idle_timeout=30\nidle_timeout=10', True, 30, False, 0),
                    ('idle_timeout=1800', True, 30, False, 0),
                    ('idle_timeout=30', True, 30, True, 1),
                    ('idle_timeout=30', True, 30, True, 1)]:
                with self.subTest(setting=setting, apply=apply, approved=approved, writes=writes):
                    conf.write_text(setting + '\n')
                    variables = dict(pharos_issuer_origin=f'http://127.0.0.1:{server.server_port}',
                                     pharos_access_admin={'json': {'access_token': 'local-test'}},
                                     keycloak_issuer_policy_apply=apply,
                                     keycloak_qa_idle_approved_minutes=approved)
                    play.write_text(yaml.safe_dump([dict(hosts='localhost', connection='local',
                                                        gather_facts=False, vars=variables, tasks=tasks)]))
                    result = subprocess.run(['ansible-playbook', '-i', 'localhost,', str(play)],
                                            env=dict(os.environ, ANSIBLE_CONFIG=str(config)),
                                            capture_output=True, timeout=40)
                    self.assertEqual(result.returncode == 0, accepted, result.stdout.decode()[-1200:])
                    self.assertEqual(len(changes), writes)
            self.assertEqual(changes, [('/admin/realms/pharos-access-qa', {'ssoSessionIdleTimeout': 1800})])
            self.assertEqual(realm['ssoSessionMaxLifespan'], 3600)
