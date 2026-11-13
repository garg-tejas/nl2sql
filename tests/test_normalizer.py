"""No models, requests, dataset downloads, or database needed."""

import unittest

from benchmarks.core.normalizer import SQLNormalizer, TEXT_MATCH_PROTOCOL
from benchmarks.core.results import BenchmarkReport


class NormalizerTests(unittest.TestCase):
    def test_keyword_case_spacing_comments_and_optional_terminator(self):
        self.assertTrue(SQLNormalizer.exact_match(
            "SELECT name,id FROM people WHERE id>=1; -- end",
            "select name , id /* explanation */ from people where id >= 1",
        ))

    def test_literal_case_is_data(self):
        self.assertFalse(SQLNormalizer.exact_match("SELECT 'Alice'", "SELECT 'alice'"))

    def test_sqlite_does_not_fold_unicode_identifier_case(self):
        self.assertFalse(SQLNormalizer.exact_match("SELECT Ä FROM items", "SELECT ä FROM items"))

    def test_literal_whitespace_and_punctuation_are_data(self):
        for first, second in [("a  b", "a b"), ("a,b", "a, b"), ("x=1", "x = 1"), ("a\nb", "a b")]:
            with self.subTest(first=first):
                self.assertFalse(SQLNormalizer.exact_match(f"SELECT '{first}'", f"SELECT '{second}'"))

    def test_comment_markers_inside_literals_survive(self):
        sql = "SELECT '--Keep /* ALL */ this'"
        self.assertIn("'--Keep /* ALL */ this'", SQLNormalizer.normalize(sql))
        self.assertFalse(SQLNormalizer.exact_match(sql, "SELECT ''"))

    def test_quoted_identifiers_and_strings_are_not_interchangeable(self):
        for first, second in [('"name"', "'name'"), ('`Name`', '`name`'), ('[Name]', '[name]')]:
            with self.subTest(first=first):
                self.assertFalse(SQLNormalizer.exact_match(f"SELECT {first}", f"SELECT {second}"))

    def test_doubled_quote_escapes_and_unicode_are_preserved(self):
        for token in ["'Alice''s résumé'", '"A""B"', '`A``B`', "'😀\nDo -- not change'", "'end;'", "X'ABCD'"]:
            with self.subTest(token=token):
                self.assertTrue(SQLNormalizer.exact_match(f"SELECT {token};", f"select {token}"))

    def test_unterminated_quotes_comments_and_empty_queries_do_not_match(self):
        for value in ["SELECT 'missing", 'SELECT "missing', "SELECT `missing", "SELECT [missing", "SELECT 1 /* missing", "", "-- comment", ";"]:
            with self.subTest(value=value):
                self.assertFalse(SQLNormalizer.exact_match(value, value))

    def test_tokens_and_numeric_values_cannot_merge_through_normalization(self):
        for first, second in [("SELECT foo bar", "SELECT foobar"), ("SELECT 1.0", "SELECT 1 . 0"), ("SELECT 1e+2", "SELECT 1 e + 2"), ("SELECT 1 >= 0", "SELECT 1 > = 0"), ("SELECT 1; SELECT 2", "SELECT 1 SELECT 2")]:
            with self.subTest(first=first):
                self.assertFalse(SQLNormalizer.exact_match(first, second))

    def test_comment_removal_preserves_token_boundaries(self):
        self.assertTrue(SQLNormalizer.exact_match("SELECT/* note */name FROM people", "select name from people"))
        self.assertFalse(SQLNormalizer.exact_match("SELECT foo/* note */bar", "SELECT foobar"))

    def test_named_parameter_case_and_indices_are_preserved(self):
        for first, second in [(":Name", ":name"), ("@Name", "@name"), ("$Name", "$name"), ("?1", "?2")]:
            with self.subTest(first=first):
                self.assertFalse(SQLNormalizer.exact_match(f"SELECT {first}", f"SELECT {second}"))

    def test_report_can_identify_changed_text_protocol(self):
        report = BenchmarkReport(text_match_protocol=dict(TEXT_MATCH_PROTOCOL))
        self.assertEqual(report.to_dict()["text_match_protocol"]["version"], 2)
        self.assertIsNone(BenchmarkReport().to_dict()["text_match_protocol"])


if __name__ == "__main__":
    unittest.main()
