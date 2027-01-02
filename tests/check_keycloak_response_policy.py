"""Measure the response-type guard on one disposable local issuer, preserving the installed provider baseline."""
from argparse import ArgumentParser
from hashlib import sha256
import json
from pathlib import Path
import runpy
import secrets
import signal
import socket
import subprocess
import time
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

import yaml

ROOT = Path(__file__).resolve().parents[1]


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def supplied_response_assertion(response, origin, realm, client, callback):
    """Use the same supplied assertion implementation as the normal Proof collector."""
    import sys
    toolkit = ROOT.parent/'pharos'
    sys.path.insert(0,str(toolkit/'scripts/security_assurance'))
    from asvs_supplied_issuer_cases import response_assertion
    return response_assertion(lambda url: response(url.removeprefix(origin)),
                              origin+'/realms/'+realm,client,callback,root=toolkit)


def run(stage):
    """Run one allowlist guard with ordinary, invalid and permitted-boundary response types."""
    stage = stage.resolve(strict=True)
    if not stage.is_relative_to(ROOT / 'dist'):
        raise ValueError('Use this repository\'s disposable provider build directory.')
    inputs = json.loads((stage / 'inputs.json').read_text())
    candidate = stage / 'candidate.jar'
    candidate_sha = sha256(candidate.read_bytes()).hexdigest()
    coordinator = runpy.run_path(str(ROOT / 'bin/pharos_qa_coordinator.py'))
    coordinator['response_provider_delta'](ROOT, stage / 'baseline.jar', candidate,
                                            inputs['baseline_sha256'], candidate_sha)
    receipt = stage / 'validation.json'
    if receipt.exists():
        previous = receipt.read_bytes()
        archive = stage / ('validation-' + sha256(previous).hexdigest() + '.json')
        if not archive.exists():
            archive.write_bytes(previous)
    receipt.write_text(json.dumps(dict(scope='issuer-response-policy', control='V10.6.1',
                                      status='blocked', reason='Current execution has not completed.')) + '\n')
    defaults = yaml.safe_load((ROOT / 'roles/pharos_access/defaults/main.yml').read_text())
    policy = defaults['pharos_access_oidc_response_policy']
    suffix = secrets.token_hex(8)
    realm = 'response-policy-' + suffix
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    origin = f'http://localhost:{port}'
    callback = origin + '/__pharos/keycloak/callback'
    client = 'owned-response-policy'
    password = secrets.token_urlsafe(32)
    declaration = dict(realm=realm, enabled=True, sslRequired='none',
        users=[dict(username='owned',email='owned@example.invalid',enabled=True,emailVerified=True,
                    firstName='Owned',lastName='Account',credentials=[dict(type='password',value=password)])],
        clientProfiles={'profiles': policy['profiles']}, clientPolicies={'policies': policy['policies']},
        clients=[dict(clientId=client, enabled=True, publicClient=True, protocol='openid-connect',
                      standardFlowEnabled=True, implicitFlowEnabled=True,
                      redirectUris=[callback])])
    realm_path = stage / 'owned-realm.json'
    realm_path.write_text(json.dumps(declaration))
    realm_path.chmod(0o644)
    candidate.chmod(0o644)
    name = 'proof-response-policy-' + suffix
    network = name + '-network'
    created = False
    opener = build_opener(ProxyHandler({}), NoRedirect())

    def response(path):
        try:
            reply = opener.open(origin + path, timeout=3)
        except HTTPError as error:
            reply = error
        with reply:
            body = reply.read(1024 * 1024 + 1)
            if len(body) > 1024 * 1024:
                raise ValueError('The owned issuer response exceeded its budget.')
            return reply.status, reply.headers, body

    subprocess.run(['docker', 'network', 'create', network],
                   check=True, capture_output=True, timeout=15)
    try:
        subprocess.run(['docker', 'create', '--pull', 'never', '--name', name,
            '--network', network, '--memory', '1536m', '--cpus', '2',
            '-p', f'127.0.0.1:{port}:8080',
            '--mount', f'type=bind,src={candidate},dst=/opt/keycloak/providers/pharos-qa-password-reauth.jar,readonly',
            '--mount', f'type=bind,src={realm_path},dst=/opt/keycloak/data/import/{realm}-realm.json,readonly',
            inputs['image'], 'start-dev', '--import-realm', '--hostname-strict=false'],
            check=True, capture_output=True, timeout=15)
        created = True
        subprocess.run(['docker', 'start', name], check=True, capture_output=True, timeout=15)
        deadline = time.monotonic() + 120
        inspected = 0
        while time.monotonic() < deadline:
            if time.monotonic() - inspected >= 1:
                state = subprocess.check_output(['docker', 'inspect', '--format', '{{.State.Status}}', name],
                                                text=True, timeout=5).strip()
                if state != 'running':
                    raise RuntimeError('The disposable issuer stopped before readiness; see issuer.log.')
                inspected = time.monotonic()
            try:
                if response(f'/realms/{realm}/.well-known/openid-configuration')[0] == 200:
                    break
            except OSError:
                pass
            time.sleep(.25)
        else:
            raise RuntimeError('The disposable issuer did not reach readiness.')
        import sys
        from base64 import urlsafe_b64encode
        sys.path.insert(0,str(ROOT.parent/'pharos/scripts/security_assurance'))
        sys.path.insert(0,str(ROOT.parent/'pharos/tests/check'))
        from asvs_python_issuer_policy import authorize
        verifier=secrets.token_urlsafe(48)
        options=dict(code_challenge=urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip('='),
                     code_challenge_method='S256',nonce=secrets.token_hex(16))
        browser,status,grant=authorize((origin+'/realms/'+realm,callback,password),client,options)
        phases=[dict(phase='valid authenticated code response',http_status=status,code_issued=bool(grant and 'code' in grant),
                     passed=status==302 and bool(grant and 'code' in grant) and 'access_token' not in grant)]
        status,_,body=response('/realms/master/.well-known/openid-configuration')
        stock=json.loads(body).get('response_types_supported',[])
        phases.append(dict(phase='unconfigured realm retains stock discovery',http_status=status,
                           passed=status==200 and 'token' in stock and 'none' in stock))
        supplied=supplied_response_assertion(response,origin,realm,client,callback)
        phases.append(dict(phase='supplied discovery and implicit response assertion',passed=supplied['passed'],
                           observations=supplied['phases']))
        report = dict(scope='issuer-response-policy', control='V10.6.1',
            status='pass' if all(row['passed'] for row in phases) else 'finding',
            source_revision=subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
            baseline_provider=str(stage / 'baseline.jar'), baseline_sha256=inputs['baseline_sha256'],
            provider_sha256=candidate_sha, image=inputs['image'],
            case='authorization-response-type-allowlist', phases=phases,
            supplied_test=supplied['reference'],supplied_sha256=supplied['reference_sha256'],
            audit_entries_preserved=True, qa_verified=False)
    finally:
        if created:
            try:
                logs = subprocess.run(['docker', 'logs', '--tail', '120', name],
                                      capture_output=True, timeout=15)
                (stage / 'issuer.log').write_bytes(logs.stdout + logs.stderr)
            finally:
                try:
                    subprocess.run(['docker', 'rm', '-f', name], check=True, capture_output=True, timeout=15)
                finally:
                    subprocess.run(['docker', 'network', 'rm', network], check=True, capture_output=True, timeout=15)
        else:
            subprocess.run(['docker', 'network', 'rm', network], check=True, capture_output=True, timeout=15)
    report['owned_resources_cleaned'] = True
    receipt.write_text(json.dumps(report, indent=2) + '\n')
    return report


if __name__ == '__main__':
    def interrupted(_signal, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupted)
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('stage', type=Path)
    result = run(parser.parse_args().stage)
    print(json.dumps(result, sort_keys=True))
    raise SystemExit(0 if result['status'] == 'pass' else 1)
