# SPDX-License-Identifier: AGPL-3.0-only
"""#9873 : borner les dépôts privés du cache APRÈS les avoir filtrés.

Le cache de visibilité mêle dépôts publics et privés dans l'ordre de leur
découverte. Un dépôt privé découvert après vingt dépôts publics restait hors
des titres surveillés par la garde de publication (#9865)."""
import json
import re
import time
import unittest

from ameesh import github_publication as gp

PRIVATE = "acme/secret-app"
TITLE = "Rotate the payment provider key in staging"


def fake_read(titles):
    """Un `gh api` de lecture qui ne sert que les tickets d'un dépôt."""
    def read(argv):
        match = re.match(r"repos/([^/]+/[^/]+)/issues\?.*page=(\d+)", argv[1])
        if match:
            rows = titles.get(match.group(1), []) if match.group(2) == "1" else []
            return 0, "".join(json.dumps([n, t]) + "\n" for n, t in rows), ""
        return 1, "", "HTTP 404"
    return read


def index_with_cache(visibility, titles):
    idx = gp.Index(env={}, read=fake_read(titles), declared=())
    idx._cache = {"visibility": visibility, "titles": {}, "owners": {}}
    return idx


class PrivateTitlesBoundTest(unittest.TestCase):

    def test_private_repo_after_twenty_public_entries_is_checked(self):
        until = time.time() + 3600
        visibility = {"public/repo-%02d" % i: ["public", until] for i in range(20)}
        visibility[PRIVATE] = ["private", until]
        idx = index_with_cache(visibility, {PRIVATE: [(527, TITLE)]})
        self.assertIn((PRIVATE, 527, TITLE), idx.private_titles())

    def test_the_bound_still_limits_private_repositories(self):
        until = time.time() + 3600
        visibility = {"acme/private-%02d" % i: ["private", until] for i in range(25)}
        titles = {repo: [(number, "Private ticket %d with enough words" % number)]
                  for number, repo in enumerate(visibility)}
        idx = index_with_cache(visibility, titles)
        rows = idx.private_titles()
        self.assertEqual(len(rows), gp.MAX_PRIVATE_REPOS)
        self.assertEqual({repo for repo, _number, _title in rows},
                         {"acme/private-%02d" % i for i in range(gp.MAX_PRIVATE_REPOS)})

    def test_a_declared_repository_is_not_read_twice_from_the_cache(self):
        until = time.time() + 3600
        idx = gp.Index(env={}, read=fake_read({PRIVATE: [(527, TITLE)]}),
                       declared=[PRIVATE])
        idx._cache = {"visibility": {PRIVATE: ["private", until]},
                      "titles": {}, "owners": {}}
        self.assertEqual(idx.private_titles(), [(PRIVATE, 527, TITLE)])


if __name__ == "__main__":
    unittest.main()
