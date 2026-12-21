#!/usr/bin/env python3
"""Writes the Software Bill of Materials (SBOM) of a pi-gen image in CycloneDX 1.7 JSON with the fields
BSI TR-03183-2 (version 2.1) requires.

It builds on the SBOM syft wrote for the image's root filesystem, which lists the installed Debian
packages with their licences and dependencies and the packages syft found built into their files. Each
executable file and each archive in the image becomes a file component with its SHA-512 hash. A file
belongs to the component a build stage declared it for in /var/lib/sbom, to the Debian package dpkg
installed it from or whose maintainer scripts generated it, or, if it is a copy of a file of the pi-gen
tree, to the image itself. A file that nothing accounts for fails the build. The files of a component
the SBOM refers to another SBOM for are left to that SBOM.

Usage: scripts/sbom.py <root filesystem> <syft SBOM> <output> --name <image> --version <date>
       --image <image file> --manufacturer <name> --url <url> [--email <address>]"""

from __future__ import annotations

import argparse
import datetime
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import urllib.request
import uuid
import xml.etree.ElementTree as ElementTree
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

CYCLONEDX = '1.7'
BASE_DIR = Path(__file__).resolve().parent.parent
PI_GEN_LICENCE = 'BSD-3-Clause'
FRAGMENTS = 'var/lib/sbom'
LICENSEDB = Path('/usr/lib/python3/dist-packages/license_expression/data/scancode-licensedb-index.json')

# Files that maintainer scripts generate, by the package whose scripts do it
GENERATED = {
    '/boot/initrd.img-*': 'initramfs-tools',
    '/etc/console-setup/cached_*.sh': 'console-setup',
    '/usr/share/dispsetup.sh': 'raindrop',
}

# purl namespaces of the archives the image installs from, by host
ARCHIVES = {
    'deb.debian.org': 'debian',
    'security.debian.org': 'debian',
    'raspbian.raspberrypi.com': 'raspbian',
    'archive.raspberrypi.com': 'raspberrypi',
    'pkg.duet3d.com': 'duet3d',
}

# Where the creators of packages built into files are found, by purl type
REGISTRIES = {
    'nuget': 'https://www.nuget.org/packages/{name}',
    'golang': 'https://pkg.go.dev/{namespace}/{name}',
    'pypi': 'https://pypi.org/project/{name}',
    'maven': 'https://central.sonatype.com/artifact/{namespace}/{name}',
    'npm': 'https://www.npmjs.com/package/{name}',
    'cargo': 'https://crates.io/crates/{name}',
}

# NuGet packages that ship their licence as a file instead of an SPDX expression: the licence of that file
NUGET_LICENCE_FILES = {'MQTTnet': 'MIT'}

SCRIPT_SUFFIXES = ('.py', '.pyc', '.pm', '.pl', '.js', '.mjs', '.js.gz', '.mjs.gz', '.wasm', '.sh', '.ko', '.ko.xz', '.ko.gz', '.ko.zst')
# Kernels and firmware for other processors are executable too, though nothing in their content says so
EXECUTABLE_PATHS = ('/boot/vmlinuz-*', '/boot/firmware/kernel*.img', '*/bootcode.bin', '/usr/lib/firmware/*', '/boot/firmware/firmware/*')
ARCHIVE_MAGIC = (b'PK\x03\x04', b'!<arch>\n', b'070701', b'070707', b'hsqs')
ARCHIVE_SUFFIXES = ('.tar', '.tar.gz', '.tgz', '.tar.xz', '.tar.zst', '.tar.bz2', '.cpio', '.cpio.gz')
SKIPPED = {'proc', 'sys', 'dev', 'run', 'tmp'}


class SbomError(Exception):
    pass


def sha512_file(path: Path) -> str:
    digest = hashlib.sha512()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def properties(pairs: list[tuple[str, str]]) -> list[dict[str, str]]:
    return [{'name': name, 'value': value} for name, value in pairs]


def kind_of(component: dict[str, object]) -> str | None:
    return next((p['value'] for p in component.get('properties', []) if p['name'] == 'pi-gen:sbom:kind'), None)  # type: ignore[union-attr, index]


def bsi_properties(filename: str, executable: bool, archive: bool) -> list[tuple[str, str]]:
    """The properties TR-03183-2 requires of every file. An archive is structured, an executable keeps no
    record of the components it was made from"""
    return [('bsi:component:filename', filename),
            ('bsi:component:executable', 'executable' if executable else 'non-executable'),
            ('bsi:component:archive', 'archive' if archive else 'no archive'),
            ('bsi:component:structured', 'structured' if archive else 'unstructured')]


# Licences


def enclosed(expression: str) -> bool:
    """Whether the parenthesis an SPDX expression starts with closes at its end"""
    if not expression.startswith('('):
        return False
    depth = 0
    for i, char in enumerate(expression):
        if char == '(':
            depth += 1
        elif char == ')':
            depth -= 1
            if depth == 0:
                return i == len(expression) - 1
    return False


