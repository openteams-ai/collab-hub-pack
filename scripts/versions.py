"""Read the tool versions CI installs from the files that own them, and check the copies.

CI installs the Python, uv, Node and pixi that api/Dockerfile ships, and tests
the Python range each package's pyproject.toml declares, reading each from
there instead of restating it (docs/dependency-versions.md):

- python, python_minor: the Dockerfile's `python` stage (X.Y.Z and X.Y);
- uv: its `ghcr.io/astral-sh/uv` stage;
- node: its `node` stage;
- pixi, pixi_bare: its `ghcr.io/prefix-dev/pixi` stage, with the `v` setup-pixi
  expects and without;
- api_python_floor: the X.Y floor of api/pyproject.toml's requires-python;
- cli_python_matrix, worker_python_matrix: JSON ["<floor>", "<python_minor>"]
  for cli/ and worker/, the oldest Python each supports and the one the image
  runs.

.github/actions/tool-versions publishes them as step outputs through
`github-output`; `get KEY` prints one. `check` fails CI when one of the few
copies kept on purpose drifts from its source, or when a removed copy or an
unpinned version comes back (.github/workflows/versions.yaml). `node-lts-due`
drives the yearly Node LTS reminder (.github/workflows/node-lts-reminder.yaml).

The readers, `github-output` and `node-lts-due` run on the runner's system
Python before any Python is set up, so they use the standard library only and
need Python 3.11+ (tomllib). `check` alone also needs PyYAML, which it imports
when it runs: CI runs it as `uv run --project api --frozen python
scripts/versions.py check`, so the PyYAML is the one api/uv.lock pins.

The interface (subcommands, exit codes, output format) is shared with
apollo-desktop's scripts/ci/pins.py (openteams-ai/apollo-desktop#1098); keep the two in step.

Exit codes: 0 on success; 1 when the answer is "no" (`check` found a problem,
or `node-lts-due` says the bound is due); 2 when an answer can't be given (a
usage error, an unknown key, or a source that is missing or malformed), with
the reason on stderr as "error: <path>[:<line>]: <message>". In `check`, a
missing or malformed source is reported like any other finding, so it exits 1.
"""

from __future__ import annotations

import argparse
import json
import operator
import re
import shlex
import subprocess
import sys
import tomllib
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

DOCKERFILE = "api/Dockerfile"
API_PYPROJECT = "api/pyproject.toml"
CLI_PYPROJECT = "cli/pyproject.toml"
WORKER_PYPROJECT = "worker/pyproject.toml"

EXIT_OK = 0
EXIT_NO = 1
EXIT_CANNOT_ANSWER = 2


class SourceError(Exception):
    """A version source that is missing or doesn't have the expected shape."""

    def __init__(self, path: str, message: str, line: int | None = None):
        super().__init__(message)
        self.path = path
        self.message = message
        self.line = line

    def __str__(self) -> str:
        where = self.path if self.line is None else f"{self.path}:{self.line}"
        return f"{where}: {self.message}"


def read_text(root: Path, relpath: str) -> str:
    """Return a source file's text, or raise SourceError naming it."""
    try:
        return (root / relpath).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise SourceError(relpath, "file not found") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise SourceError(relpath, f"cannot read: {exc}") from None


FROM_LINE = re.compile(r"^\s*FROM\s+(?:--platform=\S+\s+)?(?P<ref>\S+)", re.IGNORECASE)
# <name>:<X.Y.Z>[-<variant>]@sha256:<64 hex>; the name is matched separately.
VERSIONED_REF = re.compile(
    r"^(?P<name>[^@]+?):v?(?P<version>\d+\.\d+\.\d+)(?:-[A-Za-z0-9][A-Za-z0-9._-]*)?"
    r"@sha256:[0-9a-f]{64}$"
)


def image_name(ref: str) -> str:
    """Return an image reference's name, without its tag or digest."""
    name = ref.split("@", 1)[0]
    last_slash = name.rfind("/")
    colon = name.find(":", last_slash + 1)
    return name if colon == -1 else name[:colon]


def dockerfile_stage(root: Path, image: str) -> tuple[str, int]:
    """Return (X.Y.Z, line) of the Dockerfile's first `FROM <image>:X.Y.Z[-variant]@sha256:…`.

    The first wins: later stages name it by its alias (`FROM python AS runtime`).
    """
    text = read_text(root, DOCKERFILE)
    for number, line in enumerate(text.splitlines(), start=1):
        from_line = FROM_LINE.match(line)
        if not from_line or image_name(from_line["ref"]) != image:
            continue
        match = VERSIONED_REF.match(from_line["ref"])
        if not match:
            raise SourceError(
                DOCKERFILE,
                f"the {image} FROM must look like {image}:<X.Y.Z>[-<variant>]@sha256:<64 hex>, "
                f"found {from_line['ref']}",
                number,
            )
        return match["version"], number
    raise SourceError(DOCKERFILE, f"no FROM line uses the {image} image")


def dockerfile_version(root: Path, image: str) -> str:
    """Return X.Y.Z from the Dockerfile's first `FROM <image>:X.Y.Z[-variant]@sha256:…`."""
    return dockerfile_stage(root, image)[0]


def minor(version: str) -> str:
    """Return X.Y of X.Y.Z."""
    return ".".join(version.split(".")[:2])


def key_line(text: str, table: str, key: str) -> int | None:
    """Return the 1-based line of `key = …` directly under `[table]`, if any.

    Only used to point messages at a line; values are always read with tomllib.
    """
    current = None
    header = re.compile(r"^\s*\[\[?\s*([^\[\]]+?)\s*\]\]?\s*(?:#.*)?$")
    assignment = re.compile(rf"^\s*{re.escape(key)}\s*=")
    for number, line in enumerate(text.splitlines(), start=1):
        found = header.match(line)
        if found:
            current = found[1] if not line.lstrip().startswith("[[") else None
        elif current == table and assignment.match(line):
            return number
    return None


def load_toml(root: Path, relpath: str) -> tuple[str, dict]:
    """Return a TOML file's text and data, or raise SourceError naming it."""
    text = read_text(root, relpath)
    try:
        return text, tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise SourceError(relpath, f"invalid TOML: {exc}") from None


# `>=X.Y[.Z]`, optionally followed by more comma-separated clauses.
PYTHON_FLOOR = re.compile(r"^>=\s*(?P<major>\d+)\.(?P<minor>\d+)(?:\.\d+)?\s*(?:,.*)?$")


def python_floor(root: Path, pyproject: str) -> str:
    """Return X.Y from a pyproject's `[project] requires-python = ">=X.Y[.Z]…"`."""
    text, data = load_toml(root, pyproject)
    project = data.get("project")
    if not isinstance(project, dict):
        raise SourceError(pyproject, "no [project] table")
    spec = project.get("requires-python")
    line = key_line(text, "project", "requires-python")
    if not isinstance(spec, str):
        raise SourceError(
            pyproject, f"[project].requires-python must be a string, found {spec!r}", line
        )
    match = PYTHON_FLOOR.match(spec.strip())
    if not match:
        raise SourceError(
            pyproject,
            f'[project].requires-python must start with a ">=X.Y" floor, found "{spec}"',
            line,
        )
    return f"{match['major']}.{match['minor']}"


def python_matrix(root: Path, pyproject: str) -> str:
    """Return JSON ["<floor>", "<image minor>"], or one entry when they're equal."""
    versions = [python_floor(root, pyproject), minor(dockerfile_version(root, "python"))]
    return json.dumps(list(dict.fromkeys(versions)))


# The outputs of .github/actions/tool-versions, in the order its action.yml
# declares them. Each reads only its own sources, so a sparse checkout can ask
# for the keys whose files it has.
KEYS: dict[str, Callable[[Path], str]] = {
    "python": lambda root: dockerfile_version(root, "python"),
    "python_minor": lambda root: minor(dockerfile_version(root, "python")),
    "uv": lambda root: dockerfile_version(root, "ghcr.io/astral-sh/uv"),
    "node": lambda root: dockerfile_version(root, "node"),
    "pixi": lambda root: "v" + dockerfile_version(root, "ghcr.io/prefix-dev/pixi"),
    "pixi_bare": lambda root: dockerfile_version(root, "ghcr.io/prefix-dev/pixi"),
    "api_python_floor": lambda root: python_floor(root, API_PYPROJECT),
    "cli_python_matrix": lambda root: python_matrix(root, CLI_PYPROJECT),
    "worker_python_matrix": lambda root: python_matrix(root, WORKER_PYPROJECT),
}


class UnknownKeyError(Exception):
    pass


def check_keys(keys: list[str]) -> None:
    unknown = [key for key in keys if key not in KEYS]
    if unknown:
        raise UnknownKeyError(
            f"unknown key(s): {', '.join(unknown)}; valid keys: {', '.join(KEYS)}"
        )


def github_output(root: Path, keys: list[str]) -> list[str]:
    """Return `key=value` lines for the requested keys, or all of them."""
    check_keys(keys)
    wanted = list(dict.fromkeys(keys)) if keys else list(KEYS)
    return [f"{key}={KEYS[key](root)}" for key in wanted]


# --- check: the copies kept on purpose agree; removed copies and unpinned versions stay gone

PYTHON_VERSION_FILE = "api/.python-version"
TEST_WORKFLOW = ".github/workflows/test.yaml"
FLOOR_JOB = "test-python-floor"
NVMRC = "api/admin-ui/.nvmrc"
HERMES_MANIFEST = "cogs/hermes/pixi.toml"
E2E_REQUIREMENTS = "scripts/cog-execution-e2e/requirements.in"
E2E_DOCKERFILE = "scripts/cog-execution-e2e/Dockerfile"
PIXI_IMAGE = "ghcr.io/prefix-dev/pixi"
EXECUTION_PYPROJECT = "execution/pyproject.toml"
DEPENDABOT = ".github/dependabot.yml"
PRE_COMMIT_CONFIG = ".pre-commit-config.yaml"
PREK_WORKFLOW = ".github/workflows/prek.yaml"
DEV_MAKEFILE = "dev/Makefile"
COG_LOCAL_MAKEFILE = "examples/cog-local/Makefile"
TOOL_VERSIONS_ACTION = "./.github/actions/tool-versions"
# Single-sourced in api/Dockerfile (scripts/versions.py) and deleted; a copy that comes back
# would drift from it again.
REMOVED_FILES = (".github/uv.toml", ".github/pixi-version")

# The eMudhra floors (#285; apollo-desktop#1078), as one rule for both tables: a version in a
# listed major (minor) must meet its floor; a major (minor) newer than the newest listed passes,
# since every release of it postdates the fix; any other fails (older, or an odd Node major, which
# is end-of-life and got no fix).
# The October 2026 Node security releases: https://nodejs.org/en/blog/release/v26.12.1. The same
# table as apollo-desktop's scripts/ci/pins.py.
NODE_SECURITY_FLOORS = {22: "22.23.4", 24: "24.22.1", 26: "26.12.1"}
# The first CPython whose ssl module refuses the compromised intermediates whatever trust store it
# is handed, as api/Dockerfile's comment and CONTRIBUTING.md say. A minor newer than the newest
# here passes: every release of it postdates the fix.
PYTHON_SECURITY_FLOORS = {"3.14": "3.14.10", "3.15": "3.15.2"}

# The repo's own images, built locally or in CI and never pulled, so there is no digest to pin.
OWN_IMAGES = (
    "collab-hub-api",
    "collab-hub/cog-serve-e2e-client",
    "collab-hub/cog-e2e",
    "collab-hub/cog-e2e-pixi",
)


