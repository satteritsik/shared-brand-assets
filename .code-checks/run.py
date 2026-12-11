"""Run a repository's canonical code checks after an edit, at commit, or over the whole tree.

The steward writes this file, its sibling `checks.json` and the canonical configurations into the
repository; the edit hook, the commit hook and the repository's `lint` task all run it, so every
caller checks with one definition. Usage:

    python3 .code-checks/run.py edit <file>
    python3 .code-checks/run.py commit <hook-id> [file ...]
    python3 .code-checks/run.py all [technology ...]

Each check runs in the repository's own environment: Python tools against the repository's
`.venv` (the primary working tree's when a worktree has none), Node tools from its
`node_modules`. Exit status: 0 clean, 1 findings, 2 usage error, 3 when a check could not run (its
environment or tool missing, or the tool failing with a status that is not a findings status), so a
caller never takes a check that did not run for one that found something. Findings go to stdout.
At a repository's first commit, which records the content `polyrepo create` rendered, the
commit hook prints its findings and exits 0: the build of the repository's first Task fixes that
content.

In edit mode, when the environment variable `CODE_CHECKS_SUMMARY` names a file, the runner also
writes there a JSON list with one entry per check that ran: the check, its tool, whether it was
clean, and the rule id of each finding (`unparsed` when a check failed with output no rule pattern
recognises). The edit hook reads it to log what agents get wrong on their first write.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import configparser
import dataclasses
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import] - every command is a fixed argv list run without a shell
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

CHECKS_DIR: Final = Path(__file__).resolve().parent
TREE: Final = CHECKS_DIR.parent
SPEC_FILE: Final = CHECKS_DIR / "checks.json"
CDK_NAG_RUNNER: Final = CHECKS_DIR / "cdk_nag_synth.py"
CDK_NAG_CONFIG: Final = CHECKS_DIR / "cdk-nag.json"
MYPY_CONFIG: Final = TREE / "mypy.ini"
ESLINT_BASE: Final = "eslint.base.mjs"
ESLINT_OWN_CONFIGS: Final = tuple(f"eslint.config.{ext}" for ext in ("js", "mjs", "cjs", "ts", "mts", "cts"))
PYTHON_SUFFIXES: Final = frozenset({".py", ".pyi"})
TYPESCRIPT_SUFFIXES: Final = frozenset({".ts", ".tsx", ".mts", ".cts"})
JAVASCRIPT_SUFFIXES: Final = frozenset({".js", ".jsx", ".mjs", ".cjs"})
SHELL_SUFFIXES: Final = frozenset({".sh", ".bash"})
SHELL_SHEBANG: Final = re.compile(r"^#!.*\b(ba)?sh\b")
CDK_FILES: Final = frozenset({"cdk.json", "cdk.context.json"})
CONFIG_SUFFIXES: Final = frozenset({".js", ".mjs", ".cjs", ".ts", ".mts", ".cts"})
TSC_LOCATED: Final = re.compile(r"^(\S.*?)\(\d+,\d+\): (?:error|warning|message) TS\d+:")
TSC_FINDINGS_EXIT_CODES: Final = frozenset({1, 2})
TSC_UNLOCATED: Final = re.compile(r"^(?:error|warning|message) TS\d+:")
TOOL_TIMEOUT_SECONDS: Final = 600
EXIT_CLEAN: Final = 0
EXIT_FINDINGS: Final = 1
EXIT_USAGE: Final = 2
EXIT_UNRUN: Final = 3
FINDINGS_EXIT_CODES: Final = frozenset({1})
SUMMARY_ENV: Final = "CODE_CHECKS_SUMMARY"
UNPARSED_RULE: Final = "unparsed"
FORMAT_RULE: Final = "format"
TOOLS: Final = ("ruff", "mypy", "eslint", "prettier", "tsc", "shellcheck", "cdk-nag")
RULE_PATTERNS: Final[dict[str, re.Pattern[str]]] = {
    "ruff check": re.compile(r"^([A-Z]{1,4}\d{1,4}|[a-z][a-z0-9]*(?:-[a-z0-9]+)+):? ", re.MULTILINE),
    "ruff format": re.compile(r"^(?:unformatted: |Would reformat: )", re.MULTILINE),
    "mypy": re.compile(r": error: .*\[([a-z0-9-]+)\]$", re.MULTILINE),
    "eslint": re.compile(r"^\s+\d+:\d+\s+(?:error|warning)\s+.*?\s{2,}(\S+)$", re.MULTILINE),
    "prettier": re.compile(r"^\[warn\] (?!Code style issues)\S", re.MULTILINE),
    "tsc": re.compile(r"(?:error|warning) (TS\d+):"),
    "shellcheck": re.compile(r"\^[-^]*\s(SC\d{4})\b"),
    "cdk-nag": re.compile(r"^.+?: [A-Z]+ (\S+) ", re.MULTILINE),
}
# TypeScript is left to npm, which installs the release typescript-eslint's peer range allows.
NODE_TOOLCHAIN: Final = ("eslint", "@eslint/js", "globals", "typescript-eslint", "prettier")
NODE_TOOLCHAIN_PREFIX: Final = "node-latest-"
LATEST: Final = "latest"
"""Every checker runs at its latest release; `uvx tool@latest` refreshes the cached copy."""


class CheckEnvironmentError(Exception):
    """The repository lacks the environment a check needs (no `.venv`, no `node_modules`, no tool)."""


@dataclasses.dataclass(frozen=True)
class Spec:
    """What `checks.json` says about this repository."""

    technologies: frozenset[str]
    cdk_apps: tuple[str, ...]
    cdk_app_files: frozenset[str]


@dataclasses.dataclass(frozen=True)
class Outcome:
    """One check's result: its name, whether it found nothing, what it printed, and whether it ran."""

    check: str
    clean: bool
    output: str
    ran: bool = True


