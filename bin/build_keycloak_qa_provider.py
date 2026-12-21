"""Build the QA Keycloak extension from the reviewed installed SDK and a local JDK."""

from argparse import ArgumentParser
from hashlib import sha256
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZipInfo


PROVIDER = Path(__file__).resolve().parents[1] / 'roles/keycloak/provider'
SERVICES = 'org.keycloak.keycloak-services-26.8.1.jar'
SERVICES_SHA256 = 'eef91c0d261559393e829231ab44e99d06ec380bd331ee106a2ad8c05cf32da1'


def build(lib, javac, output):
    """Compile against Keycloak's packaged libraries and write a deterministic provider JAR."""
    main = lib / 'lib/main'
    if sha256((main / SERVICES).read_bytes()).hexdigest() != SERVICES_SHA256:
        raise ValueError('The local Keycloak service library differs from the reviewed version.')
    sources = sorted((PROVIDER / 'src').rglob('*.java'))
    if not sources:
        raise ValueError('The QA provider has no source files.')
    with TemporaryDirectory(prefix='keycloak-qa-provider-', dir=output.parent) as temporary:
        classes = Path(temporary)
        subprocess.run([javac, '--release', '21', '-g:none', '-Xlint:all', '-Werror',
                        '-classpath', str(main / '*'), '-d', str(classes), *map(str, sources)], check=True)
        archive_path = classes / output.name
        resources = PROVIDER / 'resources'
        with ZipFile(archive_path, 'w') as archive:
            for root, files in ((resources, resources.rglob('*')), (classes, classes.rglob('*.class'))):
                for path in sorted(path for path in files if path.is_file()):
                    archive.writestr(ZipInfo(path.relative_to(root).as_posix()), path.read_bytes())
        digest = sha256(archive_path.read_bytes()).hexdigest()
        archive_path.replace(output)
    return digest


if __name__ == '__main__':
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--lib', required=True, type=Path, help='Exact Keycloak image /opt/keycloak/lib directory')
    parser.add_argument('--javac', default='javac')
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    print(build(args.lib.resolve(), args.javac, args.output.resolve()))
