# SPDX-License-Identifier: AGPL-3.0-only
"""Read-only, uncached GitHub API transport for CI transition evidence."""
import json
import re
from urllib.request import HTTPRedirectHandler, Request, build_opener


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHubReader:
    """Use a dedicated service credential; never expose it in errors or repr."""

    def __init__(self, token, *, timeout=10, opener=None):
        if (not isinstance(token, str) or not token or
                not re.fullmatch(r'[A-Za-z0-9_]+', token) or timeout <= 0):
            raise ValueError('invalid GitHub reader configuration')
        self._token = token
        self._timeout = timeout
        self._opener = opener or build_opener(_NoRedirect())

    def __call__(self, path):
        # Do not let a caller redirect a credential to an arbitrary host.
        if not isinstance(path, str) or not re.fullmatch(r'repos/[A-Za-z0-9_./?=&%-]+', path):
            raise ValueError('invalid GitHub API path')
        request = Request('https://api.github.com/' + path, headers={
            'Authorization': 'Bearer ' + self._token,
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': '2022-11-28',
            'Cache-Control': 'no-cache',
        }, method='GET')
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                if response.status != 200:
                    raise ValueError('unexpected status')
                return json.load(response)
        except Exception:
            # HTTP errors can include URLs and other server-provided content.
            raise RuntimeError('GitHub API read failed') from None
