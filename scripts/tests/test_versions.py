"""Tests for scripts/versions.py.

    python3 -m unittest discover --start-directory scripts/tests --pattern test_versions.py --verbose

Each reader runs against the real files and against fixtures for every failure path. A fixture is
a temporary `git init` repository passed with --root, as the interface shared with
apollo-desktop's scripts/ci/pins.py requires. Standard library only, like the readers.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "versions.py"
_spec = importlib.util.spec_from_file_location("versions", SCRIPT)
versions = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = versions
_spec.loader.exec_module(versions)

ACTION_YML = versions.REPO_ROOT / ".github" / "actions" / "tool-versions" / "action.yml"
DIGEST = "sha256:" + "a" * 64

DOCKERFILE = f"""\
FROM python:3.14.10-slim-trixie@{DIGEST} AS python
FROM ghcr.io/astral-sh/uv:0.13.11@{DIGEST} AS uv
FROM node:26.13.1-bookworm-slim@{DIGEST} AS node
FROM ghcr.io/prefix-dev/pixi:0.85.0-bookworm-slim@{DIGEST} AS pixi
FROM node AS admin-ui
FROM python AS runtime
"""


def pyproject(requires_python: str = ">=3.11") -> str:
    return f'[project]\nname = "x"\nrequires-python = "{requires_python}"\n'


ALL_SOURCES = {
    "api/Dockerfile": DOCKERFILE,
    "api/pyproject.toml": pyproject(">=3.13"),
    "cli/pyproject.toml": pyproject(),
    "worker/pyproject.toml": pyproject(),
}


def make_repo(files: dict[str, str]) -> Path:
    """Write `files` ({relpath: text}) into a new git repository and add them."""
    root = Path(tempfile.mkdtemp(prefix="versions-test-"))
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for relpath, text in files.items():
        path = root / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    if files:
        subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    return root


def remove_repo(root: Path) -> None:
    """Delete a fixture repository, including git's read-only files on Windows."""

    def make_writable_and_retry(function, path, _exc):
        os.chmod(path, stat.S_IWRITE)
        function(path)

    if sys.version_info >= (3, 12):
        shutil.rmtree(root, onexc=make_writable_and_retry)
    else:
        shutil.rmtree(root, onerror=make_writable_and_retry)


def run_cli(*args: str, root: Path | None = None) -> tuple[int, bytes, str]:
    """Run versions.py as CI does; return (exit code, stdout bytes, stderr text)."""
    command = [sys.executable, str(SCRIPT)]
    if root is not None:
        command += ["--root", str(root)]
    result = subprocess.run(command + list(args), capture_output=True, check=False)
    # stderr is only read by people; Windows' text mode may end its lines with CRLF.
    stderr = result.stderr.decode("utf-8").replace("\r\n", "\n")
    return result.returncode, result.stdout, stderr


class FixtureTestCase(unittest.TestCase):
    def repo(self, files: dict[str, str]) -> Path:
        root = make_repo(files)
        self.addCleanup(remove_repo, root)
        return root


class RealFilesTest(unittest.TestCase):
    """The committed sources parse, so CI's reads can't fail on main."""

    def test_every_key(self):
        patterns = {
            "python": r"^\d+\.\d+\.\d+$",
            "python_minor": r"^\d+\.\d+$",
            "uv": r"^\d+\.\d+\.\d+$",
            "node": r"^\d+\.\d+\.\d+$",
            "pixi": r"^v\d+\.\d+\.\d+$",
            "pixi_bare": r"^\d+\.\d+\.\d+$",
            "api_python_floor": r"^3\.\d+$",
            "cli_python_matrix": r'^\["3\.\d+"(, "3\.\d+")?\]$',
            "worker_python_matrix": r'^\["3\.\d+"(, "3\.\d+")?\]$',
        }
        self.assertEqual(list(patterns), list(versions.KEYS))
        for key, pattern in patterns.items():
            with self.subTest(key=key):
                self.assertRegex(versions.KEYS[key](versions.REPO_ROOT), pattern)

    def test_github_output_all_keys(self):
        code, out, err = run_cli("github-output")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(
            [line.split("=", 1)[0] for line in out.decode().splitlines()], list(versions.KEYS)
        )


