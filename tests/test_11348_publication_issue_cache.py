import unittest
from types import SimpleNamespace

from ameesh import github_publication as gp


class Reader:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.paths = []
        self.last_read = None

    def get(self, path, **kwargs):
        self.paths.append(path)
        result = next(self.replies)
        if isinstance(result, Exception):
            raise result
        self.last_read = SimpleNamespace(stale=False)
        return result


class IssueCacheTest(unittest.TestCase):
    def test_partial_pages_are_kept_and_retried_without_advancing_since(self):
        idx = gp.Index(env={}, declared=[], now=10000)
        idx._cache = {"visibility": {}, "titles": {}, "owners": {}}
        idx._save = lambda: None
        idx._issue_reader = Reader([[{"number": n, "title": str(n)} for n in range(100)],
                                    RuntimeError("quota")])
        self.assertEqual(len(idx.titles("a/b")), 100)
        self.assertIn("titles of a/b", idx.incomplete)
        self.assertIsNone(idx._cache["titles"]["a/b"]["since"])
        idx.incomplete.clear()
        idx._issue_reader = Reader([[{"number": n, "title": str(n)} for n in range(100)], []])
        self.assertEqual(len(idx.titles("a/b")), 100)
        self.assertFalse(idx.incomplete)
        self.assertEqual(idx._cache["titles"]["a/b"]["since"], 10000)
        idx.now += gp.TITLES_TTL + 1
        idx._issue_reader = Reader([[{"number": 1, "title": "renamed"}]])
        result = idx.titles("a/b")
        self.assertIn("since=", idx._issue_reader.paths[0])
        self.assertIn(("a/b", 1, "1"), result)
        self.assertIn(("a/b", 1, "renamed"), result)
