"""Exercise cross-chat consolidation, stale rejection and exact-artifact leases."""
import importlib.util
import base64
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
spec = importlib.util.spec_from_file_location(
    'migration_gate', ROOT / 'roles/pharos_deploy/files/verify_runtime_migrations.py')
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


class CoordinatorTests(unittest.TestCase):
    def test_failed_issuer_policy_does_not_select_audit_provider_or_another_scope(self):
        revision='a'*40
        self.state.mkdir(exist_ok=True)
        c.write(self.state/'deployed-keycloak.json',dict(status='verified',provider_sha256='b'*64))
        args=SimpleNamespace(apply=None,provider=None,validation=None,issuer_policy='V10.4.8')
        with patch.object(c,'clean'),patch.object(c,'current',return_value=revision),\
             patch.object(c,'git',side_effect=lambda root,*args: 'main' if args==('branch','--show-current') else revision),\
             patch.object(c.subprocess,'run') as execute:
            for control in ('V10.4.8','V10.6.1','V10.7.1'):
                args.issuer_policy=control
                c.deploy_keycloak(args,self.state)
                variables=json.loads(execute.call_args.args[0][-1])
                self.assertEqual(variables['keycloak_qa_failed_policy_control'],control)
                self.assertTrue(variables['keycloak_qa_failed_policy_only'])
                self.assertEqual(variables['keycloak_qa_failed_policy_provider'],'b'*64)
                self.assertFalse(variables['keycloak_qa_audit_only'])
                self.assertFalse(variables['keycloak_qa_signing_only'])
                self.assertFalse(variables['keycloak_qa_service_clients_only'])
            execute.reset_mock();args.rsa4096_signing=True
            with self.assertRaises(ValueError):c.deploy_keycloak(args,self.state)
            execute.assert_not_called()
            args.rsa4096_signing=False;args.issuer_policy='V10.4.2'
            with self.assertRaises(ValueError):c.deploy_keycloak(args,self.state)
            execute.assert_not_called()

    def test_observe_promotion_cannot_establish_proof_app_source_custody(self):
        for index,(app,revision) in enumerate((('proof_spa','a'*40),('pharos_observe','b'*40)),1):
            batch=str(index)*24;folder=self.state/batch;folder.mkdir(parents=True)
            artifact=folder/'app.tar.gz';artifact.write_bytes(app.encode())
            c.write(folder/'vars.json',dict(app_id=app,pharos_app_deploy_archive_path=str(artifact)))
            record=c.candidate_path(self.state,batch)
            c.write(record,dict(status='deployed',revision=revision,sha256=c.digest(artifact)))
            os.utime(record,ns=(index*1000000000,index*1000000000))
        self.assertEqual(c.deployed_kind(self.state,'app')['revision'],'b'*40)
        self.assertEqual(c.deployed_kind(self.state,'app','proof_spa')['revision'],'a'*40)
        self.assertEqual(c.deployed_kind(self.state,'app','architect'),{})

    def test_prior_hostname_gate_without_actual_issuer_evidence_cannot_reach_dns_or_installation(self):
        frozen=self.root/'frozen';frozen.mkdir()
        previous_gate=dict(status='pass',source_revision='a'*40,package_sha256='b'*64)
        with patch.object(c.subprocess,'run') as execute:
            with self.assertRaisesRegex(ValueError,'actual RSA 4096 QA issuer'):
                c.hostname_plan(ROOT,dict(pharos_qa_configure_application_hosts=True),previous_gate,frozen,self.repo)
            execute.assert_not_called()
        self.assertEqual(list(frozen.iterdir()),[])

    def test_signing_key_plan_cannot_select_audit_or_provider_replacement(self):
        revision='a'*40
        args=SimpleNamespace(apply=None,provider=None,validation=None,rsa4096_signing=True)
        with patch.object(c,'clean'),patch.object(c,'current',return_value=revision),\
             patch.object(c,'git',side_effect=lambda root,*args: 'main' if args==('branch','--show-current') else revision),\
             patch.object(c.subprocess,'run') as execute:
            c.deploy_keycloak(args,self.state)
            variables=json.loads(execute.call_args.args[0][-1])
            self.assertTrue(variables['keycloak_qa_signing_only'])
            self.assertFalse(variables['keycloak_qa_audit_only'])
            execute.reset_mock();args.provider=self.root/'unselected.jar'
            with self.assertRaises(ValueError):c.deploy_keycloak(args,self.state)
            execute.assert_not_called()

    def test_management_provider_can_change_only_its_health_entry(self):
        from zipfile import ZipFile
        baseline=self.root/'old.jar';candidate=self.root/'new.jar'
        retained={'META-INF/services/org.keycloak.events.EventListenerProviderFactory':b'audit',
                  'io/llight/keycloak/qa/ExistingAudit.class':b'retained bytecode'}
        def archive(path,rows):
            with ZipFile(path,'w') as stream:
                for name,raw in rows.items():stream.writestr(name,raw)
        archive(baseline,retained)
        current=dict(retained,**{'io/llight/keycloak/qa/QaManagementHealth.class':b'health bytecode'})
        archive(candidate,current)
        c.management_provider_delta(baseline,candidate,c.digest(baseline),c.digest(candidate))
        current['io/llight/keycloak/qa/ExistingAudit.class']=b'changed'
        archive(candidate,current)
        with self.assertRaises(ValueError):
            c.management_provider_delta(baseline,candidate,c.digest(baseline),c.digest(candidate))

    def test_access_tls_cutover_requires_its_refusal_phases_and_prevents_downgrade(self):
        binary=self.root/'access';binary.write_bytes(b'validated Linux access service')
        frozen=self.root/'frozen';frozen.mkdir()
        self.state.mkdir(exist_ok=True)
        c.write(self.state/'deployed-keycloak-service-clients.json',dict(introspection_verified=True))
        receipt=dict(status='pass',source_revision='a'*40,target='linux-x86_64-gnu',
            binary_sha256=c.digest(binary),baseline_sha256='b'*64,proof_callback_status=303,
            authenticated_read=True)
        variables=dict(pharos_qa_access_binary=str(binary),pharos_qa_access_tls13=True)
        with self.assertRaises(ValueError):
            c.freeze_access_prerequisite(variables,dict(access_prerequisite=receipt),dict(revision='a'*40),frozen,self.state)
        receipt['tls13_transport']=dict(tls13_authenticated_ready=True,tls12_protocol_refused=True,plaintext_refused=True)
        self.assertTrue(c.freeze_access_prerequisite(variables,dict(access_prerequisite=receipt),dict(revision='a'*40),frozen,self.state)['tls13'])
        c.write(self.state/'deployed-access.json',dict(tls13=True));variables['pharos_qa_access_tls13']=False
        with self.assertRaises(ValueError):
            c.freeze_access_prerequisite(variables,dict(access_prerequisite=receipt),dict(revision='a'*40),frozen,self.state)

    def test_access_prerequisite_requires_callback_custody_and_exact_binary(self):
        binary=self.root/'access';binary.write_bytes(b'validated Linux access service')
        frozen=self.root/'frozen';frozen.mkdir()
        candidate=dict(revision='a'*40)
        receipt=dict(status='pass',source_revision='a'*40,target='linux-x86_64-gnu',
            binary_sha256=c.digest(binary),baseline_sha256='b'*64,
            proof_callback_status=303,authenticated_read=True)
        variables=dict(pharos_qa_access_binary=str(binary))
        with self.assertRaises(ValueError):
            c.freeze_access_prerequisite(variables,dict(access_prerequisite=receipt),candidate,frozen,self.state)
        self.state.mkdir(exist_ok=True)
        c.write(self.state/'deployed-keycloak-service-clients.json',dict(status='verified',introspection_verified=True))
        invalid=dict(receipt,proof_callback_status=400)
        with self.assertRaises(ValueError):
            c.freeze_access_prerequisite(variables,dict(access_prerequisite=invalid),candidate,frozen,self.state)
        result=c.freeze_access_prerequisite(variables,dict(access_prerequisite=receipt),candidate,frozen,self.state)
        self.assertEqual(c.digest(result['binary']),receipt['binary_sha256'])
        binary.write_bytes(b'changed binary');variables['pharos_qa_access_binary']=str(binary)
        with self.assertRaises(ValueError):
            c.freeze_access_prerequisite(variables,dict(access_prerequisite=receipt),candidate,frozen,self.state)

    def test_access_runner_binding_preserves_project_and_restores_the_prior_artifact(self):
        runner=(self.root/'runner').resolve();runner.mkdir(mode=0o700)
        native=runner/'asvs-qa-runtime-inputs.json';c.write(native,{})
        old=self.repo/'prior-access';old.write_bytes(b'old validated ELF')
        binary=self.root/'access';binary.write_bytes(b'new validated ELF')
        frozen=self.root/'frozen';frozen.mkdir()
        prior=dict(schema='pharos.asvs.qa-access-test-inputs.v1',project_id='a'*64,
            target='https://pharos.llight.io',binary=str(old.resolve()),source_revision='b'*40,
            linux_image='sha256:'+'c'*64)
        selected=runner/'asvs-qa-access-test-inputs.json';c.write(selected,prior)
        receipt=dict(status='pass',source_revision='d'*40,target='linux-x86_64-gnu',
            binary_sha256=c.digest(binary),baseline_sha256=c.digest(old))
        c.write(frozen/'validation.json',dict(access_prerequisite=receipt))
        candidate=dict(repo=str(self.repo.resolve()),revision='d'*40)
        variables=dict(pharos_qa_access_binary=str(binary))
        bindings=c.prepare_access_runner_inputs(candidate,variables,frozen,[native])
        self.assertEqual(len(bindings),1)
        path,current=bindings[0]
        self.assertEqual(current['project_id'],prior['project_id'])
        self.assertEqual(current['linux_image'],prior['linux_image'])
        self.assertEqual(c.digest(current['binary']),c.digest(binary))
        c.write(path,current);c.restore_access_runner_inputs(frozen)
        self.assertEqual(c.read(path),prior)
        binary.write_bytes(b'changed bytes')
        with self.assertRaises(ValueError):
            c.prepare_access_runner_inputs(candidate,variables,frozen,[native])

    def test_retained_collector_inputs_require_exact_deployed_source_bytes(self):
        name='containers/keycloak/access-service-clients.json'
        path=self.repo/name;path.parent.mkdir(parents=True);path.write_text('{"clients": []}')
        c.git(self.repo,'add',name);c.git(self.repo,'commit','-m','owned protocol input')
        revision=c.git(self.repo,'rev-parse','HEAD')
        self.assertTrue(c.retained_runtime_input(self.repo,revision,revision,name))
        self.assertFalse(c.collector_input('tests/encrypted_recovery_integrity.rs'))
        self.assertFalse(c.retained_runtime_input(self.repo,revision,revision,name+'.backup'))
        path.write_text('{"clients": ["changed"]}')
        c.git(self.repo,'add',name);c.git(self.repo,'commit','-m','changed protocol input')
        changed=c.git(self.repo,'rev-parse','HEAD')
        self.assertFalse(c.retained_runtime_input(self.repo,revision,changed,name))
        manifest='src/crates/pharos_runtime_access/Cargo.toml'
        path=self.repo/manifest;path.parent.mkdir(parents=True);path.write_text('[package]\nname="access"\n')
        c.git(self.repo,'add',manifest);c.git(self.repo,'commit','-m','native crate manifest')
        revision=c.git(self.repo,'rev-parse','HEAD')
        self.assertTrue(c.retained_runtime_input(self.repo,revision,revision,manifest))
        self.assertFalse(c.retained_runtime_input(self.repo,revision,revision,manifest+'.backup'))
        path.write_text('[package]\nname="changed"\n')
        c.git(self.repo,'add',manifest);c.git(self.repo,'commit','-m','changed native manifest')
        changed=c.git(self.repo,'rev-parse','HEAD')
        self.assertFalse(c.retained_runtime_input(self.repo,revision,changed,manifest))

    def test_runtime_recovery_preserves_current_tls_and_hostname_configuration(self):
        self.state.mkdir(exist_ok=True)
        (self.state/'prior').mkdir()
        package=self.root/'prior.deb';package.write_bytes(b'prior validated runtime')
        candidate=dict(revision='a'*40,repo=str(self.repo),sha256=c.digest(package))
        variables=dict(pharos_deploy_package_src=str(package),pharos_native_upstream_scheme='https',
            pharos_application_hosts={'proof_spa':{'name':'proof.llight.io'}})
        c.write(self.state/'prior/validation.json',dict(binary_sha256='b'*64))
        manifest=self.root/'recovery.json';c.write(manifest,dict(preserve_configuration=True,configurations=[]))
        args=SimpleNamespace(batch='prior',vars=manifest,resume=False,ansible='ansible-playbook')
        with patch.object(c,'clean'),patch.object(c,'current',return_value='a'*40), \
             patch.object(c,'git',side_effect=lambda root,*args: 'main' if args==('branch','--show-current') else 'a'*40), \
             patch.object(c,'retained_recovery',return_value=(candidate,variables)), \
             patch.object(c,'freeze_runtime_inputs',return_value={}), \
             patch.object(c,'freeze_migration_sources',return_value=[]), \
             patch.object(c.subprocess,'run') as execute:
            c.recover_runtime(args,self.state)
            rendered=c.read(Path(execute.call_args.args[0][-1][1:]))
            self.assertTrue(rendered['pharos_recovery_preserve_configuration'])
            self.assertEqual(rendered['pharos_recovery_configs'],[])
            self.assertEqual(rendered['pharos_native_upstream_scheme'],'https')
            self.assertEqual(rendered['pharos_application_hosts'],variables['pharos_application_hosts'])
            execute.reset_mock();c.write(manifest,dict(preserve_configuration=True,configurations=[{}]))
            with self.assertRaises(ValueError):c.recover_runtime(args,self.state)
            execute.assert_not_called()

    def test_retained_recovery_requires_matching_success_and_exact_package_bytes(self):
        batch='a'*24;folder=self.state/batch;folder.mkdir(parents=True)
        artifact=folder/'retained.deb';artifact.write_bytes(b'previously validated package')
        sha=c.digest(artifact);revision='b'*40
        c.write(c.candidate_path(self.state,batch),dict(status='deployed',revision=revision,sha256=sha))
        c.write(folder/'vars.json',dict(pharos_deploy_package_src=str(artifact)))
        report=dict(status='pass',source_revision=revision,package_sha256=sha)
        c.write(folder/'validation.json',report)
        self.assertEqual(c.retained_recovery(self.state,batch)[0]['revision'],revision)
        c.write(folder/'validation.json',dict(report,status='not-run'))
        with self.assertRaises(ValueError):c.retained_recovery(self.state,batch)
        c.write(folder/'validation.json',report);artifact.write_bytes(b'changed package')
        with self.assertRaises(ValueError):c.retained_recovery(self.state,batch)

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

    def test_observe_prerequisite_requires_the_installed_runtime_and_one_additive_field(self):
        import io,tarfile
        artifact = self.root / 'observe.tar.gz'
        variables = dict(pharos_app_deploy_preserve_operator_config=True, pharos_app_deploy_bundle_models=False)
        report = dict(status='pass', app_id='pharos_observe', runtime_revision='installed',
                      migration='observe_log_correlation', migration_checksum='a'*64)
        field = dict(name='correlation_id',kind='text',nullable=True,max_length=64)
        def archive(value):
            database = dict(schema=dict(app_id='pharos_observe'),migrations=[dict(
                id='observe_log_correlation',checksum='a'*64,
                changes=[dict(add_field=dict(entity='observe_log',field=value))])])
            with tarfile.open(artifact,'w:gz') as bundle:
                for name, document in [('pharos.app.json',dict(app_id='pharos_observe',database=dict(migration_contract='data/contracts/database.json'))),
                                       ('data/contracts/database.json',database)]:
                    raw=json.dumps(document).encode();item=tarfile.TarInfo(name);item.size=len(raw)
                    bundle.addfile(item,io.BytesIO(raw))
        with patch.object(c,'deployed_kind',return_value=dict(revision='installed')):
            archive(field)
            c.verify_observe_archive(artifact,report,self.state,variables)
            with self.assertRaises(ValueError):
                c.verify_observe_archive(artifact,dict(report,runtime_revision='stale'),self.state,variables)
            archive(dict(field,nullable=False))
            with self.assertRaises(ValueError):
                c.verify_observe_archive(artifact,report,self.state,variables)

    def test_hostname_cutover_binds_the_saved_plan_and_ops_revision(self):
        stage = self.root / 'hostnames'
        stage.mkdir()
        plan = stage / 'saved.tfplan'
        plan.write_bytes(b'local saved plan')
        revision = 'a' * 40
        variables = dict(pharos_qa_configure_application_hosts=True, pharos_qa_application_dns_plan=str(plan))
        report = dict(status='pass', ops_revision=revision, dns_plan_sha256=c.digest(plan),
                      issuer_compatibility=dict(status='pass', local_login_status=303, rsa_bits=4096))
        helper=stage/'source/scripts/security_assurance/qa_application_hosts.py'
        helper.parent.mkdir(parents=True)
        helper.write_text('def public_signing_profile(): return {"rsa_bits":4096}\n')
        old = [dict(type='A', name='pharos', address='192.0.2.4', ttl=3600)]
        new = old + [dict(type='A', name=name, address='192.0.2.4', ttl=3600)
                     for name in ('proof', 'architect', 'ucal', 'beacon-beats')]
        document = dict(resource_changes=[dict(mode='managed', address='spaceship_dns_records.root',
            change=dict(actions=['update'], before=dict(domain='llight.io', records=old),
                        after=dict(domain='llight.io', records=new)))])
        with patch.object(c, 'clean'), patch.object(c, 'current', return_value=revision), \
             patch.object(c, 'git', side_effect=lambda repo, *args: 'main' if args[0]=='branch' else revision), \
             patch.object(c.shutil, 'which', return_value='/local/terraform'), \
             patch.object(c.subprocess, 'run', return_value=SimpleNamespace(stdout=json.dumps(document))):
            accepted = c.hostname_plan(ROOT, variables, report, stage, stage/'source')
            self.assertEqual(accepted['preserved_records'], 1)
            self.assertEqual(Path(accepted['plan']).read_bytes(), plan.read_bytes())
            for field in ('ops_revision', 'dns_plan_sha256'):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    c.hostname_plan(ROOT, variables, dict(report, **{field: 'b'*len(report[field])}), stage, stage/'source')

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

    def test_keycloak_plan_and_apply_keep_pharos_state_and_bind_the_lease(self):
        revision = c.git(self.repo, 'rev-parse', 'HEAD')
        c.git(self.repo, 'switch', 'main')
        self.state.mkdir()
        c.write(self.state / 'deployed.json', {'revision': revision})
        plan = 'a' * 64
        real_run = subprocess.run
        with patch.object(c, '__file__', str(self.repo / 'bin/pharos_qa_coordinator.py')):
            with patch.object(c.subprocess, 'run') as run:
                def play(command, **kwargs):
                    if command[0] != 'ansible-playbook':
                        return real_run(command, **kwargs)
                    self.assertEqual(command[1:6], ['keycloak.yml', '-l', 'web0', '-t', 'keycloak'])
                    if not command[-1].startswith('@'):
                        self.assertEqual(json.loads(command[-1]), {'keycloak_qa_audit_only': True, 'keycloak_qa_signing_only': False, 'keycloak_qa_service_clients_only': False})
                        self.assertFalse((self.state / 'active.json').exists())
                        return
                    args = SimpleNamespace(kind='keycloak', artifact=command[-1][1:])
                    with patch.dict(os.environ, kwargs['env']):
                        self.assertEqual(c.guard(args, self.state)['plan_sha256'], plan)
                        Path(args.artifact).write_text('{}')
                        with self.assertRaisesRegex(ValueError, 'differs'):
                            c.guard(args, self.state)
                run.side_effect = play
                c.deploy_keycloak(SimpleNamespace(apply=None), self.state)
                c.deploy_keycloak(SimpleNamespace(apply=plan), self.state)
        self.assertFalse((self.state / 'active.json').exists())
        self.assertEqual(c.read(self.state / 'deployed.json'), {'revision': revision})
        self.assertEqual(c.read(self.state / 'deployed-keycloak.json')['plan_sha256'], plan)

    def test_keycloak_rejects_held_or_busy_qa(self):
        args = SimpleNamespace(apply='a' * 64)
        with c.locked(self.state):
            with self.assertRaisesRegex(ValueError, 'busy'):
                c.deploy_keycloak(args, self.state)
        c.write(self.state / 'hold.json', {'active': True, 'reason': 'assessment'})
        with self.assertRaisesRegex(ValueError, 'held'):
            c.deploy_keycloak(args, self.state)

    def test_collector_source_review_scope_does_not_admit_runtime_or_other_helpers(self):
        for path in ('scripts/setup_observe.py', 'scripts/security_assurance/review_source_facts.py',
                     'tests/check/test_setup_observe.py', 'tests/check/proof_project_retention.mjs'):
            self.assertTrue(c.collector_input(path), path)
        for path in ('scripts/setup_other.py', 'scripts/setup_observe.py/extra',
                     'scripts/setup_observe.sh', 'src/runtime.rs',
                     'apps/proof_spa/static/project-workflow.js', 'apps/ucal/application.py'):
            self.assertFalse(c.collector_input(path), path)

    def test_frozen_collector_startup_fails_before_a_broken_engine_can_be_released(self):
        source=self.root/'scripts/security_assurance';source.mkdir(parents=True)
        engine=source/'review_worker.py';engine.write_text('import pathlib\n')
        c.collector_startup_check(self.root)
        engine.write_text('raise RuntimeError("required input missing")\n')
        with self.assertRaises(subprocess.CalledProcessError):c.collector_startup_check(self.root)

    def test_collector_recovery_uses_only_verified_retained_bytes(self):
        runner=self.root.resolve()/'runner/state';runner.mkdir(parents=True)
        root=runner/'collector-toolkits'/('a'*64);root.mkdir(parents=True)
        source=root/'tests/check/saved.py';source.parent.mkdir(parents=True);source.write_text('checked source')
        manifest=root/'COLLECTOR-INPUTS.json';c.write(manifest,dict(revision='a'*40,origin=str(self.repo)))
        previous=dict(status='deployed',validation_status='pass',revision='a'*40,batch='1'*24,
            runner_repo=str(self.repo),runner_state=str(runner),
            retained_collectors=dict(toolkit=str(root),manifest_sha256=c.digest(manifest)),
            inputs=[dict(path='tests/check/saved.py',sha256=c.digest(source))])
        self.state.mkdir(exist_ok=True)
        c.write(self.state/'deployed-collectors.json',previous)
        args=SimpleNamespace(runner_state=str(runner),reason='recover failed collector startup')
        with patch.object(c,'runner_input_path',return_value=runner/'asvs-qa-runtime-inputs.json'), \
             patch.object(c,'collector_startup_check'):
            self.assertEqual(c.recover_collectors(args,self.state)['revision'],'a'*40)
            self.assertEqual(c.read(runner/'collector-release.json'),previous)
            source.write_text('changed source')
            with self.assertRaisesRegex(ValueError,'changed'):c.recover_collectors(args,self.state)

    def test_archived_asvs_python_inputs_require_frozen_absence(self):
        name='tests/check/ASVSL2/test_asvs_11_1_1_to_11_3_1.py'
        c.verify_retired_supplied_input(self.root,name,frozen=True)
        with self.assertRaises(ValueError):c.verify_retired_supplied_input(self.root,name,frozen=False)
        with self.assertRaises(ValueError):
            c.verify_retired_supplied_input(self.root,'scripts/security_assurance/runner.py',frozen=True)
        path=self.root/name;path.parent.mkdir(parents=True);path.write_text('archived source')
        with self.assertRaisesRegex(ValueError,'remains'):c.verify_retired_supplied_input(self.root,name,frozen=True)
        path.unlink();path.symlink_to(self.root/'missing-input')
        with self.assertRaisesRegex(ValueError,'remains'):c.verify_retired_supplied_input(self.root,name,frozen=True)

    def test_runtime_handoff_requires_exact_deployed_regular_files(self):
        paths = ('data/framework/auth/idle-session.js', 'scripts/build_native.sh',
                 'scripts/check.sh', 'vendor/oxiwhisper/src/attention.rs',
                 'vendor/oxiwhisper/src/decoder/sdpa.rs','scripts/ops/retain_proof_history.py')
        for name in (*paths, 'scripts/other.sh'):
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('deployed')
        c.git(self.repo, 'add', '.')
        c.git(self.repo, 'commit', '-m', 'deployed inputs')
        deployed = c.git(self.repo, 'rev-parse', 'HEAD')
        changed = self.commit(paths[0], 'new')
        for name in paths:
            self.assertFalse(c.collector_input(name))
            self.assertTrue(c.retained_runtime_input(self.repo, deployed, deployed, name))
        self.assertFalse(c.retained_runtime_input(self.repo, deployed, changed, paths[0]))
        self.assertFalse(c.retained_runtime_input(self.repo, deployed, deployed, 'scripts/other.sh'))
        self.assertFalse(c.retained_runtime_input(self.repo, 'HEAD~2', deployed, paths[1]))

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
        frozen = c.read(self.state / batch['batch'] / 'vars.json')
        self.assertEqual(frozen['pharos_app_deploy_archive_stamp'], batch['batch'])
        self.assertEqual(frozen['pharos_app_deploy_archive_revision'], batch['revision'])
        self.assertEqual(frozen['pharos_app_deploy_archive_basename'], Path(frozen['pharos_app_deploy_archive_path']).name)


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

    def test_migration_sources_use_declared_app_identity_and_reject_duplicates(self):
        (self.repo / 'apps/observe/data/contracts').mkdir(parents=True)
        (self.repo / 'apps/duplicate').mkdir(parents=True)
        self.commit('apps/observe/pharos.app.yml', 'app_id: pharos_observe\n')
        self.commit('apps/observe/data/contracts/database.yml', 'schema: {}\n')
        frozen = self.root / 'frozen'
        frozen.mkdir()
        batch = self.batch()
        result = c.freeze_migration_sources(batch, frozen)
        sources = json.loads(base64.b64decode(Path(result['path']).read_bytes()))
        self.assertEqual(set(sources), {'pharos_observe'})
        self.assertEqual(sources['pharos_observe']['pharos.app.yml'], 'app_id: pharos_observe\n')
        self.commit('apps/duplicate/pharos.app.yml', 'app_id: pharos_observe\n')
        with self.assertRaisesRegex(ValueError, 'unique declared app identities'):
            c.freeze_migration_sources(dict(batch, revision=c.git(self.repo, 'rev-parse', 'HEAD')), frozen)

    def test_runtime_lease_binds_committed_migration_inputs_even_with_waiver(self):
        path = self.repo / 'apps/ucal'
        path.mkdir(parents=True)
        self.commit('apps/ucal/pharos.app.yml', 'app_id: ucal\n')
        (path / 'app.conf').write_text('local configuration only')
        batch = self.batch()
        args = self.deployment(batch)
        args.kind = 'runtime'
        args.owner_no_validation_reason = 'owner waived local tests'
        package = self.root / 'runtime.deb'
        package.write_bytes(b'package')
        c.write(Path(args.vars), {'pharos_deploy_package_src': str(package)})
        c.write(Path(args.validation), {'status': 'not-run', 'authority': 'explicit-owner-request',
                                        'source_revision': batch['revision'], 'package_sha256': c.digest(package)})
        original = subprocess.run

        def deploy(*command, **kwargs):
            if command[0][0] != 'ansible-playbook':
                return original(*command, **kwargs)
            lease = c.read(self.state / 'active.json')
            request = SimpleNamespace(kind='runtime', artifact=lease['artifact'])
            with patch.dict(os.environ, kwargs['env']):
                result = c.guard(request, self.state)
                sources = Path(result['migration_sources']['path'])
                self.assertEqual(json.loads(base64.b64decode(sources.read_bytes())),
                                 {'ucal': {'pharos.app.yml': 'app_id: ucal\n'}})
                sources.write_bytes(b'changed')
                with self.assertRaisesRegex(ValueError, 'intact migration sources'):
                    c.guard(request, self.state)
            raise subprocess.CalledProcessError(1, 'ansible')

        with patch.object(subprocess, 'run', side_effect=deploy):
            with self.assertRaises(subprocess.CalledProcessError):
                c.deploy(args, self.state)


class RuntimeMigrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.apps = self.root / 'installed'
        self.config = self.root / 'pharos.conf'
        self.config.write_text(f'apps_dir={self.apps}\n')
        self.inputs = {}
        self.required = {}
        for app in ('architect', 'ucal'):
            root = self.apps / app
            (root / 'data/contracts').mkdir(parents=True)
            c.write(root / 'pharos.app.json', {'app_id': app, 'database': {'migration_contract': gate.CONTRACT}})
            (root / 'app.conf').write_text('db_backend=postgresql\n')
            self.inputs[app] = {'pharos.app.yml': f'app_id: {app}', gate.SOURCE: 'source'}
            self.required[app] = {'v1': 'one', 'pharos_session_deadline_v2': 'two'}
            self.contract(root, app, self.required[app])
        (self.apps / 'static').mkdir()
        c.write(self.apps / 'static/pharos.app.json', {'app_id': 'static'})
        self.calls = []
        self.unavailable = None
        self.pending = None

    def contract(self, root, app, rows):
        path = root / gate.CONTRACT
        path.parent.mkdir(parents=True, exist_ok=True)
        c.write(path, {'schema': {'app_id': app}, 'migrations': [
            {'id': key, 'checksum': value} for key, value in rows.items()]})

    def run_command(self, command, **kwargs):
        self.assertIn('verify', command)
        self.assertNotIn('apply', command)
        app = command[command.index('app') + 1]
        root = Path(command[command.index('--app-dir') + 1])
        self.assertFalse((root / 'app.conf').is_symlink())
        self.assertEqual((root / 'app.conf').read_bytes(), (self.apps / app / 'app.conf').read_bytes())
        if root != self.apps / app:
            self.assertEqual((root / 'app.conf').stat().st_mode & 0o777, 0o600)
        self.calls.append(app)
        if root != self.apps / app:
            target = Path(command[command.index('--build-dir') + 1]) / 'apps' / app
            self.contract(target, app, self.required[app])
        backend = gate.setting(root / 'app.conf', 'db_backend')
        self.assertEqual(command[command.index('--backend') + 1], backend)
        credential_file = '--property=EnvironmentFile=/etc/pharos/db-qa-postgresql.env'
        self.assertEqual(credential_file in command, backend == 'postgresql')
        if backend == 'sqlite':
            database = Path(gate.setting(root / 'app.conf', 'db_path'))
            writable = [part for part in command if part.startswith('--property=ReadWritePaths=')]
            self.assertEqual(writable, [f'--property=ReadWritePaths={command[command.index("--build-dir") + 1]}', f'--property=ReadWritePaths={database.parent}'])
            self.assertIn('--property=ProtectSystem=strict', command)
        report = {'status': 'verified', 'app_id': app, 'backend': backend}
        failed = app == self.unavailable or (app == self.pending and root != self.apps / app)
        return subprocess.CompletedProcess(command, int(failed), json.dumps(report).encode())

    def check(self):
        with patch.object(gate, 'CONFIG', self.config), patch.object(gate.os, 'chown'), \
                patch.object(gate, 'service_ids', return_value=(1, 1)), \
                patch.object(subprocess, 'run', side_effect=self.run_command):
            return gate.check_apps(self.root / 'binary', self.inputs, self.root / 'work', 'pharos', 'pharos')

    def test_checks_both_contracts_for_each_database_and_skips_static_app(self):
        self.contract(self.apps / 'architect', 'architect', {**self.required['architect'], 'extra': 'three'})
        self.assertEqual(self.check(), ['architect', 'ucal'])
        self.assertEqual(self.calls, ['architect', 'architect', 'ucal', 'ucal'])

    def test_sqlite_contract_uses_its_own_backend_without_postgresql_credentials(self):
        database = self.root / 'sqlite-state/observe.sqlite3'
        database.parent.mkdir()
        database.write_bytes(b'private synthetic database')
        (self.apps / 'architect/app.conf').write_text(f'db_backend=sqlite\ndb_path={database}\n')
        self.assertEqual(self.check(), ['architect', 'ucal'])
        self.assertEqual(self.calls, ['architect', 'architect', 'ucal', 'ucal'])

    def test_unknown_backend_blocks_promotion(self):
        (self.apps / 'architect/app.conf').write_text('db_backend=unknown\n')
        with self.assertRaisesRegex(ValueError, 'unsupported configured QA database backend'):
            self.check()

    def test_installed_v1_contract_cannot_hide_candidate_v2(self):
        self.contract(self.apps / 'ucal', 'ucal', {'v1': 'one'})
        with self.assertRaisesRegex(ValueError, 'ucal: .*pharos_session_deadline_v2'):
            self.check()

    def test_changed_migration_checksum_blocks_promotion(self):
        self.required['architect']['v1'] = 'different'
        with self.assertRaisesRegex(ValueError, 'architect: .*v1'):
            self.check()

    def test_unavailable_database_blocks_promotion(self):
        self.unavailable = 'ucal'
        with self.assertRaisesRegex(ValueError, 'ucal: installed database'):
            self.check()

    def test_missing_database_ledger_entry_blocks_matching_manifests(self):
        self.pending = 'ucal'
        with self.assertRaisesRegex(ValueError, 'ucal: database does not satisfy'):
            self.check()

    def test_missing_sources_block_promotion(self):
        self.inputs.pop('ucal')
        with self.assertRaisesRegex(ValueError, 'ucal: missing'):
            self.check()

    def test_preflight_precedes_service_mutations(self):
        import yaml
        tasks = yaml.safe_load((ROOT / 'roles/pharos_deploy/tasks/main.yml').read_text())
        names = [task['name'] for task in tasks]
        index = names.index('Verify existing QA databases against the staged runtime before changing services')
        self.assertGreater(index, names.index('Require every pinned runtime package to match its content identity'))
        self.assertLess(index, names.index('Ensure Pharos systemd override directory exists'))
        self.assertEqual(tasks[index]['when'], "inventory_hostname == 'web0'")
        self.assertNotIn('ignore_errors', tasks[index])


