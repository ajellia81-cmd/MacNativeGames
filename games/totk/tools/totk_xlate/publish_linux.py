#!/usr/bin/env python3
"""Build the pinned shader translator for off-device Linux preparation."""

import argparse
import ast
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]


def run(args, **options):
    return subprocess.run(args, check=True, **options)


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def spirv_settings():
    names = {'SPIRV_CROSS', 'SPIRV_CROSS_SOURCES', 'SPIRV_CROSS_FLAGS'}
    settings = {node.targets[0].id: ast.literal_eval(node.value)
                for node in ast.parse((REPO / 'build_app.py').read_text()).body
                if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id in names}
    flags = list(settings['SPIRV_CROSS_FLAGS'])
    architecture = flags.index('-arch')
    del flags[architecture:architecture + 2]
    return (*settings['SPIRV_CROSS'], settings['SPIRV_CROSS_SOURCES'], flags)


def build_cross(args, work, output):
    url, expected, files, flags = spirv_settings()
    src = args.spirv_source
    if src is None:
        src = work / 'spirv-cross'
        src.mkdir()
        run(['git', 'init', '-q', src])
        run(['git', '-C', src, 'fetch', '-q', '--depth', '1', url, expected])
        run(['git', '-C', src, 'checkout', '-q', 'FETCH_HEAD'])
    head = run(['git', '-C', src, 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
    if head != expected or run(['git', '-C', src, 'status', '--porcelain'], capture_output=True, text=True).stdout:
        raise ValueError('Expected unchanged pinned SPIRV-Cross sources')
    objects = work / 'obj'
    objects.mkdir()

    def compile_source(name):
        target = objects / (name + '.o')
        run([args.cxx, *flags, '-c', src / name, '-o', target])
        return target

    with ThreadPoolExecutor(args.jobs) as pool:
        built = list(pool.map(compile_source, files))
    run([args.cxx, *built, '-o', output / 'spirv-cross'])


def build_service(args, work, output):
    vendor = work / 'ryujinx-src'
    shutil.copytree(REPO / 'vendor/ryujinx', vendor, ignore=shutil.ignore_patterns('bin', 'obj'))
    for patch in sorted((HERE / 'patches').glob('*.patch')):
        with patch.open('rb') as source:
            run(['patch', '-s', '-p1', '--forward', '-d', vendor], stdin=source)
    src = work / 'xlate'
    src.mkdir()
    project = src / 'totk_xlate.csproj'
    for file in [*HERE.glob('*.cs'), HERE / project.name]:
        shutil.copyfile(file, src / file.name)

    dlls = output / 'managed'
    common = ['-m:1', '-p:BuildInParallel=false', f'-p:RyuSrc={vendor}']
    config = ['--configfile', args.nuget_config] if args.nuget_config else []
    run([args.dotnet, 'restore', project, '-p:RestoreUseStaticGraphEvaluation=true', *common, *config])
    run([args.dotnet, 'publish', project, '-c', 'Release', '--no-restore', '--self-contained', 'false',
         '-o', dlls, *common])
    # The seed cache hashes this launcher. Include the managed dependency
    # payloads and SDK version so it cannot reuse results from older code.
    fingerprints = ''.join(f'# {path.name} {digest(path)}\n' for path in sorted(dlls.iterdir()) if path.is_file())
    sdk = run([args.dotnet, '--version'], text=True, capture_output=True).stdout.strip()
    launcher = output / 'totk_xlate'
    launcher.write_text(
        '#!/bin/sh\nset -eu\n' + f'# .NET SDK {sdk}\n' + fingerprints +
        'export TOTK_XLATE_SPIRV_CROSS=process\n'
        'folder=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)\n'
        f'exec {shlex.quote(str(args.dotnet))} "$folder/managed/totk_xlate.dll" "$@"\n'
    )
    launcher.chmod(0o700)


def smoke(output, work):
    # A synthetic Maxwell compute block with unconditional EXIT instructions.
    code = work / 'synthetic-compute.bin'
    code.write_bytes(struct.pack('<4Q', 0, *([0xe30000000007000f] * 3)))
    translated = work / 'smoke'
    request = dict(variant='fixture-compute', stage='cs', code=str(code), c1='', local=[1, 1, 1],
                   tex={}, img={}, attr={}, fout={})
    reply = run([output / 'totk_xlate', '--service', '--spirv-cross', output / 'spirv-cross',
                 '--out', translated, '--chain', 'fixture'],
                input=json.dumps(request) + '\n', capture_output=True, text=True, timeout=30)
    metal = translated / 'fixture-compute_b.metal'
    reflection = translated / 'fixture-compute_b.json'
    if not json.loads(reply.stdout).get('ok') or 'kernel void' not in metal.read_text():
        raise RuntimeError('Synthetic Linux translator smoke test failed')
    if json.loads(reflection.read_text()).get('stage') != 'cs':
        raise RuntimeError('Synthetic Linux compute shader reflection failed')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path, help='new directory for the local translator and SPIRV-Cross')
    parser.add_argument('--dotnet', type=Path, default=shutil.which('dotnet'))
    parser.add_argument('--cxx', default='c++')
    parser.add_argument('--jobs', type=int, default=3)
    parser.add_argument('--nuget-config', type=Path)
    parser.add_argument('--spirv-source', type=Path, help='optional clean checkout of the pinned public source')
    args = parser.parse_args()
    if sys.platform != 'linux' or args.dotnet is None or args.jobs < 1:
        parser.error('requires Linux, a .NET 10 SDK and a positive job count')
    args.dotnet = Path(args.dotnet).resolve(strict=True)
    output = args.output.resolve()
    if output.exists():
        parser.error('output must be a new directory')
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix='totk-xlate-', dir=output.parent) as temporary:
        work = Path(temporary)
        prepared = work / 'output'
        prepared.mkdir()
        build_service(args, work, prepared)
        build_cross(args, work, prepared)
        smoke(prepared, work)
        if output.exists():
            raise FileExistsError(output)
        prepared.rename(output)
    print('Synthetic Linux shader translation passed. Tools: ' + str(output))


if __name__ == '__main__':
    main()
