r"""Tests for scripts/versions.py.

CI (.github/workflows/versions.yaml) runs them in the API's locked environment, which has the
PyYAML that `check` needs:

    uv run --project api --frozen python -m unittest discover \
        --start-directory scripts/tests --pattern test_versions.py --verbose

Under a plain `python3` without PyYAML, the reader and node-lts-due tests still run (they are
standard library only, like those subcommands), and the `check` tests are skipped.

Each reader runs against the real files and against fixtures for every failure path. Each check
and guard passes on its own against the real tree, and fails on a fixture of its own, so one
guard's false positive can't hide behind another's. A fixture is a temporary `git init`
repository passed with --root, as the interface shared with apollo-desktop's scripts/ci/pins.py
requires.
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
from datetime import date
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "versions.py"
_spec = importlib.util.spec_from_file_location("versions", SCRIPT)
versions = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = versions
_spec.loader.exec_module(versions)

try:
    import yaml  # noqa: F401 - only probing whether `check` can run
except ModuleNotFoundError:
    HAVE_YAML = False
else:
    HAVE_YAML = True
needs_yaml = unittest.skipUnless(
    HAVE_YAML, "check needs PyYAML: run under `uv run --project api --frozen python`"
)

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
        # -f: a contributor's global gitignore must not drop a fixture file (a .node-version, say).
        subprocess.run(["git", "-C", str(root), "add", "-A", "-f"], check=True)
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


# --- check


def run_check(fn, root: Path) -> versions.Report:
    """Run one check as `check` does, so a SourceError becomes a finding."""
    return versions.check(root, (fn,))


def workflow(steps: str, job: str = "build", extra: str = "") -> str:
    """A one-job workflow; `steps` are its step items, already indented by six spaces."""
    return (
        f"on: push\njobs:\n  {job}:\n    runs-on: ubuntu-latest\n{extra}    steps:\n"
        "      - uses: actions/checkout@x\n" + steps
    )


SETUP_UV = (
    "      - id: versions\n        uses: ./.github/actions/tool-versions\n"
    "        with:\n          keys: uv\n"
    "      - uses: astral-sh/setup-uv@x # v10.4.1\n        with:\n"
    "          version: ${{ steps.versions.outputs.uv }}\n          require-checksums: true\n"
)


def dependabot(node_bound: str = ">= 27", docker_days: str = "0", postgres_ignore: bool = True):
    return (
        "version: 2\nupdates:\n"
        "  - package-ecosystem: uv\n    directories:\n      - /api\n"
        "    cooldown:\n      default-days: 3\n"
        "  - package-ecosystem: docker\n    directories:\n      - /api\n      - /e2e\n"
        f"    cooldown:\n      default-days: {docker_days}\n"
        "    ignore:\n      - dependency-name: node\n"
        f'        versions: ["{node_bound}"]\n'
        "  - package-ecosystem: docker-compose\n    directories:\n"
        "      # the dev stack\n      - /dev\n"
        "    cooldown:\n      default-days: 0\n"
        + (
            "    ignore:\n      - dependency-name: postgres\n"
            '        update-types: ["version-update:semver-major"]\n'
            if postgres_ignore
            else ""
        )
    )


DEV_COMPOSE = f"services:\n  postgres:\n    image: postgres:16.16-alpine@{DIGEST}\n"
# A Kubernetes manifest of several documents, as scripts/cog-execution-e2e/k8s.yaml is.
K8S_MANIFEST = f"""\
apiVersion: v1
kind: Namespace
metadata:
  name: e2e
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: registry
spec:
  template:
    spec:
      containers:
        - name: registry
          image: registry:2.8.3@{DIGEST}
"""
PREK = ".github/workflows/prek.yaml"
WEB_DOCKER_ENTRY = (
    "  - package-ecosystem: docker\n    directory: /web\n    cooldown:\n      default-days: 0\n"
    '    ignore:\n      - dependency-name: node\n        versions: [">= 27"]\n'
)
PACKAGES = ("api", "cli", "execution", "worker")


class CheckTestCase(FixtureTestCase):
    def assert_fails(self, report: versions.Report, *fragments: str) -> None:
        self.assertTrue(report.failed, report.lines)
        text = "\n".join(report.lines)
        for fragment in fragments:
            self.assertIn(fragment, text)

    def assert_passes(self, report: versions.Report) -> None:
        self.assertFalse(report.failed, report.lines)
        self.assertTrue(any(line.startswith("ok: ") for line in report.lines), report.lines)

    def check(self, fn, files: dict[str, str]) -> versions.Report:
        return run_check(fn, self.repo(files))


@needs_yaml
class RealTreeCheckTest(unittest.TestCase):
    """Each check and guard passes on its own against the committed tree."""

    def test_each_check_passes_on_the_real_tree(self):
        for fn in versions.CHECKS:
            with self.subTest(check=fn.__name__):
                report = run_check(fn, versions.REPO_ROOT)
                self.assertFalse(report.failed, report.lines)
                self.assertTrue(report.lines and report.lines[-1].startswith("ok: "))

    def test_listings_find_the_expected_files(self):
        # A listing that silently stopped matching would leave its guard checking nothing.
        for patterns, expected in [
            (versions.WORKFLOW_PATTERNS, {".github/workflows/test.yaml", PREK}),
            (versions.ACTION_PATTERNS, {".github/actions/tool-versions/action.yml"}),
            (
                versions.DOCKERFILE_PATTERNS,
                {
                    "api/Dockerfile",
                    "scripts/cog-execution-e2e/Dockerfile",
                    "scripts/cog-serve-e2e/Dockerfile",
                },
            ),
            (
                versions.COMPOSE_PATTERNS,
                {
                    "dev/compose.yaml",
                    ".github/compose.ci.yaml",
                    "scripts/cog-serve-e2e/compose.images.yaml",
                },
            ),
            (versions.MAKEFILE_PATTERNS, {"dev/Makefile", "examples/cog-local/Makefile"}),
            (versions.PIXI_PATTERNS, {"cogs/hermes/pixi.toml", "dev/cogs/echo/pixi.toml"}),
            (versions.PYPROJECT_PATTERNS, {f"{p}/pyproject.toml" for p in PACKAGES}),
            (
                versions.INSTALL_SCRIPT_PATTERNS,
                {f"scripts/ci/install_{t}.sh" for t in ("helm", "kind", "kubeconform", "kubectl")},
            ),
            (versions.SMOKE_SCRIPT_PATTERNS, {"scripts/smoke_frames_s3.sh"}),
            (versions.E2E_SCRIPT_PATTERNS, {"scripts/cog-serve-e2e/run.sh"}),
            (versions.EXECUTION_E2E_SCRIPT_PATTERNS, {"scripts/cog-execution-e2e/run.sh"}),
            (versions.KUBERNETES_PATTERNS, {"scripts/cog-execution-e2e/k8s.yaml"}),
        ]:
            with self.subTest(patterns=patterns):
                listed = set(versions.ls_files(versions.REPO_ROOT, *patterns))
                self.assertLessEqual(expected, listed)

    def test_the_watchfiles_exemption_fires_exactly_once(self):
        # So the guard really sees dev/Makefile's `env $(…) uv run` recipes, and the exemption
        # covers api-watch and nothing else.
        total = 0
        for path in versions.ls_files(versions.REPO_ROOT, *versions.MAKEFILE_PATTERNS):
            text = (versions.REPO_ROOT / path).read_text(encoding="utf-8")
            problems, exempted = versions.uv_findings(path, text, True)
            self.assertEqual(problems, [], path)
            total += exempted
        self.assertEqual(total, 1)

    def test_cli_passes_on_the_real_tree(self):
        code, out, err = run_cli("check")
        self.assertEqual((code, err), (0, ""), out)
        lines = out.decode().splitlines()
        self.assertEqual(len(lines), len(versions.CHECKS))
        self.assertTrue(all(line.startswith("ok: ") for line in lines), lines)
        self.assertNotIn(b"\r", out)


@needs_yaml
class PythonVersionFileTest(CheckTestCase):
    def test_equal_minor_passes(self):
        files = {"api/Dockerfile": DOCKERFILE, "api/.python-version": "3.14\n"}
        self.assert_passes(self.check(versions.check_python_version_file, files))

    def test_other_minor_fails_naming_both(self):
        files = {"api/Dockerfile": DOCKERFILE, "api/.python-version": "3.99\n"}
        self.assert_fails(
            self.check(versions.check_python_version_file, files),
            "::error file=api/.python-version,line=1::Python minor: expected 3.14 "
            "(as api/Dockerfile's python 3.14.10), found 3.99",
        )

    def test_missing_file_is_a_finding(self):
        self.assert_fails(
            self.check(versions.check_python_version_file, {"api/Dockerfile": DOCKERFILE}),
            "::error file=api/.python-version::file not found",
        )


FLOOR_WORKFLOW = """\
name: Test
jobs:
  test:
    runs-on: ubuntu-latest
  test-python-floor:
    name: Test (Python 3.13)
    runs-on: ubuntu-latest
