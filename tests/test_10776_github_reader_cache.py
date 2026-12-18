# SPDX-License-Identifier: AGPL-3.0-only
import io
import unittest
from unittest import mock
from urllib.error import HTTPError

from ameesh.ci_github_reader import GitHubReader


class Response(io.BytesIO):
    status = 200
    headers = {'ETag': '"version-1"'}


class ReaderCacheTest(unittest.TestCase):
    def test_repeated_read_and_conditional_not_modified(self):
        opener = mock.Mock()
        opener.open.side_effect = [Response(b'{"runs": [1]}'),
                                   HTTPError('url', 304, 'not modified', {}, None)]
        reader = GitHubReader('token', opener=opener)
        first = reader('repos/a/b/actions/runs')
        first['runs'].append(2)
        self.assertEqual(reader('repos/a/b/actions/runs'), {'runs': [1]})
        self.assertEqual(opener.open.call_count, 2)
        self.assertEqual(opener.open.call_args.args[0].get_header('If-none-match'), '"version-1"')

    def test_changed_state_is_read_immediately(self):
        opener = mock.Mock()
        opener.open.side_effect = [Response(b'{"busy": false}'),
                                   Response(b'{"busy": true}')]
        reader = GitHubReader('token', opener=opener)
        self.assertFalse(reader('repos/a/b/actions/runners')['busy'])
        self.assertTrue(reader('repos/a/b/actions/runners')['busy'])
        self.assertEqual(opener.open.call_count, 2)

    def test_distinct_paths_and_errors_are_not_cached(self):
        opener = mock.Mock()
        opener.open.side_effect = [OSError(), Response(b'{}'), Response(b'{}')]
        reader = GitHubReader('token', opener=opener)
        with self.assertRaises(RuntimeError):
            reader('repos/a/b/actions/runs')
        reader('repos/a/b/actions/runs')
        reader('repos/a/b/actions/jobs')
        self.assertEqual(opener.open.call_count, 3)