# ------------------------------------------------------------------------------------------
# the spec


def _string_map(value: object, what: str) -> dict[str, str]:
    """Validate a JSON object of strings.

    Args:
        value: The parsed value.
        what: The value's name, for the error.

    Returns:
        The mapping.

    Raises:
        ValueError: When the value is not an object of strings.

    """
    if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        message = f"{SPEC_FILE}: {what} must be an object of strings"
        raise ValueError(message)
    return {str(k): str(v) for k, v in value.items()}


def _string_list(value: object, what: str) -> tuple[str, ...]:
    """Validate a JSON list of strings.

    Args:
        value: The parsed value.
        what: The value's name, for the error.

    Returns:
        The strings.

    Raises:
        ValueError: When the value is not a list of strings.

    """
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        message = f"{SPEC_FILE}: {what} must be a list of strings"
        raise ValueError(message)
    return tuple(str(item) for item in value)


def load_spec() -> Spec:
    """Read `checks.json` beside this file.

    Returns:
        The spec.

    Raises:
        ValueError: When the file is missing or malformed.
        TypeError: When the file does not hold an object.

    """
    try:
        parsed: object = json.loads(SPEC_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        message = f"reading {SPEC_FILE} failed: {error}"
        raise ValueError(message) from error
    if not isinstance(parsed, dict):
        message = f"{SPEC_FILE}: expected an object"
        raise TypeError(message)
    return Spec(
        frozenset(_string_list(parsed.get("technologies"), "technologies")),
        _string_list(parsed.get("cdk_apps", []), "cdk_apps"),
        frozenset(_string_list(parsed.get("cdk_app_files", sorted(CDK_FILES)), "cdk_app_files")),
    )


# ------------------------------------------------------------------------------------------
# running tools


def run_tool(
    check: str,
    argv: Sequence[str],
    cwd: Path = TREE,
    findings: frozenset[int] = FINDINGS_EXIT_CODES,
) -> Outcome:
    """Run one tool and turn its exit status into an outcome.

    Args:
        check: The check's name.
        argv: The command.
        cwd: Where to run it.
        findings: The exit statuses with which the tool reports findings.

    Returns:
        Clean when the tool exits 0; its stdout and stderr otherwise. One that could not be started,
        ran out of time or exited with a status outside `findings` did not run.

    """
    try:
        completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv list, no shell
            list(argv),
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=TOOL_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return Outcome(check, clean=False, output=f"running {argv[0]} failed: {error}", ran=False)
    if completed.returncode == 0:
        return Outcome(check, clean=True, output="")
    output = (completed.stdout + completed.stderr).strip()
    if completed.returncode in findings:
        return Outcome(check, clean=False, output=output)
    return Outcome(check, clean=False, output=f"exited with status {completed.returncode}\n{output}", ran=False)


def _guarded(check: str, produce: Callable[[], list[Outcome]]) -> list[Outcome]:
    """Run a check, turning a missing environment into a failed outcome that says what to do.

    Args:
        check: The check's name.
        produce: Runs the check.

    Returns:
        The check's outcomes.

    """
    try:
        return produce()
    except CheckEnvironmentError as error:
        return [Outcome(check, clean=False, output=f"no environment: {error}", ran=False)]


def _git(*args: str) -> str | None:
    """Run git in the tree.

    Args:
        args: The git arguments.

    Returns:
        The stripped output, or None when git fails.

    """
    outcome = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv list, no shell
        ["git", "-C", str(TREE), *args],  # ruff: ignore[start-process-with-partial-path] - git is found on PATH like every developer tool
        capture_output=True,
        text=True,
        check=False,
    )
    return outcome.stdout.strip() if outcome.returncode == 0 else None


def primary_tree() -> Path:
    """Return the primary working tree of this repository (the tree itself unless it is a worktree).

    Returns:
        The folder holding the repository's `.git` folder.

    """
    common: str | None = _git("rev-parse", "--path-format=absolute", "--git-common-dir")
    if common is None or Path(common).name != ".git":
        return TREE
    return Path(common).parent