def escape_data(text: str) -> str:
    """Escape a workflow-command message (GitHub's toolkit rules)."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(text: str) -> str:
    """Escape a workflow-command property value, such as `file=`."""
    return escape_data(text).replace(":", "%3A").replace(",", "%2C")


class Report:
    """Collects `ok:` lines and annotations; `failed` decides the exit code."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.failed = False

    def ok(self, what: str) -> None:
        self.lines.append(f"ok: {what}")

    def error(self, what: str, path: str | None = None, line: int | None = None) -> None:
        self.failed = True
        props = []
        if path is not None:
            props.append(f"file={escape_property(path)}")
            if line is not None:
                props.append(f"line={line}")
        head = f"::error {','.join(props)}::" if props else "::error::"
        annotation = head + escape_data(what)
        # Several checks read api/Dockerfile: if it can't be read, say so once.
        if annotation not in self.lines:
            self.lines.append(annotation)

    def source_error(self, exc: SourceError) -> None:
        self.error(exc.message, exc.path, exc.line)


# Each file is listed and parsed once per `check` run, however many checks read it.
_CACHE: dict = {}


def cached(key: tuple, compute: Callable):
    if key not in _CACHE:
        _CACHE[key] = compute()
    return _CACHE[key]


def ls_files(root: Path, *patterns: str) -> list[str]:
    """Return tracked files matching git pathspecs, sorted, relative to root."""

    def run() -> list[str]:
        result = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--", *patterns],
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            raise SourceError(".", "git ls-files failed: " + result.stderr.decode().strip())
        return sorted(name for name in result.stdout.decode("utf-8").split("\0") if name)

    return list(cached(("ls-files", str(root), patterns), run))


def guard_files(root: Path, report: Report, what: str, *patterns: str) -> list[str]:
    """List the files a check inspects; an empty listing is itself a failure."""
    files = ls_files(root, *patterns)
    if not files:
        report.error(f"{what}: no files matched {' '.join(patterns)}")
    return files


def read_each(root: Path, report: Report, paths: list[str]) -> tuple[list[tuple[str, str]], bool]:
    """Return ([(path, text)] for the files that can be read, whether any couldn't). Each
    unreadable file is reported, and doesn't keep the others from being checked."""
    sources = []
    bad = False
    for path in paths:
        try:
            sources.append((path, read_text(root, path)))
        except SourceError as exc:
            bad = True
            report.source_error(exc)
    return sources, bad


# The listings the checks inspect (git pathspecs). An empty one fails, so no check passes on
# nothing; the tests check that each still finds the files it is meant to.
WORKFLOW_PATTERNS = (":(glob).github/workflows/*.yml", ":(glob).github/workflows/*.yaml")
ACTION_PATTERNS = (":(glob).github/actions/**/action.yml", ":(glob).github/actions/**/action.yaml")
ACTION_FILES = ("action.yml", "action.yaml")
DOCKERFILE_PATTERNS = ("*Dockerfile*",)
COMPOSE_PATTERNS = ("*compose*.yaml", "*compose*.yml")
MAKEFILE_PATTERNS = (":(glob)**/Makefile", ":(glob)**/*.mk")
PIXI_PATTERNS = (":(glob)**/pixi.toml",)
PIXI_LOCK_PATTERNS = (":(glob)**/pixi.lock",)
PYPROJECT_PATTERNS = (":(glob)**/pyproject.toml",)
UV_LOCK_PATTERNS = (":(glob)**/uv.lock",)
INSTALL_SCRIPT_PATTERNS = (":(glob)scripts/ci/install_*.sh",)
SMOKE_SCRIPT_PATTERNS = (":(glob)scripts/smoke_*.sh",)
E2E_SCRIPT_PATTERNS = (":(glob)scripts/cog-serve-e2e/*.sh",)
EXECUTION_E2E_SCRIPT_PATTERNS = (":(glob)scripts/cog-execution-e2e/*.sh",)
# Kubernetes manifests are named k8s*.yaml, so the image-pin guard finds them; Dependabot's docker
# ecosystem reads any YAML with a top-level apiVersion and kind in its directories.
KUBERNETES_PATTERNS = (":(glob)scripts/**/k8s*.yaml", ":(glob)scripts/**/k8s*.yml")


def workflow_files(root: Path, report: Report, actions: bool = False) -> list[str]:
    """The workflows, and with `actions` the local actions' action.yml files too."""
    patterns = WORKFLOW_PATTERNS + (ACTION_PATTERNS if actions else ())
    return guard_files(root, report, "workflows", *patterns)


def version_key(version: str) -> tuple[int, ...]:
    parts = [int(part) for part in version.split(".")]
    return tuple(parts + [0] * (4 - len(parts)))


SPEC_CLAUSE = re.compile(r"^\s*(>=|<=|==|!=|>|<)\s*(\d+(?:\.\d+)*)\s*$")
SPEC_OPERATORS = {
    ">=": operator.ge,
    "<=": operator.le,
    "==": operator.eq,
    "!=": operator.ne,
    ">": operator.gt,
    "<": operator.lt,
}


def spec_allows(spec: str, version: str) -> bool | None:
    """Whether `version` meets every clause of a `>=A,<B`-style spec; None if it can't be read.

    Only plain release numbers and the six comparison operators, which is all the specs this
    checks use.
    """
    clauses = [SPEC_CLAUSE.match(clause) for clause in spec.split(",")]
    if not all(clauses):
        return None
    return all(
        SPEC_OPERATORS[clause[1]](version_key(version), version_key(clause[2]))
        for clause in clauses
    )


REQUIREMENT_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def requirement_name(requirement: str) -> str | None:
    match = REQUIREMENT_NAME.match(requirement)
    return re.sub(r"[-_.]+", "-", match[1]).lower() if match else None


def requirement_spec(requirement: str) -> str:
    """The version spec of `name[extras]spec ; markers`, whitespace removed."""
    rest = REQUIREMENT_NAME.sub("", requirement, count=1).split(";", 1)[0]
    rest = re.sub(r"^\s*\[[^\]]*\]", "", rest)
    return re.sub(r"\s+", "", rest)


def text_line(text: str, pattern: str) -> int | None:
    """The 1-based line of the first non-comment line matching `pattern`."""
    compiled = re.compile(pattern)
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.lstrip().startswith("#") and compiled.search(line):
            return number
    return None


# --- YAML, for the checks that need a file's structure. PyYAML is imported here, not at the
# top, so the readers and node-lts-due keep running on a bare system Python.


def load_yaml(root: Path, relpath: str):
    """Return (text, root node) of a YAML file; nodes keep their line for messages."""

    def parse():
        import yaml

        text = read_text(root, relpath)
        try:
            node = yaml.compose(text, Loader=yaml.SafeLoader)
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            problem = getattr(exc, "problem", None) or str(exc)
            raise SourceError(
                relpath, f"invalid YAML: {problem}", mark.line + 1 if mark else None
            ) from None
        return text, node

    return cached(("yaml", str(root), relpath), parse)


def ymap(node) -> dict:
    """A mapping node's {key: value node}; {} for anything else."""
    if node is None or node.id != "mapping":
        return {}
    return {key.value: value for key, value in node.value if key.id == "scalar"}


def yitems(node) -> list:
    """A sequence node's item nodes; [] for anything else."""
    return node.value if node is not None and node.id == "sequence" else []


def yscalar(node) -> str | None:
    return node.value if node is not None and node.id == "scalar" else None


def yline(node) -> int:
    return node.start_mark.line + 1


def is_expression(value: str | None) -> bool:
    return value is not None and value.strip().startswith("${{")


def workflow_jobs(root: Path, path: str) -> list[tuple[str, object]]:
    """Return (job id, job node) for a workflow's jobs."""
    _, doc = load_yaml(root, path)
    return list(ymap(ymap(doc).get("jobs")).items())


def job_steps(job) -> list[dict]:
    return [ymap(step) for step in yitems(ymap(job).get("steps"))]


def file_steps(root: Path, path: str) -> list[dict]:
    """Every step of a workflow's jobs, or of a composite action."""
    if path.endswith(ACTION_FILES):
        _, doc = load_yaml(root, path)
        return [ymap(step) for step in yitems(ymap(ymap(doc).get("runs")).get("steps"))]
    return [step for _, job in workflow_jobs(root, path) for step in job_steps(job)]


def uses_action(step: dict, action: str) -> bool:
    uses = yscalar(step.get("uses"))
    return uses is not None and uses.split("@", 1)[0] == action


def parsed_workflows(root: Path, report: Report, actions: bool = False) -> tuple[list[str], bool]:
    """Return (the workflows that parse, whether any problem was reported). An empty listing
    and a workflow that won't parse are each reported."""
    files = workflow_files(root, report, actions)
    parsed = []
    for path in files:
        try:
            load_yaml(root, path)
        except SourceError as exc:
            report.source_error(exc)
            continue
        parsed.append(path)
    return parsed, not files or len(parsed) < len(files)


# --- 1. The copies kept on purpose


def dockerfile_or_report(root: Path, report: Report, image: str) -> tuple[str, int] | None:
    """The Dockerfile stage's (version, line), or None once the reason it can't be read is
    reported (once in all: Report drops the repeats from the other checks)."""
    try:
        return dockerfile_stage(root, image)
    except SourceError as exc:
        report.source_error(exc)
        return None


def check_python_version_file(root: Path, report: Report) -> None:
    python, _ = dockerfile_stage(root, "python")
    found = read_text(root, PYTHON_VERSION_FILE).strip()
    if found != minor(python):
        report.error(
            f"Python minor: expected {minor(python)} (as {DOCKERFILE}'s python {python}), "
            f"found {found or 'nothing'}",
            PYTHON_VERSION_FILE,
            1,
        )
    else:
        report.ok(f"{PYTHON_VERSION_FILE} {found} is {DOCKERFILE}'s Python minor")


def check_floor_job_name(root: Path, report: Report) -> None:
    # Branch protection requires the API's floor job by its display name, so the name restates the
    # floor (`Test (Python X.Y)`) instead of deriving it, which would rename the required check
    # whenever the floor moved. Its Python comes from api_python_floor; this holds the name to it.
    floor = None
    try:
        floor = python_floor(root, API_PYPROJECT)
    except SourceError as exc:
        report.source_error(exc)
    try:
        _, doc = load_yaml(root, TEST_WORKFLOW)
    except SourceError as exc:
        report.source_error(exc)
        return
    job = ymap(ymap(doc).get("jobs")).get(FLOOR_JOB)
    if job is None:
        report.error(f"floor job name: no {FLOOR_JOB} job", TEST_WORKFLOW)
        return
    if floor is None:
        return
    node = ymap(job).get("name")
    found = yscalar(node)
    expected = f"Test (Python {floor})"
    if found != expected:
        report.error(
            f"floor job name: expected {expected} ({API_PYPROJECT}'s requires-python floor), "
            f"found {found or 'none'}",
            TEST_WORKFLOW,
            yline(node if node is not None else job),
        )
    else:
        report.ok(f"{FLOOR_JOB} is named {expected}, after {API_PYPROJECT}'s requires-python floor")


# A file holds no copy at all (a pyproject with another build backend).
NOT_A_COPY = object()


def toml_copies(
    root: Path, report: Report, what: str, paths: list[str], copy_of: Callable
) -> tuple[list[tuple[str, int | None, str]], bool]:
    """Return ([(path, line, value)] of each file's copy, whether any problem was reported).
    copy_of(text, data) gives (line, value), with value None when the file lacks its copy, or
    NOT_A_COPY. One unreadable file doesn't keep the others from being read."""
    copies, bad = [], False
    for path in paths:
        try:
            text, data = load_toml(root, path)
        except SourceError as exc:
            bad = True
            report.source_error(exc)
            continue
        found = copy_of(text, data)
        if found is NOT_A_COPY:
            continue
        line, value = found
        if value is None:
            bad = True
            report.error(f"{what}: expected one here, found none", path, line)
            continue
        copies.append((path, line, value))
    return copies, bad


