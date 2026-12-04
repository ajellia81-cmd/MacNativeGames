"""Read bounded byte ranges of an approved private release."""

from contextlib import contextmanager
import http.client
import json
import re
from urllib.parse import urlsplit

API = 'api.github.com'
CDN = {'release-assets.githubusercontent.com', 'objects.githubusercontent.com', 'github-cloud.s3.amazonaws.com'}
METADATA_LIMIT = 128 << 10
BLOCK = 4 << 20
ETAG = re.compile(r'"[!#-~]+"')


@contextmanager
def get(host, path, headers):
    connection = http.client.HTTPSConnection(host, timeout=20)
    try:
        try:
            connection.request('GET', path, headers=headers)
            reply = connection.getresponse()
        except (OSError, ValueError, http.client.HTTPException):
            raise OSError('Private release request failed') from None
        with reply:
            yield reply
    finally:
        connection.close()


def read_body(reply, count):
    try:
        return reply.read(count)
    except (OSError, ValueError, http.client.HTTPException):
        raise OSError('Private release response interrupted') from None


def get_json(path, headers):
    with get(API, path, headers) as reply:
        if reply.status != 200:
            raise ValueError(f'Private release metadata returned HTTP {reply.status}')
        raw = read_body(reply, METADATA_LIMIT + 1)
    if len(raw) > METADATA_LIMIT:
        raise ValueError('Private release metadata exceeds its byte limit')
    try:
        return json.loads(raw)
    except ValueError:
        raise ValueError('Invalid private release metadata JSON') from None


def read_validated_range(reply, start, length, size, validator=None):
    if reply.status != 206:
        raise ValueError(f'Range request: HTTP {reply.status}; response body skipped')
    end = start + length - 1
    if reply.getheader('Content-Range') != f'bytes {start}-{end}/{size}':
        raise ValueError('Range request: unexpected Content-Range')
    tag = reply.getheader('ETag') or ''
    if not ETAG.fullmatch(tag) or (validator is not None and tag != validator):
        raise ValueError('Range request: strong attachment validator missing or changed')
    if (reply.getheader('Content-Length') != str(length)
            or reply.getheader('Content-Encoding') not in (None, 'identity')):
        raise ValueError('Range request: unexpected response framing')
    data = read_body(reply, length)
    if len(data) != length:
        raise OSError('Range request: short response')
    return data, tag


class ReleaseVolumeReader:
    def __init__(self, manifest, token):
        repo, release, planned = (manifest.get(key) for key in ('repository', 'release_id', 'volumes'))
        if (not isinstance(repo, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+', repo)
                or repo.split('/')[1] in ('.', '..') or type(release) is not int or not 0 < release < 2**63
                or not isinstance(planned, list) or len(planned) != 9
                or not all(isinstance(item, dict) for item in planned)):
            raise ValueError('Invalid private split-volume manifest')
        names = [item.get('name', '') for item in planned]
        if any(not isinstance(name, str) or not re.fullmatch(r'[^/\\\r\n]+\.7z\.\d{3}', name, re.I) for name in names):
            raise ValueError('Invalid split-volume name')
        stem = names[0][:-3]
        if names != [f'{stem}{index:03}' for index in range(1, 10)]:
            raise ValueError('Expected nine consecutive split volumes')
        self.repo = repo
        self.headers = {'Authorization': f'Bearer {token}', 'Accept': 'application/vnd.github+json',
                        'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'private-split-volume-reader'}
        scope = get_json('/installation/repositories?per_page=2', self.headers)
        repos = scope.get('repositories', []) if isinstance(scope, dict) else []
        if (not isinstance(scope, dict) or not isinstance(repos, list) or scope.get('total_count') != 1 or len(repos) != 1 or not isinstance(repos[0], dict) or repos[0].get('full_name') != repo
                or repos[0].get('private') is not True):
            raise ValueError('Expected the single approved private repository')
        endpoint = f'/repos/{repo}/releases/{release}'
        record = get_json(endpoint, self.headers)
        if not isinstance(record, dict) or record.get('id') != release or record.get('draft') is not True:
            raise ValueError('Expected the approved private draft')
        assets = get_json(endpoint + '/assets?per_page=11', self.headers)
        if (not isinstance(assets, list) or len(assets) != 10 or not all(
                isinstance(asset, dict) and isinstance(asset.get('name'), str) for asset in assets)):
            raise ValueError('Unexpected private attachment inventory')
        by_name = {asset['name']: asset for asset in assets}
        if len(by_name) != len(assets):
            raise ValueError('Duplicate private attachment names')
        ids = set()
        for item in planned:
            asset = by_name.get(item['name'], {})
            asset_id, size, digest = item.get('id'), item.get('size'), item.get('sha256')
            if (type(asset_id) is not int or not 0 < asset_id < 2**63 or asset_id in ids
                    or type(size) is not int or not 0 < size < 2**31
                    or not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)
                    or (asset.get('id'), asset.get('size'), asset.get('digest'), asset.get('state')) !=
                       (asset_id, size, f'sha256:{digest}', 'uploaded')):
                raise ValueError('Private attachment differs from the pinned manifest')
            ids.add(asset_id)
        self.volumes = tuple((item['id'], item['size']) for item in planned)
        self.sizes = tuple(size for _, size in self.volumes)
        self.redirects = {}
        self.etags = {}

    def read_range(self, volume, start, length):
        asset_id, size = self.volumes[volume]
        if not 0 <= start < start + length <= size or length > BLOCK:
            raise ValueError('Invalid private byte range')
        end = start + length - 1
        headers = {'Range': f'bytes={start}-{end}', 'Accept-Encoding': 'identity',
                   'User-Agent': self.headers['User-Agent']}
        if volume in self.etags:
            headers['If-Range'] = self.etags[volume]

        def read(reply):
            body, tag = read_validated_range(reply, start, length, size, self.etags.get(volume))
            self.etags[volume] = tag
            return body

        previous = self.redirects.get(volume)
        if previous is not None:
            with get(*previous, headers) as reply:
                if reply.status not in (401, 403):
                    return read(reply)
            # A CDN URL can expire before its installation token. Obtain one
            # replacement from GitHub and keep enforcing the original validator.
            self.redirects.pop(volume)

        endpoint = f'/repos/{self.repo}/releases/assets/{asset_id}'
        with get(API, endpoint, {**self.headers, **headers, 'Accept': 'application/octet-stream'}) as reply:
            if reply.status != 302:
                return read(reply)
            try:
                target = urlsplit(reply.getheader('Location') or '')
            except ValueError:
                raise ValueError('Unexpected private attachment destination') from None
            if (target.scheme != 'https' or target.netloc not in CDN or not target.path.startswith('/')
                    or target.fragment):
                raise ValueError('Unexpected private attachment destination')
            path = target.path + ('?' + target.query if target.query else '')
            self.redirects[volume] = (target.netloc, path)
        with get(target.netloc, path, headers) as reply:
            return read(reply)
