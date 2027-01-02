"""Consolidate committed fixes and serialize validated web0 QA deployments."""
import argparse
import base64
from contextlib import contextmanager
import fcntl
import hashlib
from io import BytesIO
import json
import os
import re
from pathlib import Path
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import yaml
from zipfile import BadZipFile,ZipFile

LOGIN_APPS = frozenset({'architect', 'commerce_spa', 'dynamic_app', 'menu_spa', 'todo_list', 'ucal'})
LOGIN_MIGRATION = 'pharos_session_deadline_v2'


def run(*args, cwd=None):
    """Run a checked controller operation without a shell."""
    return subprocess.check_output(args, cwd=cwd, text=True).strip()


def git(repo, *args):
    """Resolve source identity from the selected checkout."""
    return run('git', '-C', str(repo), *args)


def digest(path):
    """Hash the exact frozen deployment input."""
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def read(path, default=None):
    """Load a coordinator record, preserving explicit missing-state handling."""
    return json.loads(path.read_text()) if path.exists() else default


def write(path, value):
    """Publish state atomically while the controller lock is held."""
    temporary = path.with_suffix('.new')
    temporary.write_text(json.dumps(value, indent=2) + '\n')
    temporary.chmod(0o600)
    temporary.replace(path)


@contextmanager
def locked(state, name='lock', wait=False):
    """Hold one nonblocking controller lock across consolidation or deployment."""
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (state / name).open('a') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError as error:
            raise ValueError('QA coordinator is busy; queued fixes remain pending. Retry after the active batch.') from error
        yield


def ancestor(repo, older, newer):
    """Require every accepted fix to remain in the candidate source history."""
    if subprocess.call(['git', '-C', str(repo), 'merge-base', '--is-ancestor', older, newer], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL):
        raise ValueError(f'Candidate {newer} does not contain required revision {older}. Consolidate first.')


def clean(repo):
    """Refuse mutable tracked source as deployment authority."""
    if git(repo, 'status', '--porcelain', '--untracked-files=no'):
        raise ValueError('Candidate checkout has tracked changes; commit fixes before consolidation or validation.')


def current(repo):
    """Refresh the main branch used to reject stale snapshots."""
    git(repo, 'fetch', 'origin', 'main')
    return git(repo, 'rev-parse', 'origin/main')


def candidate_path(state, batch):
    """Bound batch identifiers to coordinator-owned records."""
    if len(batch) != 24 or any(c not in '0123456789abcdef' for c in batch):
        raise ValueError('Invalid batch identifier.')
    return state / (batch + '.json')


def check_source(state, candidate):
    """Preserve the consolidated main anchor and queue later commits without replacing a build's source."""
    repo = Path(candidate['repo'])
    clean(repo)
    if git(repo, 'rev-parse', 'HEAD') != candidate['revision']:
        raise ValueError('Checkout changed after consolidation; create and validate a new batch.')
    latest=current(repo)
    main=candidate.get('main_revision',latest)
    if not git(repo, 'branch', '--show-current'):
        ancestor(repo,latest,candidate['revision'])
    ancestor(repo,main,candidate['revision'])
    ancestor(repo,main,latest)
    if latest!=main:
        with locked(state,'queue.lock',wait=True):
            queue=read(state/'queue.json',[])
            if not any(item['revision']==latest for item in queue):
                queue.append(dict(revision=latest,repo=str(repo),submitted_at=time.time()))
                write(state/'queue.json',queue)
    deployed = read(state / 'deployed.json')
    if deployed:
        ancestor(repo, deployed['revision'], candidate['revision'])
    collectors=read(state/'deployed-collectors.json')
    if collectors:
        ancestor(repo,collectors['revision'],candidate['revision'])


def submit(args, state):
    """Queue an immutable commit; never deploy from a submitting chat."""
    revision = git(args.repo, 'rev-parse', '--verify', args.revision + '^{commit}')
    with locked(state, 'queue.lock', wait=True):
        queue = read(state / 'queue.json', [])
        if not any(item['revision'] == revision for item in queue):
            queue.append({'revision': revision, 'repo': str(Path(args.repo).resolve()), 'submitted_at': time.time()})
            write(state / 'queue.json', queue)
    return {'queued': revision}


def consolidate(args, state):
    """Merge main and queued commits into a clean dedicated integration checkout."""
    repo = Path(args.repo).resolve()
    with locked(state):
        reservation = read(state / 'integration.json')
        if reservation and read(candidate_path(state, reservation['batch']), {}).get('status') in ('consolidated', 'deploying'):
            raise ValueError(f"QA batch {reservation['batch']} owns the integration lane through validation and deployment. Submit fixes and wait.")
        clean(repo)
        if git(repo, 'branch', '--show-current') in ('main', 'master', ''):
            raise ValueError('Use a dedicated integration branch, not main or a detached checkout.')
        main = current(repo)
        queue = read(state / 'queue.json', [])
        refs = [main]
        deployed = read(state / 'deployed.json')
        if deployed:
            if deployed.get('repo'):
                git(repo, 'fetch', deployed['repo'], deployed['revision'])
            refs.append(deployed['revision'])
        collectors=read(state/'deployed-collectors.json')
        if collectors:
            git(repo,'fetch',collectors['repo'],collectors['revision'])
            refs.append(collectors['revision'])
        for item in queue:
            git(repo, 'fetch', item['repo'], item['revision'])
            refs.append(item['revision'])
        original = git(repo, 'rev-parse', 'HEAD')
        try:
            for revision in dict.fromkeys(refs):
                git(repo, 'merge', '--no-edit', revision)
        except subprocess.CalledProcessError:
            subprocess.run(['git', '-C', str(repo), 'merge', '--abort'], check=False)
            raise ValueError(f'Integration conflict; queue retained, no deployment. Resolve in {repo}; starting revision was {original}.')
        batch = secrets.token_hex(12)
        candidate = {'batch': batch, 'repo': str(repo), 'revision': git(repo, 'rev-parse', 'HEAD'),
                     'main_revision':main,'requests': queue, 'status': 'consolidated'}
        write(candidate_path(state, batch), candidate)
        write(state / 'integration.json', {'batch': batch, 'repo': str(repo), 'owner': os.environ.get('CODEX_THREAD_ID', 'integration operator')})
    return candidate


def abandon(args, state):
    """Release a failed preparation without discarding any queued fixes."""
    with locked(state):
        path = candidate_path(state, args.batch)
        candidate = read(path)
        if not candidate or candidate['status'] != 'consolidated':
            raise ValueError('Only an inactive consolidated batch may be abandoned.')
        candidate.update(status='abandoned', reason=args.reason)
        write(path, candidate)
    return {'batch': args.batch, 'status': 'abandoned', 'queue_preserved': True}


def require_unheld(state):
    """Reject promotion while the owner has protected an active QA assessment."""
    held = read(state / 'hold.json')
    if held and held.get('active') is True:
        raise ValueError('QA deployments are held: ' + held['reason'])


def freeze_runtime_inputs(candidate, variables, frozen):
    """Retain original native build artifacts beside the exact package for registered Proof collectors."""
    source = Path(variables.get('pharos_deploy_native_artifact_root') or candidate['repo']) / 'dist/native/linux-x86_64-gnu'
    manifest = read(source / 'ARTIFACT-MANIFEST.json')
    if (not isinstance(manifest, dict) or manifest.get('source_revision') != candidate['revision']
            or manifest.get('target_id') != 'linux-x86_64-gnu' or manifest.get('source_tree_dirty') is not False
            or manifest.get('build_profile') != 'release' or manifest.get('build_features') != 'local-full'
            or digest(source / 'pharos') != manifest.get('sha256')):
        raise ValueError('Registered Proof collectors require the original clean native build inputs for this package.')
    root = frozen / 'runtime-inputs'
    destination = root / 'dist/native/linux-x86_64-gnu'
    destination.mkdir(parents=True, exist_ok=True)
    # These are built artifacts in coordinator staging, never app source or runner evidence.
    for name in ('ARTIFACT-MANIFEST.json', 'pharos'):
        target = destination / name
        if target.exists():
            if digest(target) != digest(source / name):
                raise ValueError('Frozen native collector inputs cannot be replaced with different bytes.')
        else:
            shutil.copyfile(source / name, target)
            target.chmod(0o400)
    return {'schema': 'pharos.asvs.qa-runtime-inputs.v1', 'artifact_root': str(root.resolve()),
            'package_path': variables['pharos_deploy_package_src']}


def runner_input_path(value):
    """Restrict automatic input refresh to an existing owned private runner registration file."""
    path = Path(value)
    info = path.lstat()
    if (not path.is_absolute() or path.resolve(strict=True) != path or path.name != 'asvs-qa-runtime-inputs.json'
            or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or info.st_mode & 0o077):
        raise ValueError('Proof runtime input registration must be an existing owned private regular file.')
    return path