def tracked(suffixes: Iterable[str]) -> list[str]:
    """List the files git tracks or does not ignore that carry one of the suffixes.

    Args:
        suffixes: The suffixes, each with its dot.

    Returns:
        The paths relative to the tree, outside `.code-checks/`.

    """
    listing: str = _git("ls-files", "--cached", "--others", "--exclude-standard") or ""
    wanted = frozenset(suffixes)
    return [rel for rel in listing.splitlines() if Path(rel).suffix in wanted and not rel.startswith(".code-checks/")]


def _uvx() -> str:
    """Find uvx.

    Returns:
        Its path.

    Raises:
        CheckEnvironmentError: When uv is not installed.

    """
    found = shutil.which("uvx")
    if found is None:
        message = "uvx is not on PATH: install uv"
        raise CheckEnvironmentError(message)
    return found


# ------------------------------------------------------------------------------------------
# Python


def python_environment() -> Path | None:
    """Find the repository's own Python interpreter.

    Returns:
        The `.venv` interpreter of this tree or of the primary tree, or None when the repository
        declares no Python project (its Python files are checked without third-party packages).

    Raises:
        CheckEnvironmentError: When the repository has a Python project but no environment.

    """
    candidates = (TREE / ".venv" / "bin" / "python", primary_tree() / ".venv" / "bin" / "python")
    found = next((candidate for candidate in candidates if candidate.exists()), None)
    if found is not None:
        return found
    if (TREE / "pyproject.toml").is_file():
        message = "the repository has a pyproject.toml but no .venv: run `task install`"
        raise CheckEnvironmentError(message)
    return None


def _mypy_excluded() -> re.Pattern[str] | None:
    """Read the `exclude` pattern of the repository's mypy.ini.

    Returns:
        The compiled pattern, or None when the config sets none.

    """
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(MYPY_CONFIG, encoding="utf-8")
    pattern = parser.get("mypy", "exclude", fallback="").strip()
    return re.compile(pattern) if pattern else None


def _mypy_targets(files: Sequence[str]) -> list[str]:
    """Drop the files the mypy config excludes (mypy checks every file it is handed).

    Args:
        files: Candidate paths relative to the tree.

    Returns:
        The paths mypy should check.

    """
    excluded = _mypy_excluded()
    return [rel for rel in files if excluded is None or not excluded.search(rel)]


def ruff_checks(mode: str, files: Sequence[str], _spec: Spec) -> list[Outcome]:
    """Run `ruff check` and `ruff format`; at commit they fix, elsewhere they only report.

    At commit the formatter runs first, so a line it can wrap is wrapped before the lint check
    reads it, and again after `ruff check --fix`, whose fixes (a trailing comma, a sorted import)
    can leave code the formatter rewrites. The files then come out of one run as the next run
    leaves them.

    Args:
        mode: `edit`, `commit` or `all`.
        files: The paths to check (all: ignored, the whole tree is checked).
        _spec: The spec (unused: ruff needs nothing from it).

    Returns:
        The outcomes: three at commit (format, check with fixes, format), two elsewhere.

    """
    ruff = [_uvx(), f"ruff@{LATEST}"]
    targets = ["."] if mode == "all" else ["--force-exclude", *files]
    if mode == "commit":
        return [
            run_tool("ruff format", [*ruff, "format", *targets]),
            run_tool("ruff check --fix", [*ruff, "check", "--fix", *targets]),
            run_tool("ruff format after fixes", [*ruff, "format", *targets]),
        ]
    return [
        run_tool("ruff check", [*ruff, "check", "--no-fix", *targets]),
        run_tool("ruff format --check", [*ruff, "format", "--check", *targets]),
    ]


def mypy_check(mode: str, files: Sequence[str], _spec: Spec) -> list[Outcome]:
    """Run the latest mypy against the repository's own interpreter and packages.

    Args:
        mode: `edit`, `commit` or `all`.
        files: The paths to check (all: every tracked Python file).
        _spec: The spec (unused).

    Returns:
        One outcome.

    """
    targets = _mypy_targets(tracked(PYTHON_SUFFIXES) if mode == "all" else files)
    if not targets:
        return []
    interpreter = python_environment()
    mypy = f"mypy@{LATEST}"
    # The pydantic.mypy plugin in mypy.ini is imported from mypy's own environment, refreshed like mypy.
    plugin = ["--refresh-package", "pydantic", "--with", "pydantic"]
    if interpreter is None:
        return [run_tool("mypy", [_uvx(), *plugin, mypy, *targets])]
    argv = [_uvx(), "--python", str(interpreter), *plugin, mypy, "--python-executable", str(interpreter), *targets]
    return [run_tool("mypy", argv)]


# ------------------------------------------------------------------------------------------
# CDK