def check_copies_against_image(
    root: Path,
    report: Report,
    what: str,
    noun: str,
    copies: list[tuple[str, int | None, str]],
    bad: bool,
    reference: str | None,
    image: str,
) -> None:
    """The uv_build ranges and the Cogs' requires-pixi: the copies agree, and api/Dockerfile's
    `image` version meets the spec they agree on. The two parts are checked independently, so an
    unreadable Dockerfile doesn't hide drift between the copies.

    The reference copy is `reference` when it is one of them (the floor's source), else the value
    most copies hold (the first, on a tie), so a drifted copy is blamed, not those that agree.
    """
    if not copies:
        if not bad:
            report.error(f"{what}: no {noun} found")
        return
    values = [value for _, _, value in copies]
    ref = next((copy for copy in copies if copy[0] == reference), None)
    if ref is None:
        common = max(values, key=values.count)
        ref = next(copy for copy in copies if copy[2] == common)
    ref_path, ref_line, spec = ref
    for path, line, value in copies:
        if value != spec:
            bad = True
            report.error(f"{what}: expected {spec} (as {ref_path}), found {value}", path, line)
    label = image.rsplit("/", 1)[-1]
    stage = dockerfile_or_report(root, report, image)
    if stage is None:
        return
    version, line = stage
    allowed = spec_allows(spec, version)
    if allowed is None:
        bad = True
        report.error(f"{what}: cannot read {spec}", ref_path, ref_line)
    elif not allowed:
        bad = True
        report.error(
            f"{label}: expected a version meeting {what} {spec} (as {ref_path}), found {version}",
            DOCKERFILE,
            line,
        )
    if not bad:
        report.ok(
            f"{what} {spec} in all {len(copies)} {noun}, and {DOCKERFILE}'s {label} {version} "
            "meets it"
        )


def uv_build_copy(text: str, data: dict):
    build = data.get("build-system")
    if not isinstance(build, dict) or build.get("build-backend") != "uv_build":
        return NOT_A_COPY
    specs = [
        requirement_spec(r)
        for r in build.get("requires", [])
        if isinstance(r, str) and requirement_name(r) == "uv-build"
    ]
    return key_line(text, "build-system", "requires"), specs[0] if specs else None


def check_uv_build(root: Path, report: Report) -> None:
    pyprojects = guard_files(root, report, "pyprojects", *PYPROJECT_PATTERNS)
    copies, bad = toml_copies(root, report, "uv_build", pyprojects, uv_build_copy)
    check_copies_against_image(
        root,
        report,
        "uv_build",
        "pyprojects",
        copies,
        bad or not pyprojects,
        None,
        "ghcr.io/astral-sh/uv",
    )


def requires_pixi_copy(text: str, data: dict):
    for table in ("workspace", "project"):
        spec = (data.get(table) or {}).get("requires-pixi")
        if spec is not None:
            return key_line(text, table, "requires-pixi"), str(spec)
    return None, None


def check_requires_pixi(root: Path, report: Report) -> None:
    manifests = guard_files(root, report, "pixi manifests", *PIXI_PATTERNS)
    locks = set(ls_files(root, *PIXI_LOCK_PATTERNS))
    # Only a manifest with a lock is a Cog environment; the parser fixtures under
    # api/tests/fixtures/cogs/ have none and set no requires-pixi.
    locked = [m for m in manifests if m.removesuffix("pixi.toml") + "pixi.lock" in locks]
    bad = not manifests
    if manifests and not locked:
        bad = True
        report.error("requires-pixi: no pixi.toml has a sibling pixi.lock")
    copies, unreadable = toml_copies(root, report, "requires-pixi", locked, requires_pixi_copy)
    # The floor's source: the other Cogs copy it, and examples/cog-local/Makefile reads it there.
    check_copies_against_image(
        root,
        report,
        "requires-pixi",
        "locked pixi manifests",
        copies,
        bad or unreadable,
        HERMES_MANIFEST,
        "ghcr.io/prefix-dev/pixi",
    )


def node_major(version: str) -> int:
    return int(version.split(".", 1)[0])


def node_floor_problem(version: str) -> str | None:
    """Return why `version` is below its major's eMudhra floor, or None."""
    major = node_major(version)
    if major > max(NODE_SECURITY_FLOORS):
        return None
    floor = NODE_SECURITY_FLOORS.get(major)
    if floor is None:
        return f"Node {major} has no eMudhra fix (#285); use an LTS major"
    if version_key(version) < version_key(floor):
        return f"expected at least {floor} for Node {major} (eMudhra, #285), found {version}"
    return None


def python_floor_problem(version: str) -> str | None:
    """Return why `version` is below its minor's eMudhra floor, or None."""
    python_minor = minor(version)
    newest = max(PYTHON_SECURITY_FLOORS, key=version_key)
    if version_key(python_minor) > version_key(newest):
        return None
    floor = PYTHON_SECURITY_FLOORS.get(python_minor)
    if floor is None:
        oldest = min(PYTHON_SECURITY_FLOORS, key=version_key)
        return f"Python {python_minor} has no eMudhra floor (#285); use {oldest} or newer"
    if version_key(version) < version_key(floor):
        return (
            f"expected at least {floor} for Python {python_minor} (eMudhra, #285), found {version}"
        )
    return None


def check_python_floor(root: Path, report: Report) -> None:
    python, line = dockerfile_stage(root, "python")
    problem = python_floor_problem(python)
    if problem:
        report.error(f"Python security floor: {problem}", DOCKERFILE, line)
    else:
        report.ok(f"{DOCKERFILE}'s Python {python} meets its eMudhra floor")


def check_node_floor(root: Path, report: Report) -> None:
    node, line = dockerfile_stage(root, "node")
    problem = node_floor_problem(node)
    if problem:
        report.error(f"Node security floor: {problem}", DOCKERFILE, line)
    else:
        report.ok(f"{DOCKERFILE}'s Node {node} meets its eMudhra floor")


def check_nvmrc(root: Path, report: Report) -> None:
    node, _ = dockerfile_stage(root, "node")
    found = read_text(root, NVMRC).strip()
    major = str(node_major(node))
    if found != major:
        report.error(
            f"local Node major: expected {major}, a bare major (as {DOCKERFILE}'s node {node}), "
            f"found {found or 'nothing'}",
            NVMRC,
            1,
        )
    else:
        report.ok(f"{NVMRC} {found} is {DOCKERFILE}'s Node major")


def dependabot_updates(root: Path) -> list[tuple[str, int, dict]]:
    """Return (ecosystem, line, entry) for each dependabot.yml update entry."""
    _, doc = load_yaml(root, DEPENDABOT)
    updates = yitems(ymap(doc).get("updates"))
    if not updates:
        raise SourceError(DEPENDABOT, "no updates entries")
    return [
        (yscalar(ymap(entry).get("package-ecosystem")) or "?", yline(entry), ymap(entry))
        for entry in updates
    ]


def entry_directories(entry: dict) -> list[str]:
    single = yscalar(entry.get("directory"))
    if single is not None:
        return [single]
    return [d for d in (yscalar(item) for item in yitems(entry.get("directories"))) if d]


def entry_ignores(entry: dict, dependency: str) -> list[dict]:
    return [
        ignore
        for ignore in (ymap(item) for item in yitems(entry.get("ignore")))
        if yscalar(ignore.get("dependency-name")) == dependency
    ]


NODE_BOUND = re.compile(r"^>=\s*(\d+)$")


def guard_node_bound(root: Path, report: Report) -> None:
    docker = [(line, entry) for eco, line, entry in dependabot_updates(root) if eco == "docker"]
    if not docker:
        report.error("Node LTS bound: no docker entry", DEPENDABOT)
        return
    bad = False
    bounds = []
    # The ignore is required on the entry that updates api/Dockerfile's Node image; another
    # docker entry needs none, but one it has must have the same shape.
    node_dir = "/" + DOCKERFILE.rsplit("/", 1)[0]
    holders = [
        id(entry)
        for _, entry in docker
        if node_dir in ["/" + d.strip("/") for d in entry_directories(entry)]
    ]
    if not holders:
        report.error(
            f"Node LTS bound: expected a docker entry for {node_dir} ({DOCKERFILE}'s Node image), "
            "found none",
            DEPENDABOT,
        )
        return
    # The yearly reminder reads the bound with node-lts-due's regex, not PyYAML: a shape only
    # PyYAML reads would pass here and fail the reminder on 31 October instead.
    try:
        reminder = {where: n for n, _, where in node_bounds(root)}
    except SourceError as exc:
        bad = True
        reminder = None
        report.error(
            f"Node LTS bound: node-lts-due can't read it: {exc.message}", exc.path, exc.line
        )
    # The ignore's shape first, which needs no Dockerfile.
    for line, entry in docker:
        where = directory_name((entry_directories(entry) or ["?"])[0])
        ignores = entry_ignores(entry, "node")
        if not ignores and id(entry) not in holders:
            continue
        versions = [yscalar(v) for v in yitems(ignores[0].get("versions"))] if ignores else []
        bound = NODE_BOUND.match((versions[0] or "").strip()) if len(versions) == 1 else None
        if len(ignores) != 1 or not bound:
            bad = True
            report.error(
                f"Node LTS bound: expected the docker entry for {where} to have one node ignore "
                f'of versions: [">= N"], found {len(ignores)} node ignore(s) '
                f"with versions {versions}",
                DEPENDABOT,
                yline(ignores[0]["dependency-name"]) if ignores else line,
            )
            continue
        bounds.append((int(bound[1]), yline(ignores[0]["versions"])))
        if reminder is not None and reminder.get(where) != bounds[-1][0]:
            bad = True
            report.error(
                f"Node LTS bound: expected node-lts-due to read >= {bounds[-1][0]} for {where}, "
                f"found {reminder.get(where, 'nothing')}",
                DEPENDABOT,
                bounds[-1][1],
            )
    stage = dockerfile_or_report(root, report, "node")
    if stage is None:
        return
    node, _ = stage
    major = node_major(node)
    for n, line in bounds:
        # The bound moves on 31 October and the Node PR merges after 1 November, so in between
        # it is two above the image's major.
        if not major < n <= major + 2:
            bad = True
            report.error(
                f'Node LTS bound: expected ">= {major + 1}" or ">= {major + 2}" (above '
                f'{DOCKERFILE}\'s node {node}), found ">= {n}"',
                DEPENDABOT,
                line,
            )
    if not bad:
        report.ok(
            f"Dependabot's node ignore >= {bounds[0][0]} is above {DOCKERFILE}'s Node {major}"
        )


def e2e_requirement(root: Path, report: Report, name: str) -> tuple[str, int] | None:
    """Return (spec, line) of `name` in the e2e requirements.in, or report why not."""
    try:
        requirements = read_text(root, E2E_REQUIREMENTS)
    except SourceError as exc:
        report.source_error(exc)
        return None
    for number, line in enumerate(requirements.splitlines(), start=1):
        requirement = line.split("#", 1)[0].strip()
        if requirement and requirement_name(requirement) == name:
            return requirement_spec(requirement), number
    report.error(f"{name} floor: no {name} requirement", E2E_REQUIREMENTS)
    return None


