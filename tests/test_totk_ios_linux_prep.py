"""Verify the Linux preparation entry routes only prepared inputs to consumers."""
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('prepare_totk_ios_linux', ROOT / 'tools/prepare_totk_ios_linux.py')
prep = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(prep)


class LinuxPreparation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.tree = self.work / 'source-work/totk'
        self.selection = self.tree / 'extracted/v143/romfs'
        self.selection.mkdir(parents=True)
        self.shader_list = prep.build.GAME / 'assets/shader_list.tsv'
        self.expected = prep.build.VERSIONS['v143']['romfs']
        self.write_selection(self.expected['sha256'])
        self.tools = self.work / 'tools'
        self.tools.mkdir()
        for name in ('totk_xlate', 'spirv-cross'):
            executable = self.tools / name
            executable.write_text('#!/bin/sh\nexit 1\n')
            executable.chmod(0o700)
        self.update, self.keys, self.firmware = (self.work / name for name in ('fixture.nsp', 'fixture.keys', 'firmware'))

    def write_selection(self, digest):
        manifest = dict(status='pass', romfs_layout='selected-files', integrity='BKTR merge; all six IVFC levels verified',
                        romfs_size=self.expected['size'], romfs_sha256=digest, selected_sha256={},
                        shader_selection=dict(shader_list_sha256=hashlib.sha256(self.shader_list.read_bytes()).hexdigest()))
        (self.selection / 'index.json').write_text(json.dumps(manifest))

    def test_stage_order_and_no_full_image_or_keys_in_shader_invocation(self):
        service = Mock(GAME=prep.build.GAME, VERSIONS=prep.build.VERSIONS)
        service.prepare_work.return_value = self.tree
        service.identify_update.return_value = ('v143', self.update)
        with patch.object(prep, 'build', service):
            self.assertEqual(prep.prepare(self.work, self.update, self.keys, self.firmware, self.tools), self.tree)
        self.assertEqual([call[0] for call in service.mock_calls], [
            'prepare_work', 'identify_update', 'step_code', 'step_data', 'step_update_overlays', 'make_game_data', 'run'
        ])
        self.assertTrue(service.step_data.call_args.kwargs['update'])
        command = service.run.call_args.args[0]
        self.assertEqual(command[command.index('--romfs') + 1], self.selection)
        self.assertNotIn(self.keys, command)
        self.assertNotIn(self.update, command)

    def test_rejects_wrong_hash_or_an_image_before_source_setup(self):
        for mode in ('wrong hash', 'image'):
            with self.subTest(mode=mode), patch.object(prep.build, 'prepare_work') as source_setup:
                if mode == 'wrong hash':
                    self.write_selection('0' * 64)
                else:
                    self.write_selection(self.expected['sha256'])
                    (self.selection / 'romfs.bin.00').touch()
                with self.assertRaisesRegex(ValueError, 'verified 1.4.3'):
                    prep.prepare(self.work, self.update, self.keys, self.firmware, self.tools)
                source_setup.assert_not_called()