def prepare_access_runner_inputs(candidate, variables, frozen, consumers):
    """Retain the exact companion locally and preserve each existing project/image binding."""
    selected = variables.get('pharos_qa_access_binary')
    if not selected:
        return []
    receipt = read(frozen / 'validation.json', {}).get('access_prerequisite', {})
    binary = Path(selected)
    sha = digest(binary)
    if (receipt.get('status') != 'pass' or receipt.get('source_revision') != candidate['revision']
            or receipt.get('target') != 'linux-x86_64-gnu' or receipt.get('binary_sha256') != sha):
        raise ValueError('Collector Access inputs require the exact validated deployed companion.')
    repository = Path(git(candidate['repo'], 'rev-parse', '--path-format=absolute', '--git-common-dir')).parent
    folder = repository / 'dist/binaries/qa-access' / sha
    if folder.resolve() != folder:
        raise ValueError('Access collector artifact custody cannot follow an alias.')
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = folder / 'pharos_access_service'
    if target.exists():
        if target.is_symlink() or digest(target) != sha:
            raise ValueError('An immutable Access collector artifact changed.')
    else:
        shutil.copyfile(binary, target)
        target.chmod(0o555)
    if digest(target) != sha:
        raise ValueError('The retained Access collector artifact changed during copy.')
    bindings = []
    for consumer in consumers:
        path = runner_input_path(consumer).parent / 'asvs-qa-access-test-inputs.json'
        if not path.exists():
            continue
        info = path.lstat()
        if (path.resolve() != path or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077 or info.st_size > 16384):
            raise ValueError('Access collector registration must remain an owned private regular file.')
        record = read(path)
        if (not isinstance(record, dict) or set(record) != {'schema','project_id','target','binary','source_revision','linux_image'}
                or record['schema'] != 'pharos.asvs.qa-access-test-inputs.v1'
                or not re.fullmatch(r'[a-f0-9]{64}', record['project_id'])
                or not re.fullmatch(r'sha256:[a-f0-9]{64}', record['linux_image'])):
            raise ValueError('The existing Access collector project/image registration is invalid.')
        prior = Path(record['binary'])
        if prior.resolve() != prior or not prior.is_relative_to(repository) or not prior.is_file():
            raise ValueError('The prior Access registration is outside repository artifact custody.')
        if digest(prior) not in {sha, receipt.get('baseline_sha256')}:
            raise ValueError('The existing Access collector binding identifies another installed artifact.')
        backup = frozen / 'access-runner-inputs' / (hashlib.sha256(str(path).encode()).hexdigest() + '.json')
        if not backup.exists():
            backup.parent.mkdir(mode=0o700, exist_ok=True)
            write(backup, dict(path=str(path), record=record))
        bindings.append((path, dict(record, binary=str(target), source_revision=candidate['revision'])))
    return bindings


def restore_access_runner_inputs(frozen):
    """Restore only the original project bindings retained with the recovered companion."""
    for backup in (frozen / 'access-runner-inputs').glob('*.json'):
        saved = read(backup)
        path = Path(saved['path'])
        runner_input_path(path.parent / 'asvs-qa-runtime-inputs.json')
        current = read(path)
        prior = saved['record']
        if any(current.get(key) != prior.get(key) for key in ('schema','project_id','target','linux_image')):
            raise ValueError('Recovery cannot replace another Access project or execution image binding.')
        write(path, prior)


def bind_runner_inputs(args, state):
    """Bind a local runner to a successful runtime batch and keep it current on later coordinated deployments."""
    with locked(state):
        candidate = read(candidate_path(state, args.batch))
        if not candidate or candidate.get('status') != 'deployed':
            raise ValueError('Bind collector inputs only to a successfully deployed runtime batch.')
        frozen = state / args.batch
        variables = read(frozen / 'vars.json', {})
        package = variables.get('pharos_deploy_package_src')
        if not package or digest(package) != candidate.get('sha256'):
            raise ValueError('The selected batch does not contain its exact deployed runtime package.')
        path = runner_input_path(Path(args.runner_state).resolve(strict=True) / 'asvs-qa-runtime-inputs.json')
        binding = freeze_runtime_inputs(candidate, variables, frozen)
        consumers = read(state / 'runtime-input-consumers.json', [])
        if not isinstance(consumers, list) or len(consumers) >= 128 or any(not isinstance(item, str) for item in consumers):
            raise ValueError('The registered collector input list exceeds its bound.')
        access = read(state / 'deployed-access.json', {})
        if variables.get('pharos_qa_access_binary') and digest(variables['pharos_qa_access_binary']) != access.get('sha256'):
            raise ValueError('Access collector rebinding requires the currently deployed companion.')
        access_bindings = prepare_access_runner_inputs(candidate, variables, frozen, [path])
        write(path, binding)
        for access_path, record in access_bindings: write(access_path, record)
        write(state / 'runtime-input-consumers.json', sorted(set([*consumers, str(path)])))
        write(state / 'runtime-inputs.json', binding)
    return {'status': 'bound', 'batch': args.batch, 'runner_state': str(path.parent)}


def hold(args, state):
    """Protect an active QA run without stopping submissions, integration or the running server."""
    reason = args.reason.strip()
    if not reason or len(reason) > 2048:
        raise ValueError('A deployment hold requires a concise reason.')
    with locked(state):
        if read(state / 'active.json'):
            raise ValueError('A deployment is already active; its owner must stop that rollout before holding new promotions.')
        current = read(state / 'hold.json')
        if current and current.get('active') is True:
            return current
        value = {'active': True, 'reason': reason, 'created_at': time.time(),
                 'owner': os.environ.get('CODEX_THREAD_ID', '')}
        write(state / 'hold.json', value)
    return value


def release_hold(args, state):
    """Record the observed completion or owner cancellation that permits QA promotion again."""
    reason = args.reason.strip()
    if not reason or len(reason) > 2048:
        raise ValueError('Releasing a hold requires its completion or cancellation reason.')
    with locked(state):
        value = read(state / 'hold.json', {})
        value.update(active=False, released_at=time.time(), release_reason=reason)
        write(state / 'hold.json', value)
    return value


def freeze_migration_sources(candidate, frozen):
    """Bind only committed compiler inputs to the runtime lease, excluding local configuration."""
    repo, revision = candidate['repo'], candidate['revision']
    paths = git(repo, 'ls-tree', '-r', '--name-only', revision, '--', 'apps').splitlines()
    sources = {}
    for path in paths:
        match = re.fullmatch(r'apps/([a-zA-Z0-9_-]+)/(pharos\.app\.yml|data/contracts/database\.yml)', path)
        if not match:
            continue
        app, name = match.groups()
        blob = subprocess.check_output(['git', '-C', repo, 'cat-file', 'blob', f'{revision}:{path}'])
        sources.setdefault(app, {})[name] = blob.decode()
    if not sources:
        raise ValueError('Runtime deployment requires committed app migration sources.')
    declared = {}
    for inputs in sources.values():
        manifest = yaml.safe_load(inputs.get('pharos.app.yml', ''))
        app = manifest.get('app_id') if isinstance(manifest, dict) else None
        if not isinstance(app, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', app) or app in declared:
            raise ValueError('Migration sources require unique declared app identities.')
        declared[app] = inputs
    sources = declared
    target = frozen / 'migration-sources.b64'
    target.write_bytes(base64.b64encode(json.dumps(sources).encode()))
    target.chmod(0o600)
    return {'path': str(target), 'sha256': digest(target)}


def guard(args, state):
    """Permit a role only while its exact artifact is owned by an active batch."""
    require_unheld(state)
    lease = read(state / 'active.json')
    if not lease or not secrets.compare_digest(os.environ.get('PHAROS_QA_COORDINATOR_LEASE', ''), lease['token']):
        raise ValueError('web0 deployment requires the shared QA coordinator; submit and consolidate fixes first.')
    os.kill(lease['pid'], 0)
    if args.kind != lease['kind'] or str(Path(args.artifact).resolve()) != lease['artifact'] or digest(args.artifact) != lease['sha256']:
        raise ValueError('Deployment input differs from the validated coordinator artifact.')
    result = {'batch': lease['batch'], 'authorized': True}
    if args.kind == 'keycloak':
        config = read(Path(args.artifact))
        if config['keycloak_qa_audit_revision'] != git(Path(__file__).resolve().parents[1], 'rev-parse', 'HEAD'):
            raise ValueError('Keycloak audit source changed after the coordinator plan.')
        result['plan_sha256'] = config['keycloak_qa_audit_plan']
        if 'keycloak_qa_audit_jar' in config:
            jar = Path(config['keycloak_qa_audit_jar'])
            if digest(jar) != config['keycloak_qa_audit_candidate']:
                raise ValueError('The frozen Keycloak provider changed after validation.')
            result['provider_sha256'] = digest(jar)
    if args.kind == 'runtime':
        access = lease.get('access')
        if access:
            if digest(access['binary']) != access['sha256']:
                raise ValueError('The frozen Access prerequisite changed.')
            result['access'] = access
        if lease.get('access_recovery'):
            result['access_recovery'] = lease['access_recovery']
        sources = lease.get('migration_sources')
        if not sources or digest(sources['path']) != sources['sha256']:
            raise ValueError('Runtime deployment requires the intact migration sources from its batch.')
        result.update(migration_sources=sources, package_sha256=lease['sha256'])
    return result


def provider_entries(path,expected):
    with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):raise ValueError('A provider input is not a regular archive.')
        raw=stream.read(16*1024*1024+1)
    if len(raw)>16*1024*1024:raise ValueError('The issuer provider exceeds the scoped archive budget.')
    if hashlib.sha256(raw).hexdigest()!=expected:raise ValueError('The issuer archive changed before its scoped comparison.')
    try:
        with ZipFile(BytesIO(raw)) as archive:
            rows=archive.infolist()
            if (len(rows)>512 or len({row.filename for row in rows})!=len(rows)
                or sum(row.file_size for row in rows)>32*1024*1024
                or any(row.filename.startswith('/') or '\\' in row.filename or '..' in row.filename.split('/') for row in rows)):
                raise ValueError('The issuer provider inventory is ambiguous or exceeds its budget.')
            return {row.filename:archive.read(row) for row in rows}
    except (BadZipFile,RuntimeError) as error:
        raise ValueError('The issuer provider archive is not readable.') from error

