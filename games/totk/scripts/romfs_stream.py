"""Build a verified RomFS index and retain selected files from sequential output."""
import hashlib
from pathlib import Path
from extract_exefs import require
from extract_romfs import index_romfs_tables, romfs_header

BLOCK = 4 * 1024 * 1024
MAX_TABLE = 512 * 1024 * 1024


def hash_stream(stream, expected_size, expected_hash, visit, offset=0, digest=None):
    if digest is None:
        digest = hashlib.sha256()
    while offset < expected_size:
        chunk = stream.read(min(BLOCK, expected_size - offset))
        require(bool(chunk), 'Truncated RomFS stream')
        digest.update(chunk)
        visit(offset, chunk)
        offset += len(chunk)
    require(not stream.read(1), 'Oversized RomFS stream')
    require(digest.hexdigest() == expected_hash, 'Wrong RomFS stream SHA-256')


def scan(stream, size, digest):
    header = stream.read(80)
    require(len(header) == 80, 'Short RomFS stream header')
    h = romfs_header(header, size)
    wanted = [(h[3], h[4], bytearray()), (h[7], h[8], bytearray())]
    for offset, length, _ in wanted:
        require(length <= MAX_TABLE and (not length or offset >= 80), 'Unsupported RomFS metadata range')

    def collect(offset, block):
        end = offset + len(block)
        for start, length, data in wanted:
            first, last = max(offset, start), min(end, start + length)
            if first < last:
                data.extend(block[first-offset:last-offset])

    hash_stream(stream, size, digest, collect, offset=80, digest=hashlib.sha256(header))
    return index_romfs_tables(h, wanted[0][2], wanted[1][2], size)


def select(stream, size, digest, rows, names, destination):
    """Verify the second stream independently before its caller publishes any output."""
    require(len(set(names)) == len(names), 'Duplicate requested RomFS file')
    lookup = {row['path']: row for row in rows}
    selected = []
    for name in names:
        path = Path(name)
        require(not path.is_absolute() and '..' not in path.parts and path.as_posix() == name, 'Unsafe selection')
        require(name in lookup, 'Selected file is missing from RomFS')
        row = lookup[name]
        target = destination / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch(exist_ok=False)
        if row['size']:
            selected.append((row['offset'], row['offset'] + row['size'], target))
    pending = iter(sorted(selected))
    next_range = next(pending, None)
    active = []

    def retain(offset, block):
        nonlocal next_range
        end = offset + len(block)
        while next_range and next_range[0] < end:
            active.append(next_range)
            next_range = next(pending, None)
        for first, last, path in active:
            start, stop = max(first, offset), min(last, end)
            if start < stop:
                with path.open('ab') as out:
                    out.write(block[start-offset:stop-offset])
        active[:] = [item for item in active if item[1] > end]

    hash_stream(stream, size, digest, retain)
    require(next_range is None and not active, 'Incomplete RomFS selection')
