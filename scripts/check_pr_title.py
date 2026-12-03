#!/usr/bin/env python3
"""Check that PR titles, which become squash commit subjects, are Conventional Commits.

The squash commit that lands on main takes its subject from the PR title, and
semantic-release derives the next version from those subjects, so a title must be
machine-parseable before the PR can merge. The format is Conventional Commits 1.0.0
(https://www.conventionalcommits.org/en/v1.0.0/): type(scope)!: description, where the
scope and the ! are optional. No third-party action or library: the contract is the
one regular expression below. See docs/pr-style-guide.md.

Usage:
    check_pr_title.py < TITLE
        Check the PR title read from stdin.
    check_pr_title.py --merge-group BASE_REF
        Check the subject of every commit on HEAD that is not on origin/BASE_REF. A
        merge-queue group holds one squash commit per queued PR, whose subject is that
        PR's title, and those subjects are what semantic-release parses; so a title
        edited at merge time or taken from a single-commit PR cannot slip past, and
        neither can an earlier PR in the group whose own run failed. BASE_REF is the
        group's base branch (refs/heads/ optional), not its base_sha: base_sha is the
        previous PR in the queue, so diffing against it would see only this PR's
        commit. The clone needs the history of origin/BASE_REF.

Prints one line per title checked and exits 1 if any title fails.

The canonical copy lives in openteams-ai/collab-hub-pack; other repositories
vendor it unchanged, so change it there first.
"""

import argparse
import os
import re
import subprocess
import sys

from check_pr_body import _annotation

# feat releases a minor version, fix and perf a patch, and a ! or a BREAKING CHANGE:
# footer marks a breaking change; the housekeeping types after them release nothing.
TYPES = ("feat", "fix", "perf", "refactor", "docs", "test", "build", "ci", "chore", "style", "revert")
TITLE = re.compile(rf"(?:{'|'.join(TYPES)})(?:\([A-Za-z0-9_./-]+\))?!?: .+")
EXPECTED = (
    "Expected type(scope): description, for example "
    "'fix(connectors): retry a Slack token refresh once', with an optional (scope) "
    f"and one of these types: {', '.join(TYPES)}."
)


class TitleError(Exception):
    """The titles to check could not be collected."""


def check_pr_title(title: str) -> str | None:
    """Return why the title fails, or None if it is a conventional commit."""
    if TITLE.fullmatch(title):
        return None
    return f"Title is not a conventional commit: {title!r}. {EXPECTED}"


def merge_group_titles(base_ref: str) -> list[str]:
    """Return the subject of each commit on HEAD that is not on the base branch."""
    revisions = f"origin/{base_ref.removeprefix('refs/heads/')}..HEAD"
    result = subprocess.run(["git", "log", "--format=%s", revisions], capture_output=True)
    if result.returncode:
        stderr = result.stderr.decode("utf-8", "replace").strip()
        raise TitleError(f"git log {revisions} failed, so there are no titles to check: {stderr}")
    titles = result.stdout.decode("utf-8", "replace").splitlines()
    if not titles:
        raise TitleError(f"No commits in {revisions}, so there are no titles to check.")
    return titles


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--merge-group",
        metavar="BASE_REF",
        help="check every commit subject on HEAD that is not on origin/BASE_REF, not stdin",
    )
    args = parser.parse_args(argv)
    try:
        if args.merge_group:
            titles = merge_group_titles(args.merge_group)
        else:
            # A trailing newline is the shell's, not the title's.
            titles = [sys.stdin.buffer.read().decode("utf-8").rstrip("\r\n")]
    except (TitleError, UnicodeError) as error:
        titles, errors = [], [str(error)]
    else:
        errors = [error for error in map(check_pr_title, titles) if error]
    if os.environ.get("GITHUB_ACTIONS") == "true":
        # GitHub Actions shows ::error:: lines as annotations on the run summary.
        lines = [f"::error::{_annotation(error)}" for error in errors]
    else:
        lines = [f"check_pr_title: {error}" for error in errors]
    lines += [f"Title is conventional: {title}" for title in titles if not check_pr_title(title)]
    # Bytes, so a title quoted in a message prints on any console encoding.
    sys.stdout.buffer.write(("\n".join(lines) + "\n").encode("utf-8"))
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