def response_provider_delta(ops,baseline,candidate,baseline_sha256,candidate_sha256=None):
    """Permit only the reviewed protocol factory and its response-policy service registration to change."""
    baseline=Path(baseline);candidate=Path(candidate)
    if baseline.resolve(strict=True)!=baseline or not baseline.is_file() or digest(baseline)!=baseline_sha256:
        raise ValueError('The retained issuer provider differs from the validated baseline.')
    descriptors=('META-INF/services/org.keycloak.services.clientpolicy.executor.ClientPolicyExecutorProviderFactory',
                 'META-INF/services/org.keycloak.wellknown.WellKnownProviderFactory')
    prefix='io/llight/keycloak/qa/QaPasswordReauthenticationFactory'
    previous,current=provider_entries(baseline,baseline_sha256),provider_entries(candidate,candidate_sha256 or digest(candidate))
    if prefix+'.class' not in previous or prefix+'.class' not in current:
        raise ValueError('The response policy requires the retained protocol factory.')
    for descriptor in descriptors:
        required=(ops/'roles/keycloak/provider/resources'/descriptor).read_bytes().strip()
        expected=previous.get(descriptor,b'')
        if required not in expected.splitlines():expected+= (b'\n' if expected and not expected.endswith(b'\n') else b'')+required+b'\n'
        if current.get(descriptor)!=expected:raise ValueError('The response policy registration differs from the reviewed factory.')
        if any(line.decode('ascii').replace('.','/')+'.class' not in current for line in required.splitlines()):
            raise ValueError('The registered response-policy factory is missing from the provider.')
    for name in previous.keys()|current.keys():
        owned=name==prefix+'.class' or name.startswith(prefix+'$') and name.endswith('.class')
        if name not in descriptors and not owned and previous.get(name)!=current.get(name):
            raise ValueError('The issuer provider changed outside its response-policy factory.')


def management_provider_delta(baseline,candidate,baseline_sha256,candidate_sha256):
    """Add only the readiness entry; retain every installed authentication and audit byte."""
    previous=provider_entries(Path(baseline),baseline_sha256)
    current=provider_entries(Path(candidate),candidate_sha256)
    helper='io/llight/keycloak/qa/QaManagementHealth.class'
    if helper not in current or any(previous.get(name)!=current.get(name)
            for name in previous.keys()|current.keys() if name!=helper):
        raise ValueError('TLS readiness may change only its standalone helper class.')


def keycloak_release(ops, revision, args):
    """Check the local listener build against the committed inventory and smoke receipt."""
    if not args.validation:
        raise ValueError('Keycloak provider promotion requires local validation.')
    report = read(Path(args.validation))
    previous = report['baseline_sha256']
    candidate = digest(args.provider)
    approved = yaml.safe_load((ops / 'group_vars/qa_web/main.yml').read_text())['keycloak_qa_provider_digest']
    if (not re.fullmatch('[a-f0-9]{64}', previous) or previous == candidate or candidate != approved
            or report.get('source_revision') != revision or report.get('provider_sha256') != candidate
            or report.get('status') != 'pass' or report.get('scope') not in {'issuer-audit-listener','issuer-response-policy','issuer-transport'}):
        raise ValueError('The validated provider must match the committed QA inventory and source revision.')
    if bool(getattr(args,'transport',False))!=(report['scope']=='issuer-transport'):
        raise ValueError('The provider validation scope must match the selected issuer operation.')
    if report['scope']=='issuer-response-policy':
        response_provider_delta(ops,report['baseline_provider'],args.provider,previous,candidate)
        return dict(keycloak_qa_audit_baseline=previous,keycloak_qa_audit_candidate=candidate,
                    keycloak_qa_provider_only=True)
    if report['scope']=='issuer-transport':
        if not getattr(args,'transport',False) or report.get('control')!='V12.3.1' or not all(
                report.get(key) is True for key in ('tls13_connections_only','tls12_refused','plaintext_refused',
                                                   'authenticated_login','https_readiness')):
            raise ValueError('Issuer transport requires its exact local TLS and readiness observations.')
        management_provider_delta(report['baseline_provider'],args.provider,previous,candidate)
        return dict(keycloak_qa_audit_baseline=previous,keycloak_qa_audit_candidate=candidate,
                    keycloak_qa_transport_only=True)
    return dict(keycloak_qa_audit_baseline=previous, keycloak_qa_audit_candidate=candidate)


def deploy_keycloak(args, state):
    """Bind the audit-only play to the reviewed ops revision and exact realm plan."""
    ops = Path(__file__).resolve().parents[1]
    with locked(state):
        require_unheld(state)
        clean(ops)
        revision = git(ops, 'rev-parse', 'HEAD')
        if git(ops, 'branch', '--show-current') != 'main' or current(ops) != revision:
            raise ValueError('Keycloak audit requires the clean, pushed ops main revision.')
        command = ['ansible-playbook', 'keycloak.yml', '-l', 'web0', '-t', 'keycloak', '--extra-vars']
        signing_only=getattr(args,'rsa4096_signing',False)
        service_only=getattr(args,'service_clients',False)
        policy=getattr(args,'issuer_policy',None)
        transport=getattr(args,'transport',False)
        if policy is not None and policy not in {'V10.4.8','V10.6.1','V10.7.1'}:
            raise ValueError('Select one supported failed issuer policy control.')
        scoped=bool(signing_only or service_only or policy or transport)
        if scoped and (sum(map(bool,(signing_only,service_only,policy,transport)))!=1
                or not transport and (getattr(args,'provider',None) or getattr(args,'validation',None))):
            raise ValueError('A scoped issuer operation must be separate from provider or audit changes.')
        if transport and (not getattr(args,'provider',None) or not getattr(args,'validation',None)):
            raise ValueError('Issuer transport requires the locally validated readiness provider.')
        variables = {'keycloak_qa_audit_only': not scoped,
                     'keycloak_qa_signing_only':signing_only,'keycloak_qa_service_clients_only':service_only,
                     'keycloak_qa_failed_policy_only':bool(policy),'keycloak_qa_failed_policy_control':policy or '',
                     'keycloak_qa_transport_only':transport}
        if policy:
            deployed=read(state/'deployed-keycloak.json',{})
            if deployed.get('status')!='verified' or not re.fullmatch(r'[a-f0-9]{64}',str(deployed.get('provider_sha256',''))):
                raise ValueError('Issuer policy changes require the retained validated provider identity.')
            variables['keycloak_qa_failed_policy_provider']=deployed['provider_sha256']
        if getattr(args, 'provider', None):
            variables.update(keycloak_release(ops, revision, args))
        elif getattr(args, 'validation', None):
            raise ValueError('A provider validation requires the matching archive.')
        if not args.apply:
            subprocess.run(command + [json.dumps(variables)], cwd=ops, check=True)
            return {'status': 'planned', 'revision': revision}
        if not re.fullmatch(r'[a-f0-9]{64}', args.apply):
            raise ValueError('Expected the SHA-256 of the reviewed Keycloak audit plan.')
        batch = secrets.token_hex(12)
        if 'keycloak_qa_audit_candidate' in variables:
            jar = (state / (batch + '-keycloak.jar')).resolve()
            shutil.copyfile(args.provider, jar)
            jar.chmod(0o400)
            if digest(jar) != variables['keycloak_qa_audit_candidate']:
                raise ValueError('The copied Keycloak provider differs from the validated artifact.')
            variables['keycloak_qa_audit_jar'] = str(jar)
        artifact = (state / (batch + '-keycloak.json')).resolve()
        variables.update(keycloak_qa_audit_apply=True, keycloak_qa_audit_plan=args.apply,
                         keycloak_qa_audit_revision=revision, keycloak_qa_audit_artifact=str(artifact))
        write(artifact, variables)
        lease = dict(batch=batch, kind='keycloak', artifact=str(artifact), sha256=digest(artifact),
                     pid=os.getpid(), token=secrets.token_hex(32))
        environment = dict(os.environ, PHAROS_QA_COORDINATOR_LEASE=lease['token'],
                           PHAROS_QA_COORDINATOR_STATE=str(state))
        write(state / 'active.json', lease)
        try:
            subprocess.run(command + ['@' + str(artifact)], cwd=ops, env=environment, check=True)
            result = dict(batch=batch, revision=revision, plan_sha256=args.apply, status='verified')
            if signing_only:result.update(scope='issuer-signing-key',rsa_bits=4096)
            if service_only:result.update(scope='access-service-clients',introspection_verified=True)
            if policy:result.update(scope='issuer-policy',control=policy)
            if transport:result.update(scope='issuer-transport',control='V12.3.1',minimum_tls='TLSv1.3')
            if 'keycloak_qa_audit_candidate' in variables:
                result.update(provider_sha256=variables['keycloak_qa_audit_candidate'],
                              previous_sha256=variables['keycloak_qa_audit_baseline'])
            write(state / ('deployed-keycloak-policy-'+policy.lower().replace('.','-')+'.json' if policy else 'deployed-keycloak-service-clients.json' if service_only else 'deployed-keycloak-signing.json' if signing_only else 'deployed-keycloak.json'), result)
            return result
        finally:
            (state / 'active.json').unlink(missing_ok=True)