def cdk_app_folder(cdk_json: str) -> Path | None:
    """Return the folder of the app script a `cdk.json` runs.

    Args:
        cdk_json: The `cdk.json` path relative to the tree.

    Returns:
        The folder, or None when the file names no app command.

    """
    try:
        parsed: object = json.loads((TREE / cdk_json).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    command: object = parsed.get("app") if isinstance(parsed, dict) else None
    if not isinstance(command, str) or not command.split():
        return None
    return ((TREE / cdk_json).parent / command.split()[-1]).resolve().parent


def present_apps(spec: Spec) -> list[str]:
    """Return the spec's CDK apps whose `cdk.json` still exists in the tree.

    The spec is written at sync time, so a change that deletes an app leaves it named there.

    Args:
        spec: The spec.

    Returns:
        The `cdk.json` paths that exist, in the spec's order.

    """
    return [app for app in spec.cdk_apps if (TREE / app).is_file()]


def apps_for(path: Path, spec: Spec) -> list[str]:
    """Return the CDK apps a changed file belongs to.

    A file named in the spec's `cdk_app_files` (`cdk.json`, `cdk.context.json` and the dependency
    files that set the CDK library version) belongs to the apps whose `cdk.json` sits beside it.

    Args:
        path: The changed file.
        spec: The spec.

    Returns:
        The `cdk.json` paths whose app folder holds the file, or whose folder holds the changed
        file named in `cdk_app_files`.

    """
    if path.name in spec.cdk_app_files:
        return [app for app in present_apps(spec) if (TREE / app).parent.resolve() == path.parent]
    return [
        app for app in present_apps(spec) if (folder := cdk_app_folder(app)) is not None and path.is_relative_to(folder)
    ]


def apps_for_files(mode: str, files: Sequence[str], spec: Spec) -> list[str]:
    """Return the CDK apps a set of changed files belongs to, in the spec's order.

    Args:
        mode: `edit`, `commit` or `all`; `all` takes every app that exists.
        files: The changed files relative to the tree.
        spec: The spec.

    Returns:
        The `cdk.json` paths to check.

    """
    if mode == "all":
        return present_apps(spec)
    touched: set[str] = {app for rel in files for app in apps_for((TREE / rel).resolve(), spec)}
    return [app for app in present_apps(spec) if app in touched]


def cdk_nag_check(apps: Sequence[str]) -> list[Outcome]:
    """Synthesize each CDK app with the cdk-nag packs and report every finding.

    The runner synthesizes each app under the interpreter its `cdk.json` names, so the apps run in
    the repository's own environment whatever interpreter runs this file.

    Args:
        apps: The `cdk.json` paths relative to the tree.

    Returns:
        One outcome, or none when there is no app.

    Raises:
        CheckEnvironmentError: When the cdk-nag runner or its configuration is missing.

    """
    if not apps:
        return []
    missing = [path.name for path in (CDK_NAG_RUNNER, CDK_NAG_CONFIG) if not path.is_file()]
    if missing:
        message = f"{', '.join(missing)} missing from .code-checks: the steward's checks-sync writes them"
        raise CheckEnvironmentError(message)
    return [run_tool("cdk-nag", [sys.executable, str(CDK_NAG_RUNNER), "--config", str(CDK_NAG_CONFIG), *apps])]


# ------------------------------------------------------------------------------------------
# TypeScript and JavaScript


def node_tool(name: str) -> Path | None:
    """Find a Node tool installed in this tree or, for a worktree, in the primary tree.

    Args:
        name: The binary's name under `node_modules/.bin`.

    Returns:
        Its path, or None.

    """
    candidates = (TREE / "node_modules" / ".bin" / name, primary_tree() / "node_modules" / ".bin" / name)
    return next((candidate for candidate in candidates if candidate.exists()), None)


def _cache_root() -> Path:
    """Return the user cache folder for the checks' own toolchains.

    Returns:
        `$XDG_CACHE_HOME/code-checks`, or `~/.cache/code-checks`.

    """
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "code-checks"


def ephemeral_toolchain() -> Path:
    """Install, once a day, the latest ESLint and Prettier for a repository with no package.json.

    The folder is named for the UTC day, so a new day installs the releases of that day; the
    folders of earlier days are removed once the new one is in place.

    Returns:
        The toolchain folder, holding `node_modules`.

    Raises:
        CheckEnvironmentError: When npm is missing or the install fails.

    """
    packages = [f"{name}@{LATEST}" for name in NODE_TOOLCHAIN]
    folder = _cache_root() / f"{NODE_TOOLCHAIN_PREFIX}{datetime.datetime.now(datetime.UTC).date().isoformat()}"
    if (folder / "node_modules" / ".bin" / "eslint").exists():
        return folder
    npm = shutil.which("npm")
    if npm is None:
        message = "npm is not on PATH: install Node.js"
        raise CheckEnvironmentError(message)
    folder.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="node-", dir=folder.parent))
    (staging / "package.json").write_text('{"private": true}\n', encoding="utf-8")
    install = [npm, "install", "--no-audit", "--no-fund", "--prefix", str(staging), *packages]
    installed = run_tool("npm install", install)
    if not installed.clean:
        shutil.rmtree(staging, ignore_errors=True)
        raise CheckEnvironmentError(installed.output)
    try:
        staging.rename(folder)
    except OSError:
        shutil.rmtree(staging, ignore_errors=True)
    for earlier in folder.parent.glob(f"{NODE_TOOLCHAIN_PREFIX}*"):
        if earlier != folder:
            shutil.rmtree(earlier, ignore_errors=True)
    return folder


