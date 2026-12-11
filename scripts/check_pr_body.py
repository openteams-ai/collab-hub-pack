#!/usr/bin/env python3
"""Read a PR body from stdin and check the summary that becomes its squash commit body.

The summary is everything above the first line holding only the reviewer-context
marker. It must be MIN_CHARS to MAX_CHARS characters of plain prose with at most
MAX_LINE_BREAKS line breaks: no Markdown headings, Markdown tables, HTML comments, HTML
tags or unedited PR template placeholders, and nothing strip_pr_body.py would delete
from it at merge. Prints one message per broken rule and exits 1 if any rule fails.
See docs/pr-style-guide.md.

The canonical copy lives in openteams-ai/collab-hub-pack; other repositories
vendor it unchanged, so change it there first.
"""

import os
import re
import sys

from strip_pr_body import CLOSE_DETAILS, HEADING, MARKER, OPEN_DETAILS, UNEDITED

MIN_CHARS = 50
MAX_CHARS = 3000
MAX_LINE_BREAKS = 20
GUIDE = "docs/pr-style-guide.md"
# The marker on a line of its own; it may be the last line, with no newline after it.
MARKER_LINE = re.compile(r"\n" + re.escape(MARKER) + r"(?:\n|\Z)")

# Line-level Markdown block syntax (CommonMark/GFM), up to three spaces of indent.
# A backtick fence's opening line can't contain more backticks; "```x``` y" is inline code.
FENCE = re.compile(r"^ {0,3}(`{3,}(?!.*`)|~{3,})")
ATX_HEADING = re.compile(r"^ {0,3}#{1,6}(?:[ \t]|$)")
SETEXT_UNDERLINE = re.compile(r"^ {0,3}(?:=+|-+)[ \t]*$")
LIST_OR_QUOTE = re.compile(r"^ {0,3}(?:[-+*>]|\d{1,9}[.)])(?:[ \t]|$)")
# No optional whitespace runs that can match the same spaces, so matching stays linear.
TABLE_DELIMITER = re.compile(r"^ {0,3}\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*(?:\|[ \t]*)?$")
# An opening, closing or self-closing HTML tag. Autolinks such as <https://...> don't match.
HTML_TAG = re.compile(r"</?[A-Za-z][A-Za-z0-9-]*(?:[ \t/][^<>]*)?>")
# Inline code opens and closes with backtick runs of exactly the same length.
CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)")


def _block_violations(summary: str) -> list[str]:
    """Report Markdown and HTML that doesn't belong in a plain-prose commit body.

    HTML comments, <details> tags and lines strip_pr_body.py deletes count everywhere,
    since it deletes them even in code. Headings, tables and other HTML tags count only
    outside code.
    """
    errors = []
    fence = None  # The opening fence run while inside a fenced code block.
    previous = ""  # The previous line outside fenced code.
    for number, line in enumerate(summary.split("\n"), start=1):
        if "<!--" in line:
            errors.append(
                f"Line {number}: HTML comment above the reviewer-context marker. "
                "Delete it (including template instructions) or move it below the marker."
            )
        details = OPEN_DETAILS.match(line) or CLOSE_DETAILS.match(line)
        if details:
            errors.append(
                f"Line {number}: <details> tag above the reviewer-context marker. "
                "strip_pr_body.py deletes <details> blocks at merge, losing their contents; "
                "move it below the marker."
            )
        opening = FENCE.match(line)
        if fence:
            run = opening.group(1) if opening else ""
            if run[:1] == fence[0] and len(run) >= len(fence) and not line[opening.end() :].strip():
                fence = None
            elif HEADING.match(line):
                errors.append(
                    f"Line {number}: line starting with '##' in a code block above the "
                    "reviewer-context marker. strip_pr_body.py deletes such lines at merge; "
                    "change the line or move the code below the marker."
                )
            previous = ""
            continue
        if opening:
            fence = opening.group(1)
            previous = ""
            continue
        tag = None if details else HTML_TAG.search(CODE_SPAN.sub("", line))
        if tag:
            errors.append(
                f"Line {number}: HTML tag {tag.group()!r} above the reviewer-context marker. "
                "Use plain text or Markdown, or move it below the marker."
            )
        # A setext underline only counts after a paragraph line.
        after_paragraph = previous.strip() and not LIST_OR_QUOTE.match(previous) and not ATX_HEADING.match(previous)
        if ATX_HEADING.match(line):
            errors.append(
                f"Line {number}: Markdown heading above the reviewer-context marker: "
                f"{line.strip()!r}. Remove it, or move the section below the marker."
            )
        elif "|" in line and "|" in previous and TABLE_DELIMITER.match(line):
            errors.append(
                f"Line {number - 1}: Markdown table above the reviewer-context marker. "
                "Move it below the marker, or rewrite it as prose."
            )
        elif after_paragraph and SETEXT_UNDERLINE.match(line):
            errors.append(
                f"Line {number - 1}: Markdown heading above the reviewer-context marker "
                f"(text underlined with {line.strip()[0]!r} on the next line): "
                f"{previous.strip()!r}. Remove the underline, or put a blank line before it "
                "if it is meant as a horizontal rule."
            )
        previous = line
    return errors