def verify_login_archive(artifact, app_id, report, state, variables):
    """Admit only a validated forward login migration for the installed runtime."""
    runtime = deployed_kind(state, 'runtime')
    if (not runtime or report.get('runtime_revision') != runtime['revision']
            or report.get('app_id') != app_id or report.get('migration') != LOGIN_MIGRATION
            or report.get('status') != 'pass'
            or variables.get('pharos_app_deploy_preserve_operator_config') is not True
            or variables.get('pharos_app_deploy_bundle_models') is not False):
        raise ValueError('Login app promotion requires the current runtime, validated migration and preserved configuration.')
    with tarfile.open(artifact, 'r:gz') as bundle:
        def document(name):
            members = [m for m in bundle.getmembers() if m.name in (name, './' + name)]
            if len(members) != 1 or not members[0].isfile() or members[0].size > 8 * 1024 * 1024:
                raise ValueError('Login app archive must contain one bounded ' + name)
            return json.load(bundle.extractfile(members[0]))
        manifest = document('pharos.app.json')
        database = document('data/contracts/database.json')
        migration = database['migrations'][-1]
        if (manifest.get('app_id') != app_id or database['schema']['app_id'] != app_id
                or migration.get('id') != LOGIN_MIGRATION or migration.get('app_id') != app_id
                or not re.fullmatch(r'[a-f0-9]{64}', str(migration.get('checksum')))
                or migration.get('checksum') != report.get('migration_checksum')):
            raise ValueError('Login app archive and validated migration identity must agree.')
        changes = migration.get('changes')
        if not isinstance(changes, list) or len(changes) != 1 or set(changes[0]) != {'add_field'}:
            raise ValueError('The session migration must add exactly one field.')
        addition = changes[0]['add_field']
        field = addition['field']
        if (addition['entity'] != 'data_session_issue' or field.get('name') != 'pending_until_ms'
                or field.get('kind') != 'integer' or field.get('nullable') is not True):
            raise ValueError('The session migration must add the nullable login deadline.')


def verify_observe_archive(artifact, report, state, variables):
    """Admit only the pending additive Observe correlation migration before a runtime preflight."""
    runtime = deployed_kind(state, 'runtime')
    if (not runtime or report.get('runtime_revision') != runtime['revision']
            or report.get('app_id') != 'pharos_observe' or report.get('status') != 'pass'
            or report.get('migration') != 'observe_log_correlation'
            or variables.get('pharos_app_deploy_preserve_operator_config') is not True
            or variables.get('pharos_app_deploy_bundle_models') is not False):
        raise ValueError('Observe promotion requires the installed runtime gate and preserved configuration.')
    with tarfile.open(artifact, 'r:gz') as bundle:
        def document(name):
            members = [row for row in bundle.getmembers() if row.name in (name, './' + name)]
            if len(members) != 1 or not members[0].isfile() or members[0].size > 8 * 1024 * 1024:
                raise ValueError('Observe archive requires one bounded ' + name)
            return json.load(bundle.extractfile(members[0]))
        manifest = document('pharos.app.json')
        database = document('data/contracts/database.json')
        rows = [row for row in database['migrations'] if row.get('id') == 'observe_log_correlation']
        if (manifest.get('app_id') != 'pharos_observe'
                or (manifest.get('database') or {}).get('migration_contract') != 'data/contracts/database.json'
                or database['schema']['app_id'] != 'pharos_observe'
                or len(rows) != 1 or rows[0]['checksum'] != report.get('migration_checksum')):
            raise ValueError('Observe migration identity or checksum mismatch.')
        changes = rows[0].get('changes')
        if not isinstance(changes, list) or len(changes) != 1 or set(changes[0]) != {'add_field'}:
            raise ValueError('Observe prerequisite must add exactly one field.')
        addition = changes[0]['add_field']
        field = addition['field']
        if (addition['entity'] != 'observe_log' or field.get('name') != 'correlation_id'
                or field.get('kind') != 'text' or field.get('nullable') is not True
                or field.get('max_length') != 64):
            raise ValueError('Observe prerequisite must add the nullable bounded correlation ID.')


def hostname_plan(ops, variables, report, frozen, source=None):
    """Freeze only the approved four-host DNS plan for a source-bound runtime cutover."""
    enabled = variables.get('pharos_qa_configure_application_hosts', False)
    if type(enabled) is not bool:
        raise ValueError('Hostname cutover must be an explicit boolean selection.')
    if not enabled:
        return None
    if report.get('status') != 'pass':
        raise ValueError('Hostname cutover requires the completed local green gate.')
    compatibility=report.get('issuer_compatibility',{})
    if (source is None or compatibility.get('status')!='pass'
            or compatibility.get('local_login_status')!=303 or compatibility.get('rsa_bits')!=4096):
        raise ValueError('Hostname cutover requires the native local login entry to admit the actual RSA 4096 QA issuer.')
    import importlib.util
    profile_spec=importlib.util.spec_from_file_location('approved_qa_application_hosts',
        Path(source)/'scripts/security_assurance/qa_application_hosts.py')
    profile_module=importlib.util.module_from_spec(profile_spec)
    profile_spec.loader.exec_module(profile_module)
    published=profile_module.public_signing_profile()
    if any(compatibility.get(key)!=value for key,value in published.items()):
        raise ValueError('The QA issuer public keys changed after the actual native compatibility gate.')
    clean(ops)
    revision = git(ops, 'rev-parse', 'HEAD')
    if git(ops, 'branch', '--show-current') != 'main' or report.get('ops_revision') != revision or current(ops) != revision:
        raise ValueError('Hostname cutover requires the locally validated, clean and pushed ops main revision.')
    plan = Path(variables.get('pharos_qa_application_dns_plan', '')).resolve()
    if not plan.is_file() or report.get('dns_plan_sha256') != digest(plan):
        raise ValueError('Hostname cutover requires the exact reviewed DNS plan checksum.')
    terraform = shutil.which('terraform')
    if not terraform:
        raise ValueError('The existing local Terraform executable is required.')
    document = json.loads(subprocess.run([terraform, '-chdir=tf', 'show', '-json', str(plan)],
                         cwd=ops, check=True, capture_output=True, text=True).stdout)
    changes = [row for row in document.get('resource_changes', []) if row.get('address') == 'spaceship_dns_records.root']
    if len(changes) != 1:
        raise ValueError('Expected the existing DNS zone in the saved plan.')
    records = changes[0]['change']['before']['records']
    addresses = {row['address'] for row in records if row['type'] == 'A' and row['name'] == 'pharos'}
    if len(addresses) != 1:
        raise ValueError('Expected the existing Pharos address without changing it.')
    import importlib.util
    spec = importlib.util.spec_from_file_location('application_dns_guard', ops / 'bin/check_keycloak_dns_plan.py')
    guard_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard_module)
    preserved = guard_module.check_application_hosts(document, addresses.pop())
    target = (frozen / 'application-dns.tfplan').resolve()
    shutil.copyfile(plan, target)
    target.chmod(0o400)
    if digest(target) != report['dns_plan_sha256']:
        raise ValueError('Frozen hostname plan checksum mismatch.')
    return dict(terraform=terraform, plan=str(target), preserved_records=preserved,
                plan_sha256=report['dns_plan_sha256'], ops_revision=revision)