def check_certifi_floor(root: Path, report: Report) -> None:
    # Each file is read on its own, so an unreadable one doesn't hide the other's findings.
    bad = False
    hermes = None
    try:
        _, data = load_toml(root, HERMES_MANIFEST)
    except SourceError as exc:
        bad = True
        report.source_error(exc)
    else:
        overrides = (data.get("pypi-options") or {}).get("dependency-overrides") or {}
        hermes = overrides.get("certifi")
        if not isinstance(hermes, str):
            bad = True
            report.error(
                "certifi floor: no certifi in [pypi-options.dependency-overrides]",
                HERMES_MANIFEST,
            )
    found = e2e_requirement(root, report, "certifi")
    if bad or found is None:
        return
    e2e, e2e_line = found
    hermes = re.sub(r"\s+", "", hermes)
    if e2e != hermes:
        report.error(
            f"certifi floor: expected {hermes} (as {HERMES_MANIFEST}'s dependency-overrides), "
            f"found {e2e}",
            E2E_REQUIREMENTS,
            e2e_line,
        )
    else:
        report.ok(f"certifi {e2e} in {E2E_REQUIREMENTS} and {HERMES_MANIFEST}")


def check_httpx_floor(root: Path, report: Report) -> None:
    # The e2e image installs the execution package's dependencies by hand, so the two floors
    # must agree. Each file is read on its own, as above.
    package = None
    try:
        _, data = load_toml(root, EXECUTION_PYPROJECT)
    except SourceError as exc:
        report.source_error(exc)
    else:
        for requirement in (data.get("project") or {}).get("dependencies") or []:
            if isinstance(requirement, str) and requirement_name(requirement) == "httpx":
                package = requirement_spec(requirement)
                break
        else:
            report.error("httpx floor: no httpx in [project].dependencies", EXECUTION_PYPROJECT)
    found = e2e_requirement(root, report, "httpx")
    if package is None or found is None:
        return
    e2e, e2e_line = found
    if e2e != package:
        report.error(
            f"httpx floor: expected {package} (as {EXECUTION_PYPROJECT}), found {e2e}",
            E2E_REQUIREMENTS,
            e2e_line,
        )
    else:
        report.ok(f"httpx {e2e} in {E2E_REQUIREMENTS} and {EXECUTION_PYPROJECT}")


def pixi_stage(root: Path, report: Report, path: str) -> tuple[str, int] | None:
    """The ref and line of a Dockerfile's first FROM of the pixi image, or None (reported)."""
    try:
        text = read_text(root, path)
    except SourceError as exc:
        report.source_error(exc)
        return None
    for number, line in dockerfile_instructions(text):
        from_line = FROM_LINE.match(line)
        if from_line and image_name(from_line["ref"]) == PIXI_IMAGE:
            return from_line["ref"], number
    report.error(f"E2E pixi: no FROM line uses the {PIXI_IMAGE} image", path)
    return None


def check_e2e_pixi(root: Path, report: Report) -> None:
    # The Cog-execution E2E image stands in for the hub's as the worker pod's, so it runs each Cog
    # with the hub's pixi: the same tag and digest. Dependabot's pixi group moves both in one PR.
    hub = pixi_stage(root, report, DOCKERFILE)
    e2e = pixi_stage(root, report, E2E_DOCKERFILE)
    if hub is None or e2e is None:
        return
    if e2e[0] != hub[0]:
        report.error(
            f"E2E pixi: expected {hub[0]} (as {DOCKERFILE}), found {e2e[0]}", E2E_DOCKERFILE, e2e[1]
        )
    else:
        tag = hub[0].split("@", 1)[0].removeprefix(PIXI_IMAGE + ":")
        digest = " and its digest" if DIGEST.search(hub[0]) else ""
        report.ok(f"pixi {tag}{digest} in {E2E_DOCKERFILE} as in {DOCKERFILE}")


# --- 2. Single-sourcing guards


def guard_removed_files(root: Path, report: Report) -> None:
    # Absence guards: an empty listing is their pass.
    back = ls_files(root, *REMOVED_FILES, ":(glob)**/.node-version")
    nvmrcs = [path for path in ls_files(root, ":(glob)**/.nvmrc") if path != NVMRC]
    for path in back:
        report.error(
            "removed copy is back: CI reads uv, pixi and Node from "
            f"{DOCKERFILE} (scripts/versions.py), and {NVMRC} is the local Node",
            path,
        )
    for path in nvmrcs:
        report.error(f"another .nvmrc: {NVMRC} is the only one, checked against {DOCKERFILE}", path)
    if not back and not nvmrcs:
        report.ok(f"no {', '.join(REMOVED_FILES)} or .node-version, and {NVMRC} is the only .nvmrc")


def guard_target_version(root: Path, report: Report) -> None:
    pyprojects = guard_files(root, report, "pyprojects", *PYPROJECT_PATTERNS)
    sources, bad = read_each(root, report, pyprojects)
    bad = bad or not pyprojects
    for path, text in sources:
        line = text_line(text, r"^\s*target-version\s*=")
        if line is not None:
            bad = True
            report.error(
                "target-version: Ruff infers it from requires-python; delete it", path, line
            )
    if not bad:
        report.ok("no pyproject.toml sets target-version")


def is_comment(line: str, makefile: bool = False) -> bool:
    """A line whose first non-blank character is `#` (`@#` and the like in a Makefile recipe)."""
    stripped = line.lstrip()
    if makefile:
        stripped = stripped.lstrip("@+-")
    return stripped.startswith("#")


def logical_lines(text: str, makefile: bool = False) -> list[tuple[int, str]]:
    """Return (first line number, text) per command, with `\\` continuations joined and
    comment lines dropped."""
    lines: list[tuple[int, str]] = []
    start, buffer = 0, None
    for number, line in enumerate(text.splitlines(), start=1):
        if buffer is None:
            if is_comment(line, makefile):
                continue
            start, buffer = number, line
        else:
            buffer += " " + line.strip()
        if buffer.endswith("\\"):
            buffer = buffer[:-1]
            continue
        lines.append((start, buffer))
        buffer = None
    if buffer is not None:
        lines.append((start, buffer))
    return lines


# `${{ … }}`, `${…}` and `$(…)` (one level of nesting) never count as a literal: each is
# replaced by `$X` before matching.
INTERPOLATION = re.compile(r"\$\{\{.*?\}\}|\$\{[^}]*\}|\$\((?:[^()]|\([^()]*\))*\)")
SUBSTITUTION = re.compile(r"\$\(((?:[^()]|\([^()]*\))*)\)")
GITHUB_EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}")
SHELL_INTERPOLATION = re.compile(r"\$\{(?!\{)[^}]*\}|\$\((?:[^()]|\([^()]*\))*\)")


def mask(line: str, keep_expressions: bool = False) -> str:
    """Replace interpolations by `$X`. With `keep_expressions`, a `${{ … }}` stays, without its
    spaces, so a guard can check what it reads while it still splits as one shell word."""
    if not keep_expressions:
        return INTERPOLATION.sub("$X", line)
    line = GITHUB_EXPRESSION.sub(lambda m: "${{" + re.sub(r"\s+", "", m[1]) + "}}", line)
    return SHELL_INTERPOLATION.sub("$X", line)


# `bash -e -c '…'`, `zsh -c "…"`: the quoted script, as AD's pins.py reads it.
SHELL_C = re.compile(r"\b(?:ba|z)?sh\s+(?:-\S+\s+)*-[A-Za-z]*c\s+([\"'])(?P<script>.*?)\1")


def commands(line: str, keep_expressions: bool = False) -> list[str]:
    """The line with interpolations masked, then each `$(…)`'s contents (a Make `$(shell …)`'s
    too) and each `sh -c` script as a command of its own, so `v=$(pip install x)` is still
    seen."""
    found = [mask(line, keep_expressions)]
    for inner in SUBSTITUTION.finditer(line):
        found += commands(re.sub(r"^\s*shell\s+", "", inner[1]), keep_expressions)
    for script in SHELL_C.finditer(line):
        found += commands(script["script"], keep_expressions)
    return found


# A workflow step's `name:` is prose, not a command.
STEP_NAME = re.compile(r"^\s*(?:-\s+)?name:")


def command_lines(
    text: str, makefile: bool = False, keep_expressions: bool = False
) -> list[tuple[int, str]]:
    """Return (first line number, masked command) for each command in a workflow, script or
    Makefile: each logical line, then the commands inside its `$(…)`s."""
    return [
        (number, command)
        for number, line in logical_lines(text, makefile)
        if makefile or not STEP_NAME.match(line)
        for command in commands(line, keep_expressions)
    ]


# A command position: the start of a line (after a YAML list dash, `run:` and an optional quote
# opening a one-line run, or a Make recipe's `@`, `-` or `+`), or after `;`, `&&`, `||`, `|`,
# `$(`, `(`, `{`, `!`, a backtick, a shell's `-c` (`bash -lc`), or a shell keyword (`then`, `do`,
# `else`, `if`, `elif`, `while`, `until`); then any `sudo [-flags]`, `time [-p]`, `exec`,
# `command`, `nohup`, `timeout [-flags] N`, `xargs [-flags]`, `env` with its flags, `VAR=…` and
# (masked) `$(MAKE_VARS)`, or `VAR=…` prefixes.
COMMAND = (
    r"(?:^\s*(?:-\s+)?(?:run:\s*[\"']?)?[@+-]*|[;|&({!`]\s*|\$\(\s*"
    r"|\b(?:then|do|else|if|elif|while|until)\s+"
    r"|\b(?:ba|z)?sh\s+(?:-\S+\s+)*-[A-Za-z]*c\s+[\"']?)"
    r"(?:(?:sudo(?:\s+-[A-Za-z]+(?:\s+(?!-)[\w.-]+)?)*|time(?:\s+-p)?|exec|command|nohup"
    r"|timeout(?:\s+-\S+)*\s+\S+|xargs(?:\s+-\S+(?:\s+\d+)?)*"
    r"|env(?:\s+(?:-\S+|\w+=\S*|\$X))*|\w+=\S*)\s+)*"
)
# The uv commands that pick a Python or add packages, with any global options (`uv -q run`,
# `uv --directory api run`) between `uv` and the subcommand.
UV_COMMAND = re.compile(
    COMMAND
    + r"(?:uvx|uv(?P<globals>(?:\s+-\S+(?:\s+(?!-|(?:run|venv|sync|tool)\b)\S+)?)*)"
    + r"\s+(?P<sub>run|venv|sync|tool\s+(?:run|install)))\b(?P<args>[^;&|]*)"
)
# Their options that take a value, so the value isn't read as the command uv runs. A list, not a
# pattern: only the option's name tells `--project api` (a value) from `--frozen python` (a flag,
# then the command).
UV_VALUE_OPTIONS = set(
    """
    -p --python -w --with --with-editable --with-requirements --with-executables-from --from
    --project --directory --group --only-group --no-group --upgrade-group --extra --no-extra
    --package --env-file --index --default-index --index-url -i --extra-index-url --find-links
    -f --python-preference --python-platform --cache-dir --config-file --color --resolution
    --prerelease --prerelease-package --exclude-newer --exclude-newer-package --link-mode
    --index-strategy --keyring-provider --allow-insecure-host --fork-strategy --config-setting
    --config-settings --config-settings-package -C --override --overrides -c --constraints
    --build-constraint --build-constraints -b --upgrade-package -P --reinstall-package
    --refresh-package --no-build-package --no-binary-package --no-sources-package
    --no-build-isolation-package --no-editable-package --no-install-package --prompt
    --torch-backend --output-format
    """.split()
)


def uv_command_name(uv: re.Match) -> str:
    """`uvx`, or `uv <subcommand>` without the global options."""
    return "uv " + " ".join(uv["sub"].split()) if uv["sub"] else "uvx"


# `-p3.12`, `-wruff`: a short option with its value attached.
ATTACHED_SHORT = re.compile(r"^-([pw])([^-=\s]\S*)$")
WITH_OPTIONS = ("-w", "--with", "--with-editable", "--with-requirements")


