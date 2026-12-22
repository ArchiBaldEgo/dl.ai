"""Дополнительные unit-тесты веток ai/services/code_carver.py (coverage)."""

from __future__ import annotations

import re
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from ai.services import code_carver


class CodeCarverEdgeCoverageTests(SimpleTestCase):
    def test_protected_labels_data_directive(self):
        protected = code_carver._candidate_protected_labels(["dw Code, Data"], "")
        self.assertIn("code", protected)
        self.assertIn("data", protected)

    def test_prose_heading_balancing_parens_returns_false(self):
        self.assertFalse(
            code_carver._is_prose_heading_line("Answer (a) (b):")
        )

    def test_looks_like_code_blank_lines(self):
        self.assertFalse(code_carver._looks_like_code("   \n\t", ""))

    def test_looks_like_code_only_comments_with_ext(self):
        self.assertFalse(
            code_carver._looks_like_code("// comment\n/* block */", ".c")
        )

    def test_is_prose_sentence_in_comment_flag(self):
        self.assertFalse(code_carver._is_prose_sentence("anything at all", in_comment=True))

    def test_is_prose_sentence_blank_after_masking_with_ext(self):
        self.assertFalse(code_carver._is_prose_sentence("// comment", ".c"))

    def test_is_prose_sentence_legacy_pure_inline_comment(self):
        self.assertFalse(code_carver._is_prose_sentence("// comment", ""))

    def test_line_is_code_in_comment_flag(self):
        self.assertTrue(code_carver._line_is_code("not code", in_comment=True))

    def test_line_is_code_comment_line_with_ext(self):
        self.assertFalse(code_carver._line_is_code("// comment", ".c"))

    def test_is_trailing_prose_in_comment_flag(self):
        self.assertFalse(code_carver._is_trailing_prose("anything", in_comment=True))

    def test_is_trailing_prose_comment_line_with_ext(self):
        self.assertTrue(code_carver._is_trailing_prose("// c", ext=".c"))

    def test_trim_prose_tail_stops_at_block_comment(self):
        lines = ["mov ax, 1", "/* comment"]
        self.assertEqual(code_carver._trim_prose_tail(lines, ".c"), lines)

    def test_code_follows_heading_skips_blank_line(self):
        lines = ["Alternative:", "", "mov ax, 1"]
        self.assertTrue(code_carver._code_follows_heading(lines, 0))

    def test_code_follows_heading_no_lines_after(self):
        self.assertFalse(code_carver._code_follows_heading(["Alternative:"], 0))

    def test_alternative_is_tail_blank_lines_to_eof(self):
        lines = ["Alternative:", "", ""]
        self.assertTrue(code_carver._alternative_is_tail(lines, 0))

    def test_normalize_glue_empty(self):
        self.assertEqual(code_carver.normalize_dl_marker_glue(""), "")

    def test_strip_code_fence_lines_empty(self):
        self.assertEqual(code_carver.strip_code_fence_lines(""), "")


class CommentScannerCoverageTests(SimpleTestCase):
    def test_multiline_triple_string_state(self):
        with patch.dict(code_carver._BLOCK_COMMENT_DELIMS, {".py": ()}):
            scan = code_carver._scan_comment_spans(
                ['x = """start', "middle no close", 'end"""', "y = 1"], ".py"
            )
        self.assertIn(1, scan.span_lines)
        self.assertIn(2, scan.span_lines)
        self.assertEqual(scan.blanked[0], "x =         ")
        self.assertEqual(scan.blanked[1], "               ")

    def test_same_line_triple_string(self):
        with patch.dict(code_carver._BLOCK_COMMENT_DELIMS, {".py": ()}):
            scan = code_carver._scan_comment_spans(['x = """hi"""'], ".py")
        self.assertEqual(scan.blanked[0], "x =         ")
        self.assertEqual(scan.span_lines, frozenset())

    def test_single_line_string_backslash_before_quote_and_at_eol(self):
        scan = code_carver._scan_comment_spans(
            ['s = "a\\"b";', 't = "abc\\'], ".c"
        )
        self.assertNotIn('"', scan.blanked[0])
        self.assertIn("s =", scan.blanked[0])
        self.assertNotIn("abc", scan.blanked[1])

    def test_python_doc_prefix_not_code(self):
        scan = code_carver._scan_comment_spans([r'r"""doc"""'], ".py")
        self.assertEqual(scan.span_lines, frozenset({0}))
        self.assertIn(0, scan.block_span_lines)

    def test_comment_span_lines_returns_indices(self):
        self.assertEqual(
            code_carver._comment_span_lines(["/* a */", "x = 1;"], ".c"),
            frozenset({0}),
        )


