import unittest

from app.chunking import split_for_phonon


class SplitForPhononTests(unittest.TestCase):
    def test_prefers_a_short_sentence_to_breaking_the_next_one(self):
        text = 'Short. ' + ('word ' * 20).strip()
        chunks = split_for_phonon(text, limit=40)
        self.assertEqual(chunks[0], 'Short.')
        self.assertEqual(' '.join(chunks), text)

    def test_unbreakable_word_is_split_instead_of_rejected(self):
        text = 'x' * 107
        chunks = split_for_phonon(text, limit=40)
        self.assertEqual([len(c) for c in chunks], [40, 40, 27])
        self.assertEqual(''.join(chunks), text)

    def test_long_reply_streams_as_sentence_bounded_parts_without_loss(self):
        text = ('First sentence. ' * 22) + 'Final thought.'
        chunks = split_for_phonon(text, limit=100)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c) <= 100 for c in chunks))
        self.assertTrue(all(c.endswith('.') for c in chunks))
        self.assertEqual(' '.join(chunks), ' '.join(text.split()))
