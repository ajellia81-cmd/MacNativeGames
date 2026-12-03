"""Linux-only synthetic split archive comparison; no network or game data."""
import ctypes as C
import hashlib
import json
from pathlib import Path
import random
import struct
import subprocess
import sys
import tempfile

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
if SCRIPTS.is_dir():
    sys.path.insert(0, str(SCRIPTS))
from extract_exefs import container_entries
from split_7z_reader import archive_library, Split7zMember

SIZE = 32 << 20
PART = 2 << 20
P = C.c_void_p


def hfs_table(name, size):
    name = name.encode() + b'\0'
    return b'HFS0' + struct.pack('<IIIQQI', 1, len(name), 0, 0, size, 0) + bytes(44) + name


def create(folder, method):
    lib = archive_library()
    for name, (result, args) in {
        'archive_write_new': (P, []),
        'archive_write_set_format_7zip': (C.c_int, [P]),
        'archive_write_set_format_option': (C.c_int, [P, C.c_char_p, C.c_char_p, C.c_char_p]),
        'archive_write_open_filename': (C.c_int, [P, C.c_char_p]),
        'archive_write_header': (C.c_int, [P, P]),
        'archive_write_data': (C.c_ssize_t, [P, C.c_char_p, C.c_size_t]),
        'archive_write_free': (C.c_int, [P]),
        'archive_entry_new': (P, []),
        'archive_entry_set_pathname': (None, [P, C.c_char_p]),
        'archive_entry_set_filetype': (None, [P, C.c_int]),
        'archive_entry_set_size': (None, [P, C.c_int64]),
        'archive_entry_free': (None, [P]),
    }.items():
        fn = getattr(lib, name)
        fn.restype, fn.argtypes = result, args
    writer = lib.archive_write_new()
    item = lib.archive_entry_new()
    archive = folder / 'archive.7z'
    assert lib.archive_write_set_format_7zip(writer) == 0
    assert lib.archive_write_set_format_option(writer, b'7zip', b'compression', method.encode()) == 0
    assert lib.archive_write_open_filename(writer, bytes(archive)) == 0
    lib.archive_entry_set_pathname(item, b'fixture.bin')
    lib.archive_entry_set_filetype(item, 0o100000)
    lib.archive_entry_set_size(item, SIZE)
    assert lib.archive_write_header(writer, item) == 0
    random_bytes = random.Random(3488)
    with (folder / 'baseline').open('wb') as plain:
        for i in range(SIZE >> 20):
            data = bytearray(random_bytes.randbytes(1 << 20) if i % 2 else bytes([i]) * (1 << 20))
            if i == 0:
                data[0x100:0x104] = b'HEAD'
                data[0x130:0x138] = struct.pack('<Q', 20 << 20)
            if i == 20:
                leaf = hfs_table('fixture.nca', 64)
                head = hfs_table('secure', len(leaf) + 64) + leaf + b'S' * 64
                data[:len(head)] = head
            plain.write(data)
            block = bytes(data)
            assert lib.archive_write_data(writer, block, len(block)) == len(block)
    lib.archive_entry_free(item)
    assert lib.archive_write_free(writer) == 0
    with archive.open('rb') as stream:
        index = 0
        while data := stream.read(PART):
            index += 1
            (folder / f'test.7z.{index:03}').write_bytes(data)
    archive.unlink()


def disk(paths):
    return sum(path.stat().st_blocks * 512 for path in paths)


def check(folder, mode):
    raw = folder / 'baseline'
    volumes = sorted(folder.glob('test.7z.*'))
    assert len(volumes) > 2
    initial_disk = peak = disk(folder.iterdir())
    with raw.open('rb') as baseline, Split7zMember(volumes, 'fixture.bin', SIZE) as reader:
        if mode == 'sequential':
            current = hashlib.sha256()
            expected = hashlib.sha256()
            while data := reader.read(256 << 10):
                current.update(data)
                expected.update(baseline.read(len(data)))
                peak = max(peak, disk(folder.iterdir()))
            assert current.digest() == expected.digest()
            assert reader.restarts == 0 and reader.decoded_bytes == SIZE
        else:
            assert container_entries(reader, SIZE) == container_entries(baseline, SIZE)
            for offset in (29 << 20, (29 << 20) + 400, (29 << 20) - 32, 4 << 20, (31 << 20) + 35, 0, SIZE - 511):
                reader.seek(offset)
                baseline.seek(offset)
                assert reader.read(511) == baseline.read(511)
                peak = max(peak, disk(folder.iterdir()))
            assert reader.restarts == 2 and reader.decoded_bytes > SIZE
        assert peak == disk(folder.iterdir()) == initial_disk
        rss_kib = int(next(line.split()[1] for line in Path('/proc/self/status').read_text().splitlines()
                           if line.startswith('VmHWM:')))
        print(json.dumps(dict(mode=mode, volumes=len(volumes), decoded=reader.decoded_bytes,
                             restarts=reader.restarts, peak_rss_kib=rss_kib, archive_disk=disk(volumes),
                             full_image_disk=disk([raw]), reader_extra_disk=peak-initial_disk)))


def reject(volumes, name):
    try:
        with Split7zMember(volumes, name, SIZE) as reader:
            reader.seek(SIZE - 512)
            reader.read(512)
    except (OSError, ValueError):
        return
    raise AssertionError('Invalid archive was accepted')


if __name__ == '__main__':
    if len(sys.argv) > 1:
        check(Path(sys.argv[1]), sys.argv[2])
    elif sys.platform == 'linux':
        with tempfile.TemporaryDirectory() as tmp:
            for method in ('lzma2', 'copy'):
                folder = Path(tmp) / method
                folder.mkdir()
                create(folder, method)
                for mode in ('sequential', 'seek'):
                    output = subprocess.check_output([sys.executable, __file__, folder, mode], text=True)
                    print(method, output.strip())
                volumes = sorted(folder.glob('test.7z.*'))
                reject(volumes[:-1], 'fixture.bin')
                reject(volumes, 'unexpected.bin')
            print('Missing volume and wrong member rejected in both archive modes.')
