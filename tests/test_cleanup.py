import time
import unittest

from app.cleanup import clean_agent_text


class CleanAgentTextTests(unittest.TestCase):
    def test_unmatched_link_syntax_has_bounded_cleanup_time(self):
        for text in ('[' * 32000, '[label](' * 4000):
            with self.subTest(prefix=text[:8]):
                start = time.process_time()
                self.assertEqual(clean_agent_text(text), text)
                self.assertLess(time.process_time() - start, 0.2)

    def test_unfinished_link_preserves_later_lines(self):
        self.assertEqual(clean_agent_text('Keep [draft](unfinished\nNext (aside) and [guide](url).'),
                         'Keep [draft](unfinished\nNext (aside) and guide.')

    def test_unfinished_link_does_not_consume_a_later_balanced_link(self):
        self.assertEqual(clean_agent_text('Keep [draft](unfinished with [guide](url).'),
                         'Keep [draft](unfinished with guide.')

    def test_link_destination_handles_nested_parentheses_and_escapes(self):
        raw = r'Read [the guide](https://example.invalid/a(b(c))/d\)e\(f\\) now.'
        self.assertEqual(clean_agent_text(raw), 'Read the guide now.')

    def test_links_respect_escaped_label_delimiters(self):
        raw = r'Keep \[literal](text) and read [the \[guide\]](url).'
        self.assertEqual(clean_agent_text(raw), r'Keep \[literal](text) and read the [guide].')

    def test_image_line_requires_a_balanced_destination(self):
        raw = 'Before.\n![diagram](a(b).png)\n![unfinished](a\\)\nAfter.'
        self.assertEqual(clean_agent_text(raw), 'Before.\n![unfinished](a\\)\nAfter.')

    def test_removes_citation_tags_without_mangling_identifiers(self):
        raw = 'The `INVALID_FINAL_ANSWER` flag is set. citeturn0search1\n---\nNext.'
        self.assertEqual(clean_agent_text(raw), 'The INVALID_FINAL_ANSWER flag is set.\nNext.')

    def test_unclosed_native_citation_openers_have_bounded_cleanup_time(self):
        malformed = '\ue200cite\ue202' * 5300
        text = malformed + '\nKeep\ue200cite\ue202turn0search1\ue201 this.'
        start = time.process_time()
        self.assertEqual(clean_agent_text(text), malformed + '\nKeep this.')
        self.assertLess(time.process_time() - start, 0.2)

    def test_removes_inline_markup_but_keeps_list_words(self):
        raw = '## Result\n- **Done**: _ready_ ✅ [1]\n![diagram](img.png)\n> Read `README.md`.'
        self.assertEqual(clean_agent_text(raw), 'Result\nDone: ready\nRead README.md.')

    def test_source_tail_marker_inside_fence_does_not_drop_following_prose(self):
        text = 'Before.\n````text\n--- SOURCE LINKS ---\n[terminal] fixture\n```\n````\nAfter.'
        self.assertEqual(clean_agent_text(text),
                         'Before.\nSee the code in the conversation history.\nAfter.')

    def test_adjacent_fences_emit_only_one_notice(self):
        self.assertEqual(clean_agent_text('```\n```\n' * 4000),
                         'See the code in the conversation history.')

    def test_adjacent_tables_emit_only_one_notice(self):
        self.assertEqual(clean_agent_text('A | B\n- | -\nx | y\n\n' * 4),
                         'Table omitted; see the conversation.')

    def test_tool_scaffold_markers_do_not_strip_prose(self):
        text = ('The literal [terminal] marker is useful.\n'
                '[terminal](https://example.invalid) docs.\n'
                '[terminal] tool output\n'
                '[/OUT-OF-BAND USER MESSAGE]\n'
                'Continue.')
        self.assertEqual(clean_agent_text(text),
                         'The literal [terminal] marker is useful.\nterminal docs.\nContinue.')

    def test_table_becomes_one_spoken_placeholder(self):
        raw = 'Status:\n| Item | State |\n| --- | --- |\n| Build | passed |\nNext step.'
        self.assertEqual(
            clean_agent_text(raw),
            'Status:\nTable omitted; see the conversation.\nNext step.',
        )

    def test_pipe_table_without_outer_pipes_requires_separator_row(self):
        raw = ('Label | Value\n:--- | ---:\nBuild | passed\nNext step.\n'
               '| This | is prose |\n| So | is this |')
        self.assertEqual(clean_agent_text(raw),
                         'Table omitted; see the conversation.\nNext step.\n'
                         '| This | is prose |\n| So | is this |')

    def test_retains_literal_numeric_lists_but_strips_single_citations(self):
        self.assertEqual(clean_agent_text('Use [1, 2] for the example [1].'),
                         'Use [1, 2] for the example .')

    def test_removes_agent_scaffolding_without_rewriting_numbers(self):
        raw = (
            '# Update\n'
            'The **API** returned 404. [Read guide](https://example.com).\n'
            '```python\nprint(42)\n```\n'
            '[terminal] tool output\n'
            '--- SOURCE LINKS ---\n- https://example.com/source\n'
        )
        self.assertEqual(
            clean_agent_text(raw),
            'Update\nThe API returned 404. Read guide.\n'
            'See the code in the conversation history.',
        )
