"""Runtime pin values live only in pyproject (and the resolved lockfile)."""

from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

_VERSION_LITERAL = re.compile(r"\d+(?:\.\d+){1,3}(?:[a-zA-Z0-9.+_-]*)?")

ROOT = Path(__file__).resolve().parents[1]

ALLOWED_FILE_NAMES = {"pyproject.toml", "uv.lock"}
REVIEWED_SDK_CONSTRAINT = Path(".github/ci/sdk-constraints.txt")
SCAN_DIRECTORIES = ("src", "tests", "scripts", "docs", ".github")
SCAN_ROOT_FILES = ("README.md", "renovate.json", "DEPENDENCY_LICENSES.md")


def _declared_runtime_requirements() -> dict[str, Requirement]:
    """Read runtime SDK requirements declared in project metadata."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]
    requirements: dict[str, Requirement] = {}
    for raw in project["dependencies"]:
        requirement = Requirement(raw)
        if canonicalize_name(requirement.name) != "medre":
            requirements[canonicalize_name(requirement.name)] = requirement
    assert requirements and all(
        requirement.specifier for requirement in requirements.values()
    ), "runtime SDK constraints must be declared"
    return requirements


def _declared_runtime_pins() -> dict[str, list[str]]:
    """Read compatibility bounds from project metadata."""
    return {
        requirement.name: [spec.version for spec in requirement.specifier]
        for requirement in _declared_runtime_requirements().values()
    }


def _reviewed_constraint_lines() -> tuple[set[int], list[str]]:
    """Validate exact declared SDK pins in the reviewed CI constraint file."""
    path = ROOT / REVIEWED_SDK_CONSTRAINT
    if not path.is_file():
        return set(), []
    declared = _declared_runtime_requirements()
    allowed_lines: set[int] = set()
    offenders: list[str] = []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    for line_number, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            constraint = Requirement(line)
        except InvalidRequirement:
            offenders.append(
                f"{REVIEWED_SDK_CONSTRAINT}:{line_number}: invalid constraint {line!r}"
            )
            continue
        requirement = declared.get(canonicalize_name(constraint.name))
        if requirement is None:
            offenders.append(
                f"{REVIEWED_SDK_CONSTRAINT}:{line_number}: unexpected package {constraint.name}"
            )
            continue
        specs = list(constraint.specifier)
        if len(specs) != 1 or specs[0].operator != "==":
            offenders.append(
                f"{REVIEWED_SDK_CONSTRAINT}:{line_number}: {constraint.name} must pin one exact version"
            )
            continue
        if specs[0].version not in requirement.specifier:
            offenders.append(
                f"{REVIEWED_SDK_CONSTRAINT}:{line_number}: {constraint.name} "
                f"{specs[0].version} is outside the declared supported range"
            )
            continue
        allowed_lines.add(line_number)
    return allowed_lines, offenders


def _scanned_files() -> list[Path]:
    files = [ROOT / name for name in SCAN_ROOT_FILES]
    for directory in SCAN_DIRECTORIES:
        base = ROOT / directory
        if not base.is_dir():
            continue
        files.extend(path for path in base.rglob("*") if path.is_file())
    return files


def test_runtime_pin_values_stay_out_of_secondary_files():
    """A version-only dependency bump stays confined to the declared pins."""
    patterns = {
        name: re.compile(
            rf"{re.escape(name)}(?:\[[^\]]*\])?(?:\s*(?:===|==|>=|<=|~=|!=|>|<|@)\s*|\s+)"
            rf"(?:{'|'.join(re.escape(value) for value in values)})(?![\w+-]|\.[a-zA-Z0-9])"
        )
        for name, values in _declared_runtime_pins().items()
    }
    offenders: list[str] = []
    reviewed_lines, constraint_offenders = _reviewed_constraint_lines()
    offenders.extend(constraint_offenders)
    for path in _scanned_files():
        relative = path.relative_to(ROOT)
        if path.name in ALLOWED_FILE_NAMES:
            continue
        if "changes" in relative.parts or "__pycache__" in relative.parts:
            continue
        if any(part.endswith(".egg-info") for part in relative.parts):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if relative == REVIEWED_SDK_CONSTRAINT:
            text = "\n".join(
                line
                for line_number, line in enumerate(text.splitlines(), start=1)
                if line_number not in reviewed_lines
            )
        offenders.extend(
            f"{relative} mentions {name}"
            for name, pattern in patterns.items()
            if pattern.search(text)
        )
    assert not offenders, offenders


def _version_literal_comparisons(source: str) -> list[int]:
    """Find equality checks between installed-version queries and literal pins."""
    tree = ast.parse(source)
    hits: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare) or not any(
            isinstance(op, (ast.Eq, ast.NotEq)) for op in node.ops
        ):
            continue
        operands = (node.left, *node.comparators)
        version_query = any(
            isinstance(value, ast.Call)
            and (
                isinstance(value.func, ast.Name)
                and value.func.id == "version"
                or isinstance(value.func, ast.Attribute)
                and value.func.attr == "version"
            )
            for value in operands
        )
        literal_pin = any(
            isinstance(value, ast.Constant)
            and isinstance(value.value, str)
            and _VERSION_LITERAL.fullmatch(value.value)
            for value in operands
        )
        if version_query and literal_pin:
            hits.append(node.lineno)
    return hits


def test_version_literal_guard_detects_assertion_forms():
    for source in (
        'assert version("simplex-chat") == "7.0.2"',
        'assert "7.0.2" == version("simplex-chat")',
        'assert metadata.version("simplex-chat") != "7.0.2"',
    ):
        assert _version_literal_comparisons(source) == [1]
    assert not _version_literal_comparisons(
        'assert version("simplex-chat") == expected_version'
    )


def test_installed_version_assertions_follow_declared_pins():
    offenders = []
    for path in _scanned_files():
        relative = path.relative_to(ROOT)
        if path.suffix != ".py" or "__pycache__" in relative.parts:
            continue
        if any(part.endswith(".egg-info") for part in relative.parts):
            continue
        offenders.extend(
            f"{relative}:{line}"
            for line in _version_literal_comparisons(path.read_text(encoding="utf-8"))
        )
    assert not offenders, offenders
