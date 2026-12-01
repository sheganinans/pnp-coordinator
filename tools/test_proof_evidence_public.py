import unittest

from proof_evidence_public import review_method, review_pair


PROOFS = 'https://github.com/open-goat/pequalnp-proofs'
THREAD = f'{PROOFS}/discussions/42'
SOURCE = f'{THREAD}#discussioncomment-52'


def pair():
    return {
        'proofs': [
            {
                'pr': 123, 'head': '1' * 40, 'blob': '2' * 40,
                'statement_sha256': 'a' * 64, 'gap': 'L-meta-123', 'mode': 'lower_bound',
                'acceptance': {'kind': 'upstream_acceptance', 'url': f'{PROOFS}/pull/123#issuecomment-789'},
            },
            {
                'pr': 456, 'head': '3' * 40, 'blob': '4' * 40,
                'statement_sha256': 'a' * 64, 'gap': 'L-meta-123', 'mode': 'lower_bound',
                'acceptance': {'kind': 'canonical_landing', 'url': f'{PROOFS}/commit/{"5" * 40}'},
            },
        ],
        'comparison': {'classification': 'different_argument', 'source_anchor': SOURCE},
    }


def method():
    return {
        'source_url': SOURCE,
        'example': {'commit': '6' * 40, 'path': 'lean/Example.lean'},
        'format_url': SOURCE,
        'reproduced_scope': 'Generated the root checks for one accepted example.',
        'classification': 'regeneration',
    }


class PublicEvidenceTest(unittest.TestCase):
    def test_pair_has_one_key_and_message_in_either_order(self):
        record = pair()
        result = review_pair(record)
        record['proofs'].reverse()
        self.assertEqual(review_pair(record), result)
        key, audience, message = result
        self.assertTrue(key.startswith('pair:open-goat/pequalnp-proofs:'))
        self.assertEqual(audience, 'lead')
        self.assertIn('different argument', message)
        self.assertIn('Benchmark candidate', message)
        self.assertIn(SOURCE, message)
        for proof in record['proofs']:
            self.assertIn(f"{PROOFS}/pull/{proof['pr']}", message)
            self.assertIn(proof['acceptance']['url'], message)
        self.assertNotIn('a' * 64, message)

    def test_pair_requires_exact_same_statement_gap_and_mode(self):
        for field, wrong_value in (('statement_sha256', 'b' * 64), ('gap', 'L-meta-999'), ('mode', 'witness')):
            with self.subTest(field=field):
                record = pair()
                record['proofs'][1][field] = wrong_value
                with self.assertRaises(ValueError):
                    review_pair(record)
                del record['proofs'][1][field]
                with self.assertRaises(ValueError):
                    review_pair(record)

    def test_pair_requires_independent_classification_and_source(self):
        for classification in ('same_mechanism', 'unknown', '', None):
            with self.subTest(classification=classification):
                record = pair()
                record['comparison']['classification'] = classification
                with self.assertRaises(ValueError):
                    review_pair(record)
        record = pair()
        del record['comparison']['source_anchor']
        with self.assertRaises(ValueError):
            review_pair(record)
        record = pair()
        record['comparison'] = {
            'classification': 'different_construction',
            'source_anchor': f'{PROOFS}/blob/{"3" * 40}/lean/Proof.lean#L4-L8',
        }
        self.assertIn('different construction', review_pair(record)[2])

    def test_pair_rejects_reused_identity_and_unbound_evidence(self):
        for field in ('pr', 'head', 'blob'):
            with self.subTest(field=field):
                record = pair()
                record['proofs'][1][field] = record['proofs'][0][field]
                with self.assertRaises(ValueError):
                    review_pair(record)
        for url in (
                f'{PROOFS}/pull/999#issuecomment-789',
                f'{PROOFS}/pull/123',
                f'{PROOFS.replace("open-goat", "fork")}/pull/123#issuecomment-789',
                f'{PROOFS}/pull/123#issuecomment-789?private=secret'):
            with self.subTest(url=url):
                record = pair()
                record['proofs'][0]['acceptance']['url'] = url
                with self.assertRaises(ValueError):
                    review_pair(record)
        record = pair()
        record['proofs'][1]['acceptance']['url'] = f'{PROOFS}/commit/main'
        with self.assertRaises(ValueError):
            review_pair(record)

    def test_method_keys_by_canonical_event_and_routes_only_to_lead(self):
        record = method()
        key, audience, message = review_method(record)
        self.assertEqual(key, f'method:{SOURCE}')
        self.assertEqual(audience, 'lead')
        self.assertIn('regeneration, not proof', message)
        self.assertIn(SOURCE, message)
        self.assertIn(f'{PROOFS}/blob/{"6" * 40}/lean/Example.lean', message)
        record['source_url'] = 'https://GitHub.COM/Open-Goat/PEqualNP-Proofs/discussions/42/#discussioncomment-52'
        record['example']['commit'] = '7' * 40
        self.assertEqual(review_method(record)[0], key)
        record['source_url'] = THREAD
        self.assertEqual(review_method(record)[0], f'method:{THREAD}')
        record['source_url'] = f'{THREAD}#discussioncomment-53'
        self.assertNotEqual(review_method(record)[0], key)

    def test_method_rejects_missing_and_unpinned_evidence(self):
        for field in method():
            with self.subTest(missing=field):
                record = method()
                del record[field]
                with self.assertRaises(ValueError):
                    review_method(record)
        for field, bad in (
                ('source_url', f'{THREAD}#comments'), ('source_url', f'{SOURCE}?junk=1'),
                ('source_url', PROOFS), ('format_url', 'file:///private/generator'),
                ('format_url', 'https://secret@example.org/generator'),
                ('classification', 'new_proof'), ('reproduced_scope', '   '),
                ('reproduced_scope', 'scope line one\nline two')):
            with self.subTest(field=field, bad=bad):
                record = method()
                record[field] = bad
                with self.assertRaises(ValueError):
                    review_method(record)
        for field, bad in (
                ('commit', 'main'), ('path', '../private/secret.lean'),
                ('path', '/home/author/private.lean')):
            with self.subTest(field=field, bad=bad):
                record = method()
                record['example'][field] = bad
                with self.assertRaises(ValueError):
                    review_method(record)

    def test_method_does_not_echo_review_text_or_unvetted_links(self):
        record = method()
        record['reproduced_scope'] = 'Generated root checks; reviewer scratch path /private/secret-scope.'
        record['format_url'] = 'https://example.com/generator?tracking=secret-format'
        key, _, message = review_method(record)
        for private in ('secret-scope', 'secret-format', '/private/'):
            self.assertNotIn(private, key)
            self.assertNotIn(private, message)


if __name__ == '__main__':
    unittest.main()
