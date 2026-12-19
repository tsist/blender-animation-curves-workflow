# SPDX-License-Identifier: GPL-3.0-or-later
"""Build the add-on and companion skill from a committed Git tree."""
from __future__ import annotations

import argparse
import hashlib
import io
import platform
from pathlib import Path
import subprocess
import tarfile
import tempfile
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]
ADDON = 'animation_curves_workflow_addon'
SKILL = 'skills/blender-animation-workflow'
NATIVE = 'fullbody_pose/_native'


def snapshot(tree, directory):
    # Worktree files on Windows may use CRLF. Package the exact Git blobs.
    raw = subprocess.check_output([
        'git', '-c', 'core.autocrlf=false', '-c', 'core.eol=lf',
        'archive', '--format=tar', tree, '--', directory
    ], cwd=ROOT)
    files = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode='r:') as archive:
        for member in archive:
            if member.isdir():
                continue
            if not member.isfile() or not member.name.startswith(directory + '/'):
                raise ValueError(f'Unexpected member {member.name}')
            name = member.name if directory == SKILL else member.name[len(directory) + 1:]
            files[name] = archive.extractfile(member).read()
    return files


def linux_native(addon, cc):
    """Build baseline x86-64 ELF from the exact same Git snapshot as the add-on."""
    if platform.system() != 'Linux' or platform.machine() != 'x86_64':
        raise ValueError('--linux-x64 requires a Linux x86-64 build machine')
    with tempfile.TemporaryDirectory(prefix='animation-native-') as directory:
        native = Path(directory) / NATIVE
        for name, data in addon.items():
            if name.startswith(NATIVE + '/') and name.endswith(('.c', '.h')):
                target = Path(directory) / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
        daqp = native / 'vendor' / 'daqp'
        sources = sorted((daqp / 'src').glob('*.c'))
        if not sources:
            raise ValueError('Missing vendored DAQP sources')
        elf = native / 'libfbik_kernel_linux64.so'
        subprocess.run([cc, '-std=c99', '-O3', '-march=x86-64', '-fno-math-errno',
                        '-fPIC', '-shared', '-Wl,--no-undefined', '-I', str(daqp / 'include'),
                        str(native / 'fbik_kernel.c'), *map(str, sources), '-lm',
                        '-o', str(elf)], check=True)
        data = elf.read_bytes()
        if data[:6] != b'\x7fELF\x02\x01' or data[16:20] != b'\x03\x00\x3e\x00':
            raise ValueError('Expected the solver to be an x86-64 ELF shared library')
    for name in tuple(addon):
        if name.startswith(NATIVE + '/') and name.endswith(('.dll', '.dylib', '.so')):
            del addon[name]
    addon[NATIVE + '/' + elf.name] = data
    manifest = addon['blender_manifest.toml'].decode()
    if 'platforms' in tomllib.loads(manifest):
        raise ValueError('Review existing manifest platforms before adding a Linux archive')
    addon['blender_manifest.toml'] = (manifest.rstrip() + '\nplatforms = ["linux-x64"]\n').encode()


def build(output, tree='HEAD', *, linux_x64=False, cc='cc'):
    addon = snapshot(tree, ADDON)
    skill = snapshot(tree, SKILL)
    version = tomllib.loads(addon['blender_manifest.toml'].decode())['version']
    if '__init__.py' not in addon or SKILL + '/SKILL.md' not in skill:
        raise ValueError('Missing entry point')
    if linux_x64:
        linux_native(addon, cc)
    output.mkdir(parents=True, exist_ok=False)
    sums = []
    for prefix, contents in [('animation-linux-x64' if linux_x64 else 'animation', addon),
                             ('blender-animation-workflow-skill', skill)]:
        target = output / f'{prefix}-{version}.zip'
        with zipfile.ZipFile(target, 'x') as archive:
            for name, data in sorted(contents.items()):
                archive.writestr(zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED)
        sums.append(f'{hashlib.sha256(target.read_bytes()).hexdigest()}  {target.name}')
    (output / 'SHA256SUMS').write_text('\n'.join(sums) + '\n', encoding='ascii', newline='\n')
    print('\n'.join(sums))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'dist')
    parser.add_argument('--linux-x64', action='store_true', help='Build the native Linux x86-64 add-on')
    parser.add_argument('--cc', default='cc', help='C compiler for --linux-x64 (GCC-compatible)')
    args = parser.parse_args()
    build(args.output, linux_x64=args.linux_x64, cc=args.cc)
