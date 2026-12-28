"""Exercise the actual scoped Proof app-config deployment tasks locally."""
import grp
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
