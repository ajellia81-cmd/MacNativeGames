#!/usr/bin/env python3
"""Merge a base XCI/NSP and an update NSP with the pinned hactool BKTR reader.

Temporary common-ticket keys are private files, never arguments or log output.
The caller additionally verifies the resulting image against its known version hash.
"""
import argparse
from contextlib import contextmanager, nullcontext, suppress
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
from threading import Thread
from extract_exefs import (load_keys, container_entries, common_tickets, nca_inventory,
                           program_nca, record_offset, require)
from extract_romfs import index_romfs
from romfs_stream import scan, select
from romfs_shader_selection import DICTIONARY_PACK, SCHEMA, required_locator_files, scan_shader_candidates
from split_7z_reader import RangeVolumeSource, Split7zMember
from release_volume_reader import BLOCK as RELEASE_BLOCK, ReleaseVolumeReader

# Some keys files hold these as 17 bytes: the 16-byte source plus a trailing NUL.
# hactool exits unless the value is exactly 16 bytes, before any BKTR check.
_NUL_PADDED_KEK_SOURCE = re.compile(r'(?:mariko_)?master_kek_source_[0-9a-f]{2}\Z')


def copy_range(source, offset, size, target):
    with source.open('rb') as src, target.open('wb') as dst:
        src.seek(offset)
        while size:
            data = src.read(min(size, 8 << 20))
            require(bool(data), 'Truncated NCA')
            dst.write(data)
            size -= len(data)


def hactool_prod_keys(source, target):
    """Copy prod.keys for hactool. The caller's file is left unchanged.

    hactool knows no comments: it reads the rest of a line as the value, so a trailing `# note` makes it exit. The copy
    keeps only the `name = value` lines, read the way load_keys reads them (comments dropped, spaces trimmed).
    A trailing NUL on master_kek_source / mariko_master_kek_source is dropped. Any other length is rejected
    without recording the key bytes.
    """
    lines = []
    for number, line in enumerate(Path(source).read_text().splitlines(), 1):
        body = line.split('#', 1)[0]
        if '=' not in body:
            continue
        name, value = (part.strip() for part in body.split('=', 1))
        if _NUL_PADDED_KEK_SOURCE.fullmatch(name.lower()) is not None:
            require(re.fullmatch(r'[0-9a-fA-F]+', value) is not None, f'Invalid key encoding at line {number}')
            if len(value) == 34 and value[-2:].lower() == '00':
                value = value[:32]
            require(len(value) == 32, f'{name.lower()} must be 16 bytes')
        lines.append(f'{name} = {value}')
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write('\n'.join(lines) + ('\n' if lines else ''))


def check_merge_log(code, log, failure_log):
    # hactool also verifies the NCA's fixed-key and NPDM signatures, which need Nintendo's public keys:
    # without them it always prints those two lines as (FAIL). They are not data failures; the six IVFC
    # levels and the image SHA-256 recorded below decide whether the merge worked.
    unsigned = re.compile(r'\s*(?:Fixed-Key Signature|NPDM Signature) \(FAIL\)')
    checked = '\n'.join(line for line in log.splitlines() if not unsigned.match(line))
    if code or re.search(r'\(FAIL\)|\(INVALID\)|Failed to|Error:', checked):
        # hactool repeats a key it cannot parse ("Key (<value>) must be 32 hex digits!"): keep no long hex in the log
        failure_log.write_text(re.sub(r'[0-9A-Fa-f]{32,}', '<hex removed>', log))
    require(code == 0 and not re.search(r'\(FAIL\)|\(INVALID\)|Failed to|Error:', checked), 'BKTR verification failed')
    require(all(re.search(rf'Level {i} \(GOOD\)', log) for i in range(6)), 'Missing verified IVFC levels')