def and_terms(expression: str) -> list[str]:
    """The top-level AND terms of an SPDX expression"""
    expression = expression.strip()
    if enclosed(expression):
        return and_terms(expression[1:-1])
    terms: list[str] = []
    depth = start = 0
    for i, char in enumerate(expression):
        if char == '(':
            depth += 1
        elif char == ')':
            depth -= 1
        elif depth == 0 and expression.startswith(' AND ', i):
            terms.append(expression[start:i].strip())
            start = i + 5
    return terms + [expression[start:].strip()]


def all_of(expressions: set[str]) -> str:
    terms = {t for e in expressions for t in and_terms(e)}
    return ' AND '.join(f'({t})' if ' ' in t and not enclosed(t) else t for t in sorted(terms))


class Licences:
    """Maps the licence names of Debian copyright files to SPDX ids, then to ScanCode's LicenseRef ids,
    and the rest to LicenseRef-debian-<name>"""

    def __init__(self) -> None:
        self.ids: dict[str, str] = {}
        for entry in json.loads(LICENSEDB.read_text()):
            key = entry.get('spdx_license_key')
            if not key or entry.get('is_deprecated'):
                continue
            for alias in [key, entry['license_key'], *entry.get('other_spdx_license_keys', [])]:
                self.ids.setdefault(alias.lower(), key)

    def spdx(self, name: str) -> str:
        name = name.strip()
        if gnu := re.fullmatch(r'(A?GPL|LGPL|GFDL)-?(\d+)(?:\.(\d+))?(\+)?', name, re.IGNORECASE):
            family, major, minor, later = gnu.groups()
            found = f'{family.upper()}-{major}.{minor or 0}-{"or-later" if later else "only"}'
            if found.lower() in self.ids:
                return found
        if name.lower() == 'expat':
            return 'MIT'
        if found := self.ids.get(name.lower()):
            return found
        return 'LicenseRef-debian-' + re.sub(r'[^A-Za-z0-9.-]+', '-', name).strip('-')

    def of(self, component: dict[str, object]) -> str | None:
        """The licences syft found for a component, all of which apply to some part of it"""
        found: set[str] = set()
        for entry in component.get('licenses', []):  # type: ignore[union-attr]
            if 'expression' in entry:
                found.add(entry['expression'])  # type: ignore[index]
            else:
                licence = entry['license']  # type: ignore[index]
                found.add(self.spdx(licence.get('id') or licence['name']))
        return all_of(found) if found else None


def nuget_licence(name: str, version: str, licence_db: Licences, warnings: list[str]) -> str | None:
    """The licence a NuGet package declares in its .nuspec, which syft cannot see in a .deps.json. A
    .deps.json prefixes the runtime packs, which NuGet lists without the prefix."""
    package = name.removeprefix('runtimepack.').lower()
    url = f'https://api.nuget.org/v3-flatcontainer/{package}/{version.lower()}/{package}.nuspec'
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            spec = ElementTree.fromstring(response.read())
    except (OSError, ElementTree.ParseError) as e:
        warnings.append(f'cannot read the licence of {name} {version} from {url}: {e}')
        return None
    licence = next((e for e in spec.iter() if e.tag.endswith('}license')), None)
    if licence is not None and licence.get('type') == 'expression' and licence.text:
        expression = licence.text.strip()
        return licence_db.spdx(expression) if re.fullmatch(r'[\w.+-]+', expression) else expression
    return NUGET_LICENCE_FILES.get(name)


def licenses(expression: str | None) -> list[dict[str, object]]:
    """A component's licences as TR-03183-2 maps them to CycloneDX: its distribution licence is the
    concluded one and its original licence, which its creator assigned, the declared one. Nothing was
    analysed beyond what the creators declare, so the two are the same. Always an expression, as the
    licence list of the CycloneDX schema need not match the one of the licence database."""
    if not expression:
        return []
    return [{'expression': expression, 'acknowledgement': a} for a in ('concluded', 'declared')]


# Debian packages


def stanzas(path: Path) -> Iterator[dict[str, str]]:
    fields: dict[str, str] = {}
    key = ''
    with open(path, encoding='utf-8', errors='replace') as f:
        for line in f:
            line = line.rstrip('\n')
            if not line:
                if fields:
                    yield fields
                fields = {}
            elif line[0] in ' \t':
                if key:
                    fields[key] += '\n' + line.strip()
            elif ':' in line:
                key, value = line.split(':', 1)
                fields[key] = value.strip()
    if fields:
        yield fields


