"""
Test suite for formatting module.
"""

import unittest

from repo_size_guardian.formatting import append_sentence, format_count, format_number


class TestFormatCount(unittest.TestCase):

    def test_singular_and_plural(self):
        self.assertEqual([format_count(count, 'file') for count in (0, 1, 2)],
                         ['0 files', '1 file', '2 files'])

    def test_irregular_plural(self):
        self.assertEqual(format_count(2, "result isn't", "results aren't"), "2 results aren't")


class TestAppendSentence(unittest.TestCase):

    def test_period_is_added_only_when_missing(self):
        self.assertEqual(append_sentence('No media', 'Sorry.'), 'No media. Sorry.')
        self.assertEqual(append_sentence('No media.', 'Sorry.'), 'No media. Sorry.')
        self.assertEqual(append_sentence('不要放圖片。', 'Sorry.'), '不要放圖片。 Sorry.')


class TestFormatNumber(unittest.TestCase):
    """Size-limit numbers render the way a person would write them."""

    def test_integer(self):
        self.assertEqual(format_number(500.0), '500')

    def test_decimal(self):
        self.assertEqual(format_number(1.5), '1.5')

    def test_zero(self):
        self.assertEqual(format_number(0.0), '0')

    def test_large_number_has_no_exponent(self):
        self.assertEqual(format_number(1048576.0), '1048576')


if __name__ == '__main__':
    unittest.main()