@contextmanager
def base_bridge(reader, start, size, environment):
    """Serve the native process's bounded reads on an inherited, local socketpair."""
    if reader is None:
        yield environment, ()
        return
    require(0 <= start < start + size <= reader.size, 'Base range outside split member')
    errors = []
    pair = socket.socketpair()
    with pair[0] as server, pair[1] as client:
        def serve():
            with server.makefile('rb') as requests:
                try:
                    while request := requests.read(16):
                        if len(request) != 16:
                            raise OSError('Truncated native read request')
                        offset, length = struct.unpack('<QQ', request)
                        if not 0 < length <= 1 << 20 or not start <= offset <= offset + length <= start + size:
                            raise OSError('Native read outside base range')
                        reader.seek(offset)
                        data = reader.read(length)
                        if len(data) != length:
                            raise OSError('Short native base read')
                        server.sendall(b'\x00' + data)
                except (OSError, ValueError) as error:
                    errors.append(error)
                    with suppress(OSError):
                        server.shutdown(socket.SHUT_RDWR)
        worker = Thread(target=serve)
        worker.start()
        try:
            yield dict(environment, MNG_BASE_RANGE_FD=str(client.fileno())), (client.fileno(),)
        finally:
            client.close()
            worker.join()
        if errors:
            raise OSError('Split base input bridge failed') from errors[0]


def pipe_merge(command, environment, log_path, failure_log, read, inherited=()):
    with log_path.open('w') as log:
        reader, writer = os.pipe()
        with os.fdopen(reader, 'rb') as stream, os.fdopen(writer, 'wb') as sink:
            arguments = [argument.replace('{section_output}', f'/proc/self/fd/{writer}') for argument in command]
            with subprocess.Popen(arguments, env=environment, stdout=log, stderr=subprocess.STDOUT,
                                  pass_fds=(writer, *inherited)) as child:
                sink.close()
                try:
                    value = read(stream)
                except BaseException:
                    child.kill()
                    raise
                code = child.wait()
    check_merge_log(code, log_path.read_text(), failure_log)
    return value


def report_range_cost(phase, reader, before, started):
    after = reader.transfer_counts()
    if after is not None:
        counts = {name: count - before.get(name, 0) for name, count in after.items()}
        print(json.dumps(dict(phase=phase, seconds=round(time.monotonic() - started, 3), **counts)),
              file=sys.stderr, flush=True)