def _base_copy(toolchain: Path) -> Path:
    """Place a copy of the repository's ESLint base inside the toolchain, so its imports resolve there.

    Args:
        toolchain: The ephemeral toolchain folder.

    Returns:
        The copy's path.

    """
    text = (TREE / ESLINT_BASE).read_text(encoding="utf-8")
    copy = toolchain / f"eslint.base-{hashlib.sha256(text.encode()).hexdigest()[:16]}.mjs"
    if not copy.exists():
        staging = toolchain / f".{copy.name}.{os.getpid()}"
        staging.write_text(text, encoding="utf-8")
        staging.replace(copy)
    return copy


def _config_copy(toolchain: Path) -> Path:
    """Place the repository's own ESLint config inside the toolchain, beside the base it imports.

    The own config at the tree's root imports the base as `./eslint.base.mjs` and may import any
    package of the toolchain; in the toolchain both resolve. A tree with no own config gets the
    base alone (:func:`_base_copy`).

    Args:
        toolchain: The ephemeral toolchain folder.

    Returns:
        The path of the config the toolchain's ESLint runs with.

    """
    own = next((TREE / name for name in ESLINT_OWN_CONFIGS if (TREE / name).is_file()), None)
    if own is None:
        return _base_copy(toolchain)
    own_text = own.read_text(encoding="utf-8")
    base_text = (TREE / ESLINT_BASE).read_text(encoding="utf-8")
    folder = toolchain / f"config-{hashlib.sha256((own_text + base_text).encode()).hexdigest()[:16]}"
    if not folder.is_dir():
        staging = toolchain / f".{folder.name}.{os.getpid()}"
        staging.mkdir(exist_ok=True)
        (staging / own.name).write_text(own_text, encoding="utf-8")
        (staging / ESLINT_BASE).write_text(base_text, encoding="utf-8")
        try:
            staging.rename(folder)
        except OSError:
            shutil.rmtree(staging, ignore_errors=True)
    return folder / own.name


def eslint_command(technology: str) -> list[str]:
    """Build the ESLint command: the repository's own ESLint, or the latest toolchain for JavaScript alone.

    Args:
        technology: `typescript` or `javascript`.

    Returns:
        The command up to the file arguments.

    Raises:
        CheckEnvironmentError: When the repository's Node packages are not installed.

    """
    own = node_tool("eslint")
    if own is not None:
        configured = any(Path(rel).name in ESLINT_OWN_CONFIGS for rel in tracked(CONFIG_SUFFIXES))
        return [str(own), "--no-warn-ignored", *([] if configured else ["--config", ESLINT_BASE])]
    if technology == "typescript" or (TREE / "package.json").is_file():
        message = "ESLint is not installed: run `npm ci`"
        raise CheckEnvironmentError(message)
    toolchain = ephemeral_toolchain()
    eslint = toolchain / "node_modules" / ".bin" / "eslint"
    return [str(eslint), "--no-warn-ignored", "--config", str(_config_copy(toolchain))]


def prettier_command(technology: str) -> list[str]:
    """Build the Prettier command, resolved like ESLint's.

    Args:
        technology: `typescript` or `javascript`.

    Returns:
        The Prettier binary.

    Raises:
        CheckEnvironmentError: When the repository's Node packages are not installed.

    """
    own = node_tool("prettier")
    if own is not None:
        return [str(own)]
    if technology == "typescript" or (TREE / "package.json").is_file():
        message = "Prettier is not installed: run `npm ci`"
        raise CheckEnvironmentError(message)
    return [str(ephemeral_toolchain() / "node_modules" / ".bin" / "prettier")]


def eslint_check(technology: str, mode: str, files: Sequence[str]) -> list[Outcome]:
    """Run ESLint over the files, or over the technology's own source files in the tree.

    Over the tree, ESLint gets the technology's files that git tracks or does not ignore, as the
    commit hook does: the TypeScript pass the TypeScript files, the JavaScript pass the JavaScript
    files. Worktrees, dependencies and build output are not the repository's source and stay out.

    Args:
        technology: `typescript` or `javascript`.
        mode: `edit`, `commit` or `all`.
        files: The paths to check.

    Returns:
        One outcome, or none when the tree has no source file of the technology.

    """
    suffixes = TYPESCRIPT_SUFFIXES if technology == "typescript" else JAVASCRIPT_SUFFIXES
    targets = tracked(suffixes) if mode == "all" else list(files)
    if not targets:
        return []
    return [run_tool(f"eslint ({technology})", [*eslint_command(technology), *targets])]


