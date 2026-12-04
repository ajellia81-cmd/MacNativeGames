#!/usr/bin/env python3
"""Probe exactly the first 32 bytes of one approved private split asset."""

from contextlib import contextmanager
import http.client
import json
import os
import re
import sys
from urllib.parse import urlsplit

API = 'api.github.com'
ASSET_HOSTS = {'release-assets.githubusercontent.com', 'objects.githubusercontent.com',
               'github-cloud.s3.amazonaws.com'}
LENGTH = 32
METADATA_LIMIT = 128 * 1024


class ProbeError(Exception):
    """A fixed, public diagnostic which cannot include request data."""


@contextmanager
def response(host, path, headers):
    connection = http.client.HTTPSConnection(host, timeout=15)
    try:
        connection.request('GET', path, headers=headers)
        with connection.getresponse() as reply:
            yield reply
    finally:
        connection.close()


def api_json(path, headers, stage):
    with response(API, path, headers) as reply:
        if reply.status != 200:
            raise ProbeError(f'{stage}: HTTP {reply.status}')
        data = reply.read(METADATA_LIMIT + 1)
        if len(data) > METADATA_LIMIT:
            raise ProbeError(f'{stage}: response exceeds limit')
        try:
            return json.loads(data)
        except ValueError:
            raise ProbeError(f'{stage}: invalid JSON') from None


def read_exact_range(reply, size):
    if reply.status != 206:
        raise ProbeError(f'Range request: HTTP {reply.status}; response body skipped')
    if reply.getheader('Content-Range') != f'bytes 0-{LENGTH - 1}/{size}':
        raise ProbeError('Range request: unexpected Content-Range')
    encoding = reply.getheader('Content-Encoding')
    if encoding not in (None, 'identity') or reply.getheader('Content-Length') != str(LENGTH):
        raise ProbeError('Range request: unexpected response framing')
    data = reply.read(LENGTH)
    if len(data) != LENGTH:
        raise ProbeError('Range request: short response')
    return len(data)


def probe(token, repository, release):
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository) or not 0 < release < 2**63:
        raise ProbeError('Expected the approved repository and release identifiers')
    headers = {'Authorization': f'Bearer {token}', 'Accept': 'application/vnd.github+json',
               'User-Agent': 'totk-private-range-preflight', 'X-GitHub-Api-Version': '2022-11-28'}
    scope = api_json('/installation/repositories?per_page=2', headers, 'Installation scope')
    repos = scope.get('repositories', [])
    if (scope.get('total_count') != 1 or len(repos) != 1
            or repos[0].get('full_name') != repository or repos[0].get('private') is not True):
        raise ProbeError('Installation scope: requires the single approved private repository')

    assets = api_json(f'/repos/{repository}/releases/{release}/assets?per_page=11', headers, 'Draft asset metadata')
    if not isinstance(assets, list) or len(assets) != 10:
        raise ProbeError('Draft asset metadata: unexpected attachment count')
    first = [asset for asset in assets if re.search(r'\.7z\.001$', asset.get('name', ''), re.IGNORECASE)]
    if len(first) != 1 or first[0].get('state') != 'uploaded':
        raise ProbeError('Draft asset metadata: expected one uploaded first split volume')
    asset_id, size = first[0].get('id'), first[0].get('size')
    if type(asset_id) is not int or asset_id <= 0 or type(size) is not int or size <= LENGTH:
        raise ProbeError('Draft asset metadata: invalid attachment metadata')

    range_headers = {'Range': f'bytes=0-{LENGTH - 1}', 'Accept-Encoding': 'identity',
                     'User-Agent': headers['User-Agent']}
    binary_headers = {**headers, **range_headers, 'Accept': 'application/octet-stream'}
    with response(API, f'/repos/{repository}/releases/assets/{asset_id}', binary_headers) as reply:
        if reply.status != 302:
            return read_exact_range(reply, size)
        redirect = urlsplit(reply.getheader('Location') or '')
        if (redirect.scheme != 'https' or redirect.netloc not in ASSET_HOSTS
                or not redirect.path.startswith('/') or redirect.fragment):
            raise ProbeError('Range request: unexpected download destination')
    path = redirect.path + ('?' + redirect.query if redirect.query else '')
    # The signed redirect lives only in memory. GitHub credentials are never
    # sent to the download host, and a second redirect is not followed.
    with response(redirect.netloc, path, range_headers) as reply:
        return read_exact_range(reply, size)


def main():
    if sys.platform != 'linux' or 'GITHUB_ACTIONS' in os.environ:
        raise ProbeError('This probe runs only in private Linux outside GitHub Actions')
    token = os.environ.pop('TOTK_INPUT_INSTALLATION_TOKEN', None)
    if not token:
        raise ProbeError('The scoped input app token is not supplied to this environment')
    repository = os.environ.get('TOTK_INPUT_REPOSITORY', '')
    release = os.environ.get('TOTK_INPUT_RELEASE_ID', '')
    if not release.isdecimal():
        raise ProbeError('Expected the approved repository and release identifiers')
    amount = probe(token, repository, int(release))
    print(f'HTTP 206 verified: {amount} bytes read and discarded')


if __name__ == '__main__':
    try:
        main()
    except ProbeError as error:
        print(error, file=sys.stderr)
        sys.exit(1)
    except Exception:
        print('Range probe failed without exposing request details.', file=sys.stderr)
        sys.exit(1)
