"""Exercise only the hostname configuration custody boundary with local Ansible."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ApplicationHostTests(unittest.TestCase):
    def test_existing_configs_preserve_values_are_idempotent_and_refuse_aliases(self):
        with tempfile.TemporaryDirectory(prefix='application-hosts-', dir=ROOT / 'dist') as temporary:
            root = Path(temporary)
            config = root / 'runtime.conf'
            (root / 'operator').mkdir()
            app = root / 'operator/ucal.conf'
            app.write_text('base_url=https://old.example.test\nretained=value\n')
            config.write_text(f'app_runtime_conf.ucal={app}\nretained=value\n')
            hosts = json.loads((ROOT / 'group_vars/qa_web/application_hosts.json').read_text())
            ansible = root / 'ansible.cfg'
            ansible.write_text(f'[defaults]\nretry_files_enabled=False\nstdout_callback=default\nlocal_tmp={root}/local-tmp\nremote_tmp={root}/remote-tmp\n')
            play = root / 'check.yml'
            play.write_text(json.dumps([dict(hosts='localhost', gather_facts=False, become=False,
                vars=dict(hosts, pharos_native_runtime_conf=str(config), pharos_auth_gateway_enabled=False,
                          ansible_python_interpreter=sys.executable),
                tasks=[{'ansible.builtin.include_tasks': str(ROOT / 'roles/pharos/tasks/application_hosts.yml')}],
                handlers=[{'name': 'Apply verified native upstream', 'ansible.builtin.debug': {'msg': 'Local handler'}}])]))

            def apply():
                return subprocess.run([str(Path(sys.executable).with_name('ansible-playbook')),
                    '-i', 'localhost,', '-c', 'local', str(play)], cwd=root, capture_output=True, text=True,
                    env=dict(os.environ, ANSIBLE_CONFIG=str(ansible), ANSIBLE_NOCOLOR='1'))

            refused = apply()
            self.assertNotEqual(refused.returncode, 0)
            self.assertNotIn('application_hosts=', config.read_text())
            declaration=json.loads(play.read_text())
            declaration[0]['vars']['pharos_application_operator_config_directories']=[str(root),str(app.parent)]
            play.write_text(json.dumps(declaration))
            first = apply()
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            expected = {key: value['name'] for key, value in hosts['pharos_application_hosts'].items()}
            for path in (config, app):
                text = path.read_text()
                self.assertIn('retained=value\n', text)
                value = next(line.split('=', 1)[1] for line in text.splitlines() if line.startswith('application_hosts='))
                self.assertEqual(json.loads(value), expected)
            second = apply()
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertRegex(second.stdout, r'changed=0\b')
            original = config.read_bytes()
            saved = app.with_suffix('.saved')
            app.rename(saved)
            app.symlink_to(saved)
            invalid = apply()
            self.assertNotEqual(invalid.returncode, 0)
            self.assertIn('Refuse missing or aliased app configuration files', invalid.stdout)
            self.assertEqual(config.read_bytes(), original)


if __name__ == '__main__':
    unittest.main()
