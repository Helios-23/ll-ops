"""Build the scoped Keycloak browser authentication provider using the reviewed SDK."""

from argparse import ArgumentParser
from hashlib import sha256
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZipInfo


PROVIDER = Path(__file__).resolve().parents[1] / 'roles/keycloak/provider'
SERVICES = 'org.keycloak.keycloak-services-26.8.1.jar'
SERVICES_SHA256 = 'eef91c0d261559393e829231ab44e99d06ec380bd331ee106a2ad8c05cf32da1'
QA_SCOPE = ('"pharos-access-qa".equals(realm.getName())\n'
            '                        && realm.getPasswordPolicy().getMaxAuthAge() == 0')
DEVELOPMENT_SCOPE = '"pharos".equals(realm.getName())'

PROTOCOL_DESCRIPTOR = 'META-INF/services/org.keycloak.protocol.LoginProtocolFactory'
PROTOCOL_CLASS = 'io/llight/keycloak/qa/QaPasswordReauthenticationFactory'
AUDIT_CLASS = 'io/llight/keycloak/qa/QaIssuerRejectionEventFactory'
AUDIT_DESCRIPTOR = 'META-INF/services/org.keycloak.events.EventListenerProviderFactory'
RESPONSE_DESCRIPTOR = 'META-INF/services/org.keycloak.services.clientpolicy.executor.ClientPolicyExecutorProviderFactory'
DISCOVERY_DESCRIPTOR = 'META-INF/services/org.keycloak.wellknown.WellKnownProviderFactory'
HEALTH_CLASS = 'io/llight/keycloak/qa/QaManagementHealth'


def retain_provider_entries(archive, baseline, resources, *, audit_listener=False, response_guard=False, management_health=False):
    """Replace only the selected factory and preserve the remaining installed entries."""
    owned = HEALTH_CLASS if management_health else AUDIT_CLASS if audit_listener else PROTOCOL_CLASS
    descriptor = AUDIT_DESCRIPTOR if audit_listener else PROTOCOL_DESCRIPTOR
    expected = (resources / descriptor).read_bytes()
    with ZipFile(baseline) as existing:
        if existing.read(descriptor) != expected:
            raise ValueError('The installed factory registration differs from the reviewed source.')
        names = existing.namelist()
        if len(set(names)) != len(names) or not management_health and owned + '.class' not in names:
            raise ValueError('The installed provider archive has an invalid factory inventory.')
        for name in sorted(names):
            if response_guard and name in (RESPONSE_DESCRIPTOR, DISCOVERY_DESCRIPTOR):
                continue
            if not (name == owned + '.class' or (name.startswith(owned + '$') and name.endswith('.class'))):
                archive.writestr(ZipInfo(name), existing.read(name))
        if response_guard:
            for descriptor in (RESPONSE_DESCRIPTOR, DISCOVERY_DESCRIPTOR):
                current = existing.read(descriptor) if descriptor in names else b''
                required = (resources / descriptor).read_bytes().strip()
                if required not in current.splitlines():
                    current = current + (b'\n' if current and not current.endswith(b'\n') else b'') + required + b'\n'
                archive.writestr(ZipInfo(descriptor), current)


def build(lib, javac, output, *, development=False, baseline=None, baseline_digest=None, audit_listener=False, response_guard=False, management_health=False):
    """Compile against Keycloak's packaged libraries and write a deterministic provider JAR."""
    main = lib / 'lib/main'
    if sha256((main / SERVICES).read_bytes()).hexdigest() != SERVICES_SHA256:
        raise ValueError('The local Keycloak service library differs from the reviewed version.')
    if (baseline is None) != (baseline_digest is None):
        raise ValueError('Provide both the installed provider archive and its verified deployment digest.')
    if audit_listener and (baseline is None or development):
        raise ValueError('An audit listener rebuild requires the retained QA provider.')
    if response_guard and (baseline is None or development or audit_listener):
        raise ValueError('The response guard requires the retained QA protocol provider.')
    if management_health and (baseline is None or development or audit_listener or response_guard):
        raise ValueError('The HTTPS readiness helper requires a separate retained-provider build.')
    if baseline is not None and sha256(baseline.read_bytes()).hexdigest() != baseline_digest:
        raise ValueError('The installed provider archive does not match its verified deployment digest.')
    sources = sorted((PROVIDER / 'src').rglob('*.java'))
    if not sources:
        raise ValueError('The QA provider has no source files.')
    protocol_source = PROVIDER / 'src/io/llight/keycloak/qa/QaPasswordReauthenticationFactory.java'
    if baseline is not None:
        sources = [PROVIDER / 'src' / (HEALTH_CLASS + '.java') if management_health else
                   PROVIDER / 'src' / (AUDIT_CLASS + '.java') if audit_listener else protocol_source]
    with TemporaryDirectory(prefix='keycloak-qa-provider-', dir=output.parent) as temporary:
        classes = Path(temporary)
        if development:
            # Scope the same protocol guard to the test realm, including persisted realm imports.
            # The default build continues to reproduce the exact archive approved for shared QA.
            java = protocol_source.read_text(encoding='utf-8')
            if java.count(QA_SCOPE) != 1:
                raise ValueError('The reviewed Keycloak password-change scope has changed.')
            development_source = classes / protocol_source.name
            development_source.write_text(java.replace(QA_SCOPE, DEVELOPMENT_SCOPE), encoding='utf-8')
            sources = [development_source if source == protocol_source else source for source in sources]
        subprocess.run([javac, '--release', '21', '-g:none', '-Xlint:all', '-Werror',
                        '-classpath', str(main / '*'), '-d', str(classes), *map(str, sources)], check=True)
        archive_path = classes / output.name
        resources = PROVIDER / 'resources'
        with ZipFile(archive_path, 'w') as archive:
            if baseline is None:
                for path in sorted(path for path in resources.rglob('*') if path.is_file()):
                    archive.writestr(ZipInfo(path.relative_to(resources).as_posix()), path.read_bytes())
            else:
                retain_provider_entries(archive, baseline, resources, audit_listener=audit_listener, response_guard=response_guard, management_health=management_health)
            for path in sorted(classes.rglob('*.class')):
                archive.writestr(ZipInfo(path.relative_to(classes).as_posix()), path.read_bytes())
        digest = sha256(archive_path.read_bytes()).hexdigest()
        archive_path.replace(output)
    return digest


if __name__ == '__main__':
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--lib', required=True, type=Path, help='Exact Keycloak image /opt/keycloak/lib directory')
    parser.add_argument('--javac', default='javac')
    parser.add_argument('--development', action='store_true', help='Require fresh passwords in the development pharos realm')
    parser.add_argument('--baseline-provider', type=Path, help='Retained archive matching the running issuer')
    parser.add_argument('--baseline-digest', help='Verified SHA-256 from the running issuer')
    parser.add_argument('--audit-listener', action='store_true', help='Replace only the installed QA issuer event listener')
    parser.add_argument('--response-guard', action='store_true', help='Register the response-type policy while preserving the installed audit components')
    parser.add_argument('--management-health', action='store_true', help='Add only the TLS 1.3 readiness helper while preserving the installed provider')
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    print(build(args.lib.resolve(), args.javac, args.output.resolve(), development=args.development,
                baseline=args.baseline_provider, baseline_digest=args.baseline_digest, audit_listener=args.audit_listener,
                response_guard=args.response_guard, management_health=args.management_health))