"""


@needs_yaml
class FloorJobNameTest(CheckTestCase):
    def name(self, workflow: str = FLOOR_WORKFLOW, floor: str = ">=3.13") -> versions.Report:
        files = {"api/pyproject.toml": pyproject(floor), ".github/workflows/test.yaml": workflow}
        return self.check(versions.check_floor_job_name, files)

    def test_the_floor_in_the_name_passes(self):
        self.assert_passes(self.name())

    def test_a_raised_floor_fails_naming_both(self):
        self.assert_fails(
            self.name(floor=">=3.14"),
            "::error file=.github/workflows/test.yaml,line=6::floor job name: expected "
            "Test (Python 3.14) (api/pyproject.toml's requires-python floor), "
            "found Test (Python 3.13)",
        )

    def test_another_name_fails(self):
        self.assert_fails(
            self.name(FLOOR_WORKFLOW.replace("Test (Python 3.13)", "Test (Python floor)")),
            "line=6::floor job name: expected Test (Python 3.13)",
            "found Test (Python floor)",
        )

    def test_a_missing_name_or_job_fails(self):
        self.assert_fails(
            self.name(FLOOR_WORKFLOW.replace("    name: Test (Python 3.13)\n", "")),
            "line=6::floor job name: expected Test (Python 3.13)",
            "found none",
        )
        self.assert_fails(
            self.name(FLOOR_WORKFLOW.replace("test-python-floor", "floor")),
            "::error file=.github/workflows/test.yaml::floor job name: no test-python-floor job",
        )

    def test_a_quoted_name_passes(self):
        quoted = FLOOR_WORKFLOW.replace("name: Test (Python 3.13)", 'name: "Test (Python 3.13)"')
        self.assert_passes(self.name(quoted))

    def test_a_missing_workflow_is_a_finding(self):
        self.assert_fails(
            self.check(versions.check_floor_job_name, {"api/pyproject.toml": pyproject(">=3.13")}),
            "::error file=.github/workflows/test.yaml::file not found",
        )

    def test_an_unreadable_pyproject_does_not_hide_a_missing_job(self):
        files = {".github/workflows/test.yaml": FLOOR_WORKFLOW.replace("test-python-floor", "x")}
        self.assert_fails(
            self.check(versions.check_floor_job_name, files),
            "::error file=api/pyproject.toml::file not found",
            "floor job name: no test-python-floor job",
        )


def uv_pyproject(spec: str = ">=0.13.6,<0.14.0") -> str:
    return (
        '[project]\nname = "x"\n\n[build-system]\n'
        f'requires = ["uv_build{spec}"]\nbuild-backend = "uv_build"\n'
    )


@needs_yaml
class UvBuildTest(CheckTestCase):
    def files(self, cli_spec=">=0.13.6,<0.14.0", dockerfile=DOCKERFILE, api_spec=None):
        files = {
            "api/pyproject.toml": uv_pyproject(api_spec or ">=0.13.6,<0.14.0"),
            "cli/pyproject.toml": uv_pyproject(cli_spec),
            "worker/pyproject.toml": uv_pyproject(),
            # Another backend: not one of the uv_build ranges.
            "tools/pyproject.toml": '[build-system]\nrequires = ["hatchling"]\n',
        }
        if dockerfile is not None:
            files["api/Dockerfile"] = dockerfile
        return files

    def test_equal_ranges_around_the_image_uv_pass(self):
        self.assert_passes(self.check(versions.check_uv_build, self.files()))

    def test_differing_range_fails_naming_both(self):
        self.assert_fails(
            self.check(versions.check_uv_build, self.files(cli_spec=">=0.13.6,<0.15.0")),
            "::error file=cli/pyproject.toml,line=5::uv_build: expected >=0.13.6,<0.14.0 "
            "(as api/pyproject.toml), found >=0.13.6,<0.15.0",
        )

    def test_the_drifted_copy_is_blamed_not_the_ones_that_agree(self):
        report = self.check(versions.check_uv_build, self.files(api_spec=">=0.13.6,<0.15.0"))
        self.assert_fails(
            report,
            "::error file=api/pyproject.toml,line=5::uv_build: expected >=0.13.6,<0.14.0 "
            "(as cli/pyproject.toml), found >=0.13.6,<0.15.0",
        )
        self.assertEqual(len(report.lines), 1, report.lines)

    def test_image_uv_outside_the_range_fails(self):
        dockerfile = DOCKERFILE.replace("uv:0.13.11", "uv:0.14.1")
        self.assert_fails(
            self.check(versions.check_uv_build, self.files(dockerfile=dockerfile)),
            "::error file=api/Dockerfile,line=2::uv: expected a version meeting uv_build "
            ">=0.13.6,<0.14.0 (as api/pyproject.toml), found 0.14.1",
        )

    def test_an_unreadable_dockerfile_does_not_hide_drift(self):
        broken = DOCKERFILE.replace(f"uv:0.13.11@{DIGEST}", "uv:0.13.11")
        for dockerfile, finding in [
            (None, "::error file=api/Dockerfile::file not found"),
            (broken, "::error file=api/Dockerfile,line=2::the ghcr.io/astral-sh/uv FROM must"),
        ]:
            with self.subTest(finding=finding):
                files = self.files(cli_spec=">=0.13.6,<0.15.0", dockerfile=dockerfile)
                self.assert_fails(
                    self.check(versions.check_uv_build, files),
                    finding,
                    "::error file=cli/pyproject.toml,line=5::uv_build: expected",
                )


def pixi_manifest(floor: str | None = ">=0.82.1") -> str:
    text = '[workspace]\nname = "x"\nchannels = ["conda-forge"]\n'
    return text + (f'requires-pixi = "{floor}"\n' if floor else "")


@needs_yaml
class RequiresPixiTest(CheckTestCase):
    def files(self, hello=">=0.82.1", dockerfile=DOCKERFILE, hermes=">=0.82.1"):
        files = {
            "cogs/hermes/pixi.toml": pixi_manifest(hermes),
            "cogs/hermes/pixi.lock": "version: 6\n",
            "examples/hello/pixi.toml": pixi_manifest(hello),
            "examples/hello/pixi.lock": "version: 6\n",
            # A parser fixture: no lock, no floor, not a Cog environment.
            "api/tests/fixtures/cogs/prog/pixi.toml": pixi_manifest(None),
        }
        if dockerfile is not None:
            files["api/Dockerfile"] = dockerfile
        return files

    def test_equal_floors_met_by_the_image_pass_and_lockless_fixtures_are_skipped(self):
        self.assert_passes(self.check(versions.check_requires_pixi, self.files()))

    def test_differing_floor_fails_naming_both(self):
        self.assert_fails(
            self.check(versions.check_requires_pixi, self.files(hello=">=0.84.0")),
            "::error file=examples/hello/pixi.toml,line=4::requires-pixi: expected >=0.82.1 "
            "(as cogs/hermes/pixi.toml), found >=0.84.0",
        )

    def test_hermes_is_the_reference_even_when_outnumbered(self):
        files = self.files(hermes=">=0.84.0")
        files["dev/cogs/echo/pixi.toml"] = pixi_manifest()
        files["dev/cogs/echo/pixi.lock"] = "version: 6\n"
        self.assert_fails(
            self.check(versions.check_requires_pixi, files),
            "::error file=examples/hello/pixi.toml,line=4::requires-pixi: expected >=0.84.0 "
            "(as cogs/hermes/pixi.toml), found >=0.82.1",
            "::error file=dev/cogs/echo/pixi.toml,line=4::requires-pixi: expected >=0.84.0",
        )

    def test_missing_floor_fails(self):
        self.assert_fails(
            self.check(versions.check_requires_pixi, self.files(hello=None)),
            "file=examples/hello/pixi.toml::requires-pixi: expected one here, found none",
        )

    def test_an_unreadable_manifest_does_not_hide_the_others(self):
        files = self.files(hello=">=0.84.0")
        files["dev/cogs/echo/pixi.toml"] = "[workspace\n"
        files["dev/cogs/echo/pixi.lock"] = "version: 6\n"
        self.assert_fails(
            self.check(versions.check_requires_pixi, files),
            "::error file=dev/cogs/echo/pixi.toml::invalid TOML",
            "file=examples/hello/pixi.toml,line=4::requires-pixi: expected >=0.82.1",
        )

    def test_image_pixi_below_the_floor_fails(self):
        dockerfile = DOCKERFILE.replace("pixi:0.85.0", "pixi:0.82.0")
        self.assert_fails(
            self.check(versions.check_requires_pixi, self.files(dockerfile=dockerfile)),
            "::error file=api/Dockerfile,line=4::pixi: expected a version meeting requires-pixi "
            ">=0.82.1 (as cogs/hermes/pixi.toml), found 0.82.0",
        )

    def test_a_missing_dockerfile_is_reported_once_and_hides_no_drift(self):
        report = versions.check(
            self.repo(self.files(hello=">=0.84.0", dockerfile=None)),
            (versions.check_uv_build, versions.check_requires_pixi, versions.check_node_floor),
        )
        self.assertEqual(report.lines.count("::error file=api/Dockerfile::file not found"), 1)
        self.assertTrue(
            any("hello/pixi.toml,line=4::requires-pixi: expected" in line for line in report.lines),
            report.lines,
        )


@needs_yaml
class SecurityFloorTest(CheckTestCase):
    def test_node_floor_table(self):
        for version, problem in [
            ("22.23.4", None),
            ("24.22.1", None),
            ("26.12.1", None),
            ("28.0.0", None),  # newer than the table: every release postdates the fix
            ("22.23.3", "expected at least 22.23.4"),
            ("26.12.0", "expected at least 26.12.1"),
            ("23.11.0", "Node 23 has no eMudhra fix"),
            ("25.9.0", "Node 25 has no eMudhra fix"),
            ("20.19.0", "Node 20 has no eMudhra fix"),
        ]:
            with self.subTest(version=version):
                found = versions.node_floor_problem(version)
                if problem is None:
                    self.assertIsNone(found)
                else:
                    self.assertIn(problem, found)

    def test_python_floor_table(self):
        for version, problem in [
            ("3.14.10", None),
            ("3.14.11", None),
            ("3.15.2", None),
            ("3.15.1", "expected at least 3.15.2 for Python 3.15"),
            ("3.16.0", None),  # newer than the table: every release postdates the fix
            ("3.14.9", "expected at least 3.14.10 for Python 3.14"),
            ("3.13.18", "Python 3.13 has no eMudhra floor (#285); use 3.14 or newer"),
        ]:
            with self.subTest(version=version):
                found = versions.python_floor_problem(version)
                if problem is None:
                    self.assertIsNone(found)
                else:
                    self.assertIn(problem, found)

    def test_dockerfile_node_below_its_floor_fails(self):
        dockerfile = DOCKERFILE.replace("node:26.13.1", "node:26.12.0")
        self.assert_fails(
            self.check(versions.check_node_floor, {"api/Dockerfile": dockerfile}),
            "::error file=api/Dockerfile,line=3::Node security floor: expected at least 26.12.1",
        )
        self.assert_passes(self.check(versions.check_node_floor, {"api/Dockerfile": DOCKERFILE}))

    def test_dockerfile_python_below_its_floor_fails(self):
        dockerfile = DOCKERFILE.replace("python:3.14.10", "python:3.14.9")
        self.assert_fails(
            self.check(versions.check_python_floor, {"api/Dockerfile": dockerfile}),
            "::error file=api/Dockerfile,line=1::Python security floor: expected at least 3.14.10",
        )
        self.assert_passes(self.check(versions.check_python_floor, {"api/Dockerfile": DOCKERFILE}))


@needs_yaml
class NvmrcTest(CheckTestCase):
    def nvmrc(self, text: str) -> versions.Report:
        return self.check(
            versions.check_nvmrc, {"api/Dockerfile": DOCKERFILE, "api/admin-ui/.nvmrc": text}
        )

    def test_bare_major_passes(self):
        self.assert_passes(self.nvmrc("26\n"))

    def test_other_or_exact_version_fails(self):
        for text in ("25\n", "26.13.1\n", "v26\n", "lts/*\n"):
            with self.subTest(nvmrc=text):
                self.assert_fails(
                    self.nvmrc(text),
                    "::error file=api/admin-ui/.nvmrc,line=1::local Node major: expected 26, a "
                    "bare major (as api/Dockerfile's node 26.13.1), found " + text.strip(),
                )


@needs_yaml
class NodeBoundTest(CheckTestCase):
    def bound(self, text: str) -> versions.Report:
        files = {"api/Dockerfile": DOCKERFILE, ".github/dependabot.yml": text}
        return self.check(versions.guard_node_bound, files)

    def test_one_or_two_above_the_image_major_passes(self):
        for bound in (">= 27", ">=28"):
            with self.subTest(bound=bound):
                self.assert_passes(self.bound(dependabot(node_bound=bound)))

    def test_bound_at_or_far_above_the_image_major_fails(self):
        for bound in (">= 26", ">= 29"):
            with self.subTest(bound=bound):
                self.assert_fails(
                    self.bound(dependabot(node_bound=bound)),
                    "::error file=.github/dependabot.yml,line=16::Node LTS bound: expected "
                    f'">= 27" or ">= 28" (above api/Dockerfile\'s node 26.13.1), found "{bound}"',
                )

    def test_missing_or_second_or_malformed_ignore_fails(self):
        text = dependabot()
        second = text.replace(
            '        versions: [">= 27"]\n',
            '        versions: [">= 27"]\n      - dependency-name: node\n'
            '        versions: [">= 28"]\n',
        )
        for name, fixture in [
            ("missing", text.replace("dependency-name: node", "dependency-name: caddy")),
            ("second", second),
            ("not >= N", text.replace('[">= 27"]', '["27.x"]')),
        ]:
            with self.subTest(name):
                self.assert_fails(
                    self.bound(fixture),
                    "Node LTS bound: expected the docker entry for /api to have one node ignore",
                )

    def test_shapes_only_pyyaml_reads_fail(self):
        # node-lts-due reads the bound by regex: a shape it can't read would fail the reminder
        # on 31 October, not this PR.
        ignore = '      - dependency-name: node\n        versions: [">= 27"]\n'
        for name, shape in [
            (
                "block sequence",
                '      - dependency-name: node\n        versions:\n          - ">= 27"\n',
            ),
            ("keys reordered", '      - versions: [">= 27"]\n        dependency-name: node\n'),
            (
                "update-types between",
                "      - dependency-name: node\n"
                '        update-types: ["version-update:semver-major"]\n'
                '        versions: [">= 27"]\n',
            ),
        ]:
            with self.subTest(name):
                self.assert_fails(
                    self.bound(dependabot().replace(ignore, shape)),
                    "::error file=.github/dependabot.yml::Node LTS bound: node-lts-due can't read "
                    'it: no docker entry has a node ignore of versions: [">= N"]',
                )
                # With another entry node-lts-due can read, the unreadable one is still named.
                text = dependabot().replace(ignore, shape) + WEB_DOCKER_ENTRY
                self.assert_fails(
                    self.bound(text),
                    "Node LTS bound: expected node-lts-due to read >= 27 for /api, found nothing",
                )

    def test_a_trailing_slash_names_the_same_directory(self):
        text = dependabot().replace("      - /api\n      - /e2e\n", "      - /api/\n      - /e2e\n")
        self.assert_passes(self.bound(text))

    def test_a_trailing_comment_is_read_by_both(self):
        text = dependabot().replace(
            "dependency-name: node\n", "dependency-name: node  # held back until LTS\n"
        )
        self.assert_passes(self.bound(text))

    def test_only_the_node_images_entry_needs_the_ignore(self):
        # A docker entry for images without Node (here /pg) needs no node ignore; the one for
        # api/Dockerfile's directory does.
        pg = (
            "  - package-ecosystem: docker\n    directory: /pg\n"
            "    cooldown:\n      default-days: 0\n"
        )
        self.assert_passes(self.bound(dependabot() + pg))
        text = dependabot().replace("      - /api\n      - /e2e\n", "      - /e2e\n")
        self.assert_fails(
            self.bound(text + WEB_DOCKER_ENTRY),
            "::error file=.github/dependabot.yml::Node LTS bound: expected a docker entry for /api "
            "(api/Dockerfile's Node image), found none",
        )


@needs_yaml
class CertifiFloorTest(CheckTestCase):
    HERMES = (
        '[workspace]\nname = "hermes"\n\n[pypi-options.dependency-overrides]\n'
        '# until #320\ncertifi = ">=2026.10.19"\n'
    )

    def floor(self, requirement: str) -> versions.Report:
        files = {
            "cogs/hermes/pixi.toml": self.HERMES,
            "scripts/cog-execution-e2e/requirements.in": f"httpx>=0.28.0\n# why\n{requirement}\n",
        }
        return self.check(versions.check_certifi_floor, files)

    def test_equal_floor_passes(self):
        self.assert_passes(self.floor("certifi >= 2026.10.19  # same incident"))

    def test_differing_floor_fails_naming_both(self):
        self.assert_fails(
            self.floor("certifi>=2026.5.20"),
            "::error file=scripts/cog-execution-e2e/requirements.in,line=3::certifi floor: "
            "expected >=2026.10.19 (as cogs/hermes/pixi.toml's dependency-overrides), "
            "found >=2026.5.20",
        )

    def test_missing_requirement_fails(self):
        self.assert_fails(self.floor("idna"), "certifi floor: no certifi requirement")

    def test_an_unreadable_manifest_does_not_hide_the_other_file(self):
        files = {"scripts/cog-execution-e2e/requirements.in": "httpx\n"}
        self.assert_fails(
            self.check(versions.check_certifi_floor, files),
            "::error file=cogs/hermes/pixi.toml::file not found",
            "file=scripts/cog-execution-e2e/requirements.in::certifi floor: no certifi",
        )


@needs_yaml
class HttpxFloorTest(CheckTestCase):
    EXECUTION = '[project]\nname = "x"\ndependencies = [\n    "httpx>=0.28.0",\n]\n'

    def floor(self, requirement: str) -> versions.Report:
        files = {
            "execution/pyproject.toml": self.EXECUTION,
            "scripts/cog-execution-e2e/requirements.in": f"# why\n{requirement}\ncertifi\n",
        }
        return self.check(versions.check_httpx_floor, files)

    def test_equal_floor_passes(self):
        self.assert_passes(self.floor("httpx >= 0.28.0  # the package's floor"))

    def test_differing_floor_fails_naming_both(self):
        self.assert_fails(
            self.floor("httpx>=0.27.0"),
            "::error file=scripts/cog-execution-e2e/requirements.in,line=2::httpx floor: "
            "expected >=0.28.0 (as execution/pyproject.toml), found >=0.27.0",
        )

    def test_missing_requirement_fails(self):
        self.assert_fails(self.floor("idna"), "httpx floor: no httpx requirement")

    def test_an_unreadable_pyproject_does_not_hide_the_other_file(self):
        files = {"scripts/cog-execution-e2e/requirements.in": "certifi\n"}
        self.assert_fails(
            self.check(versions.check_httpx_floor, files),
            "::error file=execution/pyproject.toml::file not found",
            "file=scripts/cog-execution-e2e/requirements.in::httpx floor: no httpx",
        )


@needs_yaml
class E2ePixiTest(CheckTestCase):
    HUB = f"ghcr.io/prefix-dev/pixi:0.85.0-bookworm-slim@{DIGEST}"

    def stage(self, e2e: str) -> versions.Report:
        files = {"api/Dockerfile": DOCKERFILE, "scripts/cog-execution-e2e/Dockerfile": e2e}
        return self.check(versions.check_e2e_pixi, files)

    def test_the_hub_images_tag_and_digest_pass(self):
        e2e = f"# the hub's pixi\nFROM {self.HUB} AS pixi\nFROM python:3.14@{DIGEST}\n"
        self.assert_passes(self.stage(e2e))

    def test_another_tag_or_digest_fails_naming_both(self):
        for ref in (
            f"ghcr.io/prefix-dev/pixi:0.84.1-bookworm-slim@{DIGEST}",
            "ghcr.io/prefix-dev/pixi:0.85.0-bookworm-slim@sha256:" + "b" * 64,
            "ghcr.io/prefix-dev/pixi:0.85.0-bookworm-slim",
        ):
            with self.subTest(ref=ref):
                self.assert_fails(
                    self.stage(f"FROM python:3.14@{DIGEST}\nFROM {ref} AS pixi\n"),
                    "::error file=scripts/cog-execution-e2e/Dockerfile,line=2::E2E pixi: "
                    f"expected {self.HUB} (as api/Dockerfile), found {ref}",
                )

    def test_no_pixi_stage_fails(self):
        self.assert_fails(
            self.stage(f"FROM python:3.14@{DIGEST}\n"),
            "::error file=scripts/cog-execution-e2e/Dockerfile::E2E pixi: no FROM line uses",
        )

    def test_an_unreadable_hub_dockerfile_does_not_hide_the_e2e_one(self):
        self.assert_fails(
            self.check(
                versions.check_e2e_pixi,
                {"scripts/cog-execution-e2e/Dockerfile": f"FROM python:3.14@{DIGEST}\n"},
            ),
            "::error file=api/Dockerfile::file not found",
            "file=scripts/cog-execution-e2e/Dockerfile::E2E pixi: no FROM line uses",
        )


@needs_yaml
class RemovedFilesTest(CheckTestCase):
    def test_only_the_admin_ui_nvmrc_passes(self):
        files = {"api/admin-ui/.nvmrc": "26\n", "README.md": "x\n"}
        self.assert_passes(self.check(versions.guard_removed_files, files))

    def test_removed_copies_fail(self):
        for path in (
            ".github/uv.toml",
            ".github/pixi-version",
            ".node-version",
            "scripts/release/semantic-release/.node-version",
            "cli/.nvmrc",
        ):
            with self.subTest(path=path):
                files = {"api/admin-ui/.nvmrc": "26\n", path: "x\n"}
                self.assert_fails(
                    self.check(versions.guard_removed_files, files), f"::error file={path}::"
                )


@needs_yaml
class TargetVersionTest(CheckTestCase):
    def test_target_version_fails_and_comments_pass(self):
        text = (
            '[project]\nname = "x"\n\n[tool.ruff]\n# target-version = "py313"\nline-length = 100\n'
        )
        self.assert_passes(self.check(versions.guard_target_version, {"cli/pyproject.toml": text}))
        text += 'target-version = "py311"\n'
        self.assert_fails(
            self.check(versions.guard_target_version, {"cli/pyproject.toml": text}),
            "::error file=cli/pyproject.toml,line=7::target-version",
        )


@needs_yaml
class ToolchainLiteralTest(CheckTestCase):
    def guard(self, steps: str, extra: str = "") -> versions.Report:
        text = workflow(steps, extra=extra)
        return self.check(versions.guard_toolchain_literals, {".github/workflows/x.yml": text})

    def test_expressions_comments_and_look_alikes_pass(self):
        self.assert_passes(
            self.guard(
                "      - uses: actions/setup-node@x\n        with:\n"
                "          # node-version: 22 was the old literal\n"
                "          node-version: ${{ steps.versions.outputs.node }}\n"
                '          python-version: "${{ steps.versions.outputs.python_minor }}"\n'
                "      - uses: prefix-dev/setup-pixi@x\n        with:\n"
                "          pixi-version: ${{ steps.versions.outputs.pixi }}\n"
                "      - env:\n          UV_PYTHON_PREFERENCE: only-managed\n"
                "          FLOOR: ${{ steps.versions.outputs.api_python_floor }}\n"
                '        run: echo "UV_PYTHON=${FLOOR}" >> "$GITHUB_ENV"\n'
                "      - run: uv run -p ${{ matrix.python }} --group test pytest -p no:cov\n"
                "      - run: uv run --project api --frozen python -m pytest -p xdist\n"
                '      - run: uv run --python "$PY" pytest\n'
                "      - run: uv venv --python ${{ steps.versions.outputs.python_minor }} .venv\n"
                "      - with: { node-version: '${{ needs.versions.outputs.node }}' }\n",
                extra=(
                    "    strategy:\n      matrix:\n"
                    "        python: ${{ fromJSON(needs.versions.outputs.matrix) }}\n"
                    "    env:\n      UV_PYTHON: ${{ steps.versions.outputs.api_python_floor }}\n"
                ),
            )
        )

    EXPECTED = "expected ${{ steps.versions.outputs.… }} or ${{ needs.<job>.outputs.… }}"

    def test_literals_fail(self):
        for line, key, found in [
            ("node-version: 26", "node-version", "26"),
            ('python-version: "3.14"', "python-version", "3.14"),
            ("pixi-version: v0.85.0", "pixi-version", "v0.85.0"),
            ('UV_PYTHON: "3.13"', "UV_PYTHON", "3.13"),
            ("run: uv run -p 3.13 --group test pytest", "uv run -p", "3.13"),
            ("run: uv run -p3.12 pytest", "uv run -p", "3.12"),
            ("run: cd x && uv run --python=3.14 pytest", "uv run --python", "3.14"),
            ("run: uv venv .venv --python 3.14", "uv venv --python", "3.14"),
            ("run: uv sync --python 3.13", "uv sync --python", "3.13"),
            ("run: uvx -p 3.13 tool", "uvx -p", "3.13"),
            ("run: uv tool run --python 3.13 tool", "uv tool run --python", "3.13"),
            ("run: uv tool install tool --python=3.13", "uv tool install --python", "3.13"),
            ("run: UV_PYTHON=3.12 uv run pytest", "UV_PYTHON=", "3.12"),
            ('run: UV_PYTHON="3.12" uv run pytest', "UV_PYTHON=", "3.12"),
            ("run: export UV_PYTHON='3.12'", "UV_PYTHON=", "3.12"),
            ('run: env UV_PYTHON="3.12" uv run pytest', "UV_PYTHON=", "3.12"),
            ('run: echo "UV_PYTHON=\'3.12\'" >> "$GITHUB_ENV"', "UV_PYTHON=", "3.12"),
            ('run: echo \'UV_PYTHON="3.12"\' >> "$GITHUB_ENV"', "UV_PYTHON=", "3.12"),
            ("run: uv --quiet run -p 3.12 pytest", "uv run -p", "3.12"),
            ("run: uv -q run -p 3.12 pytest", "uv run -p", "3.12"),
            ("run: uv --directory api run -p 3.12 pytest", "uv run -p", "3.12"),
            ("run: uv run ${EXTRA} -p 3.12 pytest", "uv run -p", "3.12"),
            ("run: uv run --refresh-package x -p 3.12 pytest", "uv run -p", "3.12"),
            ("run: uv run --no-extra x --python 3.12 pytest", "uv run --python", "3.12"),
            ('run: echo "UV_PYTHON=3.12" >> "$GITHUB_ENV"', "UV_PYTHON=", "3.12"),
            ("with: { cache: npm, node-version: 26 }", "node-version", "26"),
            # An expression alone isn't enough: it must read what tool-versions publishes.
            ("node-version: ${{ env.NODE }}", "node-version", "${{ env.NODE }}"),
            ("python-version: ${{ inputs.python }}", "python-version", "${{ inputs.python }}"),
            ("run: uv run -p ${{ env.PY }} pytest", "uv run -p", "${{env.PY}}"),
        ]:
            with self.subTest(line=line):
                self.assert_fails(
                    self.guard(f"      - {line}\n"),
                    f"file=.github/workflows/x.yml,line=7::{key}: {self.EXPECTED} "
                    f"(api/Dockerfile), found {found}",
                )
        for key in ("node-version-file", "python-version-file"):
            with self.subTest(key=key):
                self.assert_fails(
                    self.guard(f"      - {key}: .python-version\n"),
                    f"line=7::{key}: read the version through .github/actions/tool-versions",
                )

    def test_matrix_axis_must_come_from_needs(self):
        for matrix in (
            '        python: ["3.11", "3.14"]\n',
            "        python: ${{ fromJSON(inputs.pythons) }}\n",
        ):
            with self.subTest(matrix=matrix):
                self.assert_fails(
                    self.guard(
                        "      - run: uv run -p ${{ matrix.python }} pytest\n",
                        extra=f"    strategy:\n      matrix:\n{matrix}",
                    ),
                    "::uv run -p: expected a matrix axis from fromJSON(needs.<job>.outputs.…"
                    "), found ${{matrix.python}}",
                )
        self.assert_passes(
            self.guard(
                "      - run: uv run -p ${{ matrix.python }} pytest\n",
                extra="    strategy:\n      matrix: ${{ fromJSON(needs.versions.outputs.m) }}\n",
            )
        )


@needs_yaml
class PythonMatrixTest(CheckTestCase):
    def guard(self, matrix: str) -> versions.Report:
        extra = f"    strategy:\n      matrix:\n{matrix}"
        text = workflow("      - run: echo\n", extra=extra)
        return self.check(versions.guard_python_matrices, {".github/workflows/x.yaml": text})

    def test_expressions_and_other_axes_pass(self):
        self.assert_passes(
            self.guard(
                "        python: ${{ fromJSON(needs.versions.outputs.matrix) }}\n"
                "        os: [ubuntu-latest, macos-latest]\n"
            )
        )

    def test_literal_python_matrix_fails(self):
        for matrix, found in [
            ('        python: ["3.11", "3.14"]\n', "found python: 3.11"),
            ("        python-version:\n          - 3.13\n", "found python-version: 3.13"),
            (
                '        include:\n          - os: macos-latest\n            py: "3.12"\n',
                "py: 3.12",
            ),
            ('        interpreter: ["3.13"]\n', "found interpreter: 3.13"),
        ]:
            with self.subTest(matrix=matrix):
                self.assert_fails(
                    self.guard(matrix),
                    "file=.github/workflows/x.yaml,line=",
                    "job build: expected its Python matrix from steps.versions.outputs",
                    found,
                )


@needs_yaml
class SetupUvTest(CheckTestCase):
    def guard(self, fn, steps: str) -> versions.Report:
        return self.check(fn, {".github/workflows/x.yml": workflow(steps)})

    def test_version_from_the_action_with_checksums_passes(self):
        self.assert_passes(self.guard(versions.guard_setup_uv_version_file, SETUP_UV))
        self.assert_passes(self.guard(versions.guard_setup_uv_checksums, SETUP_UV))

    def test_version_file_fails(self):
        steps = SETUP_UV.replace(
            "version: ${{ steps.versions.outputs.uv }}", "version-file: .github/uv.toml"
        )
        self.assert_fails(
            self.guard(versions.guard_setup_uv_version_file, steps),
            "::error file=.github/workflows/x.yml,line=13::setup-uv version-file: expected "
            "version: ${{ steps.versions.outputs.uv }} (api/Dockerfile), "
            "found version-file: .github/uv.toml",
        )

    def test_literal_or_missing_version_fails(self):
        for old, new, line, found in [
            ("${{ steps.versions.outputs.uv }}", "0.13.11", 13, "0.13.11"),
            ("${{ steps.versions.outputs.uv }}", "${{ env.UV }}", 13, "${{ env.UV }}"),
            ("          version: ${{ steps.versions.outputs.uv }}\n", "", 11, "nothing"),
        ]:
            with self.subTest(found=found):
                self.assert_fails(
                    self.guard(versions.guard_setup_uv_version_file, SETUP_UV.replace(old, new)),
                    f"::error file=.github/workflows/x.yml,line={line}::setup-uv version: expected "
                    "${{ steps.versions.outputs.… }} or ${{ needs.<job>.outputs.… }} "
                    f"(api/Dockerfile), found {found}",
                )

    def test_missing_or_false_checksums_fail(self):
        for steps, line, found in [
            (SETUP_UV.replace("          require-checksums: true\n", ""), 11, "none"),
            (SETUP_UV.replace("checksums: true", "checksums: false"), 14, "false"),
        ]:
            with self.subTest(found=found):
                self.assert_fails(
                    self.guard(versions.guard_setup_uv_checksums, steps),
                    f"::error file=.github/workflows/x.yml,line={line}::setup-uv: expected "
                    f"require-checksums: true, so uv installs only with a checksum setup-uv "
                    f"bundles, found {found}",
                )

    def test_no_setup_uv_step_fails(self):
        report = self.guard(versions.guard_setup_uv_checksums, "      - run: echo\n")
        self.assert_fails(report, "no astral-sh/setup-uv step in any workflow")
        self.assertFalse(any(line.startswith("ok:") for line in report.lines))

    def test_a_local_actions_steps_are_checked_too(self):
        action = (
            "name: x\nruns:\n  using: composite\n  steps:\n"
            "    - uses: astral-sh/setup-uv@x # v10.4.1\n      with:\n        version: 0.13.11\n"
        )
        for name in ("action.yml", "action.yaml"):
            with self.subTest(name=name):
                path = f".github/actions/setup/{name}"
                root = self.repo({".github/workflows/x.yml": workflow(SETUP_UV), path: action})
                self.assert_fails(
                    run_check(versions.guard_setup_uv_version_file, root),
                    f"::error file={path},line=7::setup-uv version: expected",
                )
                self.assert_fails(
                    run_check(versions.guard_setup_uv_checksums, root),
                    f"::error file={path},line=5::setup-uv: expected require-checksums: true",
                )


@needs_yaml
class UvRunWithTest(CheckTestCase):
    # dev/Makefile's api-watch recipe, as written there: the exemption is for this text only.
    API_WATCH = (
        "api-watch: | $(LOCAL)/frames ## Same as `api` (no containers), restarted on every "
        "source change\n"
        "\t@# uv run --with ruff would float too\n"
        "\tcd $(API_DIR) && env $(BASE_ENV) $(DEV_AUTH_ENV) $(LEVEL1_ENV) $(RUNS_ENV) \\\n"
        "\t\tuv run --with watchfiles watchfiles 'python -m collab_hub_api' src\n"
    )

    def guard(self, path: str, text: str) -> versions.Report:
        files = {
            ".github/workflows/x.yml": workflow("      - run: echo\n"),
            "dev/Makefile": "SHELL := /bin/bash\n",
            path: text,
        }
        return self.check(versions.guard_uv_run_with, files)

    def test_watchfiles_in_api_watch_and_look_alikes_pass(self):
        self.assert_passes(self.guard("dev/Makefile", self.API_WATCH))
        for line in (
            "      # uv run --with ruff ruff check\n",
            "      - run: uv run --group test pytest -w ignore\n",  # pytest's own option
            "      - run: uvx prek run --all-files\n",
            "      - name: Not uvx ruff, nor uv run --with x\n        run: echo\n",
        ):
            with self.subTest(line=line):
                self.assert_passes(self.guard(".github/workflows/y.yml", workflow(line)))

    def test_no_makefiles_fails(self):
        files = {".github/workflows/x.yml": workflow("      - run: echo\n")}
        report = self.check(versions.guard_uv_run_with, files)
        self.assert_fails(report, "::error::Makefiles: no files matched")
        self.assertFalse(any(line.startswith("ok:") for line in report.lines))

    def test_other_with_or_a_second_ruff_fails(self):
        watch = self.API_WATCH
        for path, text, line, fragment in [
            (
                ".github/workflows/y.yml",
                workflow("      - run: uv run --with ruff ruff check\n"),
                7,
                "uv run --with: expected the package in a dependency group, whose lock pins it, "
                "found --with ruff",
            ),
            # Behind `env $(VARS)`, as nine dev/Makefile recipes are.
            ("dev/Makefile", watch.replace("--with watchfiles", "--with pyyaml"), 3, "pyyaml"),
            ("dev/Makefile", watch.replace("watchfiles watchfiles", "watchfiles python"), 3, ""),
            ("dev/Makefile", watch.replace("watchfiles watchfiles", "watchfiles --with=x"), 3, ""),
            ("examples/cog-local/Makefile", watch, 3, "found --with watchfiles"),
            ("dev/Makefile", "op:\n\tcd x && uv run --quiet --with pyyaml python op.py\n", 2, ""),
            ("dev/Makefile", "op:\n\tv=$$(uv run --with-requirements r.txt python -V)\n", 2, ""),
            ("dev/Makefile", "V := $(shell uv run --with pyyaml python -c 1)\n", 1, ""),
            ("dev/Makefile", "op:\n\tuv run -w pyyaml python op.py\n", 2, "found -w pyyaml"),
            ("dev/Makefile", "op:\n\tuv run -wpyyaml python op.py\n", 2, "found -w pyyaml"),
            ("dev/Makefile", "op:\n\texec uv run --with x python\n", 2, "found --with x"),
            ("dev/Makefile", "op:\n\tnohup uv run --with x python\n", 2, "found --with x"),
            ("dev/Makefile", "op:\n\tcommand uv run --with x python\n", 2, "found --with x"),
            ("dev/Makefile", "op:\n\tuv -q run --with x python\n", 2, "found --with x"),
            ("dev/Makefile", "op:\n\tuv --directory api run -w x python\n", 2, "found -w x"),
            ("dev/Makefile", "op:\n\tuv run $(TRACK_EXTRA) --with x python\n", 2, "--with x"),
            ("dev/Makefile", "op:\n\tuvx --with x tool\n", 2, "uvx --with:"),
            ("dev/Makefile", "lint:\n\tuvx ruff check .\n", 2, "uvx ruff: expected Ruff only"),
            (
                ".github/workflows/y.yml",
                workflow("      - run: uv tool run ruff@0.17.6 check\n"),
                7,
                "uv tool run ruff: expected Ruff only from .pre-commit-config.yaml's hook",
            ),
            ("dev/Makefile", "lint:\n\tuvx --from ruff==0.17.6 ruff check\n", 2, "uvx ruff"),
            ("dev/Makefile", "tools:\n\tuv tool install ruff\n", 2, "uv tool install ruff"),
        ]:
            with self.subTest(path=path, text=text):
                self.assert_fails(
                    self.guard(path, text), f"::error file={path},line={line}::", fragment
                )


@needs_yaml
class InlineInstallTest(CheckTestCase):
    def guard(self, steps: str, **files: str) -> versions.Report:
        all_files = {".github/workflows/x.yml": workflow(steps), **files}
        return self.check(versions.guard_inline_installs, all_files)

    def test_installs_fail(self):
        for line, fragment in [
            ("run: pip install pyyaml", "pip install"),
            ("run: python3 -m pip install --quiet pyyaml", "pip install"),
            ('run: "$PY" -m pip install --require-hashes -r requirements.txt', "pip install"),
            ("run: uv pip install httpx", "pip install"),
            ("run: v=$(pip3 install x)", "pip install"),
            ("run: sudo pip install x", "pip install"),
            ("run: sudo -E -u runner pip install x", "pip install"),
            ("run: time -p pip3.13 install x", "pip install"),
            ("run: if pip install x; then :; fi", "pip install"),
            ("run: (cd api && pip install x)", "pip install"),
            ("run: ! pip install x", "pip install"),
            ("run: echo `pip install x`", "pip install"),
            ("run: exec pip install x", "pip install"),
            ("run: nohup command pip install x", "pip install"),
            ("run: env -i PATH=$PATH ${{ env.X }} pip install x", "pip install"),
            ("run: 'pip install x'", "pip install"),
            ('run: "python3 -m pip install x"', "pip install"),
            ("run: bash -c 'pip install x'", "pip install"),
            ('run: sh -c "cd api && pip install x"', "pip install"),
            ("run: bash -e -c 'echo hi; pip install x'", "pip install"),
            ("run: bash -lc 'pip install requests'", "pip install"),
            (
                'run: sh -ec "curl -LO https://example.com/releases/download/v1.2.3/x"',
                "versioned download",
            ),
            ('run: zsh -c "pip install x"', "pip install"),
            (
                "run: Invoke-WebRequest https://github.com/a/b/releases/download/v1/b.zip",
                "versioned download",
            ),
            (
                "run: iwr -Uri https://example.com/tool-1.2.3.zip -OutFile t.zip",
                "versioned download",
            ),
            ("run: timeout 60 pip install x", "pip install"),
            ("run: echo x | xargs -n 1 pip install", "pip install"),
            ("run: pip -q install x", "pip install"),
            ("run: python3 -I -m pip --disable-pip-version-check install x", "pip install"),
            (
                "run: 'curl -fLO https://github.com/a/b/releases/download/v1/b.tgz'",
                "versioned download",
            ),
            (
                "run: curl -sSfLo kind https://kind.sigs.k8s.io/dl/v0.30.0/kind-linux-amd64",
                "versioned download",
            ),
            (
                "run: set -e; wget https://github.com/a/b/releases/download/latest/b.tgz",
                "versioned download",
            ),
        ]:
            with self.subTest(line=line):
                self.assert_fails(
                    self.guard(f"      - {line}\n"),
                    f"::error file=.github/workflows/x.yml,line=7::{fragment}",
                )

    def test_scripts_loopback_and_comments_pass(self):
        script = (
            "#!/usr/bin/env bash\nversion=v4.3.1\n"
            'curl -sSfLo "$tmp/helm.tgz" "https://get.helm.sh/helm-${version}-linux-amd64.tar.gz"\n'
            "curl -sSfLo x https://example.com/tool-1.2.3.tgz\n"
        )
        self.assert_passes(
            self.guard(
                "      - run: scripts/ci/install_helm.sh\n"
                "      - run: bash scripts/ci/install_kind.sh\n"
                "      - run: bash -lc 'echo ok'\n"
                "      # pip install pyyaml was the old way\n"
                "      - name: pip install is gone; curl https://x.dev/v1.2.3/a stays out too\n"
                "        run: echo ok\n"
                "      - name: Check pip install is gone\n"
                "        run: |\n"
                "          curl -sf -m 2 -o /dev/null http://127.0.0.1:8000/v1/health\n"
                "          curl -sf http://localhost:5000/v2/\n"
                # GitHub's API names a release's tag; it downloads nothing.
                "          curl -fsS https://api.github.com/repos/o/r/releases/tags/v1.2.3\n",
                **{"scripts/ci/install_helm.sh": script},
            )
        )


COG_LOCAL_MAKEFILE = """\
PIXI_VERSION := $(shell sed -nE 's|^FROM ghcr\\.io/prefix-dev/pixi:v?([0-9.]+).*|\\1|p' x)
PIXI_FLOOR := $(shell sed -nE 's|^requires-pixi *= *">= *([0-9]+(\\.[0-9]+)*).*|\\1|p' y)

