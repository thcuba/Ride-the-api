"""Neutrality guards for ``core/``.

The engine must work for any device family whose traffic can be deciphered. A family is
onboarded with data (a profile, learned patterns) or with a connector/adapter outside the
engine, never by teaching ``core/`` a vendor name or by importing the adapter package from
the engine.

Two checks enforce that, both with a **shrink-only** allow-list:

* **Vendor names in executable code.** Non-docstring identifiers, attributes and string
  constants in ``core/**/*.py`` (outside ``core/connectors/``, which by design owns the
  families it speaks to) must not name a vendor. Comments and docstrings may mention
  vendors as history or attribution — they do not execute.
* **Import boundary.** ``core/`` may import ``adapters.base`` / ``adapters.base.models``
  (the shared neutral vocabulary) and nothing else from ``adapters``, except the known
  lazy entry points listed below.

An entry that is no longer needed must be removed: the lists are meant to shrink to
nothing, and a stale entry fails the test just as a new offender does.
"""

from __future__ import annotations

import ast
import functools
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

REPO_ROOT = Path(__file__).resolve().parents[1]
CORE_DIR = REPO_ROOT / "core"

#: Connector implementations are where a device family is allowed to be named: a connector
#: knows the family it talks to, the core does not.
CONNECTOR_AREA = "core/connectors/"

_VENDOR_WORD = r"(?:dreame|haier|haismart|hisense|midea|mova|shelly)"
_VENDOR_IN_TEXT = re.compile(rf"(?<![A-Za-z0-9]){_VENDOR_WORD}(?![A-Za-z0-9])", re.IGNORECASE)
_VENDOR_TOKEN = re.compile(_VENDOR_WORD, re.IGNORECASE)

#: Executable vendor names that still exist in ``core/``. Each carries a tracking note; the
#: list may only lose entries.
EXECUTABLE_VENDOR_EXCEPTIONS: dict[str, str] = {
    "core/cloud_api.py": (
        "Dreame cloud HTTP emulation: the OAuth/IoT route prefixes and the command-prefix "
        "check are wire paths the device itself sends. Tracked for the generic cloud-route "
        "config; until then it is the one named exception in executable core code."
    ),
}

#: The only pieces of ``adapters`` the engine may import: the shared, vendor-neutral base.
NEUTRAL_ADAPTER_IMPORTS = frozenset({"adapters.base", "adapters.base.models"})

#: Non-base imports of ``adapters`` still made from ``core/``, by file. Shrink-only.
ADAPTER_IMPORT_EXCEPTIONS: dict[str, str] = {
    "core/server.py": (
        "``from adapters import get_registered_registry`` at module level: the process "
        "entrypoint hands the proxy/router the populated adapter registry."
    ),
    "core/dns_server.py": (
        "Lazy ``from adapters import register_all_adapters`` inside ``_adapter_hostnames`` "
        "(cached, wrapped in try/except, falls back to configured names): adapters declare "
        "which hostnames they claim."
    ),
    "core/protocol_servers/__init__.py": (
        "Lazy ``from adapters import STANDARD_PROTOCOL_DEFINITIONS`` inside "
        "``register_standard_plugins``: server plugins are registered from the same "
        "protocol definitions the adapters package exposes."
    ),
}

_VENDOR_CONNECTOR_MODULES = (
    "core.connectors.midea",
    "core.connectors.mova",
    "core.connectors.homeassistant",
)


def _string_annotation_or_docstring_parents(tree: ast.AST) -> set[int]:
    """Return ids of string constants that are docstrings (not executable)."""
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                docstrings.add(id(body[0].value))
    return docstrings


