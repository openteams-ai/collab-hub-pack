"""Regression coverage for the PR title check (standard library only).

The canonical copy lives in openteams-ai/collab-hub-pack; other repositories
vendor it unchanged, so change it there first.
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from check_pr_title import TitleError, check_pr_title, merge_group_titles

SCRIPT = str(Path(__file__).resolve().parent / "check_pr_title.py")
# Commit without the user's identity or signing configuration.
GIT = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false"]


class CheckPrTitleTests(unittest.TestCase):
    def test_conventional_titles_pass(self):
        for title in (
            "feat: add model labels",
            "fix(connectors): retry a Slack token refresh once",
            "feat(api)!: drop the v1 config",
            "revert: drop the v1 config",
            "ci(deps/pip_tools.v2-x): bump",
        ):
            with self.subTest(title=title):
                self.assertIsNone(check_pr_title(title))

    def test_other_titles_fail(self):
        for title in (
            "",
            'Revert "feat: add model labels"',
            "Feat: add model labels",
            "feature: add model labels",
            "feat:add model labels",
            "feat: ",
            "feat(): add model labels",
            "feat(two words): add model labels",
            "feat!(api): add model labels",
            "feat: add model labels\nfix: and more",
        ):
            with self.subTest(title=title):
                error = check_pr_title(title)
                self.assertIn("not a conventional commit", error)
                self.assertIn("feat, fix, perf", error)

    def test_cli_reads_stdin(self):
        env = {key: value for key, value in os.environ.items() if key != "GITHUB_ACTIONS"}
        ok = subprocess.run([sys.executable, SCRIPT], input=b"fix: a\n", capture_output=True, env=env)
        self.assertEqual((ok.returncode, ok.stdout.decode()), (0, "Title is conventional: fix: a\n"))
        bad = subprocess.run([sys.executable, SCRIPT], input="Fix 🤖".encode(), capture_output=True, env=env)
        self.assertEqual(bad.returncode, 1)
        self.assertTrue(bad.stdout.decode().startswith("check_pr_title: Title is not a conventional commit: 'Fix 🤖'."))

    def test_cli_annotations(self):
        env = {**os.environ, "GITHUB_ACTIONS": "true"}
        bad = subprocess.run([sys.executable, SCRIPT], input=b"100% done", capture_output=True, env=env)
        self.assertEqual(bad.returncode, 1)
        self.assertTrue(bad.stdout.decode().startswith("::error::Title is not a conventional commit: '100%25 done'."))


class MergeGroupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = directory.name
        self.git("init", "--quiet")
        self.commit("chore: base")
        # Stand in for the base branch a merge-group clone fetches.
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def git(self, *args: str):
        subprocess.run([*GIT, "-C", self.repo, *args], check=True, capture_output=True)

    def commit(self, message: str):
        self.git("commit", "--quiet", "--allow-empty", "-m", message)

    def titles(self, base_ref: str = "refs/heads/main") -> list[str]:
        previous = os.getcwd()
        os.chdir(self.repo)
        try:
            return merge_group_titles(base_ref)
        finally:
            os.chdir(previous)

    def test_lists_commits_not_on_base_branch(self):
        self.commit("fix: first PR\n\nBody.")
        self.commit("Bad second PR")
        self.assertEqual(self.titles(), ["Bad second PR", "fix: first PR"])
        self.assertEqual(self.titles("main"), ["Bad second PR", "fix: first PR"])

    def test_empty_range_fails(self):
        with self.assertRaisesRegex(TitleError, r"No commits in origin/main\.\.HEAD"):
            self.titles()

    def test_missing_base_branch_fails(self):
        with self.assertRaisesRegex(TitleError, r"git log origin/missing\.\.HEAD failed"):
            self.titles("refs/heads/missing")

    def test_cli_checks_every_commit(self):
        self.commit("fix: first PR")
        self.commit("Bad second PR")
        env = {**os.environ, "GITHUB_ACTIONS": "true"}
        run = subprocess.run(
            [sys.executable, SCRIPT, "--merge-group", "refs/heads/main"], cwd=self.repo, capture_output=True, env=env
        )
        self.assertEqual(run.returncode, 1)
        lines = run.stdout.decode().splitlines()
        self.assertTrue(lines[0].startswith("::error::Title is not a conventional commit: 'Bad second PR'."))
        self.assertEqual(lines[1:], ["Title is conventional: fix: first PR"])

    def test_cli_reports_empty_range(self):
        env = {**os.environ, "GITHUB_ACTIONS": "true"}
        run = subprocess.run(
            [sys.executable, SCRIPT, "--merge-group", "main"], cwd=self.repo, capture_output=True, env=env
        )
        self.assertEqual(run.returncode, 1)
        self.assertEqual(
            run.stdout.decode(), "::error::No commits in origin/main..HEAD, so there are no titles to check.\n"
        )


if __name__ == "__main__":
    unittest.main()
