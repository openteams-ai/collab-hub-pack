"""Regression coverage for the PR description check (standard library only).

The canonical copy lives in openteams-ai/collab-hub-pack; other repositories
vendor it unchanged, so change it there first.
"""

import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

from check_pr_body import MAX_CHARS, MAX_LINE_BREAKS, MIN_CHARS, _annotation, check_pr_body

MARKER = "<!-- reviewer-context -->"
CONTEXT = "\n\n" + MARKER + "\n\n## Validation\n\n<!-- notes -->\n| a | b |\n|---|---|\n"
# A paragraph long enough on its own to satisfy MIN_CHARS.
PADDING = "Retry the token refresh once before signing the user out."
TEMPLATE = Path(__file__).resolve().parent.parent / ".github" / "pull_request_template.md"


def marked(summary: str) -> str:
    """A PR body with exactly this summary above the marker."""
    return summary + CONTEXT


def body(summary: str) -> str:
    """A PR body with this summary, padded past MIN_CHARS with a final paragraph."""
    return marked(summary + "\n\n" + PADDING)


class CheckPrBodyTests(unittest.TestCase):
    def assertOneError(self, text: str, fragment: str):
        errors = check_pr_body(text)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn(fragment, errors[0])

    def test_plain_summary_passes(self):
        summary = "Fixes #12\n\nRetry the token refresh once.\n\nBREAKING CHANGE: drop v1 config"
        self.assertEqual(check_pr_body(body(summary)), [])

    def test_crlf_body_passes(self):
        self.assertEqual(check_pr_body(body("Fixes #12").replace("\n", "\r\n")), [])

    def test_attribution_line_passes(self):
        summary = "Fixes #12\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)"
        self.assertEqual(check_pr_body(body(summary)), [])

    def test_missing_marker(self):
        self.assertOneError("Fixes #12\n\n" + PADDING, "has no <!-- reviewer-context --> marker")

    def test_marker_not_on_own_line(self):
        for text in (PADDING + " " + MARKER + "\nContext", MARKER + "\nContext", PADDING + "\n" + MARKER + " x"):
            with self.subTest(text=text):
                self.assertOneError(text, "on a line of its own")

    def test_marker_may_be_last_line(self):
        for end in ("", "\n", "\n\n"):
            with self.subTest(end=end):
                self.assertEqual(check_pr_body(PADDING + "\n" + MARKER + end), [])

    def test_only_text_above_first_marker_line_is_checked(self):
        self.assertEqual(check_pr_body(body("Fixes #12") + "\n" + MARKER + "\n# Later\n"), [])

    def test_minimum_length(self):
        self.assertEqual(check_pr_body(marked("\n " + "x" * MIN_CHARS + " \n")), [])
        self.assertOneError(marked("x" * (MIN_CHARS - 1)), f"{MIN_CHARS - 1} characters; it needs at least")

    def test_maximum_length(self):
        self.assertEqual(check_pr_body(marked("x" * MAX_CHARS)), [])
        self.assertOneError(marked("x" * (MAX_CHARS + 1)), f"{MAX_CHARS + 1} characters; the limit")

    def test_line_break_limit_ignores_surrounding_blank_lines(self):
        lines = "\n".join(["line"] * (MAX_LINE_BREAKS + 1))
        self.assertEqual(check_pr_body(marked("\n\n" + lines + "\n\n\n")), [])
        self.assertOneError(marked(lines + "\nline"), f"{MAX_LINE_BREAKS + 1} line breaks")

    def test_placeholders(self):
        for summary in ("SUMMARY_HERE", "Fixes #", "Fixes #\n", "Fixes # 12"):
            with self.subTest(summary=summary):
                self.assertOneError(body(summary), "PR template placeholders")

    def test_unfilled_template_fails_and_filled_template_passes(self):
        template = TEMPLATE.read_text(encoding="utf-8")
        errors = check_pr_body(template)
        self.assertEqual(len(errors), 2, errors)
        self.assertIn("characters; it needs at least", errors[0])
        self.assertIn("PR template placeholders", errors[1])
        filled = template.replace("Fixes #", "Fixes #12", 1).replace("SUMMARY_HERE", PADDING, 1)
        self.assertEqual(check_pr_body(filled), [])

    def test_atx_headings(self):
        for heading in ("# Summary", "## Summary", "   ###### Deep", "#"):
            with self.subTest(heading=heading):
                self.assertOneError(body("Summary.\n\n" + heading), "Line 3: Markdown heading")

    def test_issue_references_are_not_headings(self):
        self.assertEqual(check_pr_body(body("#123 and #456\n#hashtag\n    # indented code")), [])

    def test_setext_headings(self):
        self.assertOneError(body("Fixes #1\n\nSummary\n======="), "Line 3: Markdown heading")
        self.assertOneError(body("Summary\n---"), "underlined with '-'")

    def test_horizontal_rules_and_list_dashes_are_not_headings(self):
        self.assertEqual(check_pr_body(body("Summary\n\n---\n\nMore")), [])
        self.assertEqual(check_pr_body(body("- item\n---\n> quote\n***")), [])

    def test_tables(self):
        self.assertOneError(body("Summary\n\n| a | b |\n|:--|--:|\n| 1 | 2 |"), "Line 3: Markdown table")
        self.assertOneError(body("a | b\n--- | ---"), "Line 1: Markdown table")

    def test_pipes_in_prose_are_not_tables(self):
        self.assertEqual(check_pr_body(body("Use `a | b` here.\nAnd `c|d` there.")), [])

    def test_html_comments_anywhere_above_marker(self):
        self.assertOneError(body("Summary <!-- todo -->"), "Line 1: HTML comment")
        self.assertOneError(body("```\n<!-- in code -->\n```"), "Line 2: HTML comment")

    def test_inline_marker_above_real_marker_is_a_comment(self):
        # strip_pr_body.py splits at the first marker anywhere, so it must not pass.
        self.assertOneError(body("Mention `" + MARKER + "` inline."), "Line 1: HTML comment")

    def test_details_tags_anywhere_above_marker(self):
        summary = "Summary\n\n<details>\n\nBREAKING CHANGE: drop v1\n  </DETAILS>\n```\n<details open>\n```"
        errors = check_pr_body(body(summary))
        self.assertEqual([error.split(":")[0] for error in errors], ["Line 3", "Line 6", "Line 8"], errors)
        self.assertTrue(all("<details> tag" in error for error in errors), errors)

    def test_html_tags_outside_code(self):
        for summary in ("Line<br>break", "A <a href='x'>link</a>", "</b>", "<img src=x />", "<sub>1</sub>"):
            with self.subTest(summary=summary):
                self.assertOneError(body(summary), "Line 1: HTML tag")

    def test_angle_brackets_that_are_not_html_tags_pass(self):
        summary = "`Vec<u8>` and ``<b>``, <https://example.com>, <me@example.com>, a < b > c, x<=y\n```\n<div>\n```"
        self.assertEqual(check_pr_body(body(summary)), [])

    def test_fenced_code_is_not_a_heading_or_table(self):
        code = "Summary:\n\n```sh\n# a comment\na | b\n--|--\n```\n~~~\n#x\n~~~"
        self.assertEqual(check_pr_body(body(code)), [])

    def test_unequal_backtick_runs_are_not_code(self):
        self.assertOneError(body("Not code: `<b>`` bold"), "Line 1: HTML tag '<b>'")

    def test_fenced_lines_strip_would_delete(self):
        for line in ("## build first", "### step"):
            with self.subTest(line=line):
                self.assertOneError(
                    body(f"```sh\n{line}\nmake\n```"), "Line 2: line starting with '##' in a code block"
                )

    def test_unclosed_fence_runs_to_end_of_summary(self):
        self.assertEqual(check_pr_body(body("````\n# a\n```\n# b")), [])

    def test_inline_triple_backticks_do_not_open_a_fence(self):
        errors = check_pr_body(body("```foo``` then\n# Heading\n<b>x</b>"))
        self.assertEqual([error.split(":")[0] for error in errors], ["Line 2", "Line 3"], errors)

    def test_table_delimiter_check_is_fast(self):
        start = time.monotonic()
        check_pr_body(body("a | b\n|-" + " " * 60_000 + "x"))
        self.assertLess(time.monotonic() - start, 1)

    def test_every_violation_is_reported(self):
        summary = "## Summary\n<!-- x -->\nSUMMARY_HERE <b>\n" + "\n".join(["w" * 200] * MAX_LINE_BREAKS)
        errors = check_pr_body(marked(summary))
        expected = [
            "characters; the limit",
            "line breaks",
            "PR template placeholders",
            "Line 1: Markdown heading",
            "Line 2: HTML comment",
            "Line 3: HTML tag",
        ]
        self.assertEqual(len(errors), len(expected), errors)
        for error, fragment in zip(errors, expected, strict=True):
            self.assertIn(fragment, error)

    def test_cli_output_outside_github_actions(self):
        script = Path(__file__).with_name("check_pr_body.py")
        env = {key: value for key, value in os.environ.items() if key != "GITHUB_ACTIONS"}
        bad = subprocess.run([sys.executable, script], input=b"Summary.", capture_output=True, env=env)
        self.assertEqual(bad.returncode, 1)
        self.assertTrue(bad.stdout.decode("utf-8").startswith("check_pr_body: The PR description has no"))

    def test_annotation_escaping(self):
        self.assertEqual(_annotation("100%\r\nnext"), "100%25%0D%0Anext")

    def test_cli_exit_codes_and_annotations(self):
        script = Path(__file__).with_name("check_pr_body.py")
        env = {**os.environ, "GITHUB_ACTIONS": "true"}
        ok = subprocess.run([sys.executable, script], input=body("Fixes #12").encode(), capture_output=True, env=env)
        self.assertEqual(ok.returncode, 0, ok.stdout)
        bad = subprocess.run([sys.executable, script], input=body("## 100% 🤖").encode(), capture_output=True, env=env)
        self.assertEqual(bad.returncode, 1)
        output = bad.stdout.decode("utf-8")
        self.assertTrue(output.startswith("::error::Line 1: Markdown heading"), output)
        self.assertIn("100%25 🤖", output)


if __name__ == "__main__":
    unittest.main()
