"""Check every Lambda runtime in a cloud assembly against the repository's `.skillspoke/versions.yaml`.

`cdk_nag_synth.py` beside this file runs it on each synthesized assembly, in place of the cdk-nag
rules `cdk-nag.json` names in `replaced_rules`. For every `AWS::Lambda::Function` with a literal
`Runtime`, and every runtime in an `AWS::Lambda::LayerVersion`'s `CompatibleRuntimes`:

- the identifier is matched to its Lambda runtime family by prefix (`python`, `nodejs`, `java`,
  `dotnet`, `ruby`, `provided` for the OS-only family); one that matches no family (for example the
  retired `go1.x`) is a finding;
- a runtime the family lists in `preview` or `deprecated`, or any runtime other than the family's
  `selected`, is a finding that names the `selected` runtime;
- a family whose constraint has `nag: ignore` is not checked;
- a function with no `Runtime` property (a container image function) is skipped.

`polyrepo versions-sync` writes `.skillspoke/versions.yaml`; its `constraints` section is read here
with the standard library only, because this runs in each repository's environment: each Lambda
family constraint is a list item whose `family`, `nag` and `selected` are plain scalars and whose
`preview` and `deprecated` are flow lists, as `versions-resolve` writes them.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

VERSIONS_FILE: Final = Path(".skillspoke") / "versions.yaml"
RULE: Final = "aws-lambda-runtime"
FUNCTION: Final = "AWS::Lambda::Function"
LAYER: Final = "AWS::Lambda::LayerVersion"
FAMILY_PREFIXES: Final = (
    ("python", "python"),
    ("nodejs", "nodejs"),
    ("java", "java"),
    ("dotnet", "dotnet"),
    ("ruby", "ruby"),
    ("provided", "os-only"),
)
NAG_IGNORE: Final = "ignore"
ITEM_START: Final = re.compile(r"^  - id:\s*(\S+)\s*$")
ITEM_KEY: Final = re.compile(r"^    (family|nag|selected|preview|deprecated):\s*(.*?)\s*$")
SECTION: Final = re.compile(r"^[A-Za-z_]+:")


class RuntimeCheckError(RuntimeError):
    """The version file is missing, or a Lambda family constraint in it cannot be read."""


@dataclass(frozen=True)
class FamilyRule:
    """What one Lambda runtime family allows."""

    family: str
    selected: str
    preview: frozenset[str]
    deprecated: frozenset[str]
    ignored: bool


def _scalar(value: str) -> str:
    return value.strip().strip("'\"")


def _flow_list(value: str) -> frozenset[str]:
    inner = value.strip().removeprefix("[").removesuffix("]")
    return frozenset(_scalar(item) for item in inner.split(",") if item.strip())


def _constraint_items(text: str) -> Iterator[dict[str, str]]:
    """Yield the keys this check reads of each item of the `constraints:` section.

    Yields:
        One mapping per constraint, with its `id`.

    """
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.rstrip() == "constraints:"), len(lines))
    item: dict[str, str] | None = None
    for line in lines[start + 1 :]:
        if SECTION.match(line):
            break
        head = ITEM_START.match(line)
        key = ITEM_KEY.match(line)
        if head is not None:
            if item is not None:
                yield item
            item = {"id": head.group(1)}
        elif key is not None and item is not None:
            item[key.group(1)] = key.group(2)
    if item is not None:
        yield item


def load_rules(repo: Path) -> dict[str, FamilyRule]:
    """Read the Lambda family rules from the repository's version file.

    Returns:
        The rule of each family.

    Raises:
        RuntimeCheckError: when the file is missing or a family constraint lacks `selected`.

    """
    path = repo / VERSIONS_FILE
    if not path.is_file():
        message = f"{VERSIONS_FILE} is missing: run `polyrepo versions-sync` to write it"
        raise RuntimeCheckError(message)
    rules: dict[str, FamilyRule] = {}
    for item in _constraint_items(path.read_text(encoding="utf-8")):
        family = _scalar(item.get("family", ""))
        if not family:
            continue
        selected = _scalar(item.get("selected", ""))
        if not selected:
            message = f"{VERSIONS_FILE}: constraint {item['id']} has no selected runtime (run versions-update)"
            raise RuntimeCheckError(message)
        rules[family] = FamilyRule(
            family=family,
            selected=selected,
            preview=_flow_list(item.get("preview", "[]")),
            deprecated=_flow_list(item.get("deprecated", "[]")),
            ignored=_scalar(item.get("nag", "")) == NAG_IGNORE,
        )
    return rules


def family_of(identifier: str) -> str | None:
    """Name the Lambda runtime family of a runtime identifier.

    Returns:
        The family, or None when the identifier matches none.

    """
    return next((family for prefix, family in FAMILY_PREFIXES if identifier.startswith(prefix)), None)


def runtime_problem(identifier: str, rules: Mapping[str, FamilyRule]) -> str | None:
    """Judge one runtime identifier against the family rules.

    Returns:
        Why it is wrong, or None when it is the family's selected runtime or the family is ignored.

    """
    family = family_of(identifier)
    rule = rules.get(family or "")
    if family is None or rule is None:
        return f"{identifier} is not a runtime of any Lambda runtime family the version file names"
    if rule.ignored or identifier == rule.selected:
        return None
    status = "not the"
    if identifier in rule.preview | rule.deprecated:
        status = "a preview" if identifier in rule.preview else "a deprecated"
    return f"{identifier} is {status} {family} runtime; use {rule.selected}, the selected {family} runtime"


def _resource_runtimes(resource: Mapping[str, object]) -> list[object]:
    properties = resource.get("Properties")
    if not isinstance(properties, dict):
        return []
    if resource.get("Type") == FUNCTION:
        return [properties["Runtime"]] if "Runtime" in properties else []
    if resource.get("Type") == LAYER:
        runtimes = properties.get("CompatibleRuntimes")
        return list(runtimes) if isinstance(runtimes, list) else []
    return []


def template_findings(template: Path, rules: Mapping[str, FamilyRule]) -> list[str]:
    """Check the Lambda runtimes of one synthesized template.

    A runtime that is not a literal string (a reference or a parameter) is left alone.

    Returns:
        One line per finding: the rule, the template, the logical id and why.

    """
    raw: object = json.loads(template.read_text(encoding="utf-8"))
    resources = raw.get("Resources") if isinstance(raw, dict) else None
    items = resources.items() if isinstance(resources, dict) else []
    found = [
        (logical_id, runtime_problem(runtime, rules))
        for logical_id, resource in items
        if isinstance(resource, dict)
        for runtime in _resource_runtimes(resource)
        if isinstance(runtime, str)
    ]
    return [f"ERROR {RULE} {template.name} {logical_id}: {problem}" for logical_id, problem in found if problem]


def findings(assembly: Path, repo: Path) -> list[str]:
    """Check every template of a cloud assembly, nested assemblies included.

    Returns:
        One line per finding.

    """
    rules = load_rules(repo)
    templates = sorted(assembly.rglob("*.template.json"))
    return [line for template in templates for line in template_findings(template, rules)]