env:
\t@# pixi 0.82.1 or later: cogs/hermes/pixi.toml requires it
\t@{ [ "$$(printf '%s\\n' $(PIXI_FLOOR) "$$(pixi -V)" | sort -V | head -n1)" = $(PIXI_FLOOR) ]; } \\
\t  || { curl -fsSL https://pixi.sh/install.sh | PIXI_VERSION=v$(PIXI_VERSION) bash; }

tools:
\t@if [ "$$(printf '%s\\n' $(PIXI_FLOOR) x | sort -V | head -n1)" = $(PIXI_FLOOR) ]; then :; fi
"""


@needs_yaml
class CogLocalPixiTest(CheckTestCase):
    def guard(self, text: str) -> versions.Report:
        return self.check(versions.guard_cog_local_pixi, {"examples/cog-local/Makefile": text})

    def test_read_versions_and_commented_floor_pass(self):
        self.assert_passes(self.guard(COG_LOCAL_MAKEFILE))

    def test_version_literals_fail(self):
        for old, new, line in [
            ("PIXI_VERSION=v$(PIXI_VERSION)", "PIXI_VERSION=v0.85.0", 6),
            ("$(PIXI_FLOOR) x | sort -V", "0.82.1 x | sort -V", 10),
            ("PIXI_FLOOR := $(shell", "PIXI_FLOOR := 0.82.1 # $(shell", 2),
        ]:
            with self.subTest(new=new):
                self.assert_fails(
                    self.guard(COG_LOCAL_MAKEFILE.replace(old, new, 1)),
                    f"::error file=examples/cog-local/Makefile,line={line}::pixi version: "
                    "expected $(PIXI_VERSION) (api/Dockerfile) or $(PIXI_FLOOR)",
                )

    def test_missing_install_line_fails(self):
        text = COG_LOCAL_MAKEFILE.replace("https://pixi.sh/install.sh", "https://example.com/i")
        self.assert_fails(self.guard(text), "found 0 install and 2 sort -V lines")


@needs_yaml
class RuffTest(CheckTestCase):
    def test_no_ruff_passes(self):
        files = {
            "api/pyproject.toml": '[project]\nname = "x"\n# ruff comes from the hook\n',
            "api/uv.lock": 'version = 1\n\n[[package]]\nname = "ruff-lsp"\nversion = "1"\n',
        }
        self.assert_passes(self.check(versions.guard_ruff, files))

    def test_declared_or_locked_ruff_fails(self):
        for path, text, line in [
            ("api/pyproject.toml", '[dependency-groups]\nlint = ["Ruff>=0.17.3"]\n', 2),
            ("cli/pyproject.toml", '[project]\nname = "x"\ndependencies = ["ruff"]\n', 3),
            ("api/uv.lock", 'version = 1\n\n[[package]]\nname = "ruff"\nversion = "0.17.6"\n', 4),
        ]:
            with self.subTest(path=path):
                files = {"api/pyproject.toml": '[project]\nname = "x"\n', path: text}
                self.assert_fails(
                    self.check(versions.guard_ruff, files),
                    f"::error file={path},line={line}::ruff: expected only "
                    ".pre-commit-config.yaml's hook rev to pin Ruff",
                )

    def test_no_uv_lock_fails(self):
        report = self.check(versions.guard_ruff, {"api/pyproject.toml": '[project]\nname = "x"\n'})
        self.assert_fails(report, "::error::uv lockfiles: no files matched")
        self.assertFalse(any(line.startswith("ok:") for line in report.lines))


SMOKE_SCRIPT = """\
#!/usr/bin/env bash
. "${ROOT_DIR}/scripts/smoke_frames_common.sh"
IMAGE="${IMAGE:-collab-hub-api:frames-smoke}"
# POSTGRES_IMAGE="${POSTGRES_IMAGE:-postgres:16.4-alpine}" was the old default
POSTGRES_IMAGE="${POSTGRES_IMAGE:-$(compose_image postgres)}"
kubectl apply -f - <<EOF
        - name: postgres
          image: ${POSTGRES_IMAGE}
EOF
"""
E2E_SCRIPT = """\
#!/usr/bin/env bash
. "$HERE/images.sh"
HTTPD_IMAGE="$(image_for httpd)"
SUITE_IMAGE="${SUITE_IMAGE:-$(image_for conformance)}"
CLIENT_IMAGE="collab-hub/cog-serve-e2e-client:test"
for arch in amd64 arm64; do
  zot_image="$(image_for "zot-$arch")"; docker run -d "$zot_image" serve /auth/zot.json
done
docker run --rm --add-host host.docker.internal:host-gateway -p "$PORT:5000" -e A=b \\
  --user "$(id -u):$(id -g)" --name x "$HTTPD_IMAGE" htpasswd -Bbn u p
docker pull "$HTTPD_IMAGE"
docker build -q -t "$CLIENT_IMAGE" "$HERE"
docker run -dp 8080:80 "$HTTPD_IMAGE"
docker run --rm --pid host --ipc host --stop-timeout 5 --group-add 0 -a stdout --expose 80 \\
  --sysctl net.ipv4.ip_forward=1 --health-interval 5s --volumes-from c --label-file l.env \\
  --cgroupns host --userns host --runtime runc --link db:db --pids-limit 10 --cpu-shares 2 \\
  --memory-swap 1g --detach-keys ctrl-x --dns-search x.test --annotation a=b "$HTTPD_IMAGE"
docker run --health-cmd "curl -f http://localhost:80/" "$HTTPD_IMAGE"
"""
EXECUTION_SCRIPT = """\
#!/usr/bin/env bash
IMAGE="collab-hub/cog-e2e:test"
PIXI_IMAGE="collab-hub/cog-e2e-pixi:test"   # the Dockerfile's pixi stage
docker build --pull -t "$IMAGE" -f "$HERE/Dockerfile" "$ROOT"
kind load docker-image "$IMAGE" --name "$CLUSTER"
docker build -q --target pixi -t "$PIXI_IMAGE" -f "$HERE/Dockerfile" "$ROOT" >/dev/null
docker run --rm -v "$HERE/cog:/cog" -w /cog "$PIXI_IMAGE" pixi lock
kubectl --context "$CTX" apply -f "$HERE/k8s.yaml"
"""


@needs_yaml
class ScriptImageTest(CheckTestCase):
    def guard(
        self, smoke: str = SMOKE_SCRIPT, e2e: str = E2E_SCRIPT, execution: str = EXECUTION_SCRIPT
    ) -> versions.Report:
        files = {
            "scripts/smoke_frames_s3.sh": smoke,
            "scripts/cog-serve-e2e/run.sh": e2e,
            "scripts/cog-execution-e2e/run.sh": execution,
        }
        return self.check(versions.guard_script_images, files)

    def test_compose_reads_and_own_images_pass(self):
        self.assert_passes(self.guard())

    def test_the_cog_execution_e2e_takes_only_its_own_images(self):
        for line, fragment in [
            (
                'docker run --rm -v "$HERE/cog:/cog" -w /cog '
                "ghcr.io/prefix-dev/pixi:0.85.0 pixi lock",
                "docker run: expected one of the repo's own images, "
                "found ghcr.io/prefix-dev/pixi:0.85.0",
            ),
            (
                'REGISTRY_IMAGE="${REGISTRY_IMAGE:-registry:2.8.3}"',
                "REGISTRY_IMAGE: expected one of the repo's own images, found registry:2.8.3",
            ),
            (
                'IMAGE="registry:2.8.3"',
                "IMAGE: expected one of the repo's own images, found registry:2.8.3",
            ),
            (
                'PIXI_IMAGE="$(compose_image pixi)"',
                "PIXI_IMAGE: expected one of the repo's own images, found $(compose_image pixi)",
            ),
        ]:
            with self.subTest(fragment=fragment):
                self.assert_fails(
                    self.guard(execution=EXECUTION_SCRIPT + line + "\n"),
                    "::error file=scripts/cog-execution-e2e/run.sh,line=9::script image "
                    "(scripts/cog-execution-e2e/Dockerfile)",
                    fragment,
                )

    def test_no_cog_execution_e2e_scripts_fails(self):
        files = {
            "scripts/smoke_frames_s3.sh": SMOKE_SCRIPT,
            "scripts/cog-serve-e2e/run.sh": E2E_SCRIPT,
        }
        self.assert_fails(
            self.check(versions.guard_script_images, files),
            "Cog-execution E2E scripts: no files matched",
        )

    def test_image_literals_fail(self):
        for smoke, e2e, path, line, fragment in [
            (
                SMOKE_SCRIPT.replace("$(compose_image postgres)", "postgres:16.4-alpine"),
                E2E_SCRIPT,
                "scripts/smoke_frames_s3.sh",
                5,
                "POSTGRES_IMAGE: expected $(compose_image <service>), found postgres:16.4-alpine",
            ),
            (
                SMOKE_SCRIPT.replace("$(compose_image postgres)", "$(image_for postgres)"),
                E2E_SCRIPT,
                "scripts/smoke_frames_s3.sh",
                5,
                "found $(image_for postgres)",
            ),
            (
                SMOKE_SCRIPT.replace("image: ${POSTGRES_IMAGE}", "image: postgres:16"),
                E2E_SCRIPT,
                "scripts/smoke_frames_s3.sh",
                8,
                "image: expected a variable set by compose_image, found postgres:16",
            ),
            (
                SMOKE_SCRIPT,
                E2E_SCRIPT.replace('"$(image_for httpd)"', "httpd:2.4-alpine"),
                "scripts/cog-serve-e2e/run.sh",
                3,
                "HTTPD_IMAGE: expected $(image_for <service>), found httpd:2.4-alpine",
            ),
            (
                SMOKE_SCRIPT,
                E2E_SCRIPT.replace('"$(image_for "zot-$arch")"', "ghcr.io/zot:v2.1.2"),
                "scripts/cog-serve-e2e/run.sh",
                7,
                "zot_image: expected $(image_for <service>), found ghcr.io/zot:v2.1.2",
            ),
            (
                SMOKE_SCRIPT,
                E2E_SCRIPT.replace("$(image_for conformance)", "conformance:v1.1.0").replace(
                    ":-", ":="
                ),
                "scripts/cog-serve-e2e/run.sh",
                4,
                "SUITE_IMAGE: expected $(image_for <service>), found conformance:v1.1.0",
            ),
            (
                SMOKE_SCRIPT,
                E2E_SCRIPT.replace('--name x "$HTTPD_IMAGE"', "--name x httpd:2.4-alpine"),
                "scripts/cog-serve-e2e/run.sh",
                9,
                "docker run: expected a variable set by image_for, found httpd:2.4-alpine",
            ),
            (
                SMOKE_SCRIPT,
                E2E_SCRIPT.replace('docker pull "$HTTPD_IMAGE"', "docker pull registry:2.8.3"),
                "scripts/cog-serve-e2e/run.sh",
                11,
                "docker pull: expected a variable set by image_for, found registry:2.8.3",
            ),
            (
                SMOKE_SCRIPT + "kind create cluster --image kindest/node:v1.33.0\n",
                E2E_SCRIPT,
                "scripts/smoke_frames_s3.sh",
                10,
                "--image: expected a variable set by compose_image, found kindest/node:v1.33.0",
            ),
        ]:
            with self.subTest(fragment=fragment):
                self.assert_fails(
                    self.guard(smoke, e2e),
                    f"::error file={path},line={line}::script image",
                    fragment,
                )


@needs_yaml
class ServiceImageTest(CheckTestCase):
    def guard(self, image: str) -> versions.Report:
        extra = f"    services:\n      postgres:\n        image: {image}\n"
        text = workflow("      - run: echo\n", job="test", extra=extra)
        return self.check(versions.guard_service_images, {".github/workflows/x.yml": text})

    def test_image_from_needs_passes(self):
        self.assert_passes(self.guard("${{ needs.ci-images.outputs.postgres }}"))

    def test_literal_image_fails(self):
        self.assert_fails(
            self.guard(f"postgres:16.16@{DIGEST}"),
            "::error file=.github/workflows/x.yml,line=7::job test service postgres: expected its "
            "image from needs.<job>.outputs (.github/compose.ci.yaml), found postgres:16.16@",
        )


@needs_yaml
class VersionsKeysTest(CheckTestCase):
    def guard(self, keys_line: str, ref: str) -> versions.Report:
        steps = (
            "      - id: versions\n        uses: ./.github/actions/tool-versions\n"
            + keys_line
            + "      - uses: actions/setup-node@x\n        with:\n"
            f"          node-version: ${{{{ steps.versions.outputs.{ref} }}}}\n"
            "      - id: other\n        run: echo x=1 >> $GITHUB_OUTPUT\n"
            "      # steps.versions.outputs.ruby in a comment is not read\n"
            "      - run: echo ${{ steps.other.outputs.x }}\n"
        )
        return self.check(
            versions.guard_versions_keys, {".github/workflows/x.yml": workflow(steps)}
        )

    def test_requested_key_passes(self):
        self.assert_passes(self.guard("        with:\n          keys: uv node\n", "node"))

    def test_no_keys_reads_everything(self):
        self.assert_passes(self.guard("", "node"))

    def test_key_left_out_fails(self):
        self.assert_fails(
            self.guard("        with:\n          keys: uv\n", "node"),
            "::error file=.github/workflows/x.yml,line=13::job build reads "
            "steps.versions.outputs.node, but its tool-versions step's keys (uv) leave it out",
        )

    def test_unknown_key_fails(self):
        self.assert_fails(
            self.guard("", "ruby"),
            "job build reads steps.versions.outputs.ruby, which ./.github/actions/tool-versions "
            "doesn't have",
        )

    def test_unknown_step_id_fails(self):
        # A typo, or a job copied without its tool-versions step.
        report = self.check(
            versions.guard_versions_keys,
            {
                ".github/workflows/x.yml": workflow(
                    "      - run: echo ${{ steps.versoins.outputs.node }}\n"
                )
            },
        )
        self.assert_fails(
            report,
            "::error file=.github/workflows/x.yml,line=7::job build reads "
            "steps.versoins.outputs.node, but has no step with id versoins",
        )

    def test_flow_mapping_keys_are_read(self):
        self.assert_fails(
            self.guard("        with: { keys: uv }\n", "node"),
            "but its tool-versions step's keys (uv) leave it out",
        )

    def test_no_jobs_or_a_reference_outside_any_job_fails(self):
        for text, fragment in [
            ("on: push\njobs: {}\n", "workflow: expected jobs: to map at least one job"),
            (
                "on: push\nenv:\n  UV: ${{ steps.versions.outputs.uv }}\n"
                + workflow("      - run: echo\n").removeprefix("on: push\n"),
                "line=3::steps.<id>.outputs read outside any job",
            ),
        ]:
            with self.subTest(fragment=fragment):
                self.assert_fails(
                    self.check(versions.guard_versions_keys, {".github/workflows/x.yml": text}),
                    "file=.github/workflows/x.yml",
                    fragment,
                )

    def test_block_scalar_keys_and_comments_in_odd_places_are_read(self):
        text = (
            "# header\non: push\njobs: # the jobs\n# a column-0 comment\n  build:\n"
            "    runs-on: ubuntu-latest\n    steps:\n    - id: versions\n"
            "      uses: ./.github/actions/tool-versions\n      with:\n        keys: |\n"
            "          uv\n          node\n"
            "    - run: echo ${{ steps.versions.outputs.node }}\n"
            "  other:\n    runs-on: ubuntu-latest\n    steps:\n"
            "    - run: echo ${{ steps.versions.outputs.uv }}\n"
        )
        self.assert_fails(
            self.check(versions.guard_versions_keys, {".github/workflows/x.yml": text}),
            "::error file=.github/workflows/x.yml,line=18::job other reads "
            "steps.versions.outputs.uv, but has no step with id versions",
        )


PRE_COMMIT = """\
repos:
  - repo: https://github.com/astral-sh/ruff-pre-commit
    rev: 9026c9127e153371d7a78dfcb0c45ae2046a3d10  # frozen: v0.17.6
    hooks:
      - id: ruff-check
  - repo: local
    hooks:
      - id: x
"""


@needs_yaml
class PreCommitFrozenTest(CheckTestCase):
    def guard(self, text: str) -> versions.Report:
        return self.check(versions.guard_pre_commit_frozen, {".pre-commit-config.yaml": text})

    def test_frozen_sha_passes(self):
        self.assert_passes(self.guard(PRE_COMMIT))

    def test_tag_or_uncommented_sha_fails(self):
        for rev in ("rev: v0.17.6", "rev: 9026c9127e153371d7a78dfcb0c45ae2046a3d10"):
            with self.subTest(rev=rev):
                text = PRE_COMMIT.replace(
                    "rev: 9026c9127e153371d7a78dfcb0c45ae2046a3d10  # frozen: v0.17.6", rev
                )
                self.assert_fails(
                    self.guard(text),
                    "::error file=.pre-commit-config.yaml,line=3::hook "
                    "https://github.com/astral-sh/ruff-pre-commit: expected rev: <40-hex SHA>  "
                    f"# frozen: <tag>, so Dependabot moves both, found {rev}",
                )

    def test_no_remote_hook_fails(self):
        report = self.guard("repos:\n  - repo: local\n    hooks:\n      - id: x\n")
        self.assert_fails(
            report,
            "::error file=.pre-commit-config.yaml::hooks: expected at least one remote hook",
        )
        self.assertFalse(any(line.startswith("ok:") for line in report.lines))


@needs_yaml
class PrekVersionTest(CheckTestCase):
    def guard(self, with_lines: str) -> versions.Report:
        steps = "      - uses: j178/prek-action@x # v3.1.1\n" + with_lines
        return self.check(
            versions.guard_prek_version, {".github/workflows/prek.yaml": workflow(steps)}
        )

    def test_latest_known_passes(self):
        self.assert_passes(self.guard("        with:\n          prek-version: latest-known\n"))

    def test_latest_literal_or_missing_fails(self):
        for with_lines, found in [
            ("        with:\n          prek-version: latest\n", "latest"),
            ("        with:\n          prek-version: 0.3.0\n", "0.3.0"),
            ("", "none"),
        ]:
            with self.subTest(found=found):
                self.assert_fails(
                    self.guard(with_lines),
                    "file=.github/workflows/prek.yaml,line=",
                    f"prek-version: expected latest-known, the newest prek in the action's "
                    f"checksum table, found {found}",
                )


@needs_yaml
class ImagePinTest(CheckTestCase):
    def check(self, fn, files: dict[str, str]) -> versions.Report:
        # Every listing must match something; tests about other files get a pinned manifest.
        if not any(path.endswith(("k8s.yaml", "k8s.yml")) for path in files):
            files = {**files, "scripts/e2e/k8s.yaml": K8S_MANIFEST}
        return super().check(fn, files)

    def test_a_manifest_with_several_documents_is_checked_in_each(self):
        files = {
            "api/Dockerfile": DOCKERFILE,
            "dev/compose.yaml": DEV_COMPOSE,
            "scripts/e2e/k8s.yaml": K8S_MANIFEST
            + (
                "---\napiVersion: v1\nkind: Pod\nmetadata:\n  name: p\nspec:\n"
                "  initContainers:\n    - name: i\n      image: busybox:1.37\n"
                "  containers:\n    - name: c\n      image: collab-hub/cog-e2e:test\n"
            ),
        }
        report = self.check(versions.guard_image_pins, files)
        self.assert_fails(
            report,
            "::error file=scripts/e2e/k8s.yaml,line=24::image pin: expected busybox:1.37@sha256",
        )
        self.assertEqual(len(report.lines), 1, report.lines)

    def test_a_manifest_image_without_a_digest_fails(self):
        files = {
            "api/Dockerfile": DOCKERFILE,
            "dev/compose.yaml": DEV_COMPOSE,
            "scripts/e2e/k8s.yaml": K8S_MANIFEST.replace(f"2.8.3@{DIGEST}", "2.8.3"),
        }
        self.assert_fails(
            self.check(versions.guard_image_pins, files),
            "::error file=scripts/e2e/k8s.yaml,line=15::image pin: expected registry:2.8.3@sha256",
        )

    def test_no_kubernetes_manifests_fails(self):
        root = self.repo({"api/Dockerfile": DOCKERFILE, "dev/compose.yaml": DEV_COMPOSE})
        self.assert_fails(
            run_check(versions.guard_image_pins, root), "Kubernetes manifests: no files matched"
        )

    def test_digests_aliases_scratch_own_and_pinned_defaults_pass(self):
        files = {
            "api/Dockerfile": DOCKERFILE + "RUN python3 - <<'PY'\nfrom pathlib import Path\nPY\n",
            "e2e/Dockerfile": (
                f"FROM --platform=$BUILDPLATFORM golang:1.26@{DIGEST} AS build\n"
                "FROM build AS test\nFROM scratch\nFROM collab-hub-api:dev\n"
                # A stage, a named build context, and an image with its digest.
                "COPY --from=build /out /out\nCOPY --from=projectroot cli /cli\n"
                f"COPY --from=busybox:1.37@{DIGEST} /bin/sh /sh\n"
                "RUN --mount=from=build,source=/x,target=/x \\\n"
                f"    --mount=type=bind,from=alpine:3.22@{DIGEST},source=/,target=/a true\n"
            ),
            "e2e/Dockerfile.dockerignore": "node_modules\n",
            "dev/compose.yaml": (
                f"services:\n  db:\n    # image: postgres:16\n    image: postgres:16@{DIGEST}\n"
                "  api:\n    image: collab-hub-api:dev\n"
                f"  y:\n    image: ${{Y_IMAGE:-caddy:2@{DIGEST}}}\n"
                f"  z:\n    image: >-\n      caddy:2@{DIGEST}\n"
            ),
        }
        self.assert_passes(self.check(versions.guard_image_pins, files))

    def test_interpolated_refs_fail(self):
        # The digest belongs on the line Dependabot reads and updates (plan amendment A12).
        files = {
            "api/Dockerfile": "FROM ${BASE}\nFROM node:${V}-slim\n",
            "dev/compose.yaml": "services:\n  db:\n    image: postgres:${PG}\n",
        }
        expected = "image pin: expected a literal tag@sha256:<digest> here, where Dependabot"
        self.assert_fails(
            self.check(versions.guard_image_pins, files),
            f"::error file=api/Dockerfile,line=1::{expected}",
            f"::error file=api/Dockerfile,line=2::{expected}",
            f"::error file=dev/compose.yaml,line=3::{expected}",
            "found postgres:${PG}",
        )

    def test_an_image_merged_in_from_an_anchor_is_checked(self):
        files = {
            "api/Dockerfile": DOCKERFILE,
            "dev/compose.yaml": (
                "x-base: &base {image: redis:7}\nservices:\n  db:\n    <<: *base\n"
            ),
        }
        self.assert_fails(
            self.check(versions.guard_image_pins, files),
            "::error file=dev/compose.yaml,line=1::image pin: expected redis:7@sha256",
        )

    def test_copy_mount_interpolated_default_and_folded_images_need_digests(self):
        files = {
            "api/Dockerfile": (
                f"FROM golang:1.26@{DIGEST} AS build\n"
                "COPY --from=busybox:1.37 /bin/sh /sh\n"
                "RUN --mount=from=build,source=/x,target=/x \\\n"
                "    --mount=type=bind,from=ghcr.io/x/y:1,source=/,target=/a true\n"
            ),
            "dev/compose.yaml": (
                "services:\n  y:\n    image: ${Y_IMAGE:-caddy:2}\n"
                "  z:\n    image: >-\n      caddy:2-alpine\n"
            ),
        }
        self.assert_fails(
            self.check(versions.guard_image_pins, files),
            "::error file=api/Dockerfile,line=2::image pin: expected busybox:1.37@sha256",
            "::error file=api/Dockerfile,line=3::image pin: expected ghcr.io/x/y:1@sha256",
            "::error file=dev/compose.yaml,line=3::image pin: expected ${Y_IMAGE:-caddy:2}@sha256",
            "::error file=dev/compose.yaml,line=5::image pin: expected caddy:2-alpine@sha256",
        )

    def test_missing_digests_fail(self):
        files = {
            "api/Dockerfile": f"FROM golang:1.26@{DIGEST} AS build\nFROM alpine:3.22\n",
            ".github/compose.ci.yaml": 'services:\n  postgres:\n    image: "postgres:16.16"\n',
        }
        self.assert_fails(
            self.check(versions.guard_image_pins, files),
            "::error file=api/Dockerfile,line=2::image pin: expected alpine:3.22@sha256:<digest>",
            "::error file=.github/compose.ci.yaml,line=3::image pin: expected "
            "postgres:16.16@sha256:<digest>",
        )

    def test_an_unreadable_file_does_not_hide_the_others(self):
        root = self.repo(
            {
                "api/Dockerfile": DOCKERFILE,
                "e2e/Dockerfile": "FROM alpine:3.22\n",
                "dev/compose.yaml": "services:\n  db:\n    image: postgres:16\n",
                "scripts/e2e/k8s.yaml": K8S_MANIFEST,
            }
        )
        (root / "api/Dockerfile").write_bytes(b"FROM \xff\n")
        self.assert_fails(
            run_check(versions.guard_image_pins, root),
            "::error file=api/Dockerfile::cannot read",
            "file=e2e/Dockerfile,line=1::image pin: expected alpine:3.22",
            "file=dev/compose.yaml,line=3::image pin: expected postgres:16",
        )

    def test_copy_from_is_exempt_only_for_stages_indexes_and_listed_contexts(self):
        files = {
            "api/Dockerfile": (
                f"FROM python:3.14@{DIGEST} AS build\n"
                "COPY --from=build /a /a\nCOPY --from=0 /a /a\nCOPY --from=projectroot cli /cli\n"
                "COPY --from=busybox /bin/sh /sh\nCOPY --from=later /a /a\n"
                f"FROM alpine:3.22@{DIGEST} AS later\n"
            ),
            "dev/compose.yaml": DEV_COMPOSE,
        }
        report = self.check(versions.guard_image_pins, files)
        self.assert_fails(
            report,
            "::error file=api/Dockerfile,line=5::image pin: expected busybox@sha256",
            # A stage alias counts only once its FROM has been seen.
            "::error file=api/Dockerfile,line=6::image pin: expected later@sha256",
        )
        self.assertEqual(len(report.lines), 2, report.lines)

    def test_every_heredoc_on_a_line_is_skipped(self):
        files = {
            "api/Dockerfile": (
                f"FROM python:3.14@{DIGEST}\n"
                "RUN <<A cat - <<b.sh\nFROM in a\nA\nFROM in b\nb.sh\n"
                "FROM alpine:3.22\n"
            ),
            "dev/compose.yaml": DEV_COMPOSE,
        }
        report = self.check(versions.guard_image_pins, files)
        self.assert_fails(report, "::error file=api/Dockerfile,line=7::image pin: expected alpine")
        self.assertEqual(len(report.lines), 1, report.lines)

    def test_an_unclosed_heredoc_hides_no_later_from(self):
        files = {
            "api/Dockerfile": (
                f"FROM python:3.14@{DIGEST}\n"
                'RUN echo "a <<EOF b"\nRUN python3 - <<PY\nFROM in a heredoc\nPY\n'
                "FROM alpine:3.22\n"
            ),
            "dev/compose.yaml": DEV_COMPOSE,
        }
        report = self.check(versions.guard_image_pins, files)
        self.assert_fails(report, "::error file=api/Dockerfile,line=6::image pin: expected alpine")
        self.assertEqual(len(report.lines), 1, report.lines)

    def test_no_compose_files_fails(self):
        self.assert_fails(
            self.check(versions.guard_image_pins, {"api/Dockerfile": DOCKERFILE}),
            "compose files: no files matched",
        )


INSTALL_SCRIPT = """\
#!/usr/bin/env bash
set -euo pipefail
version=v0.30.0
sha256={sha}
curl -sSfLo "$tmp/kind" "https://kind.sigs.k8s.io/dl/${{version}}/kind-linux-amd64"
echo "${{sha256}}  $tmp/kind" | sha256sum -c -
"""


@needs_yaml
class InstallScriptTest(CheckTestCase):
    def guard(self, text: str) -> versions.Report:
        files = {
            "scripts/ci/install_helm.sh": INSTALL_SCRIPT.format(sha="a" * 64),
            "scripts/ci/install_kind.sh": text,
        }
        return self.check(versions.guard_install_scripts, files)

    def test_version_and_sha256_pass(self):
        self.assert_passes(self.guard(INSTALL_SCRIPT.format(sha="b" * 64)))

    def test_missing_or_short_sha256_or_version_fails(self):
        for text, fragment in [
            (
                INSTALL_SCRIPT.format(sha="abc123"),
                "line=4::install script: expected one sha256=<64 hex> line, found abc123",
            ),
            (INSTALL_SCRIPT.format(sha="").replace("sha256=\n", ""), "found none"),
            (
                INSTALL_SCRIPT.format(sha="b" * 64).replace("version=v0.30.0\n", ""),
                "install script: expected one version=<version> line, found 0",
            ),
        ]:
            with self.subTest(fragment=fragment):
                self.assert_fails(self.guard(text), "file=scripts/ci/install_kind.sh", fragment)


@needs_yaml
class CooldownTest(CheckTestCase):
    def test_right_cooldowns_pass(self):
        self.assert_passes(
            self.check(versions.guard_cooldowns, {".github/dependabot.yml": dependabot()})
        )

    def test_wrong_or_missing_cooldown_fails(self):
        removed = dependabot().replace("    cooldown:\n      default-days: 3\n", "", 1)
        for text, fragment in [
            (
                dependabot(docker_days="3"),
                "line=13::Dependabot docker entry: expected cooldown default-days 0, found 3",
            ),
            (removed, "line=3::Dependabot uv entry: expected cooldown default-days 3, found none"),
        ]:
            with self.subTest(fragment=fragment):
                self.assert_fails(
                    self.check(versions.guard_cooldowns, {".github/dependabot.yml": text}),
                    "::error file=.github/dependabot.yml," + fragment,
                )


@needs_yaml
class PostgresIgnoreTest(CheckTestCase):
    def files(self, text: str, **extra: str) -> dict[str, str]:
        return {
            ".github/dependabot.yml": text,
            "dev/compose.yaml": DEV_COMPOSE,
            "api/Dockerfile": DOCKERFILE,
            **extra,
        }

    def test_entry_with_postgres_and_its_ignore_passes(self):
        self.assert_passes(self.check(versions.guard_postgres_ignores, self.files(dependabot())))

    def test_missing_ignore_fails_where_a_directory_holds_postgres(self):
        self.assert_fails(
            self.check(
                versions.guard_postgres_ignores, self.files(dependabot(postgres_ignore=False))
            ),
            "::error file=.github/dependabot.yml,line=17::Dependabot docker-compose entry: "
            "expected an ignore of postgres version-update:semver-major",
            "since /dev holds a postgres image",
        )

    def test_dockerfile_postgres_in_a_docker_directory_needs_the_ignore_too(self):
        files = self.files(dependabot(), **{"e2e/Dockerfile": f"FROM postgres:16@{DIGEST}\n"})
        self.assert_fails(
            self.check(versions.guard_postgres_ignores, files),
            "Dependabot docker entry: expected an ignore of postgres",
            "since /e2e holds a postgres image",
        )

    def test_postgres_below_a_directory_is_not_read_there_and_none_found_fails(self):
        # The entry's own directory has no Postgres, and one below it isn't Dependabot's: with
        # no entry left to check, the guard fails rather than pass on nothing.
        files = {
            ".github/dependabot.yml": dependabot(postgres_ignore=False),
            "dev/compose.yaml": "services:\n  s3:\n    image: x\n",
            "dev/sub/compose.yaml": DEV_COMPOSE,
        }
        report = self.check(versions.guard_postgres_ignores, files)
        self.assert_fails(
            report,
            "::error file=.github/dependabot.yml::Postgres ignores: expected a docker or "
            "docker-compose entry whose directories hold a postgres image, found none",
        )
        self.assertEqual(len(report.lines), 1, report.lines)

    def test_folded_compose_image_is_read(self):
        compose = f"services:\n  postgres:\n    image: >-\n      postgres:16.16@{DIGEST}\n"
        self.assert_fails(
            self.check(
                versions.guard_postgres_ignores,
                self.files(dependabot(postgres_ignore=False), **{"dev/compose.yaml": compose}),
            ),
            "since /dev holds a postgres image",
        )


@needs_yaml
class CheckCliTest(CheckTestCase):
    def test_a_failing_tree_exits_1_and_runs_every_check(self):
        code, out, err = run_cli("check", root=self.repo({"README.md": "x\n"}))
        self.assertEqual((code, err), (1, ""))
        text = out.decode()
        self.assertIn("::error file=api/Dockerfile::file not found", text)
        self.assertIn("::error::workflows: no files matched", text)
        self.assertNotIn("internal error", text)
        self.assertNotIn("\r", text)

    def test_usage_error_exits_2(self):
        code, out, _ = run_cli("check", "--nope")
        self.assertEqual((code, out), (2, b""))

    def test_an_internal_error_is_reported_and_the_rest_still_run(self):
        def explode(root, report):
            raise ValueError("boom")

        report = versions.check(self.repo({}), (explode, versions.check_python_version_file))
        self.assertIn("::error::explode: internal error: ValueError('boom')", report.lines)
        self.assertIn("::error file=api/Dockerfile::file not found", report.lines)

    def test_missing_pyyaml_is_named(self):
        def needs_yaml_check(root, report):
            raise ModuleNotFoundError("No module named 'yaml'", name="yaml")

        report = versions.check(self.repo({}), (needs_yaml_check,))
        self.assertIn("needs_yaml_check: needs PyYAML", report.lines[0])

    def test_malformed_yaml_is_a_finding(self):
        files = {".github/dependabot.yml": "updates:\n  - [unclosed\n"}
        report = run_check(versions.guard_cooldowns, self.repo(files))
        self.assertTrue(report.failed)
        self.assertRegex(
            report.lines[0], r"^::error file=\.github/dependabot\.yml,line=\d+::invalid"
        )

    def test_no_ok_line_after_an_empty_listing(self):
        report = run_check(versions.guard_toolchain_literals, self.repo({"README.md": "x\n"}))
        self.assertFalse(any(line.startswith("ok:") for line in report.lines), report.lines)

    def test_escaping(self):
        self.assertEqual(versions.escape_data("50% done\r\nnext"), "50%25 done%0D%0Anext")
        self.assertEqual(versions.escape_property("a:b,c%"), "a%3Ab%2Cc%25")
        report = versions.Report()
        report.error("bad\nvalue", "dir,x/f:1.txt", 3)
        report.error("bad\nvalue", "dir,x/f:1.txt", 3)  # a repeat is dropped
        self.assertEqual(report.lines, ["::error file=dir%2Cx/f%3A1.txt,line=3::bad%0Avalue"])


class ShellWordTest(unittest.TestCase):
    def test_words(self):
        for text, word in [
            ('"${A:-$(compose_image postgres)}" rest', '"${A:-$(compose_image postgres)}"'),
            ('$(image_for "zot-$arch"); docker run', '$(image_for "zot-$arch")'),
            ("httpd:2.4-alpine && x", "httpd:2.4-alpine"),
            ("'a b' c", "'a b'"),
        ]:
            with self.subTest(text=text):
                self.assertEqual(versions.shell_word(text), word)


# --- node-lts-due (standard library only, like the subcommand)


def node_dependabot(bound: str = "27", name: str = "node", second: str | None = None) -> str:
    def docker(directories: str, n: str) -> str:
        return (
            f"  - package-ecosystem: docker\n    directories:\n{directories}"
            "    cooldown:\n      default-days: 0\n"
            f'    ignore:\n      - dependency-name: {name}\n        versions: [">= {n}"]\n'
        )

    text = "version: 2\nupdates:\n  - package-ecosystem: uv\n    directory: /api\n" + docker(
        "      # the image\n      - /api\n      - /e2e\n", bound
    )
    if second is not None:
        text += docker("      - /web/\n", second)  # named /web, as apollo-desktop names it
    return text


class NodeLtsDueTest(FixtureTestCase):
    def due(self, today: str, **kwargs) -> tuple[bool, str]:
        root = self.repo({".github/dependabot.yml": node_dependabot(**kwargs)})
        return versions.node_lts_due(root, date.fromisoformat(today))

    def test_dates(self):
        for today, bound, due in [
            ("2027-10-31", "27", True),
            ("2027-10-31", "28", False),
            ("2026-10-31", "27", False),
            ("2027-10-20", "27", False),  # the LTS day itself
            ("2027-03-01", "27", False),
            ("2028-03-01", "27", True),  # the missed 2027 edit
            ("2027-10-30", "27", False),  # the boundary: due from 31 October
        ]:
            with self.subTest(today=today, bound=bound):
                got, message = self.due(today, bound=bound)
                self.assertEqual(got, due, message)
                if due:
                    self.assertRegex(message, r"^Node [0-9]+ is due: ")
                else:
                    self.assertRegex(message, r"^ok: ")

    def test_due_line_names_the_due_major(self):
        _, message = self.due("2027-10-31")
        self.assertEqual(message, 'Node 27 is due: set the node ignore to ">= 28" (now ">= 27")')
        _, message = self.due("2028-03-01")
        self.assertTrue(message.startswith("Node 27 is due: "), message)

    def test_not_due_line(self):
        _, message = self.due("2026-12-04")
        self.assertEqual(message, 'ok: node ignore ">= 27" allows Node 26, current on 2026-12-04')

    def test_quoted_name(self):
        due, _ = self.due("2027-10-31", name='"node"')
        self.assertTrue(due)

    def test_trailing_comment(self):
        due, _ = self.due("2027-10-31", name="node  # held back until LTS")
        self.assertTrue(due)

    def test_differing_bounds_cannot_answer(self):
        with self.assertRaisesRegex(
            versions.SourceError, r"node bounds differ: /api >= 27, /web >= 28"
        ):
            self.due("2027-10-31", second="28")

    def test_no_ignore_cannot_answer(self):
        with self.assertRaisesRegex(
            versions.SourceError, r"no docker entry has a node ignore of versions"
        ):
            self.due("2027-10-31", name="caddy")

    def test_a_docker_entry_without_node_is_skipped(self):
        # As in interface section 4: only no ignore at all, or differing bounds, can't answer.
        text = (
            "version: 2\nupdates:\n"
            "  - package-ecosystem: docker\n    directory: /web\n"
            '    ignore:\n      - dependency-name: node\n        versions: [">= 27"]\n'
            "  - package-ecosystem: docker\n    directory: /pg\n"
            "    ignore:\n      - dependency-name: postgres\n"
            '        update-types: ["version-update:semver-major"]\n'
        )
        root = self.repo({".github/dependabot.yml": text})
        code, out, err = run_cli("node-lts-due", "--today", "2026-12-04", root=root)
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(out.decode().startswith('ok: node ignore ">= 27"'), out)

    def test_cli_exit_codes(self):
        root = self.repo({".github/dependabot.yml": node_dependabot()})
        code, out, err = run_cli("node-lts-due", "--today", "2027-10-31", root=root)
        self.assertEqual((code, err), (1, ""))
        self.assertRegex(out.decode(), r"^Node 27 is due: [^\n]*\n$")
        code, out, _ = run_cli("node-lts-due", "--today", "2027-10-30", root=root)
        self.assertEqual((code, out.decode().startswith("ok: ")), (0, True))
        broken = self.repo({".github/dependabot.yml": node_dependabot(name="caddy")})
        code, out, err = run_cli("node-lts-due", "--today", "2027-10-31", root=broken)
        self.assertEqual((code, out), (2, b""))
        self.assertTrue(err.startswith("error: .github/dependabot.yml: no docker entry"), err)
        code, _, _ = run_cli("node-lts-due", "--today", "31 October", root=root)
        self.assertEqual(code, 2)

    def test_real_tree_answers(self):
        code, out, err = run_cli("node-lts-due", "--today", "2026-12-04")
        self.assertEqual((code, err), (0, ""))
        self.assertRegex(out.decode(), r'^ok: node ignore ">= \d+" allows Node \d+')


if __name__ == "__main__":
    unittest.main()