def uv_options(uv: re.Match) -> tuple[list[tuple[str, str]], str | None]:
    """Return ([(option, value)] for a masked uv command's value-taking options, its first
    positional argument). For `uv run`, `uvx` and `uv tool run`, options end at the command they
    run, whose own options (pytest's -p) aren't uv's. A masked `$X` could be options
    (`$(TRACK_EXTRA)`), so scanning goes on past it."""
    stops = uv_command_name(uv) in ("uv run", "uvx", "uv tool run")
    tokens = f"{uv['globals'] or ''} {uv['args']}".split()
    options: list[tuple[str, str]] = []
    positional = None
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if token == "--":
            break
        if token.strip("\"'").startswith("$") and not token.startswith("${{"):
            continue
        if not token.startswith("-"):
            positional = positional or token
            if stops:
                break
            continue
        name, equals, value = token.partition("=")
        attached = ATTACHED_SHORT.match(token)
        if attached and not equals:
            options.append((f"-{attached[1]}", attached[2]))
        elif name in UV_VALUE_OPTIONS:
            if not equals:
                value = tokens[index] if index < len(tokens) else ""
                index += 1
            options.append((name, value.strip("\"'")))
    return options, positional


# pip, pip3, pip3.13, `<interpreter> [-flags] -m pip` (python3, "$PY", python3.13…) or `uv pip`,
# with any global options before `install` (`pip -q install`).
PIP_INSTALL = re.compile(
    COMMAND + r"(?:\S+\s+(?:-\S+\s+)*-m\s+|uv\s+)?pip[\d.]*(?:\s+-\S+)*\s+install\b"
)
# A version in the URL's path, not its host (so a loopback IP:port is fine).
# GitHub's API isn't a download: its release paths name tags (`/releases/tags/v1.2.3`).
VERSIONED_DOWNLOAD = re.compile(
    COMMAND
    + r"(?:curl|wget|Invoke-WebRequest|iwr)\b[^;&|]*https?://(?!api\.github\.com/)"
    + r"[^/\s]+/\S*(?:/releases/download/|v?\d+\.\d+\.\d+)",
    re.IGNORECASE,
)
# A key at the start of a line (or a list item), or inside a flow mapping.
TOOLCHAIN_KEY = re.compile(
    r"(?:^\s*(?:-\s+)?|[{,]\s*)"
    r"(?P<key>node-version-file|python-version-file|node-version|python-version|pixi-version"
    r"|UV_PYTHON):\s*(?P<value>(?:\$\{\{.*?\}\}|[^,}#])*)"
)
# `UV_PYTHON=…` in a command: a prefix, an export, or a line appended to $GITHUB_ENV.
UV_PYTHON_ASSIGNMENT = re.compile(r"(?<![\w-])UV_PYTHON=(?P<value>\"[^\"]*\"|'[^']*'|[^\s\"';&|]*)")
# What a toolchain version may be: a tool-versions output, a job output passed on through
# `needs`, or a matrix axis that itself comes from one (see job_matrix_axes).
SOURCED_EXPRESSION = re.compile(
    r"^\$\{\{\s*(?:steps\.versions\.outputs\.[\w-]+|needs\.[\w-]+\.outputs\.[\w-]+"
    r"|matrix\.(?P<axis>[\w-]+))\s*\}\}$"
)
NEEDS_JSON = re.compile(r"^\$\{\{\s*fromJSON\(\s*needs\.[\w-]+\.outputs\.[\w-]+\s*\)\s*\}\}$")


def job_matrix_axes(job) -> set[str]:
    """The matrix axes of a job that come from `fromJSON(needs.<job>.outputs.…)`; `*` when the
    whole matrix does."""
    matrix = ymap(ymap(job).get("strategy")).get("matrix")
    if NEEDS_JSON.match(yscalar(matrix) or ""):
        return {"*"}
    return {axis for axis, node in ymap(matrix).items() if NEEDS_JSON.match(yscalar(node) or "")}


def sourcing_problem(value: str, axes: set[str]) -> str | None:
    """Why a toolchain version value isn't read from api/Dockerfile through tool-versions."""
    value = value.strip().strip("\"'")
    match = SOURCED_EXPRESSION.match(value)
    if not match:
        return (
            f"expected ${{{{ steps.versions.outputs.… }}}} or ${{{{ needs.<job>.outputs.… }}}} "
            f"({DOCKERFILE}), found {value or 'nothing'}"
        )
    if match["axis"] and "*" not in axes and match["axis"] not in axes:
        return (
            f"expected a matrix axis from fromJSON(needs.<job>.outputs.…), found {value}, "
            "whose axis is not"
        )
    return None


def is_shell_variable(value: str) -> bool:
    # Set elsewhere in the step, out of this guard's sight.
    return value.startswith("$") and not value.startswith("${{")


def guard_toolchain_literals(root: Path, report: Report) -> None:
    files, bad = parsed_workflows(root, report, actions=True)
    for path in files:
        text, _ = load_yaml(root, path)
        # The matrix axes from `needs` of the job each line is in (none outside any job).
        axes: dict[int, set[str]] = {}
        for _, job in [] if path.endswith(ACTION_FILES) else workflow_jobs(root, path):
            job_axes = job_matrix_axes(job)
            for number in range(job.start_mark.line + 1, job.end_mark.line + 2):
                axes[number] = job_axes
        for number, line in enumerate(text.splitlines(), start=1):
            if is_comment(line):
                continue
            for match in TOOLCHAIN_KEY.finditer(line):
                if match["key"].endswith("-file"):
                    bad = True
                    report.error(
                        f"{match['key']}: read the version through .github/actions/tool-versions "
                        f"({DOCKERFILE})",
                        path,
                        number,
                    )
                    continue
                problem = sourcing_problem(match["value"], axes.get(number, set()))
                if problem:
                    bad = True
                    report.error(f"{match['key']}: {problem}", path, number)
        for number, command in command_lines(text, keep_expressions=True):
            found = [
                (f"{uv_command_name(uv)} {option}", value)
                for uv in UV_COMMAND.finditer(command)
                for option, value in uv_options(uv)[0]
                if option in ("-p", "--python")
            ]
            found += [
                ("UV_PYTHON=", m["value"].strip("\"'"))
                for m in UV_PYTHON_ASSIGNMENT.finditer(command)
            ]
            for what, value in found:
                if not value or is_shell_variable(value):
                    continue
                problem = sourcing_problem(value, axes.get(number, set()))
                if problem:
                    bad = True
                    report.error(f"{what}: {problem}", path, number)
    if not bad:
        report.ok("every toolchain version in the workflows comes from tool-versions")


PYTHON_MATRIX_KEY = re.compile(r"^(?:c?python|py)(?:[-_]?versions?)?$", re.IGNORECASE)
PYTHON_VERSION_VALUE = re.compile(r"^(?:c?python|pypy)?-?3\.\d+(?:\.\d+)?$", re.IGNORECASE)


def matrix_literals(matrix) -> list[tuple[int, str]]:
    """Return (line, value) for each literal Python version in a strategy.matrix node."""
    found = []

    def scan(key: str, node) -> None:
        items = yitems(node) if node.id == "sequence" else [node]
        for item in items:
            value = yscalar(item)
            if value is None or is_expression(value):
                continue
            if PYTHON_MATRIX_KEY.match(key) or PYTHON_VERSION_VALUE.match(value.strip()):
                found.append((yline(item), f"{key}: {value}"))

    for key, node in ymap(matrix).items():
        if key in ("include", "exclude"):
            for combination in yitems(node):
                for inner_key, inner in ymap(combination).items():
                    scan(inner_key, inner)
        else:
            scan(key, node)
    return found


def guard_python_matrices(root: Path, report: Report) -> None:
    files, bad = parsed_workflows(root, report)
    for path in files:
        for job_id, job in workflow_jobs(root, path):
            matrix = ymap(ymap(job).get("strategy")).get("matrix")
            for line, literal in matrix_literals(matrix):
                bad = True
                report.error(
                    f"job {job_id}: expected its Python matrix from "
                    f"steps.versions.outputs (the pyprojects' floors and {DOCKERFILE}), "
                    f"found {literal}",
                    path,
                    line,
                )
    if not bad:
        report.ok("no literal Python matrix in workflows")


def setup_uv_steps(root: Path, report: Report) -> tuple[list[tuple[str, dict]], bool]:
    """Return ([(path, step)] for every astral-sh/setup-uv step in the workflows and local
    actions, whether a problem was reported). Finding none is itself a problem: the guards on
    them would pass vacuously."""
    files, bad = parsed_workflows(root, report, actions=True)
    steps = [
        (path, step)
        for path in files
        for step in file_steps(root, path)
        if uses_action(step, "astral-sh/setup-uv")
    ]
    if files and not steps:
        bad = True
        report.error("setup-uv: no astral-sh/setup-uv step in any workflow")
    return steps, bad


def guard_setup_uv_version_file(root: Path, report: Report) -> None:
    steps, bad = setup_uv_steps(root, report)
    for path, step in steps:
        inputs = ymap(step.get("with"))
        version_file = inputs.get("version-file")
        version = inputs.get("version")
        if version_file is not None:
            bad = True
            report.error(
                f"setup-uv version-file: expected version: ${{{{ steps.versions.outputs.uv }}}} "
                f"({DOCKERFILE}), found version-file: {yscalar(version_file)}",
                path,
                yline(version_file),
            )
            continue
        # Without a version, setup-uv installs the newest uv.
        problem = sourcing_problem(yscalar(version) or "", set())
        if problem:
            bad = True
            report.error(
                f"setup-uv version: {problem}",
                path,
                yline(version) if version is not None else yline(step["uses"]),
            )
    if not bad:
        report.ok(f"all {len(steps)} setup-uv steps take uv's version from tool-versions")


# Deliberately floating: dev/Makefile's api-watch file watcher, which nothing in CI runs and whose
# version changes nothing the API does. Matched on its exact text, so nothing else inherits it.
WATCHFILES_EXEMPTION = "uv run --with watchfiles watchfiles "


def uv_findings(path: str, text: str, makefile: bool) -> tuple[list[tuple[int, str]], int]:
    """Return ([(line, problem)] for packages added outside a lock, and Ruff run outside the
    hook, the number of times the watchfiles exemption applied)."""
    problems, exempted = [], 0
    for number, command in command_lines(text, makefile):
        for uv in UV_COMMAND.finditer(command):
            cmd = uv_command_name(uv)
            options, positional = uv_options(uv)
            withs = [(option, value) for option, value in options if option in WITH_OPTIONS]
            if withs == [("--with", "watchfiles")] and path == DEV_MAKEFILE:
                if WATCHFILES_EXEMPTION in command:
                    exempted += 1
                    continue
            if withs:
                found = " ".join(f"{option} {value}" for option, value in withs)
                problems.append(
                    (
                        number,
                        f"{cmd} --with: expected the package in a dependency group, whose lock "
                        f"pins it, found {found}",
                    )
                )
            if cmd in ("uvx", "uv tool run", "uv tool install"):
                tool = dict(options).get("--from") or positional or ""
                if requirement_name(tool.strip("\"'")) == "ruff":
                    problems.append(
                        (
                            number,
                            f"{cmd} ruff: expected Ruff only from {PRE_COMMIT_CONFIG}'s hook "
                            f"(prek run), found a second, unpinned one: {tool}",
                        )
                    )
    return problems, exempted


def guard_uv_run_with(root: Path, report: Report) -> None:
    workflows = workflow_files(root, report, actions=True)
    makefiles = guard_files(root, report, "Makefiles", *MAKEFILE_PATTERNS)
    sources, bad = read_each(root, report, workflows + makefiles)
    bad = bad or not workflows or not makefiles
    for path, text in sources:
        for number, problem in uv_findings(path, text, path in makefiles)[0]:
            bad = True
            report.error(problem, path, number)
    if not bad:
        report.ok(
            "no uv --with or uvx ruff in workflows or Makefiles (but dev/Makefile api-watch's "
            "watchfiles)"
        )


