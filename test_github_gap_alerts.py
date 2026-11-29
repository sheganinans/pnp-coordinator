from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import github_discussion_alerts as priority
import github_gap_alerts as gap_alerts


BASE = 'https://github.com/open-goat/pequalnp-proofs/discussions/74051'
AT = '2026-11-29T14:46:31Z'
NOW = int(datetime(2026, 11, 29, 14, 47, tzinfo=timezone.utc).timestamp())


class GapMentions(TestCase):
    def test_mentions_use_exact_ids_and_do_not_repeat_on_edits(self):
        gaps = {'L-meta-501', 'L-clb-42'}
        def row(suffix, text, **other):
            return dict(url=BASE+suffix, createdAt=AT, bodyText=text, **other)
        nested = '#discussioncomment-20001916'
        first = [row('', 'not L-meta-5010 or other-L-meta-501'), row(nested, 'L_meta_501')]
        second = [row(nested, 'L-meta-501 and L-clb-42', lastEditedAt='2026-11-29T14:47:00Z')]
        found = []
        with TemporaryDirectory() as tmp:
            dbpath = Path(tmp)/'alerts.sqlite3'
            with closing(gap_alerts.open_state(dbpath)) as db:
                gap_alerts.setup(db)
                with patch.object(gap_alerts, 'changed_threads', return_value=[(74051,AT)]), \
                     patch.object(gap_alerts, 'read_threads', return_value=[(74051,first)]):
                    gap_alerts.observe(db,gaps,NOW,lambda *args:found.append(args))
            with closing(gap_alerts.open_state(dbpath)) as db:
                with patch.object(gap_alerts, 'changed_threads', return_value=[(74051,'2026-11-29T14:47:00Z')]), \
                     patch.object(gap_alerts, 'read_threads', return_value=[(74051,second)]):
                    gap_alerts.observe(db,gaps,NOW+30,lambda *args:found.append(args))
        self.assertEqual([(entry[2],entry[3]) for entry in found], [('L-meta-501',BASE+nested),('L-clb-42',BASE+nested)])

    def test_opt_in_nested_permalink_resolves_to_its_parent_and_dedups_overlap(self):
        reply = dict(id='reply',url=BASE+'#discussioncomment-2',createdAt=AT,author={'login':'someone'})
        def page(*nodes):
            return dict(nodes=nodes,pageInfo=dict(hasNextPage=False,endCursor=None))
        anchor = dict(id='parent',url=BASE+'#discussioncomment-1',createdAt=AT,author={'login':'someone'},replies=page(reply))
        with patch.object(priority, 'query', return_value={'repository':{'discussion':dict(
            id='thread',number=74051,url=BASE,comments=page(anchor))}}):
            self.assertEqual(priority.comment_anchor(reply['url']), ('parent', anchor['url']))
        with TemporaryDirectory() as tmp, closing(gap_alerts.open_state(Path(tmp)/'priority.sqlite3')) as db:
            first = priority.record_replies(db, [(BASE,AT,reply)])
            with patch.object(priority,'query',return_value={'nodes':[dict(
                id='parent',discussion={'url':BASE},replies=page(reply))]}):
                second = priority.record_replies(db,priority.comment_replies([(reply['url'],'parent',AT)]))
            self.assertEqual([(row[1],row[2]) for row in first], [(AT,reply['url'])])
            self.assertEqual(second, [])
