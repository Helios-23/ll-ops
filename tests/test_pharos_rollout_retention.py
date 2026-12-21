"""Check that rollout retention cannot consume the active release or unrelated files."""

import hashlib
import base64
import getpass
import grp
import importlib.util
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('pharos_build_retention', ROOT / 'bin/pharos_build_retention.py')
RETENTION = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RETENTION)


def package(directory, name, stamp, *, valid=True):
    path = directory / name
    data = name.encode()
    path.write_bytes(data)
    os.utime(path, ns=(stamp, stamp))
    digest = hashlib.sha256(data).hexdigest() if valid else '0' * 64
    path.with_name(name + '.sha256').write_text(f'{digest}  {name}\n')
    return path


class BuildRetentionTests(unittest.TestCase):
    def test_prunes_only_output_families_that_were_built(self):
        stamp = time.time_ns()
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            old_deb = package(directory, 'pharos_0.8.4_amd64.deb', stamp - 1000000000)
            old_tar = package(directory, 'pharos-0.8.4-linux-x86_64-gnu.tar.gz', stamp - 1000000000)
            new_deb = package(directory, 'pharos_0.8.5_amd64.deb', stamp)
            new_tar = package(directory, 'pharos-0.8.5-linux-x86_64-gnu.tar.gz', stamp)
            arm64 = package(directory, 'pharos_0.8.4_arm64.deb', stamp - 1000000000)
            unrelated = package(directory, 'proof-evidence.tar.gz', stamp - 1000000000)
            symlink = directory / 'pharos_0.8.1_amd64.deb'
            symlink.symlink_to(unrelated)
            RETENTION.prune(directory, stamp, ['linux-x86_64-gnu'])
            for old in (old_deb, old_tar):
                self.assertFalse(old.exists())
                self.assertFalse(old.with_name(old.name + '.sha256').exists())
            for retained in (new_deb, new_tar, arm64, unrelated, symlink):
                self.assertTrue(retained.exists())

    def test_invalid_current_package_preserves_every_previous_build(self):
        stamp = time.time_ns()
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            old = package(directory, 'pharos-0.8.4-linux-x86_64-gnu.tar.gz', stamp - 1000000000)
            package(directory, 'pharos-0.8.5-linux-x86_64-gnu.tar.gz', stamp)
            package(directory, 'pharos_0.8.5_amd64.deb', stamp, valid=False)
            with self.assertRaisesRegex(ValueError, 'Checksum mismatch'):
                RETENTION.prune(directory, stamp, ['linux-x86_64-gnu'])
            self.assertTrue(old.exists())


class RolloutRetentionTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('ansible-playbook'), 'requires the local Ansible tools')
    def test_artifact_refresh_preserves_operator_paths_and_skips_external_models(self):
        tasks = yaml.safe_load((ROOT / 'roles/pharos_app_deploy/tasks/main.yml').read_text())
        selected = [task for task in tasks if task.get('name') in {
            'Preserve configured database authority in the staged app',
            'Preserve operator configuration during an artifact-only app refresh',
        }]
        models = [task for task in tasks if 'pharos_app_deploy_bundle_models' in str(task.get('when', ''))]
        self.assertEqual(len(selected), 2)
        self.assertGreaterEqual(len(models), 7)
        old = 'db_backend=sqlite\ndb_path=/external/current.sqlite3\nstate_dir=/external/current\nMODEL_ROOT=/external/models\n'
        new = 'db_backend=postgresql\ndb_path=/defaults/new.sqlite3\nstate_dir=/defaults/new\nMODEL_ROOT=/defaults/models\n'
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            inventory = base / 'hosts.ini'
            inventory.write_text('[test]\nlocalhost ansible_connection=local\n')
            for preserve in (True, False):
                stage = base / str(preserve)
                stage.mkdir()
                config = stage / 'app.conf'
                config.write_text(new)
                variables = {
                    'app_id': 'architect',
                    'pharos_app_deploy_bundle_models': False,
                    'pharos_app_deploy_preserve_operator_config': preserve,
                    'pharos_app_deploy_remote_stage_dir': str(stage),
                    'pharos_app_deploy_owner': getpass.getuser(),
                    'pharos_app_deploy_group': grp.getgrgid(os.getgid()).gr_name,
                    'pharos_app_deploy_existing_config': {'stat': {'exists': True}},
                    'pharos_app_deploy_staged_config': {'stat': {'exists': True}},
                    'pharos_app_deploy_existing_config_raw': {'content': base64.b64encode(old.encode()).decode()},
                    'pharos_app_deploy_new_config_raw': {'content': base64.b64encode(new.encode()).decode()},
                }
                playbook = base / 'refresh.yml'
                playbook.write_text(yaml.safe_dump([dict(hosts='localhost', gather_facts=False,
                    become=False, vars=variables, tasks=models + selected)]))
                result = subprocess.run(['ansible-playbook', '-i', str(inventory), str(playbook)],
                    cwd=ROOT, capture_output=True, text=True, timeout=40)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                if preserve:
                    self.assertEqual(config.read_text(), old)
                else:
                    self.assertIn('db_path=/external/current.sqlite3', config.read_text().splitlines())
                    self.assertIn('state_dir=/defaults/new', config.read_text().splitlines())

    @unittest.skipUnless(shutil.which('ansible-playbook'), 'requires the local Ansible tools')
    def test_prune_task_keeps_selected_rollback_and_other_app_backups(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            directory = base.resolve() / 'managed'
            directory.mkdir()
            wanted = directory / 'proof_spa-rollout-current'
            obsolete = directory / 'proof_spa-rollout-obsolete'
            other = directory / 'ucal-rollout-previous'
            evidence = base / 'evidence'
            evidence.mkdir()
            signed = evidence / 'signed-result.json'
            signed.write_text('retained evidence')
            for path in (wanted, obsolete, other):
                path.mkdir()
            alias = directory / 'proof_spa-rollout-link'
            alias.symlink_to(evidence, target_is_directory=True)
            inventory = base / 'hosts.ini'
            inventory.write_text('[test]\nlocalhost ansible_connection=local\n')
            playbook = base / 'check.yml'
            playbook.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False, 'become': False, 'vars': {
                'pharos_retention_root': str(directory),
                'pharos_retention_pattern': '^proof_spa-rollout-[a-z]+$',
                'pharos_retention_type': 'directory',
                'pharos_retention_keep': [wanted.name],
            }, 'tasks': [{'ansible.builtin.include_tasks': str(ROOT / 'roles/ll_repo/tasks/prune.yml')}]}]))
            result = subprocess.run(['ansible-playbook', '-i', str(inventory), str(playbook)],
                                    cwd=ROOT, capture_output=True, text=True, timeout=40)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(obsolete.exists())
            self.assertTrue(wanted.is_dir() and other.is_dir() and alias.is_symlink())
            self.assertEqual(signed.read_text(), 'retained evidence')


if __name__ == '__main__':
    unittest.main()