def freeze_access_prerequisite(variables, report, candidate, frozen, state):
    """Bind the co-deployed Access binary and its exact-target Proof policy gate."""
    selected = variables.get('pharos_qa_access_binary')
    receipt = report.get('access_prerequisite')
    if not selected:
        if receipt is not None:
            raise ValueError('Access validation requires its selected binary.')
        return None
    binary = Path(selected).resolve(strict=True)
    sha = digest(binary)
    if (not isinstance(receipt, dict) or receipt.get('status') != 'pass'
            or receipt.get('source_revision') != candidate['revision']
            or receipt.get('target') != 'linux-x86_64-gnu'
            or receipt.get('binary_sha256') != sha
            or receipt.get('proof_callback_status') != 303
            or receipt.get('authenticated_read') is not True
            or not re.fullmatch(r'[a-f0-9]{64}', receipt.get('baseline_sha256', ''))
            or read(state / 'deployed-keycloak-service-clients.json', {}).get('introspection_verified') is not True):
        raise ValueError('Access prerequisite requires its exact Linux callback gate and coordinated service clients.')
    tls13=variables.get('pharos_qa_access_tls13',False)
    if read(state/'deployed-access.json',{}).get('tls13') and not tls13:
        raise ValueError('An Access replacement must retain the deployed TLS 1.3 transport.')
    if tls13 and not all(receipt.get('tls13_transport',{}).get(key) is True for key in
            ('tls13_authenticated_ready','tls12_protocol_refused','plaintext_refused')):
        raise ValueError('Access TLS cutover requires its actual TLS 1.3 and plaintext refusal observations.')
    target = (frozen / 'pharos_access_service').resolve()
    shutil.copyfile(binary, target)
    target.chmod(0o400)
    if digest(target) != sha:
        raise ValueError('Frozen Access prerequisite changed.')
    variables['pharos_qa_access_binary'] = str(target)
    return dict(binary=str(target), sha256=sha, baseline_sha256=receipt['baseline_sha256'],tls13=bool(tls13))


def deploy(args, state):
    """Freeze the exact QA artifact and record either validation or an explicit owner waiver."""
    with locked(state):
        require_unheld(state)
        path = candidate_path(state, args.batch)
        candidate = read(path)
        if not candidate or candidate['status'] != 'consolidated':
            raise ValueError('Batch must be consolidated and not already deployed.')
        check_source(state, candidate)
        variables = read(Path(args.vars))
        report = read(Path(args.validation))
        key = 'pharos_app_deploy_archive_path' if args.kind == 'app' else 'pharos_deploy_package_src'
        if not isinstance(variables, dict) or not variables.get(key) or not isinstance(report, dict):
            raise ValueError('Deployment variables and validation report must identify the exact artifact.')
        app_id = variables.get('app_id')
        if args.kind == 'app' and (app_id not in LOGIN_APPS | {'proof_spa', 'pharos_observe'}
                                  or variables.get('pharos_app_deploy_use_prepared_archive') is not True):
            raise ValueError('The coordinator requires a prepared Proof, native login or bounded Observe migration archive.')
        artifact = Path(variables[key]).resolve()
        sha = digest(artifact)
        owner_reason = getattr(args, 'owner_no_validation_reason', None)
        waived = bool(owner_reason and owner_reason.strip())
        if waived and (report.get('status') != 'not-run' or report.get('authority') != 'explicit-owner-request'):
            raise ValueError('An owner-requested QA deployment must record validation as not-run, never pass.')
        if (report.get('status') != ('not-run' if waived else 'pass')
                or report.get('source_revision') != candidate['revision']
                or report.get('archive_sha256' if args.kind == 'app' else 'package_sha256') != sha):
            raise ValueError('The deployment report must bind its declared validation status, consolidated revision and exact artifact checksum.')
        frozen = state / args.batch
        frozen.mkdir(exist_ok=True)
        target = (frozen / artifact.name).resolve()
        shutil.copyfile(artifact, target)
        if digest(target) != sha:
            raise ValueError('Frozen artifact checksum mismatch.')
        if args.kind == 'app' and app_id in LOGIN_APPS:
            verify_login_archive(target, app_id, report, state, variables)
            variables['pharos_app_deploy_session_deadline'] = True
        variables[key] = str(target)
        if args.kind == 'app' and app_id == 'pharos_observe':
            verify_observe_archive(target, report, state, variables)
        if args.kind == 'runtime':
            variables['pharos_deploy_preserve_existing_apps'] = True
        if args.kind == 'app':
            variables['pharos_app_deploy_prepared_archive_sha256'] = sha
            variables['pharos_app_deploy_repo_dir'] = candidate['repo']
            variables['pharos_app_deploy_archive_stamp'] = args.batch
            variables['pharos_app_deploy_archive_revision'] = candidate['revision']
            variables['pharos_app_deploy_archive_basename'] = target.name
        ops = Path(args.ops).resolve()
        if variables.get('pharos_qa_configure_application_hosts') and args.kind != 'runtime':
            raise ValueError('Hostname cutover requires the validated native runtime lane.')
        if variables.get('pharos_qa_configure_application_hosts'):
            declaration = ops / 'group_vars/qa_web/application_hosts.json'
            mirrored = Path(candidate['repo']) / 'data/proof/qa-application-hosts.json'
            if (not mirrored.is_file() or digest(mirrored) != digest(declaration)
                    or report.get('application_hosts_sha256') != digest(declaration)):
                raise ValueError('Runtime collector hosts must match the validated Terraform and Ansible declaration.')
        access = freeze_access_prerequisite(variables, report, candidate, frozen, state) if args.kind == 'runtime' else None
        if variables.get('pharos_qa_tls13'):
            issuer=read(state/'deployed-keycloak.json',{})
            if (args.kind!='runtime' or not access or not access['tls13']
                    or issuer.get('scope')!='issuer-transport' or issuer.get('minimum_tls')!='TLSv1.3'
                    or report.get('tls13_proxy',{}).get('verified_upstream') is not True
                    or report.get('tls13_proxy',{}).get('untrusted_upstream_refused') is not True):
                raise ValueError('TLS 1.3 runtime promotion requires the coordinated issuer, Access and actual proxy verifier gate.')
        if variables.get('pharos_qa_configure_application_hosts') and not access:
            raise ValueError('Hostname promotion requires the matched Access service prerequisite.')
        dns = hostname_plan(ops, variables, report, frozen, Path(candidate['repo']))
        if dns:
            variables['pharos_qa_application_dns_plan'] = dns['plan']
            write(frozen / 'application-dns.json', dns)
        vars_path = frozen / 'vars.json'
        write(vars_path, variables)
        write(frozen / 'validation.json', report)
        consumers = [runner_input_path(item) for item in read(state / 'runtime-input-consumers.json', [])] if args.kind == 'runtime' else []
        runtime_inputs = freeze_runtime_inputs(candidate, variables, frozen) if consumers else None
        access_bindings = prepare_access_runner_inputs(candidate, variables, frozen, consumers) if access else []
        lease = {'batch': args.batch, 'kind': args.kind, 'artifact': str(target), 'sha256': sha, 'pid': os.getpid(), 'token': secrets.token_hex(32)}
        if args.kind == 'runtime':
            lease['migration_sources'] = freeze_migration_sources(candidate, frozen)
            if access: lease['access'] = access
        write(state / 'active.json', lease)
        if access:
            write(state / 'access-retention.json', dict(access, batch=args.batch, revision=candidate['revision']))
        candidate.update(status='deploying', sha256=sha, validation_status=report['status'])
        if waived:
            candidate['owner_no_validation_reason'] = owner_reason.strip()
        write(path, candidate)
        ops = Path(args.ops).resolve()
        environment = dict(os.environ, PHAROS_QA_COORDINATOR_LEASE=lease['token'], PHAROS_QA_COORDINATOR_STATE=str(state))
        try:
            if dns:
                dns_environment = dict(environment, GOOGLE_APPLICATION_CREDENTIALS=str(ops / 'keys/tf/terraform-key.json'))
                subprocess.run([dns['terraform'], '-chdir=tf', 'apply', '-input=false', dns['plan']],
                               cwd=ops, env=dns_environment, check=True, umask=0o077)
                write(frozen / 'application-dns-applied.json', dict(dns, applied_at=time.time()))
            subprocess.run([args.ansible, 'deploy.yml', '-l', 'web0', '-t', 'pharos_app' if args.kind == 'app' else 'pharos_runtime', '--extra-vars', '@' + str(vars_path)], cwd=ops, env=environment, check=True)
            if runtime_inputs is not None:
                for consumer in consumers:
                    write(runner_input_path(consumer), runtime_inputs)
                write(state / 'runtime-inputs.json', runtime_inputs)
            for access_path, record in access_bindings: write(access_path, record)
            if access:
                write(state / 'deployed-access.json', dict(access, batch=args.batch, revision=candidate['revision']))
            candidate['status'] = 'deployed'
            write(state / 'deployed.json', {'revision': candidate['revision'], 'repo': candidate['repo'], 'batch': args.batch, 'kind': args.kind, 'sha256': sha})
            completed = {item['revision'] for item in candidate['requests']}
            with locked(state, 'queue.lock', wait=True):
                write(state / 'queue.json', [item for item in read(state / 'queue.json', []) if item['revision'] not in completed])
        except BaseException:
            candidate['status'] = 'failed'
            raise
        finally:
            (state / 'active.json').unlink(missing_ok=True)
            write(path, candidate)
        return {'batch': args.batch, 'status': candidate['status'], 'revision': candidate['revision']}