def prettier_check(technology: str, mode: str, files: Sequence[str]) -> list[Outcome]:
    """Run Prettier over the technology's own source files: it writes at commit and only checks elsewhere.

    Prettier formats the JavaScript or TypeScript sources and nothing else: Markdown, YAML, JSON and
    every other file are not its to check.

    Args:
        technology: `typescript` or `javascript`.
        mode: `edit`, `commit` or `all`.
        files: The paths to check.

    Returns:
        One outcome, or none when the technology has no source file to check.

    """
    suffixes = TYPESCRIPT_SUFFIXES if technology == "typescript" else JAVASCRIPT_SUFFIXES
    candidates = tracked(suffixes) if mode == "all" else files
    targets = [rel for rel in candidates if Path(rel).suffix in suffixes]
    if not targets:
        return []
    action = "--write" if mode == "commit" else "--check"
    argv = [*prettier_command(technology), action, "--ignore-unknown", *targets]
    return [run_tool(f"prettier {action} ({technology})", argv)]


def nearest_tsconfig(path: Path) -> Path | None:
    """Find the closest `tsconfig.json` at or above a file, inside the tree.

    Args:
        path: The file.

    Returns:
        The tsconfig, or None.

    """
    folders = [folder for folder in path.parents if folder.is_relative_to(TREE)]
    return next((folder / "tsconfig.json" for folder in folders if (folder / "tsconfig.json").is_file()), None)


def diagnostic_blocks(output: str) -> list[tuple[str | None, str]]:
    """Split tsc's output (`--pretty false`) into diagnostics, each with its continuation lines.

    Args:
        output: tsc's output.

    Returns:
        One (file, text) pair per diagnostic: the file it starts in relative to the tree, or None
        for a diagnostic tied to no file (such as a missing type library).

    """
    blocks: list[tuple[str | None, list[str]]] = []
    for line in output.splitlines():
        located = TSC_LOCATED.match(line)
        starts = located is not None or TSC_UNLOCATED.match(line) is not None
        if starts:
            blocks.append((located.group(1) if located else None, [line]))
        if not starts and blocks:
            blocks[-1][1].append(line)
    return [(origin, "\n".join(lines)) for origin, lines in blocks]


def _is_tsconfig(rel: str) -> bool:
    """Report whether a path names a TypeScript configuration (`tsconfig*.json`).

    Args:
        rel: The path.

    Returns:
        True for a tsconfig file.

    """
    name = PurePosixPath(rel).name
    return name.startswith("tsconfig") and name.endswith(".json")


def diagnostics_in(outcomes: Iterable[Outcome], files: Sequence[str]) -> str:
    """Keep the diagnostics that start in the given files, once each.

    A diagnostic tied to no file is kept when one of the files is a tsconfig, since only a
    configuration change can introduce one.

    Args:
        outcomes: The tsc outcomes.
        files: The paths relative to the tree.

    Returns:
        The kept diagnostics.

    """
    wanted = frozenset(files)
    config_changed = any(_is_tsconfig(rel) for rel in files)
    blocks = [block for outcome in outcomes for block in diagnostic_blocks(outcome.output)]
    kept = [text for origin, text in blocks if origin in wanted or (origin is None and config_changed)]
    return "\n".join(dict.fromkeys(kept))


def tsc_project(tsconfig: Path) -> Outcome:
    """Type-check one TypeScript project without emitting, incrementally.

    Args:
        tsconfig: The project's tsconfig.

    Returns:
        The outcome.

    Raises:
        CheckEnvironmentError: When TypeScript is not installed.

    """
    tsc = node_tool("tsc")
    if tsc is None:
        message = "TypeScript is not installed: run `npm ci`"
        raise CheckEnvironmentError(message)
    rel = tsconfig.relative_to(TREE).as_posix()
    digest = hashlib.sha256(rel.encode()).hexdigest()[:16]
    info = TREE / "node_modules" / ".cache" / "code-checks" / f"{digest}.tsbuildinfo"
    info.parent.mkdir(parents=True, exist_ok=True)
    argv = [str(tsc), "--noEmit", "--pretty", "false", "--incremental", "--tsBuildInfoFile", str(info), "-p", rel]
    return run_tool(f"tsc -p {rel}", argv, findings=TSC_FINDINGS_EXIT_CODES)


def tsc_projects() -> list[Path]:
    """List every TypeScript project in the tree: each tracked `tsconfig.json`.

    Returns:
        The tsconfig paths.

    """
    return [TREE / rel for rel in tracked([".json"]) if Path(rel).name == "tsconfig.json"]