def merge(base, update, keys_path, hactool, output, *, base_romfs=None,
          stream_selection=None, expected_size=None, expected_hash=None, base_reader=None, shader_list=None):
    require(not output.exists(), 'Output exists')
    require(shader_list is None or stream_selection is not None, 'Shader scan requires stream selection')
    if stream_selection is not None:
        require(sys.platform == 'linux', 'Stream merge needs Linux /proc/self/fd')
        require(isinstance(stream_selection, list) and all(isinstance(name, str) for name in stream_selection),
                'Expected a JSON array of RomFS paths')
        require(expected_size is not None and expected_size >= 80 and
                re.fullmatch(r'[a-f0-9]{64}', expected_hash or '') is not None,
                'Stream merge requires a trusted size and SHA-256')
    require(base_reader is None or (stream_selection is not None and base_romfs is None),
            'A split base requires Linux stream selection and no pre-extracted base image')
    keys = load_keys(keys_path)
    inputs = []
    tickets = {}
    sources = ((update, True),) if base_romfs else ((base, False), (update, True))
    for source, is_update in sources:
        streamed = base_reader if not is_update else None
        input_file = nullcontext(streamed) if streamed is not None else source.open('rb')
        size = streamed.size if streamed is not None else source.stat().st_size
        with input_file as f:
            kind, entries = container_entries(f, size)
            require(not is_update or kind == 'nsp', 'Update must be an NSP')
            found = common_tickets(f, entries)
            for rights, key in found.items():
                require(rights not in tickets or tickets[rights] == key, 'Conflicting common tickets')
                tickets[rights] = key
            record, header = program_nca(nca_inventory(f, entries, keys), update=is_update)
            rights = header[0x230:0x240]
            require(rights == bytes(16) or rights in tickets, 'Missing common ticket')
            inputs.append((source, record, header))
    sections = [i for i in range(4) if inputs[-1][2][0x400+i*512+4] == 4]
    require(len(sections) == 1, 'Expected one BKTR section')
    output.parent.mkdir(parents=True, exist_ok=True)
    update_size = inputs[-1][1]['size']
    if stream_selection is None:
        require(shutil.disk_usage(output.parent).free > update_size + 18*(1 << 30),
                'Need about 19 GiB free for the temporary update NCA and merged image')
    else:
        require(shutil.disk_usage(output.parent).free > update_size,
                'Not enough space to stage the temporary update NCA')
    failure_log = output.parent / (output.name + '-failure.log')
    if base_romfs:
        require(Path(base_romfs).is_file(), 'Previous-version RomFS is missing')
    with tempfile.TemporaryDirectory(prefix='update-merge-', dir=output.parent) as tmp:
        tmp = Path(tmp)
        keyfile = tmp/'title.keys'
        fd = os.open(keyfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as f:
            for rights, key in tickets.items():
                f.write(f'{rights.hex()} = {key.hex()}\n')
        source, record, _ = inputs[-1]
        copy_range(source, record_offset(record), record['size'], tmp/'update.nca')
        result = tmp/'result'
        result.mkdir()
        base_arg = '--baseromfs='+str(Path(base_romfs).resolve()) if base_romfs else '--basenca='+str(base.resolve())
        environment = dict(os.environ, MNG_TITLE_KEYS=str(keyfile))
        environment.pop('MNG_BASE_RANGE_FD', None)
        environment.pop('MNG_BASE_RANGE_OFFSET', None); environment.pop('MNG_BASE_RANGE_SIZE', None)
        if not base_romfs:
            environment.update(MNG_BASE_RANGE_OFFSET=str(record_offset(inputs[0][1])),
                               MNG_BASE_RANGE_SIZE=str(inputs[0][1]['size']))
        hactool_keys = tmp/'hactool.keys'
        hactool_prod_keys(keys_path, hactool_keys)
        command = [str(hactool.resolve()), '-x', '-y', '--disablekeywarns', '--suppresskeys',
                   '-k', str(hactool_keys.resolve()), base_arg,
                   f'--section{sections[0]}=' + '{section_output}', str(tmp/'update.nca')]
        if stream_selection is None:
            image = result / 'romfs.bin'
            arguments = [argument.replace('{section_output}', str(image)) for argument in command]
            with (result/'merge.log').open('w') as log:
                code = subprocess.run(arguments, env=environment, stdout=log, stderr=subprocess.STDOUT).returncode
            check_merge_log(code, (result/'merge.log').read_text(), failure_log)
            with image.open('rb') as f:
                digest = hashlib.file_digest(f, 'sha256').hexdigest()
            files = index_romfs(image)
            size = image.stat().st_size
        else:
            # Output stays inside the temporary directory until the entire
            # stream, both IVFC checks and the selected payloads are verified.
            def stream_pass(name, read):
                _, base_record, _ = inputs[0]
                started = time.monotonic()
                before = base_reader.transfer_counts() if isinstance(base_reader, Split7zMember) else None
                try:
                    with base_bridge(base_reader, record_offset(base_record), base_record['size'], environment) as (env, fds):
                        return pipe_merge(command, env, tmp/name, failure_log, read, fds)
                finally:
                    if before is not None:
                        report_range_cost(name.removesuffix('.log'), base_reader, before, started)

            files = stream_pass('index-merge.log', lambda stream: scan(stream, expected_size, expected_hash))
            names = set(stream_selection)
            lookup = {row['path']: row['size'] for row in files}
            require(len(names) == len(stream_selection) and names <= lookup.keys(),
                    'Duplicate or missing selected file')
            if shader_list is not None:
                candidates = stream_pass('shader-merge.log',
                                          lambda stream: scan_shader_candidates(stream, expected_size, expected_hash, files))
                names.update(candidates)
                list_digest = hashlib.sha256(shader_list.read_bytes()).hexdigest()
                names.update(required_locator_files(shader_list, lookup))
                require(hashlib.sha256(shader_list.read_bytes()).hexdigest() == list_digest,
                        'Shader list changed while resolving locators')
                require(DICTIONARY_PACK in lookup, 'Missing shader dictionary pack')
                names.add(DICTIONARY_PACK)
            selected_size = sum(lookup[name] for name in names)
            free = shutil.disk_usage(result).free
            require(free > selected_size, f'Selected files require {selected_size} bytes, {free} bytes available')
            if names:
                stream_pass('selection-merge.log',
                            lambda stream: select(stream, expected_size, expected_hash, files, sorted(names), result/'files'))
            size, digest = expected_size, expected_hash
        report = dict(status='pass', romfs_size=size, romfs_sha256=digest,
                      files=files, integrity='BKTR merge; all six IVFC levels verified')
        if stream_selection is not None:
            report['romfs_layout'] = 'selected-files'
            selected_sha256 = {}
            for name in sorted(names):
                with (result / 'files' / name).open('rb') as selected:
                    selected_sha256[name] = hashlib.file_digest(selected, 'sha256').hexdigest()
            report['selected_sha256'] = selected_sha256
            report['selected_bytes'] = selected_size
            if shader_list is not None:
                report['shader_selection'] = dict(schema=SCHEMA, candidates=sorted(candidates),
                                                  shader_list_sha256=list_digest)
        (result/'index.json').write_text(json.dumps(report, indent=2)+'\n')
        result.rename(output)
    print(json.dumps(dict(status='pass', files=len(files), sha256=digest)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('base', type=Path)
    parser.add_argument('update', type=Path)
    parser.add_argument('--keys', required=True, type=Path)
    parser.add_argument('--hactool', required=True, type=Path)
    parser.add_argument('--base-romfs', type=Path, help='full decrypted base IVFC section, including hash levels (not a raw RomFS image)')
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--stream-selection', type=Path, help='JSON array of file paths to retain, or [] to index only (Linux)')
    parser.add_argument('--shader-selection', type=Path, metavar='SHADER_LIST',
                        help='add all TOTK shader candidates and locator sources to the verified selection')
    parser.add_argument('--expected-size', type=int, help='trusted byte size of the entire merged RomFS')
    parser.add_argument('--expected-sha256', help='trusted SHA-256 of the entire merged RomFS')
    parser.add_argument('--base-7z-member', help='exact member name in a local split archive (base is the first volume)')
    parser.add_argument('--base-7z-size', type=int, help='trusted decoded byte size of the base archive member')
    parser.add_argument('--base-7z-volume', action='append', type=Path, default=[], help='each additional local volume in order')
    parser.add_argument('--base-7z-release-manifest', type=Path,
                        help='private scoped release manifest; use - as the base argument')
    args = parser.parse_args()
    selection = json.loads(args.stream_selection.read_text()) if args.stream_selection is not None else None
    if args.stream_selection is not None and selection is None:
        parser.error('--stream-selection must contain a JSON array')
    if args.shader_selection is not None and selection is None:
        parser.error('--shader-selection requires --stream-selection')
    remote = args.base_7z_release_manifest
    started = time.monotonic()
    if remote is not None and ('GITHUB_ACTIONS' in os.environ or args.base != Path('-') or args.base_7z_volume):
        parser.error('private release input needs - and is available only outside GitHub Actions')
    using_archive = bool(args.base_7z_member or args.base_7z_size is not None or args.base_7z_volume or remote)
    if using_archive and (not args.base_7z_member or args.base_7z_size is None or args.base_7z_size < 80
                          or selection is None or args.base_romfs is not None or sys.platform != 'linux'):
        parser.error('split input requires a member, size and Linux stream selection')
    if remote is not None:
        if (not isinstance(selection, list) or not all(isinstance(name, str) for name in selection)
                or args.expected_size is None or args.expected_size < 80
                or not re.fullmatch(r'[a-f0-9]{64}', args.expected_sha256 or '')):
            parser.error('private release input requires a trusted RomFS size, SHA-256 and selection')
        token = os.environ.pop('TOTK_INPUT_INSTALLATION_TOKEN', None)
        if not token:
            parser.error('private release input needs the scoped installation token')
        try:
            with remote.open('rb') as manifest:
                raw = manifest.read((128 << 10) + 1)
            if len(raw) > (128 << 10):
                raise ValueError('Oversized private manifest')
            config = json.loads(raw)
            if not isinstance(config, dict):
                raise ValueError('Invalid private manifest')
            transport = ReleaseVolumeReader(config, token)
            ranges = RangeVolumeSource(transport.sizes, transport.read_range, RELEASE_BLOCK)
            base = Split7zMember([], args.base_7z_member, args.base_7z_size, source=ranges)
        except (OSError, ValueError, KeyError, TypeError):
            parser.exit(1, 'Private split-volume setup failed; no local archive was written.\n')
    elif using_archive:
        base = Split7zMember([args.base, *args.base_7z_volume], args.base_7z_member, args.base_7z_size)
    else:
        base = nullcontext(None)
    try:
        with base as reader:
            merge(args.base, args.update, args.keys, args.hactool, args.output, base_romfs=args.base_romfs,
                  stream_selection=selection, expected_size=args.expected_size, expected_hash=args.expected_sha256,
                  base_reader=reader, shader_list=args.shader_selection)
    finally:
        if remote is not None:
            report_range_cost('total', base, {}, started)


if __name__ == '__main__':
    main()
