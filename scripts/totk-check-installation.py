"""Check the credential window and a single private repository scope without logging credentials."""

from datetime import datetime, timedelta, timezone
import json
import os
import sys
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, url):
        return None


def check_window():
    now = datetime.now(timezone.utc)
    for name in ('TOTK_INPUT_TOKEN_EXPIRES_AT', 'TOTK_DELIVERY_TOKEN_EXPIRES_AT'):
        expiry = datetime.strptime(os.environ[name], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
        # 50-minute job plus two minutes for startup delay and clock margin.
        if not now + timedelta(minutes=52) <= expiry <= now + timedelta(hours=1):
            raise ValueError('Invalid token window')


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


if __name__ == '__main__':
    try:
        {'window': check_window, 'scope': check_scope}[sys.argv[1]]()
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        sys.exit('Private route credential checks failed.')
