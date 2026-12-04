#!/usr/bin/env python3
"""Prepare the v1.4.3 iOS bundle tree on private Linux after verified selection."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_app as build

VERSION = 'v143'


def prepare(work, romfs_update, keys, firmware, tools):
    # The extractor has already run on this volume. Leave its verified files
    # in place instead of making a second copy on the private work disk.
    source_work = work / 'source-work'
    selection = source_work / 'totk' / f'extracted/{VERSION}/romfs'
    listing = json.loads((selection / 'index.json').read_text())
    expected = build.VERSIONS[VERSION]['romfs']
    shader_list = build.GAME / 'assets/shader_list.tsv'
    list_hash = hashlib.sha256(shader_list.read_bytes()).hexdigest()
    if ((listing.get('status'), listing.get('romfs_layout'), listing.get('integrity'),
         listing.get('romfs_size'), listing.get('romfs_sha256')) !=
        ('pass', 'selected-files', 'BKTR merge; all six IVFC levels verified', expected['size'], expected['sha256'])
        or listing.get('shader_selection', {}).get('shader_list_sha256') != list_hash
        or not isinstance(listing.get('selected_sha256'), dict)
        or any(selection.glob('romfs.bin*'))):
        raise ValueError('Expected a verified 1.4.3 streamed RomFS and production shader selection')
    translator, cross = tools / 'totk_xlate', tools / 'spirv-cross'
    if not (translator.is_file() and cross.is_file() and os.access(translator, os.X_OK) and os.access(cross, os.X_OK)):
        raise ValueError('Expected the locally built Linux shader tools')
    logs = work / 'logs'
    logs.mkdir(exist_ok=True)
    tree = build.prepare_work(source_work, Path(sys.executable), logs)
    if tree.resolve() != selection.parents[2].resolve():
        raise ValueError('The prepared tree and authenticated selection do not match')
    version, update = build.identify_update(tree, romfs_update, keys, logs)
    if version != VERSION:
        raise ValueError('Expected the verified 1.4.3 NSP')
    env = os.environ.copy()
    build.step_code(tree, update, keys, env, logs, version=version)
    build.step_data(tree, None, keys, logs, firmware=firmware, update=True)
    build.step_update_overlays(tree, logs, version=version)
    build.make_game_data(tree, version, logs, env)
    build.run([tree / '.venv/bin/python', 'scripts/prepare_shader_seed.py', '--version', version,
               '--romfs', selection, '--modules', tree / f'rewritten/{version}', '--shader-list', shader_list,
               '--translator', translator, '--spirv-cross', cross, '--output', tree / f'build/shader-seed/{version}'],
              logs / 'prepare-shader-seed.log', cwd=tree)
    return tree


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('work', 'update', 'keys', 'firmware', 'tools'):
        parser.add_argument('--' + name, type=lambda value: Path(value).resolve(), required=True)
    args = parser.parse_args()
    if sys.platform != 'linux' or 'GITHUB_ACTIONS' in os.environ:
        parser.error('the preparation command is for private Linux outside GitHub Actions')
    os.umask(0o077)
    prepare(args.work, args.update, args.keys, args.firmware, args.tools)
    print('Prepared the private iOS bundle tree.')


if __name__ == '__main__':
    try:
        main()
    except Exception:
        print('Private Linux preparation failed. Check logs in the private work directory.', file=sys.stderr)
        sys.exit(1)