def retained_recovery(state, batch):
    """Admit only an exact previously validated, successfully deployed runtime package."""
    candidate=read(candidate_path(state,batch),{})
    variables=read(state/batch/'vars.json',{})
    report=read(state/batch/'validation.json',{})
    package=variables.get('pharos_deploy_package_src')
    if (candidate.get('status')!='deployed' or not package or report.get('status')!='pass'
            or report.get('source_revision')!=candidate.get('revision')
            or report.get('package_sha256')!=candidate.get('sha256')
            or digest(Path(package))!=candidate.get('sha256')):
        raise ValueError('Recovery requires the exact retained successful runtime and its passing local validation.')
    return candidate,variables


def recover_runtime(args,state):
    """Recover a retained runtime and exact pre-cutover host configuration under the shared lease."""
    ops=Path(__file__).resolve().parents[1]
    with locked(state):
        require_unheld(state)
        clean(ops)
        if git(ops,'branch','--show-current')!='main' or current(ops)!=git(ops,'rev-parse','HEAD'):
            raise ValueError('Recovery requires clean, pushed ops main.')
        candidate,variables=retained_recovery(state,args.batch)
        binary_sha=read(state/args.batch/'validation.json',{}).get('binary_sha256','')
        if args.resume and not re.fullmatch('[a-f0-9]{64}',binary_sha):
            raise ValueError('Resuming recovery requires the previously validated installed binary checksum.')
        recovery=read(Path(args.vars),{})
        configurations=recovery.get('configurations',[])
        preserve=recovery.get('preserve_configuration',False)
        if type(preserve) is not bool or preserve and configurations:
            raise ValueError('Preserved runtime configuration cannot be combined with replacement backups.')
        expected={'/etc/pharos/pharos.conf',
                  '/var/lib/pharos/qa-cutover-122027ae/operator/ucal.conf',
                  '/var/lib/pharos/qa-cutover-122027ae/operator/commerce_spa.conf'}
        if not preserve and (len(configurations)!=3 or {row.get('destination') for row in configurations}!=expected):
            raise ValueError('Recovery requires exactly the three existing pre-cutover configuration files.')
        for row in configurations:
            destination=Path(row['destination']);backup=Path(row.get('backup',''))
            if (backup.parent!=destination.parent or not backup.name.startswith(destination.name+'.')
                    or not re.fullmatch(re.escape(destination.name)+r'[.][0-9]+[.][0-9@:_-]+~',backup.name)
                    or not re.fullmatch('[a-f0-9]{64}',row.get('sha256',''))):
                raise ValueError('Recovery configuration must identify a retained backup and its exact checksum.')
        batch=secrets.token_hex(12);frozen=state/batch;frozen.mkdir(mode=0o700)
        variables.update(pharos_qa_recover_runtime=True,pharos_qa_configure_application_hosts=False,
            pharos_deploy_configure_smtp=False,pharos_deploy_preserve_existing_apps=True,
            pharos_recovery_configs=configurations,
            pharos_recovery_preserve_configuration=preserve,
            pharos_recovery_resume=args.resume,pharos_recovery_binary_sha256=binary_sha,
            pharos_deploy_native_artifact_root=str((state/args.batch/'runtime-inputs').resolve()))
        if not preserve:
            variables.update(pharos_application_hosts={},pharos_native_upstream_scheme='http',pharos_use_socket=True)
        write(frozen/'vars.json',variables)
        write(frozen/'validation.json',read(state/args.batch/'validation.json'))
        access = read(state / 'access-retention.json', read(state / 'deployed-access.json', {}))
        access_recovery = {key: access[key] for key in ('sha256', 'baseline_sha256')} if access.get('baseline_sha256') and access.get('revision') != candidate['revision'] else None
        if access_recovery:access_recovery['tls13']=access.get('tls13',False)
        if access_recovery: variables['pharos_qa_access_recovery'] = True
        write(frozen/'vars.json',variables)
        binding=freeze_runtime_inputs(candidate,variables,frozen)
        recovered=dict(candidate,batch=batch,status='deploying',requests=[],recovery_of=args.batch,
                       ops_revision=git(ops,'rev-parse','HEAD'))
        write(candidate_path(state,batch),recovered)
        lease=dict(batch=batch,kind='runtime',artifact=variables['pharos_deploy_package_src'],
            sha256=candidate['sha256'],pid=os.getpid(),token=secrets.token_hex(32),
            migration_sources=freeze_migration_sources(candidate,frozen))
        if access_recovery: lease['access_recovery'] = access_recovery
        write(state/'active.json',lease)
        environment=dict(os.environ,PHAROS_QA_COORDINATOR_LEASE=lease['token'],PHAROS_QA_COORDINATOR_STATE=str(state))
        try:
            subprocess.run([args.ansible,'deploy.yml','-l','web0','-t','pharos_runtime',
                '--extra-vars','@'+str(frozen/'vars.json')],cwd=ops,env=environment,check=True)
            for path in read(state/'runtime-input-consumers.json',[]):write(runner_input_path(path),binding)
            write(state/'runtime-inputs.json',binding)
            write(state/'deployed.json',dict(revision=candidate['revision'],repo=candidate['repo'],
                batch=batch,kind='runtime',sha256=candidate['sha256'],recovery_of=args.batch))
            if access_recovery:
                restore_access_runner_inputs(state / access['batch'])
                write(state/'deployed-access.json', dict(sha256=access_recovery['baseline_sha256'], revision=candidate['revision'], batch=batch, recovery_of=access['batch']))
                (state/'access-retention.json').unlink(missing_ok=True)
            recovered['status']='deployed'
        except BaseException:
            recovered['status']='failed';raise
        finally:
            (state/'active.json').unlink(missing_ok=True);write(candidate_path(state,batch),recovered)
        return dict(batch=batch,status='deployed',recovery_of=args.batch)


def changed_json_paths(before,after,prefix=()):
    """Identify changed declarative owners without treating unrelated catalogue entries as release inputs."""
    if before==after:return []
    if isinstance(before,dict) and isinstance(after,dict):
        result=[]
        for key in sorted(before.keys()|after.keys()):
            if key not in before or key not in after:result.append(prefix+(key,))
            else:result.extend(changed_json_paths(before[key],after[key],prefix+(key,)))
        return result
    return [prefix]


def json_projection(document,paths):
    """Capture exact present or absent values for a release's declared JSON owners."""
    result=[]
    for path in paths:
        value=document;present=True
        for key in path:
            if not isinstance(value,dict) or key not in value:present=False;break
            value=value[key]
        result.append(dict(path=list(path),present=present,value=value if present else None))
    return result


def collector_validation(args,revision):
    """Bind completed collector validation or an explicit omitted-validation instruction."""
    location=getattr(args,'validation',None)
    reason=getattr(args,'owner_no_validation_reason',None)
    if location:
        if reason:raise ValueError('Choose completed validation or the explicit owner waiver, not both.')
        report=read(Path(location))
        if not isinstance(report,dict) or report.get('status')!='pass' or report.get('source_revision')!=revision:
            raise ValueError('Collector validation must pass against the exact consolidated revision.')
        return report
    if not reason or not reason.strip():
        raise ValueError('Collector release requires completed validation or the explicit owner instruction.')
    return dict(status='not-run',source_revision=revision,authority='explicit-owner-request',owner_instruction=reason.strip())


def deployed_kind(state,kind,app_id=None):
    """Recover the latest successful artifact of one kind, independently of later app or runtime promotions."""
    key='pharos_app_deploy_archive_path' if kind=='app' else 'pharos_deploy_package_src'
    candidates=[]
    for path in state.glob('*.json'):
        if len(path.stem)!=24 or any(char not in '0123456789abcdef' for char in path.stem):continue
        candidate=read(path,{})
        if candidate.get('status')!='deployed':continue
        variables=read(state/path.stem/'vars.json',{})
        if app_id is not None and variables.get('app_id')!=app_id:continue
        artifact=variables.get(key)
        if not artifact:continue
        candidates.append((path.stat().st_mtime_ns,candidate,Path(artifact)))
    if not candidates:return {}
    _,candidate,artifact=max(candidates,key=lambda item:item[0])
    if not artifact.is_file() or digest(artifact)!=candidate.get('sha256'):
        raise ValueError('The latest deployed '+kind+' artifact no longer matches its frozen coordinator identity.')
    return dict(candidate,kind=kind)


def collector_input(name):
    """Classify assessment code and the exact standalone source reviewed by its process collector."""
    return (name.startswith(('scripts/security_assurance/','tests/check/','tests/smoke/')) and name.endswith('.py')
        or name.startswith('tests/check/') and name.endswith('.mjs')
        or name.startswith('data/proof/') and name.endswith(('.json','.yml','.yaml'))
        or name.startswith('tests/check/inputs/') and name.endswith('.json')
        or name == 'scripts/setup_observe.py')


def verify_retired_supplied_input(root,name,*,frozen):
    """Admit only absent archived ASVS Python inputs in a verified frozen toolkit."""
    if (not frozen or not isinstance(name,str)
            or re.fullmatch(r'tests/check/ASVSL2/test_asvs_[A-Za-z0-9_]+\.py',name) is None):
        raise ValueError('Retiring supplied tests requires an exact ASVS Python input in a frozen toolkit.')
    path=Path(root)/name
    if path.exists() or path.is_symlink():
        raise ValueError('The retired supplied test remains in the frozen toolkit: '+name)


