from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
import unittest
from unittest.mock import patch

import github_alerts as alerts


def thread(number, at='2026-11-29T14:46:31Z', *, repo=alerts.UPSTREAM, reason='comment', private=False):
    return {'repository': {'full_name': repo, 'private': private}, 'reason': reason,
            'updated_at': at, 'subject': {'type': 'Discussion',
            'url': f'https://api.github.com/repos/{repo}/discussions/{number}'}}


class InboxAlerts(unittest.TestCase):
    def test_recover_failed_page_and_report_each_public_thread_revision_once(self):
        now = int(datetime(2026, 11, 29, 14, 47, tzinfo=timezone.utc).timestamp())
        reply = thread(74051)
        mention = thread(42, repo='public-org/a-repo', reason='mention')
        private_mention = thread(17, repo='private-org/hidden', reason='mention', private=True)
        unrelated = thread(18, repo='other-org/other-repo')
        inbox = alerts.Inbox()
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'inbox.sqlite3'
            with closing(alerts.open_state(path)) as db:
                with patch.object(inbox, 'page', side_effect=[([reply], True), alerts.Unavailable('page two')]):
                    with self.assertRaises(alerts.Unavailable):
                        alerts.observe(db, inbox, now)
                self.assertEqual(db.execute('SELECT url FROM event').fetchall(), [])
            with closing(alerts.open_state(path)) as db:
                with patch.object(inbox, 'page', side_effect=[([reply], True), ([mention, private_mention, unrelated], False)]):
                    first = alerts.observe(db, inbox, now + 60)
                self.assertEqual({(r[2], r[3]) for r in first}, {
                    ('https://github.com/open-goat/pequalnp-proofs/discussions/74051', 'participating thread'),
                    ('https://github.com/public-org/a-repo/discussions/42', 'mention thread'),
                })
            with closing(alerts.open_state(path)) as db:
                with patch.object(inbox, 'page', return_value=([reply, thread(74051, '2026-11-29T14:48:03Z')], False)):
                    repeated = alerts.observe(db, inbox, now + 120)
                self.assertEqual([(r[1], r[2]) for r in repeated], [
                    ('2026-11-29T14:48:03Z', 'https://github.com/open-goat/pequalnp-proofs/discussions/74051')])

    def test_rate_limited_poll_cannot_restart_at_default_interval(self):
        inbox = alerts.Inbox()
        response = subprocess.CompletedProcess([], 1, b'HTTP/2 429 Too Many Requests\r\n'
                     b'X-Poll-Interval: 120\r\nRetry-After: 180\r\n\r\n{}', b'')
        with patch('github_alerts.subprocess.run', return_value=response):
            with self.assertRaisesRegex(alerts.Unavailable, 'HTTP 429'):
                inbox.page('2026-11-29T14:46:00Z', 1)
        self.assertEqual(inbox.wait, 180)


if __name__ == '__main__':
    unittest.main()
