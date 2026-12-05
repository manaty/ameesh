# SPDX-License-Identifier: AGPL-3.0-only
import io
import unittest

from ameesh.ci_github_reader import GitHubReader


class Response(io.BytesIO):
    status = 200


class Opener:
    def __init__(self, content=b'{"total_count": 0, "runners": []}'):
        self.content = content
        self.request = None

    def open(self, request, timeout):
        self.request = request
        self.timeout = timeout
        return Response(self.content)


class ReaderTest(unittest.TestCase):
    def test_read_uses_get_and_dedicated_token(self):
        opener = Opener()
        reader = GitHubReader('github_pat_123', timeout=3, opener=opener)
        self.assertEqual(reader('repos/manaty/ameesh/actions/runners?per_page=100')['total_count'], 0)
        self.assertEqual(opener.request.get_method(), 'GET')
        self.assertEqual(opener.request.get_header('Authorization'), 'Bearer github_pat_123')
        self.assertEqual(opener.timeout, 3)
        self.assertNotIn('github_pat_123', repr(reader))

    def test_rejects_untrusted_paths_and_invalid_response(self):
        reader = GitHubReader('token', opener=Opener(b'not json'))
        for path in ('https://evil.test/', '//evil.test', 'repos/a/b#fragment', 'repos/a/b\n'):
            with self.assertRaises(ValueError):
                reader(path)
        with self.assertRaisesRegex(RuntimeError, '^GitHub API read failed$'):
            reader('repos/a/b')

    def test_rejects_header_injection(self):
        with self.assertRaises(ValueError):
            GitHubReader('token\nInjected: yes')
