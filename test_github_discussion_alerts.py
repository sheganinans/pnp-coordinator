from contextlib import closing
from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import github_discussion_alerts as alerts


def tick(second):
    return int(datetime.fromisoformat(f'2026-11-30T08:31:{second:02d}+00:00').timestamp())


def thread(number, second, role='COLLABORATOR', author='brilliant-hq'):
    return {'number': number, 'url': f'https://github.com/{alerts.REPO}/discussions/{number}',
            'createdAt': f'2026-11-30T08:31:{second:02d}Z', 'author': {'login': author},
            'authorAssociation': role}


def page(nodes, cursor=None):
    return {'repository': {'discussions': {'nodes': nodes,
            'pageInfo': {'hasNextPage': cursor is not None, 'endCursor': cursor}}}}


class UpstreamThreadDiscovery(unittest.TestCase):
    def test_discovers_only_authorized_new_threads_once_across_restart(self):
        older = thread(1, 9)
        collaborator = thread(2, 11)
        member = thread(3, 12, 'MEMBER', 'maintainer')
        contributor = thread(4, 13, 'CONTRIBUTOR', 'other-account')
        own = thread(5, 14, 'COLLABORATOR', 'sheganinans')
        owner = thread(6, 11, 'OWNER', 'open-goat')
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'alerts.sqlite3'
            with closing(alerts.open_state(path)) as db:
                with patch.object(alerts, 'query', return_value=page([older])):
                    self.assertEqual(alerts.observe_threads(db, tick(10)), [])
                responses = [page([own, contributor, member], 'next'), page([owner, collaborator, older])]
                with patch.object(alerts, 'query', side_effect=responses) as query:
                    found = alerts.observe_threads(db, tick(20))
                self.assertEqual([(url, author) for _, _, url, author in found], [
                    (collaborator['url'], 'brilliant-hq'), (owner['url'], 'open-goat'),
                    (member['url'], 'maintainer')])
                self.assertEqual(query.call_args.kwargs, {'cursor': 'next'})
            with closing(alerts.open_state(path)) as db:
                late = thread(7, 12)
                with patch.object(alerts, 'query', return_value=page([late, member, collaborator, older])):
                    self.assertEqual([url for _, _, url, _ in alerts.observe_threads(db, tick(30))], [late['url']])

    def test_failed_page_does_not_advance_checkpoint_or_partially_commit(self):
        first = thread(11, 11)
        second = thread(12, 10)
        with tempfile.TemporaryDirectory() as root, closing(alerts.open_state(Path(root) / 'alerts.sqlite3')) as db:
            with patch.object(alerts, 'query', side_effect=[page([first], 'next'), OSError('read failed')]):
                with self.assertRaises(OSError):
                    alerts.observe_threads(db, tick(10))
            with patch.object(alerts, 'query', return_value=page([first, second])):
                self.assertEqual([url for _, _, url, _ in alerts.observe_threads(db, tick(20))],
                                 [second['url'], first['url']])


if __name__ == '__main__':
    unittest.main()