class ProseHelpersCoverageTests(SimpleTestCase):
    def test_mid_prose_lines_legacy_comment_skipped(self):
        code = "int main() {\n// comment line here\n}"
        self.assertEqual(code_carver._mid_prose_lines(code, ""), [])

    def test_mid_prose_lines_legacy_prose_hit(self):
        code = "int main() {\nwe need the values here\n}"
        self.assertEqual(
            code_carver._mid_prose_lines(code, ""),
            ["we need the values here"],
        )

    def test_cut_mid_prose_legacy_keeps_comment(self):
        code = "int main() {\n// comment line\nwe need the values\n}"
        cleaned, cut = code_carver._cut_mid_prose(code, "")
        self.assertIn("// comment line", cleaned)
        self.assertEqual(cut, 1)

    def test_last_index_present_and_absent(self):
        m = code_carver._last_index(re.compile("a"), "bb aa")
        self.assertIsNotNone(m)
        self.assertIsNone(code_carver._last_index(re.compile("z"), "bb aa"))

    def test_strip_prose_tail_empty_line_popped(self):
        got = code_carver._strip_prose_tail(["mov ax, 1", ""], ext="")
        self.assertEqual(got, ["mov ax, 1"])

    def test_strip_prose_tail_stops_at_block_comment(self):
        lines = ["/* block", "comment */"]
        self.assertEqual(code_carver._strip_prose_tail(lines, ext=".c"), lines)


class AsmCarverCoverageTests(SimpleTestCase):
    def test_candidates_for_anchor_skips_blank_before_jmp_ends(self):
        lines = ["jmp begin", "begin:", "mov ax, 1", "ends:", "", "jmp ends"]
        self.assertEqual(
            code_carver._asm_candidates_for_anchor(lines, 0, ".asm"),
            (0, 5, False),
        )

    def test_asm_candidates_masm_no_end_and_no_data(self):
        self.assertEqual(
            code_carver._asm_candidates([".model small", "mov ax, bx"], ext=".asm"),
            [],
        )

    def test_asm_carver_short_circuits(self):
        with patch.object(code_carver, "strip_code_fence_lines", return_value=""):
            self.assertEqual(
                code_carver.extract_asm_i86(
                    "jmp begin\nbegin:\nmov ax, 1\njmp ends\nends:\n;$E\n"
                ),
                "",
            )
        with patch.object(code_carver, "strip_prose_heading_lines", return_value=""):
            self.assertEqual(
                code_carver.extract_asm_i86(
                    "jmp begin\nbegin:\nmov ax, 1\njmp ends\nends:\n;$E\n"
                ),
                "",
            )

    def test_asm_candidate_prose_rejected(self):
        text = (
            "jmp begin\n"
            "begin:\n"
            "we need the values and we have the data here\n"
            "we need the values and we have the data here\n"
            "we need the values and we have the data here\n"
            "we need the values and we have the data here\n"
            "jmp ends\n"
            "ends:\n"
            ";$E\n"
        )
        self.assertEqual(code_carver.extract_asm_i86(text), "")

    def test_asm_candidate_too_short(self):
        self.assertEqual(
            code_carver.extract_asm_i86("jmp begin\nbegin:\nends:\n"), ""
        )

    def test_asm_candidate_becomes_short_after_mid_prose_cut(self):
        text = (
            "jmp begin\n"
            "begin:\n"
            "we need the values\n"
            "we need the values\n"
            "ends:\n"
        )
        self.assertEqual(code_carver.extract_asm_i86(text), "")

    def test_extract_asm_empty(self):
        self.assertEqual(code_carver.extract_asm_i86(""), "")

    def test_collapse_empty_and_distinct_candidates(self):
        self.assertEqual(code_carver.collapse_duplicated_asm_answer(""), "")
        text = (
            "jmp begin\n"
            "begin:\n"
            "mov ax, 1\n"
            "mov bx, 2\n"
            "ends:\n"
            "jmp ends\n"
            "end start\n"
            "jmp begin\n"
            "begin:\n"
            "mov ax, 3\n"
            "mov bx, 4\n"
            "ends:\n"
            "jmp ends\n"
            "end start\n"
        )
        self.assertEqual(code_carver.collapse_duplicated_asm_answer(text), text)


