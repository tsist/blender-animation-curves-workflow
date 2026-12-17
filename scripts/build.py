# SPDX-License-Identifier: GPL-3.0-or-later
"""Build the add-on and companion skill from a committed Git tree."""
from __future__ import annotations

import argparse
import hashlib
import io
from pathlib import Path
import subprocess
import tarfile
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]
ADDON = 'animation_curves_workflow_addon'
SKILL = 'skills/blender-animation-workflow'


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


def build(output, tree='HEAD'):
    addon = snapshot(tree, ADDON)
    skill = snapshot(tree, SKILL)
    version = tomllib.loads(addon['blender_manifest.toml'].decode())['version']
    if '__init__.py' not in addon or SKILL + '/SKILL.md' not in skill:
        raise ValueError('Missing entry point')
    output.mkdir(parents=True, exist_ok=False)
    sums = []
    for prefix, contents in [('animation', addon), ('blender-animation-workflow-skill', skill)]:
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
    build(parser.parse_args().output)
