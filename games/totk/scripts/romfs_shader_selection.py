"""Identify the exact RomFS inputs the existing shader discovery can inspect."""
from shader_list import ShaderList

BNSH = b'BNSH\0\0\0\0'
MAGICS = (b'\x28\xb5\x2f\xfd', b'Yaz0', b'SARC', b'FSHA', b'BNSH', b'BAHS')
SCHEMA = 1
DICTIONARY_PACK = 'Pack/ZsDic.pack.zs'


def shader_candidate(prefix, chunk):
    return prefix in MAGICS or BNSH in chunk


def locator_root(source, entries):
    if not source.startswith('module:'):
        parts = source.split('/')
        for cut in range(len(parts), 0, -1):
            root = '/'.join(parts[:cut])
            if root in entries:
                return root, parts[cut:]
    return None, ()


def required_locator_files(shader_list, entries):
    return {
        root for _, source, *_ in ShaderList.load(shader_list).locators
        if (root := locator_root(source, entries)[0]) is not None
    }


def scan_shader_candidates(stream, size, digest, rows):
    """Scan raw ranges with constant scratch and the same predicate as inventory.

    The caller publishes results only after the whole stream hash and BKTR
    integrity checks have succeeded. Ranges may meet inside a block, but no
    signature is carried across two different files.
    """
    from romfs_stream import hash_stream

    ranges = sorted((row['offset'], row['offset'] + row['size'], row['path'])
                    for row in rows if row['size'])
    previous_end = 0
    for start, end, _ in ranges:
        if not previous_end <= start < end <= size:
            raise ValueError('Unsupported overlapping or invalid shader scan ranges')
        previous_end = end

    pending = iter(ranges)
    current = next(pending, None)
    candidates = set()
    start_bytes = tail = b''

    def visit(offset, block):
        nonlocal current, start_bytes, tail
        block_end = offset + len(block)
        while current is not None and current[0] < block_end:
            start, end, name = current
            if name not in candidates:
                chunk = block[max(start, offset) - offset:min(end, block_end) - offset]
                start_bytes = (start_bytes + chunk[:4])[:4]
                window = tail + chunk
                if shader_candidate(start_bytes, window):
                    candidates.add(name)
                tail = window[-(len(BNSH) - 1):]
            if end > block_end:
                break
            current = next(pending, None)
            start_bytes = tail = b''

    hash_stream(stream, size, digest, visit)
    return candidates
