"""Exercise the actual credential deployment tasks with private local test inputs."""
import base64
import grp
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]
TASKS = ROOT / 'roles/pharos_app_deploy/tasks/proof_iam_credentials.yml'


@unittest.skipUnless(shutil.which('ansible-playbook'), 'requires local Ansible')
class ProofIamCredentialTests(unittest.TestCase):
    def setUp(self):
        """Allocate test staging independently of the operator checkout's existing files."""
        (ROOT / 'tmp').mkdir(exist_ok=True)

    def apply(self, root, *, enabled=True, mismatch=False, missing=False, unquoted=False):
        """Run the canonical tasks without touching host services or real credential files."""
        issuer = 'https://auth.example.test/realms/review'
        runtime = root / 'runtime.conf'
        runtime.write_text('keycloak_issuer=' + issuer + '\n' + (
            'review_access_policy_origin=https://access.example.test\n'
            'review_access_policy_secret_env=PHAROS_PROOF_ACCESS_POLICY_SECRET\n' if enabled else ''))
        source = root / 'service.env'
        source.write_text('PHAROS_PROVISIONER_SECRET=' + json.dumps('r' * 64) + '\n' + (
            '' if missing else 'ACCESS_POLICY_TOKEN=' + ('p' * 64 if unquoted else json.dumps('p' * 64)) + '\n'))
        source.chmod(0o600)
        authority = root / 'service.json'
        authority.write_text(json.dumps(dict(origin='https://wrong.example.test' if mismatch else
            'https://access.example.test', issuer=issuer, administration=dict(proof_secret_env='ACCESS_POLICY_TOKEN'))))
        output = root / 'proof-iam.env'
        if not output.exists():
            output.write_text('OPERATOR_RETAINED="unchanged"\n')
            output.chmod(0o600)
        config = root / 'ansible.cfg'
        config.write_text('[defaults]\nhost_key_checking=False\nretry_files_enabled=False\n')
        play = root / 'check.json'
        play.write_text(json.dumps([dict(hosts='localhost', gather_facts=False, become=False, vars={
            'ansible_python_interpreter': sys.executable,
            'pharos_app_deploy_proof_access_environment_path': str(source),
            'pharos_app_deploy_proof_access_config_path': str(authority),
            'pharos_app_deploy_proof_iam_environment_path': str(output),
            'pharos_app_deploy_runtime_conf_path': str(runtime),
            'pharos_app_deploy_owner': pwd.getpwuid(os.getuid()).pw_name,
            'pharos_app_deploy_group': grp.getgrgid(os.getgid()).gr_name,
        }, tasks=[{'ansible.builtin.include_tasks': str(TASKS)}], handlers=[{
            'name': 'Restart Pharos services', 'ansible.builtin.debug': {'msg': 'Local refresh requested'},
        }])]))
        result = subprocess.run(['ansible-playbook', '-i', 'localhost,', '-c', 'local', str(play)],
            cwd=root, capture_output=True, text=True, env=dict(os.environ, ANSIBLE_NOCOLOR='1', ANSIBLE_CONFIG=str(config)))
        for secret in ['r' * 64, 'p' * 64]:
            self.assertNotIn(secret, result.stdout + result.stderr)
        self.assertIn('PLAY RECAP', result.stdout, result.stdout + result.stderr)
        return result, output

    def test_repairs_configured_policy_secret_preserves_values_and_is_idempotent(self):
        (ROOT / 'tmp').mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='proof-iam-credentials-', dir=ROOT / 'tmp') as work:
            root = Path(work)
            result, output = self.apply(root)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            values = dict(line.split('=', 1) for line in output.read_text().splitlines())
            self.assertEqual(values['OPERATOR_RETAINED'], '"unchanged"')
            self.assertEqual(json.loads(values['PHAROS_PROOF_IAM_PROVISIONER_SECRET']), 'r' * 64)
            self.assertEqual(json.loads(values['PHAROS_PROOF_ACCESS_POLICY_SECRET']), 'p' * 64)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            before = output.read_bytes()
            repeated, _ = self.apply(root)
            self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
            self.assertRegex(repeated.stdout, r'changed=0\s')
            self.assertEqual(output.read_bytes(), before)

    def test_role_only_configuration_preserves_other_credentials(self):
        with tempfile.TemporaryDirectory(prefix='proof-iam-credentials-', dir=ROOT / 'tmp') as work:
            result, output = self.apply(Path(work), enabled=False)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('OPERATOR_RETAINED="unchanged"', output.read_text())
            self.assertNotIn('PHAROS_PROOF_ACCESS_POLICY_SECRET', output.read_text())

    def test_existing_unquoted_policy_credential_keeps_its_exact_value(self):
        with tempfile.TemporaryDirectory(prefix='proof-iam-credentials-', dir=ROOT / 'tmp') as work:
            result, output = self.apply(Path(work), unquoted=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            values = dict(line.split('=', 1) for line in output.read_text().splitlines())
            self.assertEqual(json.loads(values['PHAROS_PROOF_ACCESS_POLICY_SECRET']), 'p' * 64)

    def test_wrong_authority_or_missing_secret_fails_before_mutating_environment(self):
        for kwargs in [dict(mismatch=True), dict(missing=True)]:
            with self.subTest(**kwargs), tempfile.TemporaryDirectory(prefix='proof-iam-credentials-', dir=ROOT / 'tmp') as work:
                result, output = self.apply(Path(work), **kwargs)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(output.read_text(), 'OPERATOR_RETAINED="unchanged"\n')


if __name__ == '__main__':
    unittest.main()