def retained_runtime_input(source, runtime_revision, revision, name):
    """Recognize deployed source dependencies without releasing them as collectors."""
    if not (name.startswith('src/') and name.endswith('.rs')) and not re.fullmatch(
            r'src/crates/[A-Za-z0-9_]+/Cargo\.toml', name) and name not in {
        'data/framework/auth/idle-session.js',
        'scripts/build_native.sh',
        'scripts/check.sh',
        'scripts/ops/retain_proof_history.py',
        'vendor/oxiwhisper/src/attention.rs',
        'vendor/oxiwhisper/src/decoder/sdpa.rs',
        'Cargo.toml', 'Cargo.lock',
        'pharos.conf.example', 'cross/packaging/debian/pharos.conf',
        'src/crates/pharos_runtime_compiler/assets/interaction-v1.js',
        'containers/keycloak/pharos-realm.json',
        'containers/keycloak/access-service-clients.json',
        'src/crates/pharos_runtime_oauth/tests/inputs/jwks-1.json',
        'src/crates/pharos_runtime_oauth/tests/inputs/jwks-2.json',
        'src/crates/pharos_runtime_oauth/tests/inputs/signing-1.der',
        'src/crates/pharos_runtime_oauth/tests/inputs/signing-2.der',
        'tests/encrypted_recovery_integrity.rs',
        'tests/support/encrypted_security_inputs.rs',
        'tests/user_data_migration_integrity.rs',
    }:
        return False
    deployed = git(source, 'ls-tree', runtime_revision, '--', name)
    return (deployed.startswith(('100644 blob ', '100755 blob '))
            and deployed == git(source, 'ls-tree', revision, '--', name))


def collector_startup_check(root):
    """Load the actual frozen assessment engine before changing the enrolled release pointer."""
    source=Path(root)/'scripts/security_assurance'
    subprocess.run([sys.executable,'-c','import sys;sys.dont_write_bytecode=True;'
        +f'sys.path.insert(0,{str(source)!r});import review_worker'],
        cwd=root,capture_output=True,timeout=45,check=True)


def recover_collectors(args,state):
    """Restore only the last verified frozen collector receipt after an unsuccessful reload."""
    with locked(state):
        require_unheld(state)
        if read(state/'active.json'):
            raise ValueError('An active QA deployment must finish before collector recovery.')
        previous=read(state/'deployed-collectors.json')
        runner=runner_input_path(Path(args.runner_state).resolve(strict=True)/'asvs-qa-runtime-inputs.json').parent
        if (not previous or previous.get('status')!='deployed' or previous.get('validation_status')!='pass'
                or previous.get('runner_state')!=str(runner)):
            raise ValueError('Collector recovery requires the exact runner and its last verified release.')
        retained=previous.get('retained_collectors',{});root=Path(retained.get('toolkit',''))
        if (not root.is_relative_to(runner/'collector-toolkits') or root.resolve(strict=True)!=root
                or digest(root/'COLLECTOR-INPUTS.json')!=retained.get('manifest_sha256')):
            raise ValueError('The retained collector recovery input has another custody or identity.')
        manifest=read(root/'COLLECTOR-INPUTS.json')
        if (manifest.get('revision'),manifest.get('origin'))!=(previous['revision'],previous['runner_repo']):
            raise ValueError('The retained collector recovery input identifies another release.')
        for row in previous['inputs']:
            if not collector_input(row['path']) or digest(root/row['path'])!=row['sha256']:
                raise ValueError('A retained collector recovery input changed.')
        for result in (runner/'jobs').glob('*/results/*.json'):
            if read(result,{}).get('status') in {'running','queued'}:
                raise ValueError('Wait for the enrolled assessment before restoring collector code.')
        collector_startup_check(root)
        write(runner/'collector-release.json',previous)
        record=dict(recovery_of=previous['batch'],revision=previous['revision'],reason=args.reason,
            runner_state=str(runner),restored_at=time.time(),server_artifacts_replaced=False)
        write(state/('collector-recovery-'+secrets.token_hex(12)+'.json'),record)
        return dict(record,status='restored')


def deploy_collectors(args,state):
    """Release exact committed collector inputs to an idle enrolled runner through the shared deployment lane."""
    with locked(state):
        require_unheld(state)
        path=candidate_path(state,args.batch);candidate=read(path)
        if not candidate or candidate['status']!='consolidated':
            raise ValueError('Collector release requires a consolidated batch.')
        check_source(state,candidate)
        validation=collector_validation(args,candidate['revision'])
        previous=read(state/'deployed-collectors.json') or read(state/'deployed.json')
        if not previous:raise ValueError('Collector release requires an existing coordinated QA deployment.')
        source=Path(candidate['repo']);repo=Path(args.runner_repo).resolve(strict=True)
        runner=runner_input_path(Path(args.runner_state).resolve(strict=True)/'asvs-qa-runtime-inputs.json').parent
        changed=git(source,'diff','--name-only',previous['revision'],candidate['revision']).splitlines()
        # Keep deferred app changes visible to subsequent releases until their
        # own artifact has been promoted. They are never collector inputs.
        changed=sorted(set(changed)|set(previous.get('deferred_templates',[])))
        deleted=set(git(source,'diff','--diff-filter=D','--name-only',previous['revision'],candidate['revision']).splitlines())
        retired_assessments=[name for name in changed if name in deleted and name.startswith('tests/') and name.endswith('.rs')]
        runtime=deployed_kind(state,'runtime')
        app=deployed_kind(state,'app','proof_spa')
        deployed_runtime_inputs=[]
        retained_app_source_inputs=[]
        deployed_app_inputs=[]
        if runtime.get('kind')=='runtime':
            ancestor(source,runtime['revision'],candidate['revision'])
            for name in changed:
                if retained_runtime_input(source, runtime['revision'], candidate['revision'], name):
                    deployed_runtime_inputs.append(name)
                    continue
                if not name.startswith('apps/') or name.startswith('apps/proof_spa/'):continue
                deployed=git(source,'ls-tree',runtime['revision'],'--',name)
                if deployed and deployed==git(source,'ls-tree',candidate['revision'],'--',name):
                    retained_app_source_inputs.append(name)
        if app.get('kind')=='app':
            ancestor(source,app['revision'],candidate['revision'])
            for name in changed:
                if not name.startswith('apps/proof_spa/'):continue
                # The app archive has already been promoted by its own lane.
                # A collector follow-up may retain those exact source bytes,
                # including a source path already retired by that deployment.
                if git(source,'ls-tree',app['revision'],'--',name)==git(source,'ls-tree',candidate['revision'],'--',name):
                    deployed_app_inputs.append(name)
        prior_deferred=set(previous.get('deferred_templates',[]))-set(retained_app_source_inputs)
        deferred=sorted(prior_deferred|set(getattr(args,'defer_template',[]) or []))
        for name in deferred:
            if (name not in changed or name in retained_app_source_inputs
                    or not re.fullmatch(r'apps/(?!proof_spa/)[a-zA-Z0-9_-]+/templates/(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_.-]+\.html',name)
                    or not git(source,'ls-tree',candidate['revision'],'--',name).startswith('100644 blob ')):
                raise ValueError('Only a changed, regular non-Proof app template may be deferred.')
        if any(not collector_input(name) and not name.endswith('.md')
                and name not in retired_assessments and name not in deployed_runtime_inputs
                and name not in deployed_app_inputs and name not in retained_app_source_inputs
                and name not in deferred for name in changed):
            raise ValueError('Batch changes app/runtime artifacts; use their coordinated deployment kind.')
        installed_root=repo;retained=None
        if (source/'scripts/security_assurance/frozen_assessment.py').is_file():
            retained=json.loads(subprocess.check_output([sys.executable,
                str(source/'scripts/security_assurance/collector_snapshot.py'),
                '--state',str(runner),'--source',str(repo),'--revision',candidate['revision'],
                *[arg for name in deferred for arg in ('--exclude-template',name)]],text=True,timeout=180))
            installed_root=Path(retained['toolkit'])
            if (not installed_root.is_relative_to(runner/'collector-toolkits')
                    or installed_root.resolve(strict=True)!=installed_root
                    or digest(installed_root/'COLLECTOR-INPUTS.json')!=retained['manifest_sha256']):
                raise ValueError('The retained collector release is outside runner custody or has another identity.')
            manifest=read(installed_root/'COLLECTOR-INPUTS.json')
            if manifest.get('origin')!=str(repo) or manifest.get('revision')!=candidate['revision']:
                raise ValueError('The retained collector release differs from its enrolled source or consolidated revision.')
            if manifest.get('excluded_templates',[])!=deferred or any(
                    (installed_root/name).exists() or (installed_root/name).is_symlink() for name in deferred):
                raise ValueError('The retained toolkit contains a deferred app template.')
        elif deferred:
            raise ValueError('Deferring an app template requires a frozen collector toolkit.')
        collector_startup_check(installed_root)
        inputs=[];retired_supplied_inputs=[]
        for name in changed:
            if not collector_input(name):continue
            if name in deleted:
                verify_retired_supplied_input(installed_root,name,frozen=retained is not None)
                retired_supplied_inputs.append(name)
                continue
            raw=subprocess.check_output(['git','-C',str(source),'show',candidate['revision']+':'+name])
            installed=installed_root/name
            sha=hashlib.sha256(raw).hexdigest()
            if installed.resolve(strict=True)!=installed:
                raise ValueError('The collector input is aliased: '+name)
            row=dict(path=name,sha256=sha,bytes=len(raw))
            if name.endswith('.json'):
                before=subprocess.run(['git','-C',str(source),'show',previous['revision']+':'+name],
                    capture_output=True,check=False)
                paths=changed_json_paths(json.loads(before.stdout) if before.returncode==0 else {},json.loads(raw))
                expected=json_projection(json.loads(raw),paths)
                if json_projection(read(installed),paths)!=expected:
                    raise ValueError('The installed collector declaration differs in a released owner: '+name)
                row['json_projection']=expected
            elif digest(installed)!=sha:
                raise ValueError('The enrolled collector checkout differs from the consolidated source: '+name)
            inputs.append(row)
        if not inputs:raise ValueError('The batch has no collector inputs to release.')
        for result in (runner/'jobs').glob('*/results/*.json'):
            if read(result,{}).get('status') in {'running','queued'}:
                raise ValueError('Wait for the enrolled runner assessment before releasing collector code.')
        frozen=state/args.batch;frozen.mkdir(exist_ok=True)
        write(frozen/'collector-validation.json',validation)
        receipt=dict(schema='pharos.qa.collector-release.v1',batch=args.batch,revision=candidate['revision'],
            repo=str(source),runner_repo=str(repo),runner_state=str(runner),inputs=inputs,
            validation_status=validation['status'],authority=validation.get('authority','local-validation'),
            validation_sha256=digest(frozen/'collector-validation.json'),server_artifacts_replaced=False)
        if validation['status']=='not-run':receipt['owner_instruction']=validation['owner_instruction']
        if retained is not None:receipt['retained_collectors']=retained
        if deferred:receipt['deferred_templates']=deferred
        if retired_assessments:receipt['retired_assessments']=retired_assessments
        if retired_supplied_inputs:receipt['retired_supplied_inputs']=retired_supplied_inputs
        if deployed_runtime_inputs:
            receipt['coordinated_runtime']=dict(revision=runtime['revision'],batch=runtime['batch'],
                unchanged_source_inputs=deployed_runtime_inputs)
        if retained_app_source_inputs:
            receipt['retained_app_source_inputs']=dict(source_revision=runtime['revision'],paths=retained_app_source_inputs,app_artifacts_replaced=False)
        if deployed_app_inputs:
            receipt['coordinated_app']=dict(revision=app['revision'],batch=app['batch'],
                unchanged_source_inputs=deployed_app_inputs)
        write(frozen/'collector-release.json',receipt)
        lease=dict(batch=args.batch,kind='collectors',pid=os.getpid(),token=secrets.token_hex(32))
        write(state/'active.json',lease);candidate.update(status='deploying',kind='collectors')
        write(path,candidate)
        try:
            write(runner/'collector-release.json',receipt)
            expected=digest(runner/'collector-release.json');deadline=time.monotonic()+120
            while True:
                acknowledgement=read(runner/'collector-release-loaded.json',{})
                if (acknowledgement.get('release_sha256')==expected
                        and acknowledgement.get('revision')==candidate['revision']):break
                if time.monotonic()>=deadline:
                    raise ValueError('Collector release is retained, but the enrolled runner has not acknowledged loading it.')
                time.sleep(1)
            receipt.update(status='deployed',acknowledgement=acknowledgement,released_at=time.time())
            write(state/'deployed-collectors.json',receipt)
            write(frozen/'collector-release.json',receipt)
            candidate.update(status='deployed',validation_status='not-run')
            with locked(state,'queue.lock',wait=True):
                completed={item['revision'] for item in candidate['requests']}
                write(state/'queue.json',[item for item in read(state/'queue.json',[]) if item['revision'] not in completed])
        except BaseException:
            candidate['status']='failed'
            raise
        finally:
            (state/'active.json').unlink(missing_ok=True);write(path,candidate)
        return dict(batch=args.batch,status='deployed',kind='collectors',revision=candidate['revision'])


