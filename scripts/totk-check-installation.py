"""Verify and revoke installation credentials without logging them."""

import json
import os
import sys
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, url):
        return None


def check_scope():
    token = os.environ['TOTK_INSTALLATION_TOKEN']
    expected = int(os.environ['TOTK_EXPECTED_REPOSITORY_ID'])
    if not token.startswith('ghs_') or expected < 1:
        raise ValueError('Invalid installation settings')
    request = Request(
        'https://api.github.com/installation/repositories?per_page=2',
        headers={
            'Authorization': 'Bearer ' + token,
            'Accept': 'application/vnd.github+json',
        },
    )
    with build_opener(NoRedirect()).open(request, timeout=20) as response:
        payload = json.load(response)
    repositories = payload['repositories']
    if (payload['total_count'] != 1 or len(repositories) != 1
            or repositories[0]['id'] != expected or repositories[0]['private'] is not True):
        raise ValueError('Unexpected installation scope')


def revoke_token():
    token = os.environ['TOTK_INSTALLATION_TOKEN']
    if not token.startswith('ghs_'):
        raise ValueError('Invalid installation token')
    request = Request(
        'https://api.github.com/installation/token',
        headers={
            'Authorization': 'Bearer ' + token,
            'Accept': 'application/vnd.github+json',
        },
        method='DELETE',
    )
    with build_opener(NoRedirect()).open(request, timeout=20) as response:
        if response.status != 204:
            raise ValueError('Unexpected token revocation result')


if __name__ == '__main__':
    try:
        {'scope': check_scope, 'revoke': revoke_token}[sys.argv[1]]()
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        sys.exit('Private route credential checks failed.')