def tsc_check(mode: str, files: Sequence[str]) -> list[Outcome]:
    """Type-check TypeScript, reporting in edit and commit mode only the files handed in.

    tsc needs the whole program, so each mode checks whole projects: the edited file's project
    at edit time, every project at commit and over the tree. At edit and commit time only the
    diagnostics that start in the given files are reported, so findings elsewhere never block.

    Args:
        mode: `edit`, `commit` or `all`.
        files: The edited file (edit mode) or the staged files (commit mode).

    Returns:
        The outcomes.

    """
    if mode == "all":
        return [tsc_project(tsconfig) for tsconfig in tsc_projects()]
    if not files:
        return []
    nearest = nearest_tsconfig(TREE / files[0])
    edited_project = [nearest] if nearest is not None else []
    projects = tsc_projects() if mode == "commit" else edited_project
    outcomes = [tsc_project(project) for project in projects]
    unrun = [
        dataclasses.replace(outcome, ran=False)
        for outcome in outcomes
        if not outcome.clean and (not outcome.ran or not diagnostic_blocks(outcome.output))
    ]
    own = diagnostics_in(outcomes, files)
    return [*unrun, Outcome(f"tsc ({mode})", clean=not own, output=own)] if outcomes else []


# ------------------------------------------------------------------------------------------
# shell


def is_shell_script(path: Path) -> bool:
    """Report whether a file is a shell script, by suffix or by its first line.

    Args:
        path: The file.

    Returns:
        True for `.sh`/`.bash` files and suffix-less files with a sh or bash shebang.

    """
    if path.suffix in SHELL_SUFFIXES:
        return True
    if path.suffix or not path.is_file():
        return False
    try:
        with path.open(encoding="utf-8") as script:
            first_line = script.readline()
    except (OSError, UnicodeDecodeError):
        return False
    return bool(SHELL_SHEBANG.match(first_line))


def shellcheck_check(mode: str, files: Sequence[str], _spec: Spec) -> list[Outcome]:
    """Run the latest shellcheck.

    Args:
        mode: `edit`, `commit` or `all`.
        files: The scripts (all: every tracked shell script).
        _spec: The spec (unused).

    Returns:
        One outcome, or none when there is no script.

    """
    candidates = tracked(["", *SHELL_SUFFIXES]) if mode == "all" else []
    scripts = list(files) if mode != "all" else [rel for rel in candidates if is_shell_script(TREE / rel)]
    if not scripts:
        return []
    argv = [_uvx(), "--from", f"shellcheck-py@{LATEST}", "shellcheck", *scripts]
    return [run_tool("shellcheck", argv)]


# ------------------------------------------------------------------------------------------
# dispatch

type CheckRunner = Callable[[str, Sequence[str], Spec], list[Outcome]]

HOOKS: Final[dict[str, tuple[str, CheckRunner]]] = {
    "python-ruff": ("python", ruff_checks),
    "python-mypy": ("python", mypy_check),
    "cdk-nag": ("cdk", lambda mode, files, spec: cdk_nag_check(apps_for_files(mode, files, spec))),
    "ts-eslint": ("typescript", lambda mode, files, _spec: eslint_check("typescript", mode, files)),
    "ts-prettier": ("typescript", lambda mode, files, _spec: prettier_check("typescript", mode, files)),
    "ts-tsc": ("typescript", lambda mode, files, _spec: tsc_check(mode, files)),
    "js-eslint": ("javascript", lambda mode, files, _spec: eslint_check("javascript", mode, files)),
    "js-prettier": ("javascript", lambda mode, files, _spec: prettier_check("javascript", mode, files)),
    "shellcheck": ("shell", shellcheck_check),
}


def edit_hooks(path: Path, spec: Spec) -> list[str]:
    """Choose the checks for one edited file by its type and the repository's technologies.

    Args:
        path: The edited file.
        spec: The spec.

    Returns:
        The hook ids that apply.

    """
    by_kind: list[tuple[bool, list[str]]] = [
        (path.suffix in PYTHON_SUFFIXES, ["python-ruff", "python-mypy"]),
        (path.suffix in TYPESCRIPT_SUFFIXES, ["ts-eslint", "ts-prettier", "ts-tsc"]),
        (path.suffix in JAVASCRIPT_SUFFIXES, ["js-eslint", "js-prettier"]),
        (is_shell_script(path), ["shellcheck"]),
        (bool(apps_for(path, spec)), ["cdk-nag"]),
    ]
    hooks = [hook for applies, ids in by_kind if applies for hook in ids]
    return [hook for hook in hooks if HOOKS[hook][0] in spec.technologies]


def run_hooks(hooks: Sequence[str], mode: str, files: Sequence[str], spec: Spec) -> list[Outcome]:
    """Run hooks side by side and collect their outcomes in hook order.

    Args:
        hooks: The hook ids.
        mode: `edit`, `commit` or `all`.
        files: The files handed to every hook.
        spec: The spec.

    Returns:
        Every outcome.

    """

    def one(hook: str) -> list[Outcome]:
        runner = HOOKS[hook][1]
        return _guarded(hook, lambda: runner(mode, files, spec))

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(len(hooks), 1)) as pool:
        results = list(pool.map(one, hooks))
    return [outcome for outcomes in results for outcome in outcomes]


