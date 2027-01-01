"""Reuse the production preservation tasks without connecting to any host."""
import grp
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import tempfile
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]


class PreservedConfigTests(unittest.TestCase):
    def test_archive_can_omit_config_and_missing_operator_config_is_refused(self):
        names = {'Locate existing operator app configuration', 'Read existing database connection settings privately',
                 'Require the existing operator configuration for a preserved refresh',
                 'Preserve operator configuration during an artifact-only app refresh',
                 'Refresh staged app configuration metadata after preservation'}
        tasks = [task for task in yaml.safe_load((ROOT / 'roles/pharos_app_deploy/tasks/main.yml').read_text())
                 if task.get('name') in names]
        self.assertEqual(len(tasks), len(names))
        with tempfile.TemporaryDirectory(prefix='preserved-config-', dir=ROOT / 'dist') as temporary:
            root = Path(temporary)
            old = root / 'installed'
            new = root / 'staged'
            old.mkdir()
            new.mkdir()
            original = 'db_backend=sqlite\ndb_path=/operator/owned.sqlite3\nretained=value\n'
            (old / 'app.conf').write_text(original)
            config = root / 'ansible.cfg'
            config.write_text(f'[defaults]\nlocal_tmp={root}/local\nremote_tmp={root}/remote\nstdout_callback=default\n')
            play = root / 'check.yml'
            play.write_text(json.dumps([dict(hosts='localhost',gather_facts=False,become=False,
                vars=dict(ansible_python_interpreter=sys.executable,
                    pharos_app_deploy_preserve_operator_config=True,
                    pharos_app_deploy_remote_app_dir=str(old),pharos_app_deploy_remote_stage_dir=str(new),
                    pharos_app_deploy_owner=pwd.getpwuid(os.getuid()).pw_name,
                    pharos_app_deploy_group=grp.getgrgid(os.getgid()).gr_name),
                tasks=tasks+[{'ansible.builtin.assert':{'that':['pharos_app_deploy_staged_config.stat.exists']}}])]))

            def apply():
                return subprocess.run([str(Path(sys.executable).with_name('ansible-playbook')),
                    '-i','localhost,','-c','local',str(play)],cwd=root,capture_output=True,text=True,
                    env=dict(os.environ,ANSIBLE_CONFIG=str(config),ANSIBLE_NOCOLOR='1'))

            result = apply()
            self.assertEqual(result.returncode,0,result.stdout+result.stderr)
            self.assertEqual((new / 'app.conf').read_text(),original)
            (new / 'app.conf').unlink()
            (old / 'app.conf').unlink()
            refused = apply()
            self.assertNotEqual(refused.returncode,0)
            self.assertFalse((new / 'app.conf').exists())


if __name__ == '__main__':
    unittest.main()
