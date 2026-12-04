"""Fixture-only tests for the private release transport and split byte source."""

from contextlib import contextmanager
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import release_volume_reader as transport
from split_7z_reader import RangeVolumeSource


class ReleaseTransport(unittest.TestCase):
    def setUp(self):
        self.repo = 'fixture/private'
        self.pinned = [dict(name=f'demo.7z.{i:03}', id=i, size=100, sha256='a' * 64) for i in range(1, 10)]
        self.assets = [dict(name=entry['name'], id=entry['id'], size=100,
                            digest='sha256:' + 'a' * 64, state='uploaded') for entry in self.pinned]
        self.assets.append(dict(name='update.nsp', id=22))
        self.calls = []

    def reader(self):
        callbacks = [dict(total_count=1, repositories=[dict(full_name=self.repo, private=True)]),
                     dict(id=42, draft=True), self.assets]
        with patch.object(transport, 'get_json', side_effect=callbacks):
            return transport.ReleaseVolumeReader(dict(repository=self.repo, release_id=42, volumes=self.pinned), 'fixture')

    @staticmethod
    def response(status, headers, body=b''):
        return Mock(status=status, getheader=Mock(side_effect=headers.get), read=Mock(return_value=body))

    def fake_get(self, *responses):
        @contextmanager
        def get(host, path, headers):
            self.calls.append((host, path, headers))
            yield responses[len(self.calls) - 1]
        return patch.object(transport, 'get', side_effect=get)

    def test_range_redirect_never_receives_bearer_and_checks_if_range_on_next_request(self):
        reader = self.reader()
        with self.fake_get(
            self.response(302, {'Location': 'https://release-assets.githubusercontent.com/demo?fixture'}),
            self.response(206, {'ETag': '"tag"', 'Content-Range': 'bytes 0-2/100', 'Content-Length': '3'}, b'abc'),
            self.response(206, {'ETag': '"tag"', 'Content-Range': 'bytes 9-10/100', 'Content-Length': '2'}, b'de'),
        ):
            self.assertEqual(reader.read_range(0, 0, 3), b'abc')
            self.assertEqual(reader.read_range(0, 9, 2), b'de')
        self.assertIn('Authorization', self.calls[0][2])
        self.assertNotIn('Authorization', self.calls[1][2])
        self.assertEqual(self.calls[2][2]['If-Range'], '"tag"')

    def test_expired_cdn_is_refreshed_once_with_original_validator(self):
        reader = self.reader()
        reader.redirects[0] = ('release-assets.githubusercontent.com', '/expired?fixture')
        reader.etags[0] = '"old"'
        expired = self.response(403, {})
        with self.fake_get(
            expired,
            self.response(302, {'Location': 'https://release-assets.githubusercontent.com/new?fixture'}),
            self.response(206, {'ETag': '"old"', 'Content-Range': 'bytes 0-1/100', 'Content-Length': '2'}, b'ab'),
        ):
            self.assertEqual(reader.read_range(0, 0, 2), b'ab')
        expired.read.assert_not_called()
        self.assertNotIn('Authorization', self.calls[2][2])
        self.assertEqual(self.calls[2][2]['If-Range'], '"old"')

    def test_200_changed_tag_and_wrong_range_stop_before_body(self):
        for status, fields, error in [
            (200, {}, 'body skipped'),
            (206, {'ETag': '"new"', 'Content-Range': 'bytes 0-1/100'}, 'validator'),
            (206, {'ETag': '"tag"', 'Content-Range': 'bytes 1-2/100', 'Content-Length': '2'}, 'Content-Range'),
        ]:
            with self.subTest(status=status, fields=fields):
                reader = self.reader()
                reader.etags[0] = '"tag"'
                reply = self.response(status, fields)
                self.calls.clear()
                with self.fake_get(reply), self.assertRaisesRegex(ValueError, error):
                    reader.read_range(0, 0, 2)
                reply.read.assert_not_called()

    def test_manifest_rejects_changed_asset_metadata(self):
        self.assets[-2]['digest'] = 'sha256:' + 'b' * 64
        with self.assertRaisesRegex(ValueError, 'pinned manifest'):
            self.reader()

    def test_aligned_cache_crosses_volume_and_handles_backward_seek(self):
        chunks = [b'0123456789', b'abcdef']
        calls = []

        def fetch(number, offset, size):
            calls.append((number, offset, size))
            return chunks[number][offset:offset + size]

        source = RangeVolumeSource([10, 6], fetch, block=4)
        source.seek(7, io.SEEK_SET)
        out = bytearray(8)
        offsets = 0
        while offsets < len(out):
            offsets += source.readinto(memoryview(out)[offsets:])
        self.assertEqual(out, b'789abcde')
        self.assertEqual(calls, [(0, 4, 4), (0, 8, 2), (1, 0, 4), (1, 4, 2)])
        source.seek(-3, io.SEEK_CUR)
        out = bytearray(3)
        self.assertEqual(source.readinto(out), 2)
        self.assertEqual(out[:2], b'cd')
        self.assertEqual(calls[-1], (1, 0, 4))
        self.assertLessEqual(len(source.data), 4)
        self.assertEqual(source.requested_blocks, len(calls))
        self.assertEqual(source.received_bytes, sum(length for _, _, length in calls))