def _relative(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def _core_sources(include_connectors: bool = True) -> list[Path]:
    files = sorted(CORE_DIR.rglob("*.py"))
    if include_connectors:
        return files
    return [path for path in files if not _relative(path).startswith(CONNECTOR_AREA)]


_NAMED_FIELDS: tuple[tuple[type[ast.AST], tuple[str, ...]], ...] = (
    (ast.Name, ("id",)),
    (ast.Attribute, ("attr",)),
    (ast.arg, ("arg",)),
    (ast.keyword, ("arg",)),
    (ast.alias, ("name", "asname")),
    (ast.FunctionDef, ("name",)),
    (ast.AsyncFunctionDef, ("name",)),
    (ast.ClassDef, ("name",)),
    (ast.ExceptHandler, ("name",)),
)


def _executable_names(node: ast.AST) -> list[str]:
    """Strings that occupy an executable position in ``node`` (never a docstring)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.Global | ast.Nonlocal):
        return list(node.names)
    names: list[str] = []
    for node_type, fields in _NAMED_FIELDS:
        if isinstance(node, node_type):
            for field in fields:
                value = getattr(node, field, None)
                if isinstance(value, str) and value:
                    names.append(value)
    return names


def _executable_vendor_hits(path: Path) -> list[tuple[int, str]]:
    """Vendor tokens in executable positions of one module: (line, token)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    docstrings = _string_annotation_or_docstring_parents(tree)
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and id(node) in docstrings:
            continue
        for text in _executable_names(node):
            for match in _VENDOR_TOKEN.finditer(text):
                hits.append((node.lineno, match.group(0).lower()))
    return hits


@functools.cache
def _executable_vendor_inventory() -> dict[str, list[tuple[int, str]]]:
    inventory: dict[str, list[tuple[int, str]]] = {}
    for path in _core_sources(include_connectors=False):
        hits = _executable_vendor_hits(path)
        if hits:
            inventory[_relative(path)] = hits
    return inventory


def _imported_modules(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imported: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imported.append((node.lineno, node.module))
    return imported


def _adapter_imports(path: Path) -> list[tuple[int, str]]:
    return [
        (lineno, module)
        for lineno, module in _imported_modules(path)
        if module == "adapters" or module.startswith("adapters.")
    ]


@functools.cache
def _adapter_import_inventory() -> dict[str, list[tuple[int, str]]]:
    inventory: dict[str, list[tuple[int, str]]] = {}
    for path in _core_sources():
        violations = [
            (lineno, module)
            for lineno, module in _adapter_imports(path)
            if module not in NEUTRAL_ADAPTER_IMPORTS
        ]
        if violations:
            inventory[_relative(path)] = violations
    return inventory


def _joined(hits: Iterable[tuple[int, str]]) -> str:
    return ", ".join(f"line {lineno}: {token}" for lineno, token in sorted(set(hits)))


def test_core_executable_code_names_no_vendor_outside_connectors():
    inventory = _executable_vendor_inventory()
    new = sorted(path for path in inventory if path not in EXECUTABLE_VENDOR_EXCEPTIONS)
    details = "\n".join(f"  {path}: {_joined(inventory[path])}" for path in new)
    assert not new, (
        "core/ executable code names a device family outside core/connectors/.\n"
        "Move the name into the connector/adapter or into data (profile, config).\n"
        f"New offenders:\n{details}"
    )


def test_executable_vendor_exception_list_only_shrinks():
    inventory = _executable_vendor_inventory()
    stale = sorted(path for path in EXECUTABLE_VENDOR_EXCEPTIONS if path not in inventory)
    assert not stale, (
        "these entries no longer have executable vendor names in core/ and must be removed "
        f"from EXECUTABLE_VENDOR_EXCEPTIONS: {stale}"
    )


def test_core_default_config_is_vendor_neutral():
    from core.config import Config  # noqa: PLC0415

    dumped = Config().model_dump_json()
    tokens = sorted({match.group(0).lower() for match in _VENDOR_IN_TEXT.finditer(dumped)})
    assert not tokens, f"default Config() mentions device families: {tokens}"


def test_core_imports_only_neutral_adapters_modules():
    inventory = _adapter_import_inventory()
    new = sorted(path for path in inventory if path not in ADAPTER_IMPORT_EXCEPTIONS)
    details = "\n".join(f"  {path}: {_joined(inventory[path])}" for path in new)
    assert not new, (
        "core/ imports adapters beyond the neutral base (adapters.base / adapters.base.models).\n"
        "An adapter family is a plugin, not something the engine may depend on; if the import "
        "is a deliberate lazy entry point, add it to ADAPTER_IMPORT_EXCEPTIONS with a reason.\n"
        f"New offenders:\n{details}"
    )


def test_adapter_import_exception_list_only_shrinks():
    inventory = _adapter_import_inventory()
    stale = sorted(path for path in ADAPTER_IMPORT_EXCEPTIONS if path not in inventory)
    assert not stale, (
        "these entries no longer import adapters in core/ and must be removed from "
        f"ADAPTER_IMPORT_EXCEPTIONS: {stale}"
    )


_PROBE = """
import sys

import core.config  # noqa: F401
import core.connectors  # noqa: F401

forbidden = {forbidden_prefixes!r}
loaded = [
    name
    for name in sorted(sys.modules)
    if name == "adapters" or name.startswith(forbidden)
]
print("\\n".join(loaded))
"""


def test_importing_config_and_connector_core_loads_no_vendor_module():
    forbidden_prefixes = ("adapters.", *_VENDOR_CONNECTOR_MODULES)
    script = _PROBE.replace("{forbidden_prefixes!r}", repr(forbidden_prefixes))
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    loaded = [line for line in completed.stdout.splitlines() if line.strip()]
    assert not loaded, (
        f"importing the neutral config/connectors entry points loaded {loaded}: the core "
        "surface must stay independent of adapters and vendor connector modules"
    )
