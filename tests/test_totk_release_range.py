"""Test the private range probe with fake metadata and fake response bodies."""

from contextlib import contextmanager
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

SPEC = importlib.util.spec_from_file_location('probe_totk_release_range',
    Path(__file__).resolve().parents[1] / 'tools/probe_totk_release_range.py')
REPOSITORY = 'fixture/private-inputs'
RELEASE = 42
probe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(probe)


class ReleaseRange(unittest.TestCase):
    def setUp(self):
        self.scope = dict(total_count=1, repositories=[dict(full_name=REPOSITORY, private=True)])
        self.assets = [dict(name=f'fixture.7z.{i:03}', id=i, size=1000, state='uploaded') for i in range(1, 10)]
        self.assets.append(dict(name='update.nsp', id=20, size=400, state='uploaded'))
        self.calls = []

    @staticmethod
    def reply(status, headers=None, data=b''):
        reply = Mock(status=status)
        reply.getheader.side_effect = (headers or {}).get
        reply.read.return_value = data
        return reply

    def run_probe(self, *responses):
        @contextmanager
        def respond(host, path, headers):
            self.calls.append((host, path, headers))
            yield responses[len(self.calls) - 1]

        with patch.object(probe, 'api_json', side_effect=[self.scope, self.assets]), patch.object(probe, 'response', respond):
            return probe.probe('fixture-token', REPOSITORY, RELEASE)

    def test_redirect_forwards_range_without_credentials(self):
        redirect = self.reply(302, {'Location': 'https://release-assets.githubusercontent.com/test?fixture'})
        partial = self.reply(206, {'Content-Range': 'bytes 0-31/1000', 'Content-Length': '32', 'ETag': '"fixture"'}, b'x' * 32)
        self.assertEqual(self.run_probe(redirect, partial), 32)
        self.assertEqual(self.calls[0][1], f'/repos/{REPOSITORY}/releases/assets/1')
        self.assertEqual(self.calls[0][2]['Authorization'], 'Bearer fixture-token')
        self.assertEqual(self.calls[1][2]['Range'], 'bytes=0-31')
        self.assertNotIn('Authorization', self.calls[1][2])
        redirect.read.assert_not_called()
        partial.read.assert_called_once_with(32)

    def test_ignoring_range_skips_entire_body(self):
        full = self.reply(200, data=b'never read')
        with self.assertRaisesRegex(probe.ProbeError, 'response body skipped'):
            self.run_probe(full)
        full.read.assert_not_called()

    def test_malformed_content_range_skips_entire_body(self):
        wrong_range = self.reply(206, {'Content-Range': 'bytes 0-30/1000', 'Content-Length': '32'})
        with self.assertRaisesRegex(probe.ProbeError, 'unexpected Content-Range'):
            self.run_probe(wrong_range)
        wrong_range.read.assert_not_called()

    def test_missing_or_weak_validator_skips_body(self):
        for tag in (None, 'W/"fixture"'):
            with self.subTest(tag=tag):
                self.calls.clear()
                headers = {'Content-Range': 'bytes 0-31/1000', 'Content-Length': '32'}
                if tag is not None:
                    headers['ETag'] = tag
                reply = self.reply(206, headers)
                with self.assertRaisesRegex(probe.ProbeError, 'strong attachment validator'):
                    self.run_probe(reply)
                reply.read.assert_not_called()

    def test_foreign_redirect_is_not_followed(self):
        redirect = self.reply(302, {'Location': 'https://fixture.invalid/file'})
        with self.assertRaisesRegex(probe.ProbeError, 'unexpected download destination'):
            self.run_probe(redirect)
        self.assertEqual(len(self.calls), 1)

    def test_wrong_repository_blocks_binary_request(self):
        self.scope['repositories'][0]['full_name'] = 'fixture/unrelated'
        with self.assertRaisesRegex(probe.ProbeError, 'single approved private repository'):
            self.run_probe()
        self.assertEqual(self.calls, [])
