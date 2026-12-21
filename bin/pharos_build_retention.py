"""Retire superseded Pharos packages for a completed controller build."""

import argparse
import hashlib
import re
from pathlib import Path


DEB_ARCH = {
    'linux-x86_64-gnu': 'amd64',
    'linux-aarch64-gnu': 'arm64',
    'linux-riscv64-gnu': 'riscv64',
}
TAR_ONLY = {'linux-x86_64-musl', 'macos-x86_64', 'macos-arm64', 'macos-universal'}
ZIP_TARGETS = {'windows-x86_64-msvc', 'windows-arm64-msvc'}
VERSION = r'[0-9]+\.[0-9]+\.[0-9]+[A-Za-z0-9.+~_-]*'
SIDECARS = ('.sha256', '.asc', '.manifest.json', '.manifest.json.sha256')


def artifact_patterns(target):
    """Identify precisely the package families emitted for one target."""
    stem = rf'pharos-{VERSION}-{re.escape(target)}'
    patterns = [re.compile(stem + r'\.tar\.gz')]
    if target in DEB_ARCH:
        patterns.append(re.compile(rf'pharos_{VERSION}_{DEB_ARCH[target]}\.deb'))
    elif target in ZIP_TARGETS:
        patterns.append(re.compile(stem + r'\.zip'))
    elif target not in TAR_ONLY:
        raise ValueError(f'Unknown Pharos package target: {target}')
    return patterns


def verify_checksum(artifact):
    """Require the current build package to match its emitted checksum."""
    sidecar = artifact.with_name(artifact.name + '.sha256')
    if sidecar.is_symlink() or not sidecar.is_file():
        raise ValueError(f'Missing local checksum for {artifact.name}')
    fields = sidecar.read_text(encoding='utf-8').split(maxsplit=1)
    if not fields or not re.fullmatch('[a-f0-9]{64}', fields[0]):
        raise ValueError(f'Invalid local checksum for {artifact.name}')
    digest = hashlib.sha256()
    with artifact.open('rb') as package:
        for chunk in iter(lambda: package.read(1024 * 1024), b''):
            digest.update(chunk)
    if digest.hexdigest() != fields[0]:
        raise ValueError(f'Checksum mismatch for {artifact.name}')


def prune(directory, started_ns, targets):
    """Verify all selected outputs first, then remove their superseded packages."""
    packages = [entry for entry in directory.iterdir() if not entry.is_symlink() and entry.is_file()]
    retire = []
    for target in targets:
        for pattern in artifact_patterns(target):
            family = [entry for entry in packages if pattern.fullmatch(entry.name)]
            current = [entry for entry in family if entry.stat().st_mtime_ns >= started_ns]
            if len(current) != 1:
                raise ValueError(f'Expected exactly one completed package for {target} matching {pattern.pattern}')
            verify_checksum(current[0])
            retire.extend(entry for entry in family if entry != current[0])
    for artifact in sorted(set(retire)):
        for suffix in SIDECARS:
            sidecar = artifact.with_name(artifact.name + suffix)
            if sidecar.is_file() and not sidecar.is_symlink():
                sidecar.unlink()
        artifact.unlink()
        print(artifact.name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('build_marker', type=Path)
    parser.add_argument('targets', nargs='+')
    args = parser.parse_args()
    try:
        prune(args.directory, args.build_marker.stat().st_mtime_ns, args.targets)
    except (OSError, ValueError) as error:
        parser.exit(1, f'Pharos package retention: {error}\n')


if __name__ == '__main__':
    main()