class DockerfileTest(FixtureTestCase):
    def read(self, text: str, image: str) -> str:
        return versions.dockerfile_version(self.repo({"api/Dockerfile": text}), image)

    def test_each_stage(self):
        root = self.repo({"api/Dockerfile": DOCKERFILE})
        self.assertEqual(versions.dockerfile_version(root, "python"), "3.14.10")
        self.assertEqual(versions.dockerfile_version(root, "ghcr.io/astral-sh/uv"), "0.13.11")
        self.assertEqual(versions.dockerfile_version(root, "node"), "26.13.1")
        self.assertEqual(versions.dockerfile_version(root, "ghcr.io/prefix-dev/pixi"), "0.85.0")

    def test_stage_aliases_after_the_image_are_ignored(self):
        # `FROM node AS admin-ui` names the earlier stage, not an image.
        self.assertEqual(self.read(DOCKERFILE, "node"), "26.13.1")

    def test_platform_flag(self):
        text = f"FROM --platform=$BUILDPLATFORM node:26.13.1-bookworm-slim@{DIGEST} AS node\n"
        self.assertEqual(self.read(text, "node"), "26.13.1")

    def test_registry_port_is_not_a_tag(self):
        text = f"FROM localhost:5000/node:26.13.1@{DIGEST}\n"
        with self.assertRaises(versions.SourceError):
            self.read(text, "node")
        self.assertEqual(self.read(text, "localhost:5000/node"), "26.13.1")

    def test_no_digest_fails_with_line(self):
        with self.assertRaises(versions.SourceError) as caught:
            self.read("# a comment\nFROM node:26.13.1-bookworm-slim AS node\n", "node")
        self.assertEqual((caught.exception.path, caught.exception.line), ("api/Dockerfile", 2))

    def test_major_only_tag_fails(self):
        with self.assertRaises(versions.SourceError):
            self.read(f"FROM node:26-bookworm-slim@{DIGEST}\n", "node")

    def test_missing_image_fails(self):
        with self.assertRaisesRegex(versions.SourceError, "no FROM line uses the node image"):
            self.read(f"FROM python:3.14.10-slim@{DIGEST}\n", "node")

    def test_missing_file_fails(self):
        root = self.repo({})
        with self.assertRaisesRegex(versions.SourceError, "file not found"):
            versions.dockerfile_version(root, "node")


class PythonFloorTest(FixtureTestCase):
    def floor(self, text: str) -> str:
        return versions.python_floor(self.repo({"cli/pyproject.toml": text}), "cli/pyproject.toml")

    def test_minor_floor(self):
        self.assertEqual(self.floor(pyproject(">=3.11")), "3.11")

    def test_patch_floor_and_cap(self):
        self.assertEqual(self.floor(pyproject(">=3.11.4, <4")), "3.11")

    def test_no_floor_fails_with_line(self):
        with self.assertRaises(versions.SourceError) as caught:
            self.floor(pyproject("==3.13"))
        self.assertEqual(caught.exception.line, 3)

    def test_missing_requires_python_fails(self):
        with self.assertRaisesRegex(versions.SourceError, "must be a string, found None"):
            self.floor('[project]\nname = "x"\n')

    def test_project_not_a_table_fails(self):
        with self.assertRaisesRegex(versions.SourceError, r"no \[project\] table"):
            self.floor('project = "x"\n')

    def test_invalid_toml_fails(self):
        with self.assertRaisesRegex(versions.SourceError, "invalid TOML"):
            self.floor("[project\n")


class MatrixTest(FixtureTestCase):
    def test_floor_and_image_minor(self):
        root = self.repo(ALL_SOURCES)
        self.assertEqual(
            json.loads(versions.python_matrix(root, "cli/pyproject.toml")), ["3.11", "3.14"]
        )

    def test_equal_floor_and_minor_is_one_entry(self):
        root = self.repo({**ALL_SOURCES, "cli/pyproject.toml": pyproject(">=3.14")})
        self.assertEqual(versions.python_matrix(root, "cli/pyproject.toml"), '["3.14"]')


