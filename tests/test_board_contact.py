"""Match synthetic fixtures through the same shared modes as the server."""
import json
from itertools import islice
from pathlib import Path
import unittest

from tools.board_contact import (contact_candidates, contact_key_name, has_contact_details, has_handle,
                                 normalize_contact, scan_erased_candidates)


class ContactMatcherTests(unittest.TestCase):
    def test_shared_matcher_parity(self):
        fixture = Path(__file__).resolve().parents[1] / 'schemas' / 'fixtures' / 'work-board-contact.json'
        examples = json.loads(fixture.read_text())
        for value, expected in examples['contact']:
            with self.subTest(value=value):
                self.assertEqual(has_contact_details(value), expected)
        for value, expected in examples['lineMask']:
            with self.subTest(line=value):
                self.assertEqual(normalize_contact(value, 'contact', source=True), expected)
        for mode, value, labels, expected in examples['modes']:
            with self.subTest(mode=mode, value=value):
                if mode in ('known', 'knownProse', 'importLegacy'):
                    actual = has_handle(value, labels, mode)
                elif mode in ('key', 'legacyKey'):
                    actual = contact_key_name(value, mode)
                else:
                    membership = {normalize_contact(label, mode) for label in labels}
                    candidates = [value] if mode == 'legacyLabel' else contact_candidates(value, mode)
                    actual = any(normalize_contact(candidate, mode) in membership for candidate in candidates)
                self.assertEqual(actual, expected)
        for example in examples['budget']:
            with self.subTest(budget=example):
                work = {key: example[key] for key in ('operations', 'bytes')}
                checked = set()

                def absent(candidate, mode):
                    self.assertNotIn((candidate, mode), checked)
                    checked.add((candidate, mode))
                    return False

                self.assertEqual(scan_erased_candidates(example['unit'] * example['repeat'], [example['mode']],
                                                        absent, work), example['expected'])
                self.assertEqual(work, {'operations': example['operationsLeft'], 'bytes': example['bytesLeft']})
                self.assertEqual(len(checked), example['checked'])
        self.assertTrue(has_contact_details('akm_' + 'x' * 43))
        limit = examples['entryPoints']['budgetCandidates'] + 1
        length = examples['entryPoints']['budgetWords']
        text = ' '.join(f'clean{index}' for index in range(length))
        self.assertEqual(len(list(islice(contact_candidates(text, 'erasedLegacy'), limit))), limit)