def guard_inline_installs(root: Path, report: Report) -> None:
    # Workflows only: the scripts/ci/install_*.sh scripts are where a versioned download belongs,
    # with the sha256 that guard_install_scripts requires.
    files = workflow_files(root, report, actions=True)
    sources, bad = read_each(root, report, files)
    bad = bad or not files
    for path, text in sources:
        for number, command in command_lines(text):
            problems = []
            if PIP_INSTALL.search(command):
                problems.append(
                    "pip install: expected a locked environment (uv run --project … "
                    "--frozen), found an inline install"
                )
            if VERSIONED_DOWNLOAD.search(command):
                problems.append(
                    "versioned download: expected a scripts/ci/install_*.sh with a sha256, "
                    "found an inline curl or wget"
                )
            for problem in problems:
                bad = True
                report.error(problem, path, number)
    if not bad:
        report.ok("no inline pip install or versioned download in workflows")


VERSION_LITERAL = re.compile(r"(?<![\w.])v?\d+\.\d+(?:\.\d+)*(?![\w.])")
PIXI_INSTALL_LINE = re.compile(r"pixi\.sh/install\.sh")
SORT_V_LINE = re.compile(r"\bsort\s+-V\b")
PIXI_VARIABLE = re.compile(r"^\s*PIXI_(?:VERSION|FLOOR)\s*[:?+]?=")


def guard_cog_local_pixi(root: Path, report: Report) -> None:
    text = read_text(root, COG_LOCAL_MAKEFILE)
    installs = sorts = 0
    bad = False
    for number, line in logical_lines(text, makefile=True):
        install = bool(PIXI_INSTALL_LINE.search(line))
        sort = bool(SORT_V_LINE.search(line))
        installs += install
        sorts += sort
        if not (install or sort or PIXI_VARIABLE.match(line)):
            continue
        # Inside a `$$(…)` too: the sort -V checks compare inside one.
        literal = next(
            (found for command in commands(line) if (found := VERSION_LITERAL.search(command))),
            None,
        )
        if literal:
            bad = True
            report.error(
                f"pixi version: expected $(PIXI_VERSION) ({DOCKERFILE}) or $(PIXI_FLOOR) "
                f"({HERMES_MANIFEST}'s requires-pixi), found {literal[0]}",
                COG_LOCAL_MAKEFILE,
                number,
            )
    if not installs or not sorts:
        bad = True
        report.error(
            "pixi version: expected the pixi.sh install line and the sort -V floor checks, "
            f"found {installs} install and {sorts} sort -V lines",
            COG_LOCAL_MAKEFILE,
        )
    if not bad:
        report.ok(f"{COG_LOCAL_MAKEFILE} reads pixi's version and floor rather than copying them")


def pyproject_requirements(data: dict) -> list[str]:
    """Every requirement string a pyproject declares, in any table."""
    project = data.get("project") or {}
    found = list(project.get("dependencies") or [])
    for group in (project.get("optional-dependencies") or {}).values():
        found += group
    for group in (data.get("dependency-groups") or {}).values():
        found += group
    found += ((data.get("tool") or {}).get("uv") or {}).get("dev-dependencies") or []
    found += (data.get("build-system") or {}).get("requires") or []
    return [r for r in found if isinstance(r, str)]


def guard_ruff(root: Path, report: Report) -> None:
    pyprojects = guard_files(root, report, "pyprojects", *PYPROJECT_PATTERNS)
    locks = guard_files(root, report, "uv lockfiles", *UV_LOCK_PATTERNS)
    bad = not pyprojects or not locks
    for path in pyprojects + locks:
        try:
            text, data = load_toml(root, path)
        except SourceError as exc:
            bad = True
            report.source_error(exc)
            continue
        if path in locks:
            packages = [p for p in data.get("package") or [] if isinstance(p, dict)]
            found = any(p.get("name") == "ruff" for p in packages)
            what, line = "a locked ruff package", text_line(text, r'^name = "ruff"$')
        else:
            found = any(requirement_name(r) == "ruff" for r in pyproject_requirements(data))
            what, line = "a ruff requirement", text_line(text, r"(?i)[\"']ruff\b")
        if found:
            bad = True
            report.error(
                f"ruff: expected only {PRE_COMMIT_CONFIG}'s hook rev to pin Ruff, found {what}",
                path,
                line,
            )
    if not bad:
        report.ok(
            f"no pyproject or uv.lock pins Ruff, so {PRE_COMMIT_CONFIG}'s rev is the only one"
        )


ASSIGNMENT_IMAGE = re.compile(
    r"(?:^|[\s;&|(])(?:(?:export|local|readonly|declare(?:\s+-\w+)*)\s+)?"
    r"(?P<var>(?:\w*_)?IMAGE)=",
    re.IGNORECASE,
)
YAML_IMAGE = re.compile(r"^\s*(?:-\s+)?image:\s*(?P<ref>\S+)")
# `${VAR:-default}`, `${VAR-default}`, `${VAR:=default}` or `${VAR=default}`.
DEFAULT_EXPANSION = re.compile(r"^\$\{\w+:?[-=](?P<default>.*)\}$", re.DOTALL)
DOCKER_IMAGE_COMMAND = re.compile(
    COMMAND + r"docker\s+(?:container\s+|image\s+)?(?P<sub>run|create|pull)\b(?P<args>[^;&|]*)"
)
IMAGE_OPTION = re.compile(r"(?:^|\s)--image(?:=|\s+)(?P<ref>\S+)")
# docker run/create options that take a value, so the value isn't read as the image.
DOCKER_VALUE_OPTIONS = set(
    """
    -a --attach -c --cpu-shares -e --env --env-file -h --hostname -l --label --label-file -m
    --memory -p --publish -u --user -v --volume -w --workdir --add-host --annotation
    --blkio-weight --blkio-weight-device --cap-add --cap-drop --cgroup-parent --cgroupns
    --cidfile --cpu-period --cpu-quota --cpu-rt-period --cpu-rt-runtime --cpus --cpuset-cpus
    --cpuset-mems --detach-keys --device --device-cgroup-rule --device-read-bps
    --device-read-iops --device-write-bps --device-write-iops --dns --dns-option --dns-search
    --domainname --entrypoint --expose --gpus --group-add --health-cmd --health-interval
    --health-retries --health-start-interval --health-start-period --health-timeout --ip --ip6
    --ipc --isolation --kernel-memory --link --link-local-ip --log-driver --log-opt
    --mac-address --memory-reservation --memory-swap --memory-swappiness --mount --name
    --network --network-alias --oom-score-adj --pid --pids-limit --platform --pull --restart
    --runtime --security-opt --shm-size --stop-signal --stop-timeout --storage-opt --sysctl
    --tmpfs --ulimit --userns --uts --volume-driver --volumes-from
    """.split()
)


def shell_word(text: str) -> str:
    """The shell word at the start of `text`, quotes, `$(…)` and `${…}` included."""
    depth = 0
    quote = None
    for index, char in enumerate(text):
        if quote:
            if char == quote:
                quote = None
            elif char in "({" and quote == '"' and text[index - 1 : index] == "$":
                depth += 1
            elif char in ")}" and depth and quote == '"':
                depth -= 1
            continue
        if char in "\"'":
            quote = char
        elif char in "({" and index and text[index - 1] == "$":
            depth += 1
        elif char in ")}" and depth:
            depth -= 1
        elif depth == 0 and (char.isspace() or char in ";&|"):
            return text[:index]
    return text


def unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def is_own_image(ref: str) -> bool:
    name = image_name(ref)
    return any(name == own or name.endswith("/" + own) for own in OWN_IMAGES)


def image_value_problem(value: str, reader: str | None) -> str | None:
    """Why an `*_IMAGE=` value (or its `${VAR:-default}`) holds an image literal, or None. With no
    reader, only the repo's own images and other variables pass."""
    value = unquote(value)
    default = DEFAULT_EXPANSION.match(value)
    if default:
        value = unquote(default["default"])
    if not value or is_own_image(value):
        return None
    if reader and value.startswith(f"$({reader} "):
        return None
    if value.startswith("$") and not value.startswith("$("):
        return None  # another variable
    if reader is None:
        return f"expected one of the repo's own images, found {value}"
    return f"expected $({reader} <service>), found {value}"


def docker_image_argument(args: str) -> str | None:
    """The image of a masked `docker run/create/pull`: its first argument that is no option or
    option value. A cluster of short flags takes a value when its last one does (`-dp 80:80`)."""
    try:
        tokens = shlex.split(args)
    except ValueError:  # an unbalanced quote, from a line cut at `;`, `&` or `|`
        tokens = args.split()
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if not token.startswith("-"):
            return token
        name, equals, _ = token.partition("=")
        if not name.startswith("--"):
            name = name[:1] + name[-1:]  # `-dp` takes a value as `-p` does
        index += 2 if name in DOCKER_VALUE_OPTIONS and not equals else 1
    return None


def script_image_problems(line: str, reader: str | None) -> list[str]:
    problems = []
    for assignment in ASSIGNMENT_IMAGE.finditer(line):
        problem = image_value_problem(shell_word(line[assignment.end() :]), reader)
        if problem:
            problems.append(f"{assignment['var']}: {problem}")
    references = []
    image = YAML_IMAGE.match(line)
    if image:
        references.append(("image", image["ref"]))
    for command in commands(line):
        for docker in DOCKER_IMAGE_COMMAND.finditer(command):
            references.append((f"docker {docker['sub']}", docker_image_argument(docker["args"])))
        references += [("--image", m["ref"]) for m in IMAGE_OPTION.finditer(command)]
    for where, ref in references:
        ref = unquote(ref or "")
        if ref and not ref.startswith("$") and not is_own_image(ref):
            wanted = f"a variable set by {reader}" if reader else "one of the repo's own images"
            problems.append(f"{where}: expected {wanted}, found {ref}")
    return problems


def guard_script_images(root: Path, report: Report) -> None:
    smoke = guard_files(root, report, "smoke scripts", *SMOKE_SCRIPT_PATTERNS)
    e2e = guard_files(root, report, "cog-serve E2E scripts", *E2E_SCRIPT_PATTERNS)
    # The Cog-execution E2E's scripts start only images built from its Dockerfile (a stage by
    # --target for pixi), whose FROM lines hold the pins.
    execution = guard_files(
        root, report, "Cog-execution E2E scripts", *EXECUTION_E2E_SCRIPT_PATTERNS
    )
    sources, bad = read_each(root, report, smoke + e2e + execution)
    bad = bad or not smoke or not e2e or not execution
    for path, text in sources:
        if path in smoke:
            reader, source = "compose_image", "dev/compose.yaml"
        elif path in e2e:
            reader, source = "image_for", "scripts/cog-serve-e2e/compose.images.yaml"
        else:
            reader, source = None, E2E_DOCKERFILE
        for number, line in logical_lines(text):
            for problem in script_image_problems(line, reader):
                bad = True
                report.error(f"script image ({source}): {problem}", path, number)
    if not bad:
        report.ok(
            "the smoke and cog-serve E2E scripts read every third-party image from a compose "
            "file, and the Cog-execution E2E's start only the repo's own images"
        )


def guard_service_images(root: Path, report: Report) -> None:
    files, bad = parsed_workflows(root, report)
    for path in files:
        for job_id, job in workflow_jobs(root, path):
            for service, node in ymap(ymap(job).get("services")).items():
                image = node if node.id == "scalar" else ymap(node).get("image")
                value = yscalar(image)
                if value is not None and not is_expression(value):
                    bad = True
                    report.error(
                        f"job {job_id} service {service}: expected its image from "
                        f"needs.<job>.outputs (.github/compose.ci.yaml), found {value}",
                        path,
                        yline(image),
                    )
    if not bad:
        report.ok("no workflow services: image is a literal")