class MpaCarverCoverageTests(SimpleTestCase):
    def test_salvage_fewer_than_two_mains(self):
        self.assertIsNone(
            code_carver._salvage_glued_mpa(["int main() {", "}"])
        )

    def test_salvage_too_short(self):
        cand = ["int x;", "int main() {", "}", "int main() {", "}"]
        self.assertIsNone(code_carver._salvage_glued_mpa(cand))

    def test_salvage_unbalanced_braces(self):
        cand = [
            "int x;",
            "int y;",
            "int main() {",
            "int main() {",
            "}",
            "}",
        ]
        self.assertIsNone(code_carver._salvage_glued_mpa(cand))

    def test_salvage_main_count_not_one(self):
        cand = [
            "int x;",
            "int y;",
            "int main() {",
            "int main() {",
            "}",
            "}",
        ]
        first = SimpleNamespace(blanked=cand, span_lines=frozenset(),
                                block_span_lines=frozenset())
        second = SimpleNamespace(blanked=[" "] * 5, span_lines=frozenset(),
                                 block_span_lines=frozenset())
        with patch.object(code_carver, "_scan_comment_spans",
                          side_effect=[first, second]):
            self.assertIsNone(code_carver._salvage_glued_mpa(cand))

    def test_extract_mpa_empty(self):
        self.assertEqual(code_carver.extract_mpa_c(""), "")

    def test_extract_mpa_empty_candidate_short_circuits(self):
        text = "int x __in __bits(8);\nint main() {\nx = 1;\n}\n"
        with patch.object(code_carver, "strip_code_fence_lines", return_value=""):
            self.assertEqual(code_carver.extract_mpa_c(text), "")
        with patch.object(code_carver, "strip_prose_heading_lines", return_value=""):
            self.assertEqual(code_carver.extract_mpa_c(text), "")

    def test_extract_mpa_multi_main_strict_and_relaxed(self):
        text = "int main() {\nint main() {\n}\n}\n"
        self.assertEqual(code_carver.extract_mpa_c(text), "")
        self.assertEqual(code_carver.extract_mpa_c(text, relaxed=True), "")

    def test_extract_mpa_relaxed_truncates_to_last_main(self):
        text = "int main() {\nint main() {\nx = 1;\n}\n}\n"
        got = code_carver.extract_mpa_c(text, relaxed=True)
        self.assertIn("int main()", got)
        self.assertIn("x = 1;", got)

    def test_extract_mpa_unbalanced_open_rejected(self):
        text = (
            "int x __in __bits(8);\n"
            "int main() {\n"
            "x = 1;\n"
            "y = 2;\n"
        )
        self.assertEqual(code_carver.extract_mpa_c(text), "")

    def test_extract_mpa_prose_candidate_rejected(self):
        text = (
            "int main() {\n"
            + "we need the data\n" * 5
            + "}\n"
        )
        self.assertEqual(code_carver.extract_mpa_c(text), "")

    def test_extract_mpa_prose_after_mid_cut_rejected(self):
        decl = (
            "int we need the this that these those it its is are was were "
            "be been being __in __bits(8) x;\n"
        )
        middle = " ".join(["zzz"] * 150) + "\n"
        text = decl + "int main() {\n" + middle + "}\n"
        self.assertEqual(code_carver.extract_mpa_c(text), "")

    def test_extract_mpa_cut_leaves_short_non_code(self):
        text = (
            "int main we need the data.\n"
            "we need { the data.\n"
            "zzz\n"
            "we need the data values\n"
            "}\n"
        )
        self.assertEqual(code_carver.extract_mpa_c(text), "")


class MiscCarverCoverageTests(SimpleTestCase):
    def test_empty_inputs(self):
        self.assertFalse(code_carver.has_mpa_markers(""))
        self.assertFalse(code_carver.has_asm_markers(""))
        self.assertTrue(code_carver.language_code_incomplete("", ".mpc"))
        self.assertFalse(code_carver.has_language_marker("", ".mpc"))

    def test_cut_prose_lines_empty_heading_and_cyrillic(self):
        self.assertEqual(code_carver.cut_prose_lines(""), "")
        text = (
            "int main() {\n"
            "Код:\n"
            "int x = 1;\n"
            "int у = 2;\n"
            "}\n"
        )
        got = code_carver.cut_prose_lines(text, ".mpc")
        self.assertNotIn("Код:", got)
        self.assertNotIn("у", got)
        self.assertIn("int x = 1;", got)