class GithubOutputTest(FixtureTestCase):
    def test_keys_match_action_yml(self):
        text = ACTION_YML.read_text("utf-8")
        block = text[text.index("\noutputs:\n") : text.index("\nruns:\n")]
        outputs = re.findall(r"(?m)^  (\w+):$", block)
        self.assertEqual(outputs, list(versions.KEYS))

    def test_sparse_checkout_reads_only_its_key(self):
        # A job with a sparse checkout of scripts/, the action and api/Dockerfile only.
        root = self.repo({"api/Dockerfile": DOCKERFILE})
        code, out, err = run_cli("github-output", "python_minor", root=root)
        self.assertEqual((code, out, err), (0, b"python_minor=3.14\n", ""))

    def test_argument_order_and_duplicates(self):
        root = self.repo(ALL_SOURCES)
        code, out, _ = run_cli("github-output", "pixi", "uv", "pixi", root=root)
        self.assertEqual((code, out), (0, b"pixi=v0.85.0\nuv=0.13.11\n"))

    def test_all_keys_from_fixture(self):
        root = self.repo(ALL_SOURCES)
        code, out, _ = run_cli("github-output", root=root)
        self.assertEqual(code, 0)
        self.assertEqual(
            out.decode().splitlines(),
            [
                "python=3.14.10",
                "python_minor=3.14",
                "uv=0.13.11",
                "node=26.13.1",
                "pixi=v0.85.0",
                "pixi_bare=0.85.0",
                "api_python_floor=3.13",
                'cli_python_matrix=["3.11", "3.14"]',
                'worker_python_matrix=["3.11", "3.14"]',
            ],
        )

    def test_stdout_is_lf_and_key_value_only(self):
        code, out, _ = run_cli("github-output", root=self.repo(ALL_SOURCES))
        self.assertEqual(code, 0)
        self.assertNotIn(b"\r", out)
        for line in out.decode().splitlines():
            self.assertRegex(line, r"^\w+=\S.*$")

    def test_unknown_key_exits_2(self):
        code, out, err = run_cli("github-output", "nope", root=self.repo(ALL_SOURCES))
        self.assertEqual((code, out), (2, b""))
        self.assertRegex(err, r"^error: unknown key\(s\): nope; valid keys: python, ")

    def test_missing_source_exits_2_and_names_it(self):
        root = self.repo({"api/Dockerfile": DOCKERFILE})
        code, out, err = run_cli("github-output", "api_python_floor", root=root)
        self.assertEqual((code, out), (2, b""))
        self.assertEqual(err, "error: api/pyproject.toml: file not found\n")

    def test_malformed_source_prints_no_partial_output(self):
        broken = DOCKERFILE.replace(f"node:26.13.1-bookworm-slim@{DIGEST}", "node:26")
        root = self.repo({**ALL_SOURCES, "api/Dockerfile": broken})
        code, out, err = run_cli("github-output", "python", "node", root=root)
        self.assertEqual((code, out), (2, b""))
        self.assertRegex(err, r"^error: api/Dockerfile:3: the node FROM must look like ")


class GetTest(FixtureTestCase):
    def test_prints_the_bare_value(self):
        code, out, err = run_cli("get", "pixi_bare", root=self.repo(ALL_SOURCES))
        self.assertEqual((code, out, err), (0, b"0.85.0\n", ""))

    def test_unknown_key_exits_2(self):
        code, out, _ = run_cli("get", "nope", root=self.repo(ALL_SOURCES))
        self.assertEqual((code, out), (2, b""))

    def test_usage_error_exits_2(self):
        code, _, err = run_cli()
        self.assertEqual(code, 2)
        self.assertIn("usage:", err)


if __name__ == "__main__":
    unittest.main()