STEP_OUTPUT_REF = re.compile(r"steps\.(?P<id>[\w-]+)\.outputs\.(?P<key>[\w-]+)")


def guard_versions_keys(root: Path, report: Report) -> None:
    """Every `steps.<id>.outputs.<key>` a job reads names a step of that job, and when the step
    is tool-versions, a key it asked for: either mistake would silently read as empty."""
    files, bad = parsed_workflows(root, report)
    for path in files:
        text, _ = load_yaml(root, path)
        lines = text.splitlines()
        jobs = workflow_jobs(root, path)
        if not jobs:
            # Nothing would be checked, so say so rather than pass.
            bad = True
            report.error("workflow: expected jobs: to map at least one job, found none", path)
            continue
        covered = set()
        for _, job in jobs:
            covered.update(range(job.start_mark.line + 1, job.end_mark.line + 2))
        for number, line in enumerate(lines, start=1):
            if number not in covered and not is_comment(line) and STEP_OUTPUT_REF.search(line):
                bad = True
                report.error(
                    "steps.<id>.outputs read outside any job, where no step can set it",
                    path,
                    number,
                )
        for job_id, job in jobs:
            ids = set()
            steps: dict[str, set[str] | None] = {}
            for step in job_steps(job):
                step_id = yscalar(step.get("id"))
                ids.add(step_id)
                if step_id and uses_action(step, TOOL_VERSIONS_ACTION):
                    keys = (yscalar(ymap(step.get("with")).get("keys")) or "").split()
                    steps[step_id] = set(keys) if keys else None
            # The job's own lines: its node ends where the next job (or the file) starts.
            first, last = job.start_mark.line, min(job.end_mark.line, len(lines) - 1)
            for number in range(first + 1, last + 2):
                line = lines[number - 1]
                if is_comment(line):
                    continue
                for ref in STEP_OUTPUT_REF.finditer(line):
                    step_id, key = ref["id"], ref["key"]
                    if step_id not in ids:
                        # A typo, or a job copied without its tool-versions step.
                        problem = f"but has no step with id {step_id}, so it would be empty"
                    elif step_id not in steps:
                        continue
                    elif key not in KEYS:
                        problem = f"which {TOOL_VERSIONS_ACTION} doesn't have ({', '.join(KEYS)})"
                    elif steps[step_id] is not None and key not in steps[step_id]:
                        problem = (
                            f"but its tool-versions step's keys "
                            f"({' '.join(sorted(steps[step_id]))}) leave it out, so it would "
                            "be empty"
                        )
                    else:
                        continue
                    bad = True
                    report.error(
                        f"job {job_id} reads steps.{step_id}.outputs.{key}, {problem}",
                        path,
                        number,
                    )
    if not bad:
        report.ok(
            "every job reads only outputs of its own steps, and tool-versions keys it asks for"
        )


# --- 3. Pinning guards


def guard_setup_uv_checksums(root: Path, report: Report) -> None:
    steps, bad = setup_uv_steps(root, report)
    for path, step in steps:
        node = ymap(step.get("with")).get("require-checksums")
        if yscalar(node) != "true":
            bad = True
            report.error(
                "setup-uv: expected require-checksums: true, so uv installs only with a "
                f"checksum setup-uv bundles, found {yscalar(node) or 'none'}",
                path,
                yline(node) if node is not None else yline(step["uses"]),
            )
    if not bad:
        report.ok(f"all {len(steps)} setup-uv steps set require-checksums: true")


FROZEN_REV = re.compile(r"^\s*rev:\s*[\"']?[0-9a-f]{40}[\"']?\s+#\s*frozen:\s*\S+")


def guard_pre_commit_frozen(root: Path, report: Report) -> None:
    text, doc = load_yaml(root, PRE_COMMIT_CONFIG)
    lines = text.splitlines()
    bad = False
    count = 0
    for repo in (ymap(item) for item in yitems(ymap(doc).get("repos"))):
        url = yscalar(repo.get("repo"))
        if url in ("local", "meta"):
            continue
        count += 1
        rev = repo.get("rev")
        line = yline(rev) if rev is not None else None
        if line is None or not FROZEN_REV.match(lines[line - 1]):
            bad = True
            report.error(
                f"hook {url}: expected rev: <40-hex SHA>  # frozen: <tag>, so Dependabot "
                f"moves both, found {lines[line - 1].strip() if line else 'no rev'}",
                PRE_COMMIT_CONFIG,
                line,
            )
    if not count:
        # Ruff's hook is the repo's one Ruff pin, so a config without it is a finding too.
        bad = True
        report.error("hooks: expected at least one remote hook, found none", PRE_COMMIT_CONFIG)
    if not bad:
        report.ok(f"every remote hook ({count}) is pinned by SHA with a # frozen: tag")


def guard_prek_version(root: Path, report: Report) -> None:
    found = []
    for step in file_steps(root, PREK_WORKFLOW):
        if uses_action(step, "j178/prek-action"):
            found.append((step, ymap(step.get("with")).get("prek-version")))
    if not found:
        report.error("prek: expected a j178/prek-action step, found none", PREK_WORKFLOW)
        return
    bad = False
    for step, node in found:
        if yscalar(node) != "latest-known":
            bad = True
            report.error(
                "prek-version: expected latest-known, the newest prek in the action's checksum "
                f"table, found {yscalar(node) or 'none'}",
                PREK_WORKFLOW,
                yline(node) if node is not None else yline(step["uses"]),
            )
    if not bad:
        report.ok(f"{PREK_WORKFLOW} installs prek-version: latest-known")


STAGE_ALIAS = re.compile(r"\s+AS\s+(\S+)\s*$", re.IGNORECASE)
# `<<WORD`, `<<-WORD` or `<<'WORD'`; not a shift such as `$((1<<2))`.
HEREDOC = re.compile(r"(?<![<\w])<<-?\s*[\"']?(?P<word>[\w.-]+)[\"']?")
DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
COPY_FROM = re.compile(r"^\s*COPY\b.*?\s--from=(?P<ref>\S+)", re.IGNORECASE)
MOUNT_FROM = re.compile(r"--mount=\S*?\bfrom=(?P<ref>[^,\s]+)", re.IGNORECASE)
# Named build contexts the builds pass in (`docker build --build-context projectroot=.`).
BUILD_CONTEXTS = ("projectroot",)


def dockerfile_instructions(text: str) -> list[tuple[int, str]]:
    """Return (first line, text with continuations joined) for each instruction, skipping
    comments and heredoc bodies. A `<<WORD` whose WORD never closes (a shift, or quoted text) is
    no heredoc, so it can't hide the instructions after it."""
    lines = text.splitlines()
    found: list[tuple[int, str]] = []
    continued = False
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if is_comment(line):
            continue
        if continued:
            found[-1] = (found[-1][0], found[-1][1].removesuffix("\\") + " " + line.strip())
        else:
            found.append((index, line))
        continued = line.rstrip().endswith("\\")
        # Each heredoc's body follows the previous one's terminator.
        for start in HEREDOC.finditer(line):
            end = next(
                (j for j in range(index, len(lines)) if lines[j].strip() == start["word"]), None
            )
            if end is not None:
                index = end + 1
                continued = False
    return found


def dockerfile_from_lines(text: str) -> list[tuple[int, str, str]]:
    """Return (line, ref, instruction) for each FROM instruction."""
    return [
        (number, match["ref"], line)
        for number, line in dockerfile_instructions(text)
        if (match := FROM_LINE.match(line))
    ]


def pin_problem(ref: str) -> str | None:
    """Why an image reference isn't pinned by digest on its own line, or None. A
    `${VAR:-default}` is checked on its default; any other interpolated ref fails, since the
    digest belongs on the line Dependabot reads and updates. The repo's own images are exempt."""
    default = DEFAULT_EXPANSION.match(ref)
    checked = unquote(default["default"]) if default else ref
    if "$" in checked:
        return (
            "image pin: expected a literal tag@sha256:<digest> here, where Dependabot reads and "
            f"updates it, found {ref}"
        )
    if DIGEST.search(checked) or is_own_image(checked):
        return None
    return f"image pin: expected {ref}@sha256:<digest>, found none"


def compose_images(root: Path, path: str) -> list[tuple[int, str]]:
    """Return (line, ref) for every `image:` in a compose file: under a service, or anywhere
    else, such as an `x-base: &base` block that services merge in with `<<: *base` (reported
    at the anchor). Folded scalars included."""
    _, doc = load_yaml(root, path)
    return yaml_images([doc])


def manifest_images(root: Path, path: str) -> list[tuple[int, str]]:
    """Return (line, ref) for every `image:` in a Kubernetes manifest, across its `---`
    documents, as Dependabot's docker ecosystem reads it."""

    def parse():
        import yaml

        text = read_text(root, path)
        try:
            return list(yaml.compose_all(text, Loader=yaml.SafeLoader))
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            problem = getattr(exc, "problem", None) or str(exc)
            raise SourceError(
                path, f"invalid YAML: {problem}", mark.line + 1 if mark else None
            ) from None

    return yaml_images(cached(("yaml-all", str(root), path), parse))


def yaml_images(docs: list) -> list[tuple[int, str]]:
    """Return (line, ref) for every scalar `image:` value anywhere in the given YAML nodes."""
    found, seen, pending = [], set(), list(docs)
    while pending:
        node = pending.pop()
        if node is None or id(node) in seen:
            continue
        seen.add(id(node))
        if node.id == "sequence":
            pending += node.value
        elif node.id == "mapping":
            for key, value in node.value:
                if yscalar(key) == "image" and yscalar(value):
                    found.append((yline(value), yscalar(value).strip()))
                else:
                    pending.append(value)
    return sorted(found)


def guard_image_pins(root: Path, report: Report) -> None:
    dockerfiles = [
        f
        for f in guard_files(root, report, "Dockerfiles", *DOCKERFILE_PATTERNS)
        if not f.endswith(".dockerignore")
    ]
    composes = guard_files(root, report, "compose files", *COMPOSE_PATTERNS)
    manifests = guard_files(root, report, "Kubernetes manifests", *KUBERNETES_PATTERNS)
    sources, bad = read_each(root, report, dockerfiles)
    bad = bad or not dockerfiles or not composes or not manifests
    for path, text in sources:
        aliases = set()
        for number, line in dockerfile_instructions(text):
            refs = []
            from_line = FROM_LINE.match(line)
            if from_line and from_line["ref"].lower() not in aliases | {"scratch"}:
                refs.append(from_line["ref"])
            # A COPY or RUN --mount source is an image unless it names an earlier stage (by alias
            # or index) or a build context the build passes in.
            refs += [
                m["ref"]
                for m in [COPY_FROM.match(line), *MOUNT_FROM.finditer(line)]
                if m
                and m["ref"].lower() not in aliases
                and not m["ref"].isdigit()
                and m["ref"] not in BUILD_CONTEXTS
            ]
            for ref in refs:
                problem = pin_problem(ref)
                if problem:
                    bad = True
                    report.error(problem, path, number)
            alias = STAGE_ALIAS.search(line) if from_line else None
            if alias:
                aliases.add(alias[1].lower())
    for path in composes + manifests:
        try:
            images = (manifest_images if path in manifests else compose_images)(root, path)
        except SourceError as exc:
            bad = True
            report.source_error(exc)
            continue
        for number, ref in images:
            problem = pin_problem(ref)
            if problem:
                bad = True
                report.error(problem, path, number)
    if not bad:
        report.ok(
            f"every image in {len(dockerfiles)} Dockerfiles, {len(composes)} compose files and "
            f"{len(manifests)} Kubernetes manifests has a digest"
        )


