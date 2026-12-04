"""Exercise the real capture/flow overlay with selected assets and no RomFS image."""
from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_mod_manifest import HAS_ZSTD, bflan, sarc
import make_romfs_patches as overlay


def sha(data):
    return hashlib.sha256(data).hexdigest()


@unittest.skipUnless(HAS_ZSTD, 'needs Python 3.14 (compression.zstd)')
class SelectedOverlay(unittest.TestCase):
    def setUp(self):
        from compression import zstd

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.selected = self.work / 'selected'
        self.image = self.work / 'image'
        self.output = self.work / 'output'
        self.archive = overlay.common_archive('v143')

        dictionary = zstd.train_dict(
            [f'sample {i} '.encode() * (i % 7 + 1) + bytes(range(i % 251)) for i in range(400)], 4096)
        flow = bytearray(1800)
        for event, ref, next_event in ((7, 120, 25), (25, 150, 0xffff)):
            label = (b'Event14' if event == 7 else b'Event25')
            struct.pack_into('<H', flow, ref, len(label))
            flow[ref + 2:ref + 2 + len(label)] = label
            struct.pack_into('<QBxH', flow, 0x1f0 + 0x28 * event, ref, 0, next_event)
        self.flow_sha = sha(flow)
        layout = sarc({name: bflan(panes) for name, panes in overlay.MEMBERS.items()})
        files = {
            overlay.DICTIONARY_PACK: zstd.compress(sarc({'test.zsdic': dictionary.dict_content})),
            self.archive: zstd.compress(layout, zstd_dict=dictionary),
            overlay.FLOW: zstd.compress(flow, zstd_dict=dictionary),
        }
        image = bytearray()
        rows = []
        for name, data in files.items():
            target = self.selected / 'files' / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            rows.append(dict(path=name, offset=len(image), size=len(data)))
            image.extend(data)
        self.image.mkdir()
        (self.image / 'romfs.bin').write_bytes(image)
        manifest = dict(status='pass', romfs_sha256=sha(image), romfs_size=len(image), files=rows)
        (self.image / 'index.json').write_text(json.dumps(manifest))
        manifest.update(romfs_layout='selected-files', integrity='BKTR merge; all six IVFC levels verified',
                        selected_sha256={name: sha(data) for name, data in files.items()})
        (self.selected / 'index.json').write_text(json.dumps(manifest))

    def run_overlay(self, romfs, output):
        # The fixture has a synthetic flow. Keep every real structural check
        # and substitute only the known original digest for this test.
        with patch.object(overlay, 'FLOW_SHA256', self.flow_sha), redirect_stdout(io.StringIO()):
            overlay.main(['--version', 'v143', '--romfs', str(romfs), '--output-dir', str(output)])

    def test_selected_files_produce_identical_overlay_and_manifest(self):
        original = self.work / 'image-output'
        self.run_overlay(self.image, original)
        self.run_overlay(self.selected, self.output)
        self.assertFalse((self.selected / 'romfs.bin').exists())
        for name in (self.archive, overlay.FLOW, 'manifest.tsv'):
            self.assertEqual((self.output / name).read_bytes(), (original / name).read_bytes())

    def test_runtime_index_and_config_match_full_image_without_copying_image(self):
        outputs = []
        for source in (self.image, self.selected):
            tree = self.work / (source.name + '-tree')
            script = tree / 'scripts/prepare_romfs_backend.py'
            script.parent.mkdir(parents=True)
            shutil.copyfile(Path(overlay.__file__).with_name(script.name), script)
            romfs = tree / 'extracted/v143/romfs'
            romfs.parent.mkdir(parents=True)
            source.rename(romfs)
            subprocess.run([sys.executable, script, '--version', 'v143'], check=True, capture_output=True)
            outputs.append(((romfs / 'runtime-index.bin').read_bytes(),
                            (tree / 'build/game-data/v143/romfs-config.txt').read_bytes()))
        self.assertEqual(*outputs)
        self.assertFalse((romfs / 'romfs.bin').exists())

    def test_corrupted_selection_fails_before_writing_overlay(self):
        target = self.selected / 'files' / overlay.FLOW
        data = bytearray(target.read_bytes())
        data[-1] ^= 1
        target.write_bytes(data)
        with self.assertRaisesRegex(ValueError, 'failed integrity'):
            self.run_overlay(self.selected, self.output)
        self.assertFalse(self.output.exists())

    def test_print_selection_matches_consumer_inputs(self):
        out = io.StringIO()
        with redirect_stdout(out):
            overlay.main(['--version', 'v143', '--print-selection'])
        self.assertEqual(set(json.loads(out.getvalue())), {self.archive, overlay.DICTIONARY_PACK, overlay.FLOW})