@dataclass
class Package:
    fields: dict[str, str]
    namespace: str = ''
    deb_url: str | None = None
    deb_sha256: str | None = None
    source_url: str | None = None

    @property
    def name(self) -> str:
        return self.fields['Package']

    @property
    def version(self) -> str:
        return self.fields['Version']

    @property
    def arch(self) -> str:
        return self.fields['Architecture']

    @property
    def purl(self) -> str:
        return f'pkg:deb/{self.namespace}/{self.name}@{quote(self.version, safe=".-_~")}?arch={self.arch}'

    @property
    def source(self) -> tuple[str, str]:
        """The name and version of the source package"""
        match = re.fullmatch(r'(\S+)(?:\s+\((\S+)\))?', self.fields.get('Source', self.name))
        assert match is not None
        return match.group(1), match.group(2) or self.version

    def creator(self) -> dict[str, object]:
        maintainer = self.fields.get('Maintainer', '')
        match = re.fullmatch(r'(.*?)\s*[<(]([^>)]+@[^>)]+)[>)]', maintainer)
        if not match:
            raise SbomError(f'{self.name} has no maintainer with an email address')
        return {'name': match.group(1), 'contact': [{'email': match.group(2)}]}


def source_uris(root: Path) -> dict[str, str]:
    """The URIs of the apt sources, by the prefix apt gives their files in /var/lib/apt/lists"""
    uris: list[str] = []
    sources = root / 'etc/apt'
    for path in [sources / 'sources.list', *sorted((sources / 'sources.list.d').glob('*'))]:
        if not path.is_file():
            continue
        for line in path.read_text(errors='replace').splitlines():
            line = line.split('#', 1)[0].strip()
            if line.startswith('deb '):
                uris += [w for w in line.split()[1:] if '://' in w][:1]
            elif line.startswith('URIs:'):
                uris += line.split()[1:]
    return {re.sub(r'^\w+://', '', u).rstrip('/').replace('/', '_'): u.rstrip('/') for u in uris}


def installed_packages(root: Path) -> dict[tuple[str, str], Package]:
    packages = {(p['Package'], p['Architecture']): Package(p) for p in stanzas(root / 'var/lib/dpkg/status')
                if p.get('Status', '').endswith(' installed')}
    # /etc/os-release links to this one, and a link would resolve on the build host
    os_id = next((line.split('=', 1)[1].strip('"') for line in (root / 'usr/lib/os-release').read_text().splitlines()
                  if line.startswith('ID=')), 'debian')
    uris = source_uris(root)
    for lists in sorted((root / 'var/lib/apt/lists').glob('*_Packages')):
        prefix = lists.name.split('_dists_')[0]
        if prefix not in uris:
            continue
        uri = uris[prefix]
        host = re.sub(r'^\w+://', '', uri).split('/')[0]
        for entry in stanzas(lists):
            package = packages.get((entry.get('Package', ''), entry.get('Architecture', '')))
            if package is None or package.deb_url or entry.get('Version') != package.version:
                continue
            package.namespace = ARCHIVES.get(host, host)
            package.deb_url = f'{uri}/{entry["Filename"]}'
            package.deb_sha256 = entry.get('SHA256')
            name, version = package.source
            pool = entry['Filename'].rsplit('/', 1)[0]
            package.source_url = f'{uri}/{pool}/{name}_{version.split(":", 1)[-1]}.dsc'
    for package in packages.values():
        package.namespace = package.namespace or os_id
    return packages


def dpkg_files(root: Path, packages: dict[tuple[str, str], Package]) -> dict[str, Package]:
    by_name: dict[str, list[Package]] = {}
    for package in packages.values():
        by_name.setdefault(package.name, []).append(package)
    owned: dict[str, Package] = {}
    for listing in (root / 'var/lib/dpkg/info').glob('*.list'):
        package = resolve(listing.name.removesuffix('.list'), packages, by_name)
        if package is None:
            continue
        for path in listing.read_text(errors='replace').splitlines():
            owned.setdefault(path, package)
    return owned


def resolve(key: str, packages: dict[tuple[str, str], Package], by_name: dict[str, list[Package]]) -> Package | None:
    """The installed package of a dpkg info file name, which carries the architecture only when needed"""
    name, _, arch = key.partition(':')
    if arch:
        return packages.get((name, arch))
    candidates = by_name.get(name, [])
    return candidates[0] if len(candidates) == 1 else None


# Files


@dataclass(frozen=True)
class Owner:
    ref: str
    creator: dict[str, object]
    version: str
    licence: str | None


@dataclass
class File:
    path: str
    sha512: str
    executable: bool
    archive: bool
    owner: Owner | None = None
    source: str | None = None  # the file of the pi-gen tree it is a copy of


def classify(path: str, full: Path, mode: int) -> tuple[bool, bool]:
    """Whether a file is executable and whether it is an archive. FAT shows every file as executable,
    so on the boot partition only the content counts"""
    with open(full, 'rb') as f:
        head = f.read(512)
    name = full.name
    executable = (head.startswith((b'\x7fELF', b'MZ', b'#!')) or name.endswith(SCRIPT_SUFFIXES)
                  or (bool(mode & 0o111) and not path.startswith('/boot/firmware/'))
                  or (b'\0' in head and any(fnmatch.fnmatch(path, p) for p in EXECUTABLE_PATHS)))
    archive = head.startswith(ARCHIVE_MAGIC) or head[257:262] == b'ustar' or name.endswith(ARCHIVE_SUFFIXES)
    return executable, archive