class ResponseProviderTests(unittest.TestCase):
    def test_response_provider_only_release_preserves_the_exact_archive_boundary(self):
        from zipfile import ZipFile
        import yaml
        prefix='io/llight/keycloak/qa/QaPasswordReauthenticationFactory'
        descriptor='META-INF/services/org.keycloak.services.clientpolicy.executor.ClientPolicyExecutorProviderFactory'
        registration=(ROOT/'roles/keycloak/provider/resources'/descriptor).read_bytes()
        registered_class=registration.decode().strip().replace('.','/')+'.class'
        parent=ROOT/'target/test-runs';parent.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='response-provider-',dir=parent) as temporary:
            stage=Path(temporary);baseline=stage/'baseline.jar';candidate=stage/'candidate.jar'
            def archive(path,rows):
                with ZipFile(path,'w') as output:
                    for name,body in rows.items():output.writestr(name,body)
            prior={prefix+'.class':b'prior protocol test input','io/llight/keycloak/qa/QaIssuerRejectionEventFactory.class':b'preserved listener test input'}
            desired=dict(prior,**{prefix+'.class':b'new protocol test input',descriptor:registration,
                                 registered_class:b'response factory test input'})
            discovery='META-INF/services/org.keycloak.wellknown.WellKnownProviderFactory'
            discovery_registration=(ROOT/'roles/keycloak/provider/resources'/discovery).read_bytes()
            desired[discovery]=discovery_registration
            desired[discovery_registration.decode().strip().replace('.','/')+'.class']=b'discovery factory test input'
            archive(baseline,prior);archive(candidate,desired)
            approved=stage/'roles/keycloak/provider/resources'/descriptor;approved.parent.mkdir(parents=True);approved.write_bytes(registration)
            (stage/'roles/keycloak/provider/resources'/discovery).write_bytes(discovery_registration)
            config=stage/'group_vars/qa_web/main.yml';config.parent.mkdir(parents=True)
            config.write_text(yaml.safe_dump({'keycloak_qa_provider_digest':c.digest(candidate)}))
            receipt=stage/'validation.json';c.write(receipt,dict(scope='issuer-response-policy',status='pass',
                source_revision='a'*40,baseline_provider=str(baseline),baseline_sha256=c.digest(baseline),provider_sha256=c.digest(candidate)))
            result=c.keycloak_release(stage,'a'*40,SimpleNamespace(provider=str(candidate),validation=str(receipt)))
            self.assertTrue(result['keycloak_qa_provider_only'])
            self.assertEqual(result['keycloak_qa_audit_baseline'],c.digest(baseline))
            invalid=[dict(desired,**{'io/llight/keycloak/qa/QaIssuerRejectionEventFactory.class':b'changed listener'}),
                     {name:body for name,body in desired.items() if name!=registered_class},
                     dict(desired,**{descriptor:b'other.Factory\n'})]
            for changed in invalid:
                archive(candidate,changed)
                with self.assertRaises(ValueError):c.response_provider_delta(stage,baseline,candidate,c.digest(baseline))
            tasks=(ROOT/'roles/keycloak/tasks/qa_provider.yml').read_text()
            self.assertNotIn('/events',tasks)
            self.assertNotIn('method: PUT',tasks)
            play=yaml.safe_load((ROOT/'keycloak.yml').read_text())[0]
            self.assertTrue(any(task.get('when')=='keycloak_qa_provider_only | bool' for task in play['tasks']))
            with self.assertRaisesRegex(ValueError,'baseline'):
                c.response_provider_delta(stage,baseline,candidate,'0'*64)


if __name__ == '__main__':
    unittest.main()