INSTALL_VERSION = re.compile(r"^version=(?P<value>\S+)\s*$")
INSTALL_SHA256 = re.compile(r"^sha256=(?P<value>\S*)\s*$")


def guard_install_scripts(root: Path, report: Report) -> None:
    scripts = guard_files(root, report, "install scripts", *INSTALL_SCRIPT_PATTERNS)
    sources, bad = read_each(root, report, scripts)
    bad = bad or not scripts
    for path, text in sources:
        lines = text.splitlines()
        versions = [(n, m) for n, line in enumerate(lines, 1) if (m := INSTALL_VERSION.match(line))]
        hashes = [(n, m) for n, line in enumerate(lines, 1) if (m := INSTALL_SHA256.match(line))]
        if len(versions) != 1:
            bad = True
            report.error(
                f"install script: expected one version=<version> line, found {len(versions)}",
                path,
            )
        if len(hashes) != 1 or not re.fullmatch(r"[0-9a-f]{64}", hashes[0][1]["value"]):
            bad = True
            report.error(
                "install script: expected one sha256=<64 hex> line, found "
                + (", ".join(m["value"] or "an empty one" for _, m in hashes) or "none"),
                path,
                hashes[0][0] if hashes else None,
            )
    if not bad:
        report.ok(f"all {len(scripts)} scripts/ci/install_*.sh set a version and a sha256")


DOCKER_ECOSYSTEMS = ("docker", "docker-compose")


def guard_cooldowns(root: Path, report: Report) -> None:
    entries = dependabot_updates(root)
    bad = False
    for ecosystem, line, entry in entries:
        # 0 for the Docker entries: registries give Dependabot no publication date, so a cooldown
        # only adds a warning to every PR (decision 12 of the #246 plan).
        want = 0 if ecosystem in DOCKER_ECOSYSTEMS else 3
        node = ymap(entry.get("cooldown")).get("default-days")
        found = yscalar(node)
        if found != str(want):
            bad = True
            report.error(
                f"Dependabot {ecosystem} entry: expected cooldown default-days {want}, "
                f"found {found if found is not None else 'none'}",
                DEPENDABOT,
                yline(node) if node is not None else line,
            )
    if not bad:
        report.ok(f"all {len(entries)} Dependabot entries set their cooldown")


def is_postgres(ref: str) -> bool:
    return image_name(ref).rsplit("/", 1)[-1] == "postgres"


def directory_has_postgres(root: Path, ecosystem: str, directory: str) -> bool:
    """Whether the files Dependabot reads in `directory` (not below it) name a postgres image."""
    base = directory.strip("/")
    prefix = f"{base}/" if base else ""
    if ecosystem == "docker":
        return any(
            is_postgres(ref)
            for path in ls_files(root, f":(glob){prefix}*Dockerfile*")
            for _, ref, _ in dockerfile_from_lines(read_text(root, path))
        )
    return any(
        is_postgres(ref)
        for path in ls_files(
            root, f":(glob){prefix}*compose*.yaml", f":(glob){prefix}*compose*.yml"
        )
        for _, ref in compose_images(root, path)
    )


def guard_postgres_ignores(root: Path, report: Report) -> None:
    bad = False
    covered = 0
    for ecosystem, line, entry in dependabot_updates(root):
        if ecosystem not in DOCKER_ECOSYSTEMS:
            continue
        holders = []
        for directory in entry_directories(entry):
            try:
                if directory_has_postgres(root, ecosystem, directory):
                    holders.append(directory)
            except SourceError as exc:
                bad = True
                report.source_error(exc)
        if not holders:
            continue
        covered += 1
        majors = [
            ignore
            for ignore in entry_ignores(entry, "postgres")
            if "version-update:semver-major"
            in [yscalar(t) for t in yitems(ignore.get("update-types"))]
        ]
        if not majors:
            bad = True
            report.error(
                f"Dependabot {ecosystem} entry: expected an ignore of postgres "
                "version-update:semver-major (a major needs a data migration, #300), since "
                f"{', '.join(holders)} holds a postgres image, found none",
                DEPENDABOT,
                line,
            )
    if not covered and not bad:
        # The dev stack and CI both run Postgres, so finding none means this guard lost sight
        # of them (a moved compose file, a directory dropped from an entry).
        bad = True
        report.error(
            "Postgres ignores: expected a docker or docker-compose entry whose directories hold a "
            "postgres image, found none",
            DEPENDABOT,
        )
    if not bad:
        report.ok(f"every Dependabot entry with a postgres image ({covered}) ignores its majors")


CHECKS = (
    check_python_version_file,
    check_floor_job_name,
    check_uv_build,
    check_requires_pixi,
    check_python_floor,
    check_node_floor,
    check_nvmrc,
    guard_node_bound,
    check_certifi_floor,
    check_httpx_floor,
    check_e2e_pixi,
    guard_removed_files,
    guard_target_version,
    guard_toolchain_literals,
    guard_python_matrices,
    guard_setup_uv_version_file,
    guard_uv_run_with,
    guard_inline_installs,
    guard_cog_local_pixi,
    guard_ruff,
    guard_script_images,
    guard_service_images,
    guard_versions_keys,
    guard_setup_uv_checksums,
    guard_pre_commit_frozen,
    guard_prek_version,
    guard_image_pins,
    guard_install_scripts,
    guard_cooldowns,
    guard_postgres_ignores,
)


def check(root: Path, checks=None) -> Report:
    """Run every check (or the given ones); a failure or crash in one doesn't stop the rest."""
    report = Report()
    _CACHE.clear()
    try:
        for run in CHECKS if checks is None else checks:
            try:
                run(root, report)
            except SourceError as exc:
                report.source_error(exc)
            except ModuleNotFoundError as exc:
                if exc.name != "yaml":
                    raise
                report.error(
                    f"{run.__name__}: needs PyYAML; run it as "
                    "`uv run --project api --frozen python scripts/versions.py check`"
                )
            except Exception as exc:  # noqa: BLE001 - reported, never hidden
                report.error(f"{run.__name__}: internal error: {exc!r}")
    finally:
        _CACHE.clear()
    return report


# --- node-lts-due: the yearly reminder to move the Dependabot Node bound. Stdlib only, as it runs
# on the runner's python3 with no uv step: dependabot.yml is read with regular expressions.

# Node majors become LTS in the second half of October (Node 27: 2027-10-20). The reminder runs
# on 31 October; merging the bound edit runs Dependabot at once, so it must not land before the
# LTS date. The rule is shared with apollo-desktop's scripts/ci/pins.py.
LTS_CUTOVER = (10, 31)

ECOSYSTEM = re.compile(r"^  - package-ecosystem:\s*[\"']?([\w-]+)")
NODE_IGNORE = re.compile(
    r"^\s*- dependency-name:\s*([\"']?)node\1\s*(?:#.*)?$\n"
    r"\s*versions:\s*\[\s*[\"']>=\s*(\d+)[\"']\s*\]",
    re.MULTILINE,
)
ENTRY_DIRECTORY = re.compile(r"^\s+directory:\s*[\"']?([^\"'\s#]+)")
ENTRY_DIRECTORIES = re.compile(r"^\s+directories:\s*$")
DIRECTORY_ITEM = re.compile(r"^\s+-\s*[\"']?([^\"'\s#]+)")


def dependabot_entries(root: Path) -> list[tuple[str, int, str]]:
    """Return (ecosystem, first line, block text) for each dependabot.yml entry."""
    lines = read_text(root, DEPENDABOT).splitlines()
    starts = [(n, m[1]) for n, line in enumerate(lines) if (m := ECOSYSTEM.match(line))]
    if not starts:
        raise SourceError(DEPENDABOT, "no package-ecosystem entries")
    entries = []
    for index, (start, ecosystem) in enumerate(starts):
        end = starts[index + 1][0] if index + 1 < len(starts) else len(lines)
        entries.append((ecosystem, start + 1, "\n".join(lines[start:end])))
    return entries


def directory_name(directory: str) -> str:
    """A Dependabot directory as messages name it, without a trailing slash (as apollo-desktop's
    pins.py does): `/b/` is `/b`, and `/` stays `/`."""
    return directory.rstrip("/") or "/"


def entry_name(block: str, line: int) -> str:
    """An entry's `directory`, or the first of its `directories`, to name it in messages."""
    lines = block.splitlines()
    for index, text in enumerate(lines):
        single = ENTRY_DIRECTORY.match(text)
        if single:
            return directory_name(single[1])
        if ENTRY_DIRECTORIES.match(text):
            for item in lines[index + 1 :]:
                if item.strip().startswith("#"):
                    continue
                first = DIRECTORY_ITEM.match(item)
                return directory_name(first[1]) if first else f"line {line}"
    return f"line {line}"


def node_bounds(root: Path) -> list[tuple[int, int, str]]:
    """Return (N, line, entry name) for the `node` `>= N` ignore of each docker entry that has
    one; a docker entry for images without Node needs none."""
    bounds = []
    for ecosystem, line, block in dependabot_entries(root):
        match = NODE_IGNORE.search(block) if ecosystem == "docker" else None
        if match:
            offset = block[: match.start(2)].count("\n")
            bounds.append((int(match[2]), line + offset, entry_name(block, line)))
    if not bounds:
        raise SourceError(DEPENDABOT, 'no docker entry has a node ignore of versions: [">= N"]')
    return bounds


def node_lts_due(root: Path, today: date) -> tuple[bool, str]:
    """Return (due, message) for the docker entries' `node` `>= N` bound."""
    bounds = node_bounds(root)
    values = sorted({n for n, _, _ in bounds})
    if len(values) > 1:
        listing = ", ".join(f"{where} >= {n}" for n, _, where in bounds)
        raise SourceError(
            DEPENDABOT, f"the docker entries' node bounds differ: {listing}", bounds[0][1]
        )
    n = values[0]
    yy = today.year % 100
    expected = yy if (today.month, today.day) >= LTS_CUTOVER else yy - 1
    if n - 1 < expected:
        return True, (
            f'Node {expected} is due: set the node ignore to ">= {expected + 1}" (now ">= {n}")'
        )
    return False, f'ok: node ignore ">= {n}" allows Node {n - 1}, current on {today.isoformat()}'


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read the tool versions CI installs from their single sources."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT,
        help="repository root to read (default: this script's checkout)",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    get = sub.add_parser("get", help="print one key's value")
    get.add_argument("key", metavar="KEY", help=", ".join(KEYS))
    output = sub.add_parser("github-output", help="print key=value lines for $GITHUB_OUTPUT")
    output.add_argument("keys", nargs="*", metavar="KEY", help=", ".join(KEYS))
    sub.add_parser(
        "check",
        help="fail when a version kept in more than one place drifts, or a removed copy is back "
        "(needs PyYAML)",
    )
    due = sub.add_parser("node-lts-due", help="exit 1 when the Dependabot Node bound should move")
    due.add_argument(
        "--today",
        type=date.fromisoformat,
        default=None,
        help="the date to judge by, YYYY-MM-DD (default: today, UTC)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    # $GITHUB_OUTPUT takes LF-terminated lines; text-mode stdout on Windows
    # would otherwise write CRLF and leave a CR at the end of every value.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(newline="\n")
    args = build_parser().parse_args(argv)
    root = args.root.resolve()
    try:
        if args.command == "get":
            check_keys([args.key])
            print(KEYS[args.key](root))
        elif args.command == "github-output":
            print("\n".join(github_output(root, args.keys)))
        elif args.command == "check":
            report = check(root)
            print("\n".join(report.lines))
            return EXIT_NO if report.failed else EXIT_OK
        elif args.command == "node-lts-due":
            today = args.today or datetime.now(UTC).date()
            due, message = node_lts_due(root, today)
            print(message)
            return EXIT_NO if due else EXIT_OK
    except (SourceError, UnknownKeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_CANNOT_ANSWER
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