def walk(root: Path) -> Iterator[File]:
    for directory, dirnames, filenames in os.walk(root):
        relative = os.path.relpath(directory, root)
        relative = '/' if relative == '.' else '/' + relative
        if relative == '/':
            dirnames[:] = [d for d in dirnames if d not in SKIPPED]
        dirnames.sort()
        for name in sorted(filenames):
            full = Path(directory, name)
            st = os.lstat(full)
            if not stat.S_ISREG(st.st_mode):
                continue
            path = relative.rstrip('/') + '/' + name
            executable, archive = classify(path, full, st.st_mode)
            if executable or archive:
                yield File(path, sha512_file(full), executable, archive)


def usrmerge_alias(path: str) -> str | None:
    """The path dpkg may list a file under when /bin, /sbin and /lib are links into /usr"""
    parts = path.split('/')
    if len(parts) > 2 and parts[1] == 'usr' and re.fullmatch(r's?bin|lib\w*', parts[2]):
        return '/' + '/'.join(parts[2:])
    return None


def pyc_source(path: str) -> str | None:
    match = re.fullmatch(r'(.*)/__pycache__/([^/.]+)\.[^/]*\.pyc', path)
    return f'{match.group(1)}/{match.group(2)}.py' if match else None


def tree_files(base: Path) -> dict[int, list[Path]]:
    """The files of the pi-gen tree by size, without its build output"""
    by_size: dict[int, list[Path]] = {}
    for directory, dirnames, filenames in os.walk(base):
        if Path(directory) == base:
            dirnames[:] = [d for d in dirnames if d not in ('.git', 'work', 'deploy')]
        for name in filenames:
            full = Path(directory, name)
            if full.is_file() and not full.is_symlink():
                by_size.setdefault(full.stat().st_size, []).append(full)
    return by_size


# The SBOM


@dataclass
class Fragment:
    """A component a build stage installed outside the package manager, as it declared in /var/lib/sbom"""
    path: Path
    data: dict[str, object]

    def files(self, root: Path) -> list[str]:
        """The files it declares, a directory standing for all files below it"""
        found: list[str] = []
        for path in self.data.get('files', []):  # type: ignore[union-attr]
            full = root / str(path).lstrip('/')
            if full.is_dir():
                found += sorted('/' + str(f.relative_to(root)) for f in full.rglob('*') if f.is_file() and not f.is_symlink())
            elif full.is_file():
                found.append(str(path))
            else:
                raise SbomError(f'{self.path.name} declares {path}, which is not in the image')
        if not found:
            raise SbomError(f'{self.path.name} declares no files')
        return found


@dataclass
class Sbom:
    components: dict[str, dict[str, object]] = field(default_factory=lambda: dict[str, dict[str, object]]())
    dependencies: dict[str, set[str]] = field(default_factory=lambda: dict[str, set[str]]())
    unknown: set[str] = field(default_factory=lambda: set[str]())  # refs whose dependencies are not enumerated

    def add(self, component: dict[str, object], depends_on: set[str] | None = None, unknown: bool = False) -> str:
        ref = str(component['bom-ref'])
        if self.components.setdefault(ref, component) != component:
            raise SbomError(f'{ref} stands for two different components')
        self.dependencies.setdefault(ref, set()).update(depends_on or set())
        if unknown:
            self.unknown.add(ref)
        return ref


def git_reference(base: Path) -> tuple[str | None, str | None]:
    """The web URL of the pi-gen tree's origin and its commit, read without git, as the build container
    gets .git without its objects"""
    git = base / '.git'
    try:
        head = (git / 'HEAD').read_text().strip()
        commit = head
        if head.startswith('ref: '):
            ref = head[5:]
            loose = git / ref
            if loose.is_file():
                commit = loose.read_text().strip()
            else:
                packed = (git / 'packed-refs').read_text().splitlines()
                commit = next(line.split()[0] for line in packed if line.endswith(' ' + ref))
        config = (git / 'config').read_text()
    except (OSError, StopIteration):
        return None, None
    match = re.search(r'\[remote "origin"\][^\[]*?url\s*=\s*(\S+)', config)
    url = None
    if match:
        url = re.sub(r'^git@([^:]+):', r'https://\1/', match.group(1)).removesuffix('.git')
    return url, commit


def deb_component(package: Package, licence: str | None) -> dict[str, object]:
    references: list[dict[str, object]] = []
    if package.deb_url:
        reference: dict[str, object] = {'type': 'distribution', 'url': package.deb_url}
        if package.deb_sha256:
            reference['hashes'] = [{'alg': 'SHA-256', 'content': package.deb_sha256}]
        references.append(reference)
    if package.source_url:
        references.append({'type': 'source-distribution', 'url': package.source_url})
    creator = package.creator()
    return {
        'type': 'library' if package.name.startswith('lib') else 'application',
        'bom-ref': package.purl,
        'supplier': creator,
        'manufacturer': creator,
        'name': package.name,
        'version': package.version,
        'description': package.fields.get('Description', '').split('\n')[0],
        'licenses': licenses(licence),
        'purl': package.purl,
        'externalReferences': references,
        'properties': properties([('pi-gen:sbom:kind', 'deb')]),
    }