def check_pr_body(body: str) -> list[str]:
    """Return one message per rule the PR body breaks; an empty list means it passes."""
    body = body.replace("\r\n", "\n")
    marker_line = MARKER_LINE.search(body)
    if not marker_line:
        if MARKER in body:
            return [
                f"The {MARKER} marker must be on a line of its own, with nothing else on "
                f"that line and the summary above it. See {GUIDE}."
            ]
        return [
            f"The PR description has no {MARKER} marker. Put the summary first, then the "
            f"marker on a line of its own, then the reviewer context, as in the PR template "
            f"and {GUIDE}."
        ]
    summary = body[: marker_line.start()]
    # Leading and trailing whitespace is not part of the summary's length or shape.
    text = summary.strip()
    errors = []
    if len(text) < MIN_CHARS:
        errors.append(
            f"The summary above the reviewer-context marker is {len(text)} characters; it needs "
            f"at least {MIN_CHARS}. Describe the problem and the change, not only the issue."
        )
    elif len(text) > MAX_CHARS:
        errors.append(
            f"The summary above the reviewer-context marker is {len(text)} characters; the limit "
            f"is {MAX_CHARS}. Keep one to three short paragraphs and move detail below the marker."
        )
    line_breaks = text.count("\n")
    if line_breaks > MAX_LINE_BREAKS:
        errors.append(
            f"The summary above the reviewer-context marker has {line_breaks} line breaks; the "
            f"limit is {MAX_LINE_BREAKS}, counting blank lines. Don't hard-wrap paragraphs, and "
            "move lists and detail below the marker."
        )
    if UNEDITED.search(summary):
        errors.append(
            "The summary still has the PR template placeholders: replace SUMMARY_HERE with the "
            "summary, and add the issue number after 'Fixes #'."
        )
    errors.extend(_block_violations(summary))
    return errors


def _annotation(message: str) -> str:
    """Escape a message as the value of a GitHub Actions workflow command."""
    return message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def main() -> int:
    try:
        body = sys.stdin.buffer.read().decode("utf-8")
    except UnicodeError as error:
        print(f"check_pr_body: {error}", file=sys.stderr)
        return 1
    errors = check_pr_body(body)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        # GitHub Actions shows ::error:: lines as annotations on the run summary.
        lines = [f"::error::{_annotation(error)}" for error in errors]
    else:
        lines = [f"check_pr_body: {error}" for error in errors]
    if not errors:
        lines = ["PR description summary passes."]
    # Bytes, so a summary quoted in a message prints on any console encoding.
    sys.stdout.buffer.write(("\n".join(lines) + "\n").encode("utf-8"))
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
