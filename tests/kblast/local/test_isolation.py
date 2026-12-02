"""Import isolation between the Local BLAST package and the NCBI retrieval modules.

``kblast.local`` must not import the NCBI modules, the application module, another suite
tool or a network module, and no module outside ``kblast.local`` except ``kblast.app`` may
import ``kblast.local``. The check reads source with ``ast``; nothing is imported.
"""

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[3] / "src"
LOCAL = SRC / "kblast" / "local"
NCBI_MODULES = (
    "ncbi", "network", "pipeline", "service", "parsers", "sequence", "export", "preview",
    "lifecycle", "storage", "models", "config",
)
BRIDGE = "kblast.app"
# Absolute module names ``kblast.local`` may not import, exactly or as a parent package.
FORBIDDEN = (
    *(f"kblast.{name}" for name in NCBI_MODULES),
    BRIDGE,
    "requests", "urllib", "http", "socket", "kannotate", "kmatch", "kstack",
)
DYNAMIC_IMPORTERS = ("import_module", "__import__")


def module_name(path: Path) -> str:
    parts = list(path.relative_to(SRC).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def package_of(module: str, is_package: bool) -> str:
    return module if is_package else module.rpartition(".")[0]


def resolve(name: str, level: int, package: str) -> str:
    """Absolute name of ``from <level dots><name> import ...`` seen inside ``package``."""
    if level == 0:
        return name
    base = package.split(".")
    base = base[: len(base) - (level - 1)]
    return ".".join([*base, name] if name else base)


def imports(source: str, module: str, is_package: bool = False) -> set[str]:
    """Every absolute module name a source file may import, including each name of a
    ``from`` import (it can be a submodule) and constant-string dynamic imports."""
    package = package_of(module, is_package)
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            origin = resolve(node.module or "", node.level, package)
            found.add(origin)
            found.update(f"{origin}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Call):
            function = node.func
            name = getattr(function, "attr", None) or getattr(function, "id", "")
            first = node.args[0] if node.args else None
            if (
                name in DYNAMIC_IMPORTERS
                and isinstance(first, ast.Constant)
                and isinstance(first.value, str)
            ):
                text = first.value
                dots = len(text) - len(text.lstrip("."))
                found.add(resolve(text.lstrip("."), dots, package))
    return found


def matches(name: str, targets) -> bool:
    return any(name == target or name.startswith(target + ".") for target in targets)


def forbidden_imports(source: str, module: str, is_package: bool = False) -> set[str]:
    return {name for name in imports(source, module, is_package) if matches(name, FORBIDDEN)}


def imports_local(source: str, module: str, is_package: bool = False) -> bool:
    return any(matches(name, ("kblast.local",)) for name in imports(source, module, is_package))


def sources(root: Path):
    for path in sorted(root.rglob("*.py")):
        yield path, module_name(path), path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "line",
    [
        "import requests",
        "import urllib.parse",
        "from urllib import parse",
        "from http import HTTPStatus",
        "import http.client as client",
        "import socket",
        "from socket import create_connection",
        "import kannotate",
        "from kmatch import config",
        "import kstack.cli",
        "import kblast.models",
        "from kblast import models",
        "from kblast.models import Run",
        "from kblast.ncbi import NCBIClient",
        "from .. import models",
        "from ..models import Run",
        "from .. import network, pipeline",
        "from ..service import RunManager",
        "from ..export import export_bundle",
        "from ..app import create_app",
        "import kblast.app",
        "import importlib\nimportlib.import_module('kblast.storage')",
        "import importlib\nimportlib.import_module('..config', __package__)",
        "__import__('socket')",
        "def late():\n    import kblast.lifecycle",
        "try:\n    from ..preview import context_preview\nexcept ImportError:\n    pass",
    ],
)
def test_the_check_catches_each_forbidden_form(line):
    assert forbidden_imports(line, "kblast.local.engine")


@pytest.mark.parametrize(
    "line",
    [
        "from .models import Dataset",
        "from . import models",
        "from kblast.local.models import Dataset",
        "import kblast.local.models",
        "from .. import __version__",
        "from kbiosuite import resource_client",
        "from kbiosuite.version import __version__",
        "import sqlite3, subprocess, ctypes, fcntl, gzip, json, threading",
        "from flask import Blueprint",
        "import socketserver_like_name",
        "import httpx_like_name",
        "import importlib\nimportlib.import_module('.models', __package__)",
    ],
)
def test_the_check_allows_local_and_neutral_imports(line):
    assert not forbidden_imports(line, "kblast.local.engine")


def test_relative_imports_resolve_from_packages_and_modules():
    assert resolve("models", 1, "kblast.local") == "kblast.local.models"
    assert resolve("models", 2, "kblast.local") == "kblast.models"
    assert resolve("", 2, "kblast.local") == "kblast"
    # ``from . import models`` inside the package initializer is the Local model.
    assert not forbidden_imports("from . import models", "kblast.local", is_package=True)
    assert forbidden_imports("from .. import models", "kblast.local", is_package=True)
    assert imports_local("from . import local", "kblast", is_package=True)
    assert imports_local("from .local import routes", "kblast.app")
    assert imports_local("from .local.session import LocalSession", "kblast.service")
    assert imports_local("import kblast.local.models", "kannotate.gui")
    assert imports_local("from kblast import local", "kmatch.gui")
    assert not imports_local("from .models import Run", "kblast.service")
    assert not imports_local("import kblast.locale_like_name", "kblast.service")


def test_local_package_imports_no_ncbi_network_or_other_tool_module():
    checked, problems = 0, []
    for path, module, source in sources(LOCAL):
        checked += 1
        for name in sorted(forbidden_imports(source, module, path.name == "__init__.py")):
            problems.append(f"{path.relative_to(SRC)} imports {name}")
    assert checked >= 14  # the package is present and was actually scanned
    assert not problems, "\n".join(problems)


def test_only_the_application_module_bridges_to_the_local_package():
    for name in NCBI_MODULES:
        assert (SRC / "kblast" / f"{name}.py").is_file(), f"NCBI module list is stale: {name}"
    importers = set()
    for path, module, source in sources(SRC):
        if path.is_relative_to(LOCAL):
            continue
        if imports_local(source, module, path.name == "__init__.py"):
            importers.add(module)
    assert importers <= {BRIDGE}, f"only {BRIDGE} may import kblast.local: {sorted(importers)}"
