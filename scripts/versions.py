"""Read the tool versions CI installs from the files that own them.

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
`github-output`; `get KEY` prints one.

The script runs on the runner's system Python before any Python is set up, so
it uses the standard library only and needs Python 3.11+ (tomllib).

The interface (subcommands, exit codes, output format) is shared with
apollo-desktop's scripts/ci/pins.py; keep the two in step.

Exit codes: 0 on success; 2 when an answer can't be given (a usage error, an
unknown key, or a source that is missing or malformed), with the reason on
stderr as "error: <path>[:<line>]: <message>".
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

DOCKERFILE = "api/Dockerfile"
API_PYPROJECT = "api/pyproject.toml"
CLI_PYPROJECT = "cli/pyproject.toml"
WORKER_PYPROJECT = "worker/pyproject.toml"

EXIT_OK = 0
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


def dockerfile_version(root: Path, image: str) -> str:
    """Return X.Y.Z from the Dockerfile's first `FROM <image>:X.Y.Z[-variant]@sha256:…`.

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
        return match["version"]
    raise SourceError(DOCKERFILE, f"no FROM line uses the {image} image")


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


# `>=X.Y[.Z]`, optionally followed by more comma-separated clauses.
PYTHON_FLOOR = re.compile(r"^>=\s*(?P<major>\d+)\.(?P<minor>\d+)(?:\.\d+)?\s*(?:,.*)?$")


def python_floor(root: Path, pyproject: str) -> str:
    """Return X.Y from a pyproject's `[project] requires-python = ">=X.Y[.Z]…"`."""
    text = read_text(root, pyproject)
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise SourceError(pyproject, f"invalid TOML: {exc}") from None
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
    except (SourceError, UnknownKeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_CANNOT_ANSWER
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