def fragment_component(fragment: Fragment, root: Path) -> dict[str, object]:
    data = fragment.data
    name = str(data.get('name') or '')
    creator = data.get('creator') or {}
    if not name or not creator:
        raise SbomError(f'{fragment.path.name} declares no name or creator')
    version = str(data.get('version') or '')
    if not version:
        # TR-03183-2 takes the file's modification date when a component has no version
        mtime = min((root / f.lstrip('/')).stat().st_mtime for f in fragment.files(root))
        version = datetime.datetime.fromtimestamp(mtime, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    references = [{'type': 'source-distribution', 'url': data['source']}] if data.get('source') else []
    if data.get('bom'):
        references.append({'type': 'bom', 'url': data['bom']})
    return {
        'type': 'application',
        'bom-ref': f'component:{name}',
        'supplier': creator,
        'manufacturer': creator,
        'name': name,
        'version': version,
        'licenses': licenses(str(data['licence']) if data.get('licence') else None),
        'externalReferences': references,
        # A component another SBOM describes only needs to be identified and to refer to that SBOM
        'properties': properties([('pi-gen:sbom:kind', 'referenced' if data.get('bom') else 'component')]),
    }


def embedded_component(component: dict[str, object], licence: str | None) -> dict[str, object] | None:
    """A package syft found built into a file, which TR-03183-2 lists with the file depending on it"""
    purl = str(component['purl'])
    match = re.fullmatch(r'pkg:([^/]+)/(?:(.+)/)?([^/@]+)@([^?#]+).*', purl)
    if not match:
        return None
    kind, namespace, name, version = match.groups()
    if kind not in REGISTRIES:
        raise SbomError(f'{purl} is of a kind whose creator is not known, add it to REGISTRIES')
    url = 'https://go.dev' if kind == 'golang' and name == 'stdlib' else REGISTRIES[kind].format(namespace=namespace, name=name)
    publisher = component.get('publisher') or component.get('author') or namespace or name
    creator = {'name': publisher, 'url': [url]}
    return {
        'type': 'library',
        'bom-ref': purl.split('?')[0],
        'supplier': creator,
        'manufacturer': creator,
        'name': f'{namespace}/{name}' if kind == 'golang' and namespace else name,
        'version': version,
        'licenses': licenses(licence),
        'purl': purl.split('?')[0],
        'properties': properties([('pi-gen:sbom:kind', 'embedded')]),
    }


def file_component(file: File, image: str, git: tuple[str | None, str | None]) -> dict[str, object]:
    assert file.owner is not None
    name = file.path.rsplit('/', 1)[1]
    hashes = [{'alg': 'SHA-512', 'content': file.sha512}]
    # TR-03183-2 looks for the hash of the deployable component on its distribution reference
    references: list[dict[str, object]] = [{'type': 'distribution', 'url': f'{quote(image)}#{quote(file.path)}', 'hashes': hashes}]
    url, commit = git
    if file.source and url and commit:
        references.append({'type': 'source-distribution', 'url': f'{url}/tree/{commit}/{quote(file.source)}', 'comment': f'commit {commit}'})
    if file.archive and not file.executable:
        kind = 'file'
    elif re.search(r'\.(so|dll|ko|pyc|pm)(\.|$)', name):
        kind = 'library'
    else:
        kind = 'application'
    return {
        'type': kind,
        'bom-ref': f'file:{file.path}',
        'supplier': file.owner.creator,
        'manufacturer': file.owner.creator,
        'name': name,
        'version': file.owner.version,
        'licenses': licenses(file.owner.licence),
        'hashes': hashes,
        'externalReferences': references,
        'properties': properties(bsi_properties(name, file.executable, file.archive)
                                 + [('pi-gen:sbom:kind', 'file'), ('pi-gen:sbom:path', file.path)]),
    }


def syft_locations(component: dict[str, object]) -> list[str]:
    return [str(p['value']) for p in component.get('properties', [])  # type: ignore[union-attr]
            if re.fullmatch(r'syft:location:\d+:path', str(p['name']))]  # type: ignore[index]


def generate(args: argparse.Namespace, warnings: list[str]) -> dict[str, object]:
    root: Path = args.root
    syft = json.loads(args.syft.read_text())
    licence_db = Licences()
    packages = installed_packages(root)
    owned = dpkg_files(root, packages)
    by_name: dict[str, list[Package]] = {}
    for package in packages.values():
        by_name.setdefault(package.name, []).append(package)

    # The Debian packages, with the licences syft read from their copyright files
    syft_debs: dict[tuple[str, str], dict[str, object]] = {}
    syft_refs: dict[str, str] = {}
    for c in syft['components']:
        if str(c.get('purl', '')).startswith('pkg:deb/'):
            arch = re.search(r'[?&]arch=([^&#]+)', c['purl'])
            key = (c['name'], arch.group(1) if arch else '')
            if key in packages:
                syft_debs[key] = c
                syft_refs[c['bom-ref']] = packages[key].purl
    sbom = Sbom()
    deb_owners: dict[str, Owner] = {}
    for key, package in sorted(packages.items()):
        licence = licence_db.of(syft_debs[key]) if key in syft_debs else None
        component = deb_component(package, licence)
        sbom.add(component)
        deb_owners[package.purl] = Owner(package.purl, component['supplier'], package.version, licence)  # type: ignore[arg-type]
    for d in syft.get('dependencies', []):
        if d['ref'] in syft_refs:
            sbom.dependencies[syft_refs[d['ref']]] |= {syft_refs[r] for r in d.get('dependsOn', []) if r in syft_refs}

    # The image itself
    url, commit = git = git_reference(BASE_DIR)
    manufacturer: dict[str, object] = {'name': args.manufacturer, 'url': [args.url]}
    if args.email:
        manufacturer['contact'] = [{'email': args.email}]
    references = [{'type': 'website', 'url': args.url}]
    if url:
        references.append({'type': 'vcs', 'url': url})
        if commit:
            references.append({'type': 'source-distribution', 'url': f'{url}/tree/{commit}', 'comment': f'commit {commit}'})
    product: dict[str, object] = {
        'type': 'operating-system',
        'bom-ref': f'image:{args.name}',
        'supplier': manufacturer,
        'manufacturer': manufacturer,
        'name': args.name,
        'version': args.version,
        'licenses': licenses(PI_GEN_LICENCE),
        'externalReferences': references,
        'properties': properties([('pi-gen:sbom:kind', 'product')] + ([('pi-gen:sbom:commit', commit)] if commit else [])),
    }
    image_owner = Owner(str(product['bom-ref']), manufacturer, args.version, PI_GEN_LICENCE)

    # Components the build stages declared
    declared: dict[str, Owner] = {}
    fragment_refs: set[str] = set()
    referenced: set[str] = set()
    for path in sorted((root / FRAGMENTS).glob('*.json')):
        fragment = Fragment(path, json.loads(path.read_text()))
        if fragment.data.get('name'):
            component = fragment_component(fragment, root)
            ref = sbom.add(component, unknown=bool(fragment.data.get('bom')))
            fragment_refs.add(ref)
            if fragment.data.get('bom'):
                referenced.add(ref)
            owner = Owner(ref, component['manufacturer'], str(component['version']),  # type: ignore[arg-type]
                          str(fragment.data['licence']) if fragment.data.get('licence') else None)
        else:
            owner = image_owner
        for f in fragment.files(root):
            declared[f] = owner

    def static_owner(path: str) -> Owner | None:
        if path in declared:
            return declared[path]
        for candidate in (path, usrmerge_alias(path)):
            if candidate and candidate in owned:
                return deb_owners[owned[candidate].purl]
        if path.startswith('/var/lib/dpkg/info/'):
            package = resolve(path.rsplit('/', 1)[1].rsplit('.', 1)[0], packages, by_name)
            if package:
                return deb_owners[package.purl]
        for pattern, name in GENERATED.items():
            if fnmatch.fnmatch(path, pattern):
                if not by_name.get(name):
                    raise SbomError(f'{path} is generated by {name}, which is not installed: update GENERATED')
                return deb_owners[by_name[name][0].purl]
        return None

    files = list(walk(root))
    for file in files:
        file.owner = static_owner(file.path)
        if file.owner is None and (source := pyc_source(file.path)):
            file.owner = static_owner(source)

    # Copies of files that already have an owner belong to the same one, copies of the pi-gen tree to the image
    by_hash: dict[str, list[File]] = {}
    for file in files:
        if file.owner:
            by_hash.setdefault(file.sha512, []).append(file)
    tree = tree_files(BASE_DIR)
    tree_hashes: dict[Path, str] = {}
    unaccounted: list[str] = []
    for file in files:
        if file.owner:
            continue
        name = file.path.rsplit('/', 1)[1]
        copies = sorted(by_hash.get(file.sha512, []), key=lambda f: (f.path.rsplit('/', 1)[1] != name, f.path))
        if copies:
            file.owner = copies[0].owner
            continue
        size = (root / file.path.lstrip('/')).stat().st_size
        for candidate in sorted(tree.get(size, [])):
            if tree_hashes.setdefault(candidate, sha512_file(candidate)) == file.sha512:
                file.owner = image_owner
                file.source = str(candidate.relative_to(BASE_DIR))
                break
        else:
            unaccounted.append(file.path)
    if unaccounted:
        raise SbomError(f'{len(unaccounted)} executable files or archives belong to no package, no component a stage '
                        'declared and no file of the pi-gen tree:\n  ' + '\n  '.join(unaccounted[:50])
                        + (f'\n  and {len(unaccounted) - 50} more' if len(unaccounted) > 50 else ''))

    # TR-03183-2 leaves the files of a referenced component to the SBOM it refers to
    image_files: set[str] = set()
    file_refs: dict[str, str] = {}
    referenced_files: set[str] = set()
    for file in files:
        assert file.owner is not None
        if file.owner.ref in referenced:
            referenced_files.add(file.path)
            continue
        ref = sbom.add(file_component(file, args.image, git), unknown=True)
        file_refs[file.path] = ref
        if file.owner.ref == image_owner.ref:
            image_files.add(ref)
        else:
            sbom.dependencies[file.owner.ref].add(ref)

    # Packages syft found built into files. Debian packages Python and Java projects as themselves, so
    # those in files dpkg installed are the package that installed them
    for c in syft['components']:
        purl = str(c.get('purl', ''))
        if not purl or purl.startswith(('pkg:deb/', 'pkg:generic/')):
            continue
        locations = syft_locations(c)
        if purl.startswith(('pkg:pypi/', 'pkg:maven/')) and all(p in owned or usrmerge_alias(p) in owned for p in locations):
            continue
        if locations and all(p in referenced_files for p in locations):
            continue
        # The main module or project of a program is the program file itself
        if purl.startswith('pkg:golang/') and c.get('version') == '(devel)':
            continue
        if purl.startswith('pkg:nuget/') and any(p.endswith(f'/{c["name"]}.deps.json') for p in locations):
            continue
        licence = licence_db.of(c)
        if licence is None and purl.startswith('pkg:nuget/'):
            licence = nuget_licence(str(c['name']), str(c['version']), licence_db, warnings)
        component = embedded_component(c, licence)
        if component is None:
            continue
        ref = sbom.add(component, unknown=True)
        # A package with no files of its own, such as a NuGet meta-package, belongs to the package of its manifest
        users = {file_refs[p] for p in locations if p in file_refs} or {owned[p].purl for p in locations if p in owned}
        if not users:
            raise SbomError(f'{purl} was found in {", ".join(locations)}, which no package or executable file accounts for')
        for user in users:
            sbom.dependencies[user].add(ref)

    product_ref = str(product['bom-ref'])
    sbom.dependencies[product_ref] = {p.purl for p in packages.values()} | fragment_refs | image_files
    unlicensed = sorted(str(c['name']) for c in sbom.components.values() if not c.get('licenses') and kind_of(c) not in ('file', 'referenced'))
    if unlicensed:
        warnings.append(f'{len(unlicensed)} components have no known licence: ' + ', '.join(unlicensed[:40])
                        + (f' and {len(unlicensed) - 40} more' if len(unlicensed) > 40 else ''))

    epoch = os.environ.get('SOURCE_DATE_EPOCH')
    timestamp = (datetime.datetime.fromtimestamp(int(epoch), datetime.timezone.utc) if epoch
                 else datetime.datetime.now(datetime.timezone.utc)).strftime('%Y-%m-%dT%H:%M:%SZ')
    tools = [{'type': 'application', 'name': 'pi-gen scripts/sbom.py', 'supplier': manufacturer, 'version': commit or args.version}]
    tools += [{'type': 'application', 'name': t['name'], 'version': t.get('version', '')}
              for t in syft['metadata'].get('tools', {}).get('components', [])]
    refs = sorted(sbom.dependencies)
    bom: dict[str, object] = {
        'metadata': {
            'timestamp': timestamp,
            'lifecycles': [{'phase': 'build'}],
            'tools': {'components': tools},
            'manufacturer': manufacturer,
            'supplier': manufacturer,
            'component': product,
        },
        'components': [sbom.components[ref] for ref in sorted(sbom.components)],
        'dependencies': [{'ref': ref, 'dependsOn': sorted(sbom.dependencies[ref])} for ref in refs],
        # Every executable file and archive belongs to a component, so the image, its packages and the
        # components of the stages are complete, except referenced ones, whose own SBOMs enumerate them.
        # What files have built into them is not analysed beyond what syft finds.
        'compositions': [{'aggregate': 'complete', 'dependencies': [r for r in refs if r not in sbom.unknown]},
                         {'aggregate': 'unknown', 'dependencies': sorted(sbom.unknown)}],
    }
    serial = uuid.uuid5(uuid.NAMESPACE_URL, hashlib.sha256(json.dumps(bom, sort_keys=True).encode()).hexdigest())
    return {'$schema': f'http://cyclonedx.org/schema/bom-{CYCLONEDX}.schema.json', 'bomFormat': 'CycloneDX',
            'specVersion': CYCLONEDX, 'serialNumber': f'urn:uuid:{serial}', 'version': 1} | bom


# Checks


BSI_VALUES = {'bsi:component:executable': {'executable', 'non-executable'},
              'bsi:component:archive': {'archive', 'no archive'},
              'bsi:component:structured': {'structured', 'unstructured'}}


def tr03183_check(bom: dict[str, object]) -> list[str]:
    """Errors for the fields BSI TR-03183-2 (version 2.1) requires, which the CycloneDX schema leaves
    optional. Files are fully described; the image, packages and declared or embedded components are
    logical components, which need no filename, hash or file properties. A missing licence is a gap
    in what is known and reported as a warning."""
    errors: list[str] = []
    metadata: dict[str, object] = bom['metadata']  # type: ignore[assignment]
    components: list[dict[str, object]] = [metadata['component']] + bom['components']  # type: ignore[operator]

    def has_contact(entity: object) -> bool:
        e: dict[str, object] = entity or {}  # type: ignore[assignment]
        return bool(e.get('url')) or any(c.get('email') for c in e.get('contact', []))  # type: ignore[union-attr, attr-defined]

    if not metadata.get('timestamp'):
        errors.append('the SBOM has no timestamp')
    if not has_contact(metadata.get('manufacturer')):
        errors.append('the SBOM has no creator with a URL or email address (metadata.manufacturer)')
    dependencies = {d['ref'] for d in bom['dependencies']}  # type: ignore[index, union-attr]
    stated = {ref for c in bom['compositions'] for ref in c['dependencies']}  # type: ignore[union-attr, index]
    for c in components:
        props = {p['name']: p['value'] for p in c.get('properties', [])}  # type: ignore[union-attr, index]
        missing = [f for f in ('name', 'version') if not c.get(f)]
        if not has_contact(c.get('manufacturer')):
            missing.append('creator with a URL or email address (manufacturer)')
        if kind_of(c) == 'file':
            if not props.get('bsi:component:filename'):
                missing.append('bsi:component:filename')
            missing += [f'{name} ({" or ".join(sorted(allowed))})' for name, allowed in BSI_VALUES.items() if props.get(name) not in allowed]
            hashes = [h for r in c.get('externalReferences', []) if r['type'] == 'distribution' for h in r.get('hashes', [])]  # type: ignore[union-attr, index]
            if not any(h['alg'] == 'SHA-512' for h in hashes):
                missing.append('SHA-512 hash on a distribution reference')
        if kind_of(c) == 'referenced' and not any(r['type'] == 'bom' for r in c.get('externalReferences', [])):  # type: ignore[union-attr, index]
            missing.append('reference to its SBOM')
        if kind_of(c) is None:
            missing.append('pi-gen:sbom:kind')
        if c['bom-ref'] not in dependencies:
            missing.append('entry in dependencies')
        if c['bom-ref'] not in stated:
            missing.append('composition saying whether its dependencies are complete')
        if missing:
            errors.append(f'{c["bom-ref"]} has no ' + ', '.join(missing))
    return errors


def validate(path: Path) -> None:
    """Checks an SBOM against the CycloneDX schema with cyclonedx-cli"""
    if shutil.which('cyclonedx') is None:
        raise SbomError('cyclonedx (cyclonedx-cli) is not installed')
    result = subprocess.run(['cyclonedx', 'validate', '--input-file', str(path), '--input-format', 'json',
                             '--input-version', f'v{CYCLONEDX.replace(".", "_")}', '--fail-on-errors'], capture_output=True, text=True)
    if result.returncode != 0:
        raise SbomError(f'{path.name} is not valid CycloneDX {CYCLONEDX}:\n' + (result.stdout + result.stderr).strip()[-4000:])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('root', type=Path, help='root filesystem of the image, with its boot partition mounted')
    parser.add_argument('syft', type=Path, help='CycloneDX JSON SBOM syft wrote for the root filesystem')
    parser.add_argument('output', type=Path, help='file to write the SBOM to')
    parser.add_argument('--name', required=True, help='name of the image')
    parser.add_argument('--version', required=True, help='version of the image')
    parser.add_argument('--image', required=True, help='file name of the image')
    parser.add_argument('--manufacturer', default='', help='name of the image manufacturer, SBOM_MANUFACTURER_NAME')
    parser.add_argument('--url', default='', help='website of the image manufacturer, SBOM_MANUFACTURER_URL')
    parser.add_argument('--email', default='', help='email address of the image manufacturer, SBOM_MANUFACTURER_EMAIL')
    parser.add_argument('--no-validate', action='store_true', help='skip the CycloneDX schema validation')
    args = parser.parse_args()

    try:
        if not args.manufacturer or not args.url:
            raise SbomError('set SBOM_MANUFACTURER_NAME and SBOM_MANUFACTURER_URL in the config file')
        warnings: list[str] = []
        bom = generate(args, warnings)
        args.output.write_text(json.dumps(bom, separators=(',', ':')) + '\n')
        if errors := tr03183_check(bom):
            raise SbomError(f'{args.output.name} does not meet BSI TR-03183-2:\n  ' + '\n  '.join(errors[:50]))
        if not args.no_validate:
            validate(args.output)
        for warning in warnings:
            print(f'warning: {warning}', file=sys.stderr)
        print(f'Wrote {args.output} with {len(bom["components"])} components')  # type: ignore[arg-type]
    except SbomError as e:
        print(f'error: {e}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
