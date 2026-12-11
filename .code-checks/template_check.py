"""Check synthesized CloudFormation templates for what AWS rejects only when the stack is deployed.

Usage:
    python template_check.py <cloud assembly folder>

Every `*.template.json` under the folder is checked in two ways:

- EC2 security group text: each `GroupDescription` of an `AWS::EC2::SecurityGroup`, and each
  `Description` of its `SecurityGroupIngress` and `SecurityGroupEgress` rules and of every
  `AWS::EC2::SecurityGroupIngress` and `AWS::EC2::SecurityGroupEgress` resource, is at most 255
  characters from the set EC2 accepts (`a-zA-Z0-9. _-:/()#,@[]+=&;{}!$*`). A value that is not a
  literal string is left to CloudFormation.
- cfn-lint, its latest release (`CFN_LINT`, run with `uvx`, refreshed so no cached older copy runs):
  every finding at the `Error` level.

Exit status: 0 when no template has a finding, 1 with one line per finding, and 3 when a check could
not run (the reason is printed): nothing was found, so nothing passed either.

The script uses the standard library only, because it runs in each repository's environment and in
the deploy lane, on Python 3.12 or later.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import] - runs uvx with a list argv and no shell
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

CFN_LINT: Final = "cfn-lint@latest"
"""The latest cfn-lint release, so its resource schemas match what CloudFormation accepts today."""
CFN_LINT_PACKAGE: Final = "cfn-lint"
CFN_LINT_TIMEOUT_SECONDS: Final = 600
EXIT_CLEAN: Final = 0
EXIT_FINDINGS: Final = 1
EXIT_UNRUN: Final = 3
SECURITY_GROUP: Final = "AWS::EC2::SecurityGroup"
RULE_RESOURCES: Final = frozenset({"AWS::EC2::SecurityGroupIngress", "AWS::EC2::SecurityGroupEgress"})
RULE_LISTS: Final = ("SecurityGroupIngress", "SecurityGroupEgress")
DESCRIPTION_LIMIT: Final = 255
DESCRIPTION_TEXT: Final = re.compile(r"[a-zA-Z0-9. _\-:/()#,@\[\]+=&;{}!$*]*")
ERROR_LEVEL: Final = "Error"


class TemplateCheckError(RuntimeError):
    """A check could not run, so it found nothing."""


def templates(assembly: Path) -> list[Path]:
    """List the templates of a cloud assembly, nested assemblies included.

    Returns:
        Their paths, sorted.

    """
    return sorted(assembly.rglob("*.template.json"))


def _text_problem(value: object) -> str | None:
    """Say why a literal description EC2 would refuse is refused.

    Returns:
        The reason, or None for an accepted text or a value that is not a literal string.

    """
    if not isinstance(value, str):
        return None
    if len(value) > DESCRIPTION_LIMIT:
        return f"is {len(value)} characters; EC2 accepts at most {DESCRIPTION_LIMIT}"
    if DESCRIPTION_TEXT.fullmatch(value) is None:
        refused: str = "".join(sorted({char for char in value if DESCRIPTION_TEXT.fullmatch(char) is None}))
        return f"holds {refused!r}, which EC2 refuses (it accepts only a-zA-Z0-9. _-:/()#,@[]+=&;{{}}!$*)"
    return None


def _descriptions(resource: dict[str, object]) -> Iterator[tuple[str, object]]:
    """Name each security group text of a resource with its place.

    Yields:
        The property path and its value.

    """
    kind: object = resource.get("Type")
    properties: object = resource.get("Properties")
    if not isinstance(properties, dict):
        return
    if kind == SECURITY_GROUP:
        yield "Properties.GroupDescription", properties.get("GroupDescription")
        for name in RULE_LISTS:
            rules: object = properties.get(name)
            for index, rule in enumerate(rules if isinstance(rules, list) else []):
                if isinstance(rule, dict):
                    yield f"Properties.{name}[{index}].Description", rule.get("Description")
    elif kind in RULE_RESOURCES:
        yield "Properties.Description", properties.get("Description")


def description_findings(template: Path) -> list[str]:
    """Check the security group texts of one template.

    Returns:
        One line per text EC2 would refuse.

    Raises:
        TemplateCheckError: The template is not a JSON object.

    """
    try:
        document: object = json.loads(template.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        message: str = f"{template}: the template cannot be read: {error}"
        raise TemplateCheckError(message) from error
    resources: object = document.get("Resources") if isinstance(document, dict) else None
    found: list[str] = []
    for logical_id, resource in (resources if isinstance(resources, dict) else {}).items():
        if not isinstance(resource, dict):
            continue
        for place, value in _descriptions(resource):
            problem: str | None = _text_problem(value)
            if problem is not None:
                found.append(f"{template.name}: {logical_id} ({resource.get('Type')}) {place} {value!r} {problem}")
    return found


def cfn_lint_findings(paths: Sequence[Path]) -> list[str]:
    """Run cfn-lint on the templates and keep its errors.

    Returns:
        One line per error.

    Raises:
        TemplateCheckError: uvx is missing, or cfn-lint did not run or printed no report.

    """
    if not paths:
        return []
    uvx: str | None = shutil.which("uvx")
    if uvx is None:
        message: str = f"uvx is not installed, so {CFN_LINT} cannot run"
        raise TemplateCheckError(message)
    argv: list[str] = [
        uvx,
        "--refresh-package",
        CFN_LINT_PACKAGE,
        CFN_LINT,
        "--format",
        "json",
        "--non-zero-exit-code",
        "none",
        "--",
        *map(str, paths),
    ]
    try:
        completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - list argv, no shell
            argv,
            capture_output=True,
            text=True,
            timeout=CFN_LINT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        message = f"{CFN_LINT} did not run: {error}"
        raise TemplateCheckError(message) from error
    try:
        report: object = json.loads(completed.stdout)
    except ValueError as error:
        message = f"{CFN_LINT} exited {completed.returncode} with no report: {completed.stderr.strip()[-2000:]}"
        raise TemplateCheckError(message) from error
    found: list[str] = []
    for entry in report if isinstance(report, list) else []:
        if not isinstance(entry, dict) or entry.get("Level") != ERROR_LEVEL:
            continue
        rule: object = entry.get("Rule")
        location: object = entry.get("Location")
        rule_id: object = rule.get("Id") if isinstance(rule, dict) else "?"
        path: object = location.get("Path") if isinstance(location, dict) else []
        place: str = "/".join(str(part) for part in path) if isinstance(path, list) else ""
        found.append(f"{Path(str(entry.get('Filename'))).name}: cfn-lint {rule_id} at {place}: {entry.get('Message')}")
    return found


def findings(assembly: Path) -> list[str]:
    """Check every template of a cloud assembly.

    Returns:
        One line per finding; empty when every template passes.

    ``TemplateCheckError`` propagates when a check could not run.

    """
    paths: list[Path] = templates(assembly)
    found: list[str] = [line for path in paths for line in description_findings(path)]
    return found + cfn_lint_findings(paths)


def main(argv: Sequence[str]) -> int:
    """Check the templates of the assembly folder the arguments name.

    Returns:
        The exit status.

    """
    if len(argv) != 1:
        sys.stderr.write("usage: template_check.py <cloud assembly folder>\n")
        return EXIT_UNRUN
    try:
        found: list[str] = findings(Path(argv[0]))
    except TemplateCheckError as error:
        sys.stderr.write(f"{error}\n")
        return EXIT_UNRUN
    sys.stdout.write("".join(f"{line}\n" for line in found))
    return EXIT_FINDINGS if found else EXIT_CLEAN


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
