"""Exercise cross-chat consolidation, stale rejection and exact-artifact leases."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('coordinator', ROOT / 'bin/pharos_qa_coordinator.py')
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='qa-coordinator-')
        self.root = Path(self.temp.name)
        self.state = self.root / 'state'
        self.remote = self.root / 'remote'
        self.repo = self.root / 'integration'
        c.run('git', 'init', '--bare', '--initial-branch=main', str(self.remote))
        c.run('git', 'clone', str(self.remote), str(self.repo))
        c.git(self.repo, 'config', 'user.email', 'test@example.invalid')
        c.git(self.repo, 'config', 'user.name', 'Coordinator test')
        self.commit('base', 'base')
        c.git(self.repo, 'push', 'origin', 'main')
        c.git(self.repo, 'switch', '-c', 'codex/integration')

    def tearDown(self):
        self.temp.cleanup()

    def commit(self, name, text):
        (self.repo / name).write_text(text)
        c.git(self.repo, 'add', name)
        c.git(self.repo, 'commit', '-m', name)
        return c.git(self.repo, 'rev-parse', 'HEAD')

    def batch(self):
        return c.consolidate(SimpleNamespace(repo=str(self.repo)), self.state)

    def submission(self, revision):
        return c.submit(SimpleNamespace(repo=str(self.repo), revision=revision), self.state)

    def deployment(self, batch):
        artifact = self.root / 'proof.tar.gz'
        artifact.write_bytes(b'validated app archive')
        variables = self.root / 'vars.json'
        c.write(variables, {'app_id': 'proof_spa', 'pharos_app_deploy_use_prepared_archive': True, 'pharos_app_deploy_archive_path': str(artifact)})
        validation = self.root / 'validation.json'
        c.write(validation, {'status': 'pass', 'source_revision': batch['revision'], 'archive_sha256': c.digest(artifact)})
        return SimpleNamespace(batch=batch['batch'], kind='app', vars=str(variables), validation=str(validation), ops=str(ROOT), ansible='ansible-playbook')

    def test_two_independent_chats_consolidate_and_do_not_remove_later_submission(self):
        base = c.git(self.repo, 'rev-parse', 'HEAD')
        first = self.commit('first', 'one')
        self.submission(first)
        c.git(self.repo, 'switch', '-c', 'codex/second', base)
        second = self.commit('second', 'two')
        self.submission(second)
        c.git(self.repo, 'switch', 'codex/integration')
        batch = self.batch()
        c.ancestor(self.repo, first, batch['revision'])
        c.ancestor(self.repo, second, batch['revision'])
        args = self.deployment(batch)
        real_run = subprocess.run
        def apply(*call, **kwargs):
            if call[0][0] != 'ansible-playbook':
                return real_run(*call, **kwargs)
            # A different chat may submit while the deployment lock is held.
            self.submission(base)
            lease = c.read(self.state / 'active.json')
            with patch.dict(os.environ, kwargs['env']):
                self.assertTrue(c.guard(SimpleNamespace(kind='app', artifact=lease['artifact']), self.state)['authorized'])
        with patch.object(c.subprocess, 'run', side_effect=apply):
            c.deploy(args, self.state)
        self.assertEqual([item['revision'] for item in c.read(self.state / 'queue.json')], [base])
        self.assertEqual(c.read(self.state / 'deployed.json')['revision'], batch['revision'])
        self.assertFalse((self.state / 'active.json').exists())

    def test_direct_role_invocation_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'shared QA coordinator'):
            c.guard(SimpleNamespace(kind='app', artifact='/missing'), self.state)

    def test_collector_validation_preserves_real_status_and_exact_revision(self):
        revision='a'*40
        report=self.root/'collector-validation.json'
        args=SimpleNamespace(validation=str(report),owner_no_validation_reason=None)
        for status,source,valid in [('pass',revision,True),('not-run',revision,False),('pass','b'*40,False)]:
            c.write(report,dict(status=status,source_revision=source))
            if valid:self.assertEqual(c.collector_validation(args,revision)['status'],'pass')
            else:
                with self.assertRaisesRegex(ValueError,'exact consolidated revision'):c.collector_validation(args,revision)
        args.validation=None
        with self.assertRaisesRegex(ValueError,'requires completed validation'):c.collector_validation(args,revision)
        args.owner_no_validation_reason='Explicit owner instruction'
        self.assertEqual(c.collector_validation(args,revision)['status'],'not-run')

    def test_dirty_or_older_source_cannot_deploy(self):
        batch = self.batch()
        args = self.deployment(batch)
        self.commit('later', 'new source')
        c.git(self.repo, 'push', 'origin', 'HEAD:main')
        c.git(self.repo, 'checkout', batch['revision'])
        with self.assertRaisesRegex(ValueError, 'does not contain required revision'):
            c.deploy(args, self.state)
        (self.repo / 'base').write_text('dirty')
        with self.assertRaisesRegex(ValueError, 'tracked changes'):
            c.deploy(args, self.state)

    def test_validation_must_bind_exact_artifact_and_revision(self):
        batch = self.batch()
        args = self.deployment(batch)
        (self.root / 'proof.tar.gz').write_bytes(b'replaced archive')
        with self.assertRaisesRegex(ValueError, 'exact artifact checksum'):
            c.deploy(args, self.state)
        self.assertFalse((self.state / 'active.json').exists())

    def test_failed_rollout_retains_queue_and_removes_lease(self):
        revision = self.commit('fix', 'fix')
        self.submission(revision)
        batch = self.batch()
        args = self.deployment(batch)
        real_run = subprocess.run
        def fail(*call, **kwargs):
            if call[0][0] == 'ansible-playbook':
                raise subprocess.CalledProcessError(1, 'ansible')
            return real_run(*call, **kwargs)
        with patch.object(c.subprocess, 'run', side_effect=fail):
            with self.assertRaises(subprocess.CalledProcessError):
                c.deploy(args, self.state)
        self.assertEqual(c.read(c.candidate_path(self.state, batch['batch']))['status'], 'failed')
        self.assertEqual(c.read(self.state / 'queue.json')[0]['revision'], revision)
        self.assertFalse((self.state / 'active.json').exists())

    def test_conflict_retains_requests_and_never_deploys(self):
        base = c.git(self.repo, 'rev-parse', 'HEAD')
        first = self.commit('base', 'first edit')
        self.submission(first)
        c.git(self.repo, 'switch', '-c', 'codex/other', base)
        second = self.commit('base', 'other edit')
        self.submission(second)
        c.git(self.repo, 'switch', 'codex/integration')
        with self.assertRaisesRegex(ValueError, 'Integration conflict'):
            self.batch()
        self.assertEqual(len(c.read(self.state / 'queue.json')), 2)
        self.assertFalse((self.state / 'active.json').exists())

    def test_lease_rejects_artifact_mutation_and_overlapping_batches(self):
        self.state.mkdir()
        artifact = self.root / 'artifact'
        artifact.write_bytes(b'one')
        lease = {'batch': 'batch', 'kind': 'app', 'artifact': str(artifact), 'sha256': c.digest(artifact), 'pid': os.getpid(), 'token': 'test-lease'}
        c.write(self.state / 'active.json', lease)
        with patch.dict(os.environ, PHAROS_QA_COORDINATOR_LEASE='test-lease'):
            artifact.write_bytes(b'two')
            with self.assertRaisesRegex(ValueError, 'differs from the validated'):
                c.guard(SimpleNamespace(kind='app', artifact=str(artifact)), self.state)
        with c.locked(self.state):
            with self.assertRaisesRegex(ValueError, 'busy'):
                self.batch()

    def test_validation_reserves_integration_lane_and_abandon_retains_queue(self):
        revision = self.commit('queued', 'fix')
        self.submission(revision)
        batch = self.batch()
        with self.assertRaisesRegex(ValueError, 'owns the integration lane'):
            self.batch()
        c.abandon(SimpleNamespace(batch=batch['batch'], reason='validation requires a source correction'), self.state)
        replacement = self.batch()
        self.assertNotEqual(replacement['batch'], batch['batch'])
        self.assertEqual(len(c.read(self.state / 'queue.json')), 1)

    def test_assessment_hold_blocks_promotion_but_preserves_submission_and_integration(self):
        held = c.hold(SimpleNamespace(reason='Owner is running QA tests'), self.state)
        self.assertTrue(held['active'])
        revision = self.commit('queued-during-assessment', 'fix')
        self.submission(revision)
        batch = self.batch()
        with self.assertRaisesRegex(ValueError, 'deployments are held'):
            c.deploy(self.deployment(batch), self.state)
        with self.assertRaisesRegex(ValueError, 'deployments are held'):
            c.guard(SimpleNamespace(kind='app', artifact='unused'), self.state)
        self.assertEqual(len(c.read(self.state / 'queue.json')), 1)
        self.assertIsNone(c.read(self.state / 'active.json'))
        c.release_hold(SimpleNamespace(reason='Protected assessment observed complete'), self.state)
        c.require_unheld(self.state)
        self.assertFalse(c.read(self.state / 'hold.json')['active'])

    def test_hold_does_not_interrupt_an_existing_rollout(self):
        self.state.mkdir()
        c.write(self.state / 'active.json', {'batch': 'existing'})
        with self.assertRaisesRegex(ValueError, 'already active'):
            c.hold(SimpleNamespace(reason='Protect the assessment'), self.state)
        self.assertEqual(c.read(self.state / 'active.json')['batch'], 'existing')
        self.assertIsNone(c.read(self.state / 'hold.json'))

    def test_role_guards_precede_remote_changes(self):
        import yaml
        for kind, role in [('app', 'pharos_app_deploy'), ('runtime', 'pharos_deploy')]:
            tasks = yaml.safe_load((ROOT / 'roles' / role / 'tasks/main.yml').read_text())
            gate = next(i for i, task in enumerate(tasks) if task['name'] == f'Require the shared QA deployment coordinator for {kind} promotion')
            self.assertLessEqual(gate, 1)
            self.assertEqual(tasks[gate]['delegate_to'], 'localhost')
            self.assertIn('PHAROS_QA_COORDINATOR_LEASE', tasks[gate]['environment'])


if __name__ == '__main__':
    unittest.main()