def main():
    """Expose the queue, integration and exact-artifact deployment workflow."""
    parser = argparse.ArgumentParser(description=__doc__)
    common = Path(git(Path(__file__).resolve().parents[1], 'rev-parse', '--path-format=absolute', '--git-common-dir'))
    parser.add_argument('--state', type=Path, default=Path(os.environ.get('PHAROS_QA_COORDINATOR_STATE') or common / 'qa-coordinator'))
    commands = parser.add_subparsers(dest='command', required=True)
    sub = commands.add_parser('submit'); sub.add_argument('--repo', required=True); sub.add_argument('--revision', default='HEAD')
    sub = commands.add_parser('consolidate'); sub.add_argument('--repo', required=True)
    sub = commands.add_parser('status')
    sub = commands.add_parser('bind-runner-inputs'); sub.add_argument('--runner-state', required=True); sub.add_argument('--batch', required=True)
    sub = commands.add_parser('hold'); sub.add_argument('--reason', required=True)
    sub = commands.add_parser('release-hold'); sub.add_argument('--reason', required=True)
    sub = commands.add_parser('abandon'); sub.add_argument('--batch', required=True); sub.add_argument('--reason', required=True)
    sub = commands.add_parser('guard'); sub.add_argument('--kind', choices=['app', 'runtime', 'keycloak'], required=True); sub.add_argument('--artifact', required=True)
    sub = commands.add_parser('deploy-keycloak', help='Configure only the existing web0 QA issuer audit.')
    sub.add_argument('--apply', metavar='PLAN_SHA256', help='Apply a reviewed audit plan. Default is plan only.')
    sub.add_argument('--provider', type=Path, help='Locally validated QA issuer listener archive.')
    sub.add_argument('--validation', type=Path, help='Source-bound local provider smoke receipt.')
    sub.add_argument('--rsa4096-signing',action='store_true',help='Plan or create only the RSA 4096 QA signing-key prerequisite.')
    sub.add_argument('--service-clients',action='store_true',help='Plan or reconcile only the existing Access service credential purposes.')
    sub.add_argument('--transport',action='store_true',help='Plan or apply the validated TLS 1.3 issuer/database transport prerequisite.')
    sub.add_argument('--issuer-policy',choices=['V10.4.8','V10.6.1','V10.7.1'],help='Plan or reconcile only one failed QA issuer policy, retaining the current provider and service.')
    sub = commands.add_parser('deploy'); sub.add_argument('--batch', required=True); sub.add_argument('--kind', choices=['app', 'runtime'], required=True); sub.add_argument('--vars', required=True); sub.add_argument('--validation', required=True); sub.add_argument('--ops', default=str(Path(__file__).resolve().parents[1])); sub.add_argument('--ansible', default='ansible-playbook')
    sub.add_argument('--owner-no-validation-reason', help='Use only for an explicit owner instruction to deploy this web0 QA batch without tests or validation; the report must say not-run.')
    sub=commands.add_parser('recover-runtime',help='Restore an exact retained successful runtime after an outage.')
    sub.add_argument('--batch',required=True);sub.add_argument('--vars',required=True)
    sub.add_argument('--ansible',default='ansible-playbook')
    sub.add_argument('--resume',action='store_true',help='Activate an already installed, checksum-matched retained binary without reinstalling it.')
    sub=commands.add_parser('recover-collectors',help='Restore only the last verified frozen collector release after a failed reload.')
    sub.add_argument('--runner-state',required=True);sub.add_argument('--reason',required=True)
    sub=commands.add_parser('deploy-collectors')
    sub.add_argument('--defer-template', action='append', default=[],
                     help='Keep an individual pending non-Proof HTML template outside the frozen collector toolkit.')
    sub.add_argument('--batch',required=True);sub.add_argument('--runner-repo',required=True)
    sub.add_argument('--runner-state',required=True)
    authority=sub.add_mutually_exclusive_group(required=True)
    authority.add_argument('--validation',help='Passing local collector validation bound to the consolidated source revision.')
    authority.add_argument('--owner-no-validation-reason')
    args = parser.parse_args()
    state = args.state.resolve()
    try:
        if args.command == 'status':
            result = {'pending': read(state / 'queue.json', []), 'integration': read(state / 'integration.json'), 'deployed': read(state / 'deployed.json'), 'hold': read(state / 'hold.json'), 'active': {k: v for k, v in (read(state / 'active.json', {}) or {}).items() if k != 'token'}}
            result['deployed_collectors']={key:value for key,value in read(state/'deployed-collectors.json',{}).items()
                if key not in {'inputs','owner_instruction'}}
            result['deployed_keycloak'] = read(state / 'deployed-keycloak.json')
            if result['integration']:
                result['integration']['status'] = read(candidate_path(state, result['integration']['batch']), {}).get('status', 'unknown')
        else:
            result = globals()[args.command.replace('-', '_')](args, state)
        print(json.dumps(result, indent=2))
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