def run_edit(file_argument: str, spec: Spec) -> list[Outcome]:
    """Check one edited file; the CDK check narrows to the apps the file belongs to.

    Args:
        file_argument: The file, absolute or relative to the working directory.
        spec: The spec.

    Returns:
        The outcomes.

    """
    path = Path(file_argument).resolve()
    if not path.is_file() or not path.is_relative_to(TREE) or path.is_relative_to(CHECKS_DIR):
        return []
    rel = path.relative_to(TREE).as_posix()
    narrowed = dataclasses.replace(spec, cdk_apps=tuple(apps_for(path, spec)))
    return run_hooks(edit_hooks(path, spec), "edit", [rel], narrowed)


def root_commit() -> bool:
    """Tell whether the commit being made is the repository's first: its branch has no commit yet.

    Returns:
        True when HEAD names no commit.

    """
    return _git("rev-parse", "--verify", "-q", "HEAD") is None


def report(outcomes: Iterable[Outcome], *, baseline: bool = False) -> int:
    """Print every finding.

    Args:
        outcomes: The outcomes.
        baseline: The commit is the repository's first, which records the content it was
            rendered with. The build of the repository's first Task fixes that content, so its
            findings are printed and do not fail this commit. A file a check rewrites still fails
            it, as pre-commit fails every hook that changes a file.

    Returns:
        0 for a baseline, else 3 when any check could not run, else 1 when any check found
        something, else 0.

    """
    failed = [outcome for outcome in outcomes if not outcome.clean]
    sys.stdout.write(
        "".join(
            f"== {outcome.check}{'' if outcome.ran else ' (could not run)'} ==\n{outcome.output}\n"
            for outcome in failed
        ),
    )
    if baseline and failed:
        sys.stdout.write("the repository's first commit records its starting content; its first Task fixes these\n")
    if baseline:
        return EXIT_CLEAN
    if any(not outcome.ran for outcome in failed):
        return EXIT_UNRUN
    return EXIT_FINDINGS if failed else EXIT_CLEAN


def tool_of(check: str) -> str:
    """Name the tool a check runs.

    Args:
        check: The check's name, or the hook id of a check that could not run.

    Returns:
        The first of `TOOLS` the name contains, else the name itself.

    """
    return next((tool for tool in TOOLS if tool in check), check)


def rule_ids(outcome: Outcome) -> list[str]:
    """Read the rule id of every finding in a check's output.

    Args:
        outcome: The check's outcome.

    Returns:
        One id per finding (`format` for a formatter finding); `unparsed` alone when the check
        failed and no finding was recognised; empty when it was clean.

    """
    if outcome.clean:
        return []
    pattern = next((found for key, found in RULE_PATTERNS.items() if outcome.check.startswith(key)), None)
    if pattern is None:
        pattern = RULE_PATTERNS.get(tool_of(outcome.check))
    matches = list(pattern.finditer(outcome.output)) if pattern is not None else []
    found = [match.group(1) if match.groups() else FORMAT_RULE for match in matches]
    return found or [UNPARSED_RULE]


def write_summary(outcomes: Sequence[Outcome]) -> None:
    """Write the per-check summary to the file `CODE_CHECKS_SUMMARY` names, when it names one.

    A failure to write is reported on stderr and never changes the checks' result.

    Args:
        outcomes: The outcomes of the edit checks.

    """
    target = os.environ.get(SUMMARY_ENV)
    if not target:
        return
    entries = [
        {"check": outcome.check, "tool": tool_of(outcome.check), "clean": outcome.clean, "rules": rule_ids(outcome)}
        for outcome in outcomes
    ]
    try:
        Path(target).write_text(json.dumps(entries), encoding="utf-8")
    except OSError as error:
        sys.stderr.write(f"writing the check summary to {target} failed: {error}\n")


def parse_arguments(argv: Sequence[str]) -> argparse.Namespace:
    """Parse the command line.

    Args:
        argv: The arguments after the program name.

    Returns:
        The parsed arguments.

    """
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("edit").add_argument("file")
    commit = modes.add_parser("commit")
    commit.add_argument("hook", choices=sorted(HOOKS))
    commit.add_argument("files", nargs="*")
    modes.add_parser("all").add_argument("technologies", nargs="*")
    return parser.parse_args(argv)


def main(argv: Sequence[str]) -> int:
    """Run the requested checks.

    Args:
        argv: The arguments after the program name.

    Returns:
        0 clean, 1 findings, 2 when `checks.json` cannot be read, 3 when a check could not run.

    """
    arguments = parse_arguments(argv)
    try:
        spec = load_spec()
    except ValueError as error:
        sys.stdout.write(f"{error}\n")
        return EXIT_USAGE
    if arguments.mode == "edit":
        outcomes = run_edit(arguments.file, spec)
        write_summary(outcomes)
        return report(outcomes)
    if arguments.mode == "commit":
        return report(run_hooks([arguments.hook], "commit", arguments.files, spec), baseline=root_commit())
    technologies = frozenset(arguments.technologies) or spec.technologies
    hooks = [
        hook
        for hook, (technology, _runner) in HOOKS.items()
        if technology in technologies and technology in spec.technologies
    ]
    return report(run_hooks(hooks, "all", [], spec))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
