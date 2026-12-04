"""Verify private stream selection through the real shader inventory and heap overlay."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_mod_manifest import HAS_ZSTD, sarc
from test_shader_seed import bnsh, seed
from romfs_shader_selection import DICTIONARY_PACK, scan_shader_candidates
from romfs_stream import select

ROOT = Path(__file__).resolve().parents[1]
MERGE = 'BKTR merge; all six IVFC levels verified'
HEAP = 'System/HeapSize/Product.Nin_NX_NVN.HeapDef.byml.zs'


def sha(data):
    return hashlib.sha256(data).hexdigest()


def dictionary_pack(zstd):
    samples = [f'sample {i} '.encode() * (i % 7 + 1) + bytes(range(i % 251)) for i in range(400)]
    dictionary = zstd.train_dict(samples, 4096)
    return zstd.compress(sarc({'demo': dictionary.dict_content}))


def fixture_heap():
    keys = b'Heaps\0DynamicTextureAllocatorMem\0Graphics\0Size\0'
    strings = struct.pack('<6I', 0x4c2, 24, 30, 57, 66, 71) + keys
    buf = bytearray(b'YB' + struct.pack('<HIII', 7, 16, 0, 16 + len(strings)) + strings)
    node = len(buf)

    def table(*fields):
        return struct.pack('<I', 0xc1 | (len(fields) << 8)) + b''.join(
            struct.pack('<II', key | (kind << 24), value) for key, kind, value in fields
        )
    buf += table((0, 0xc1, node + 12))
    buf += table((1, 0xc1, node + 32), (2, 0xc1, node + 44))
    buf += table((3, 0xd1, 113664))
    buf += table((3, 0xd1, 201728))
    return buf


@unittest.skipUnless(HAS_ZSTD, 'needs Python 3.14 (compression.zstd)')
class ShaderSelection(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.full = self.work / 'full'
        self.full.mkdir()
        self.selected = self.work / 'selected'
        self.selected.mkdir()

    def prepare(self, files, must_keep):
        image = bytearray()
        rows = []
        for name, data in files.items():
            rows.append(dict(path=name, offset=len(image), size=len(data)))
            image += data
        image_hash = sha(image)
        index = dict(status='pass', romfs_size=len(image), romfs_sha256=image_hash, files=rows)
        (self.full / 'romfs.bin').write_bytes(image)
        (self.full / 'index.json').write_text(json.dumps(index))
        with patch('romfs_stream.BLOCK', 13):
            candidates = scan_shader_candidates(io.BytesIO(image), len(image), image_hash, rows)
            select(io.BytesIO(image), len(image), image_hash, rows, sorted(candidates | must_keep), self.selected / 'files')
        index.update(romfs_layout='selected-files', integrity=MERGE,
                     selected_sha256={name: sha(files[name]) for name in candidates | must_keep},
                     shader_selection={'schema': 1, 'candidates': sorted(candidates)})
        (self.selected / 'index.json').write_text(json.dumps(index))
        self.assertFalse((self.selected / 'romfs.bin').exists())
        return candidates

    def test_shader_inventory_matches_with_embedded_signature_straddling_blocks(self):
        from compression import zstd

        files = {
            DICTIONARY_PACK: dictionary_pack(zstd),
            'Pack/Bootup.Nin_NX_NVN.pack.zs': zstd.compress(sarc({'startup': bytes(bnsh())})),
            'Other/locatable': b'fake locator source',
            'Other/plain': b'abcdef',
            'Other/embedded': b'12345678' + bytes(bnsh()),
        }
        candidates = self.prepare(files, {DICTIONARY_PACK, 'Other/locatable'})
        self.assertEqual(candidates, {DICTIONARY_PACK, 'Pack/Bootup.Nin_NX_NVN.pack.zs', 'Other/embedded'})
        self.assertFalse((self.selected / 'files/Other/plain').exists())
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(seed.inventory(self.full)[1:], seed.inventory(self.selected)[1:])
        with seed.source_reader(self.selected, None) as read:
            self.assertEqual(read('Other/locatable'), files['Other/locatable'])

    def test_heap_overlay_outputs_match(self):
        from compression import zstd

        self.prepare({
            DICTIONARY_PACK: dictionary_pack(zstd),
            HEAP: zstd.compress(fixture_heap()),
        }, {DICTIONARY_PACK, HEAP})
        outputs = []
        for romfs in (self.full, self.selected):
            output = self.work / (romfs.name + '-out')
            command = [sys.executable, ROOT / 'games/totk/scripts/make_output_res_overlay.py', '2560x1440',
                       '--version', 'v143', '--romfs', romfs, '--output-root', output]
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            result_dir = output / '2560x1440'
            outputs.append(tuple((result_dir / name).read_bytes() for name in (HEAP, 'manifest.tsv', 'overlay.json')))
        self.assertEqual(*outputs)

    def test_range_boundaries_and_bad_hash_fail_closed(self):
        image = b'BNSH' + b'\0' * 8
        rows = [dict(path='left', offset=0, size=2), dict(path='right', offset=2, size=10)]
        self.assertEqual(scan_shader_candidates(io.BytesIO(image), len(image), sha(image), rows), set())
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            scan_shader_candidates(io.BytesIO(image), len(image), '0' * 64, rows)
