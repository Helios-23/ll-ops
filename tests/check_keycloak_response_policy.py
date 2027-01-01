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
    callback = origin + '/callback'
    client = 'owned-response-policy'
    declaration = dict(realm=realm, enabled=True, sslRequired='none',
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
        phases = []
        for label, response_type, allowed in (
            ('ordinary-code', 'code', True), ('ordinary-id-token', 'id_token', True),
            ('permitted-boundary', 'code id_token', True),
            ('access-token-member', 'code id_token token', False), ('empty-response-set', 'none', False)):
            query = urlencode(dict(client_id=client, redirect_uri=callback, response_type=response_type,
                                   scope='openid', nonce=secrets.token_hex(16), state=secrets.token_hex(16),
                                   prompt='none'))
            status, headers, body = response(f'/realms/{realm}/protocol/openid-connect/auth?' + query)
            location = urlsplit(headers.get('Location', ''))
            parameters = parse_qs(location.query or location.fragment)
            error = parameters.get('error', [None])[0]
            description = parameters.get('error_description', [''])[0]
            # No user signs in or receives tokens. Login-required proves the
            # requested response type reached the ordinary authentication gate.
            passed = (status == 302 and error == 'login_required' if allowed else
                      error == 'unsupported_response_type'
                      and description == 'The requested response type is not permitted.')
            phases.append(dict(phase=label, response_type=response_type, expected_allowed=allowed,
                               http_status=status, error=error, passed=passed,
                               response_sha256=sha256(body).hexdigest()))
        report = dict(scope='issuer-response-policy', control='V10.6.1',
            status='pass' if all(row['passed'] for row in phases) else 'finding',
            source_revision=subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
            baseline_provider=str(stage / 'baseline.jar'), baseline_sha256=inputs['baseline_sha256'],
            provider_sha256=candidate_sha, image=inputs['image'],
            case='authorization-response-type-allowlist', phases=phases,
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
