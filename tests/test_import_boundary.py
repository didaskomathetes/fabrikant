"""Import boundary between the core and the sandbox runtime adapters (ADR 0075 decisions 7 and 12.5).

The core never imports an adapter package or the Kubernetes library, and never reads the variable that
selects the adapter: the registry (``fabrikant.execution.registry``) names adapters by string and loads
them lazily. Checked twice: statically over every import statement (also the ones inside functions) and
by importing every core module in a fresh interpreter.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

import fabrikant
from fabrikant.execution import registry

SRC = Path(fabrikant.__file__).parent
PACKAGE = "fabrikant"
# Adapter modules and packages (dotted, relative to the package). Only they and the registry may name them.
ADAPTERS = ("k8s", "execution.docker", "execution.host")
# Third-party libraries only an adapter may use.
ADAPTER_LIBRARIES = ("kubernetes",)
REGISTRY = "execution.registry"
# Modules that may name the selecting variable: the registry reads it, config documents it (ENV_VARS).
RUNTIME_VAR_READERS = (REGISTRY, "config")


def _module(path: Path) -> str:
    rel = path.relative_to(SRC).with_suffix("")
    parts = rel.parts[:-1] if rel.name == "__init__" else rel.parts
    return ".".join(parts)


def _within(module: str, prefixes: tuple[str, ...]) -> bool:
    return any(module == p or module.startswith(p + ".") for p in prefixes)


def _core_files() -> list[tuple[str, Path]]:
    files = [(_module(p), p) for p in sorted(SRC.rglob("*.py"))]
    return [(m, p) for m, p in files if not _within(m, ADAPTERS)]


def _imported(module: str, path: Path, tree: ast.AST) -> set[str]:
    """Absolute names imported by ``module`` (relative imports resolved), for ``fabrikant.*`` relative to the package."""
    package = module.split(".") if path.name == "__init__.py" else module.split(".")[:-1]
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: len(package) - (node.level - 1)] if node.level > 1 else package
                target = ".".join([PACKAGE, *base, *([node.module] if node.module else [])])
            else:
                target = node.module or ""
            names.add(target)
            names.update(f"{target}.{alias.name}" for alias in node.names)
    return names


def _violations(module: str, names: set[str]) -> list[str]:
    bad = []
    for name in sorted(names):
        inner = name.removeprefix(f"{PACKAGE}.") if name.startswith(f"{PACKAGE}.") else None
        if inner is not None and _within(inner, ADAPTERS):
            bad.append(f"{module} imports {name}")
        if _within(name, ADAPTER_LIBRARIES):
            bad.append(f"{module} imports {name}")
    return bad


@pytest.fixture(scope="module")
def _imports():
    """Every core module's absolute imports, parsed once per module: the static checks below share the result."""
    return {m: _imported(m, p, ast.parse(p.read_text(), str(p))) for m, p in _core_files()}


def test_core_does_not_import_adapters_or_their_libraries(_imports):
    offenders = []
    for module, names in _imports.items():
        if module == REGISTRY:
            continue
        offenders += _violations(module, names)
    assert offenders == []


def test_the_registry_names_adapters_only_as_strings():
    path = SRC / "execution" / "registry.py"
    assert _violations(REGISTRY, _imported(REGISTRY, path, ast.parse(path.read_text()))) == []


def test_no_core_module_reads_the_runtime_variable():
    readers = [m for m, p in _core_files() if registry.RUNTIME_VAR in p.read_text()]
    assert sorted(readers) == sorted(RUNTIME_VAR_READERS)


def test_checker_catches_a_violation(tmp_path):
    """The static check itself: a lazy relative import of an adapter and the library are both found."""
    source = "def f():\n    from ..k8s import runtime\n    import kubernetes.client\n"
    path = tmp_path / "steps" / "x.py"
    names = _imported("steps.x", path, ast.parse(source))
    assert _violations("steps.x", names) == [
        "steps.x imports fabrikant.k8s",
        "steps.x imports fabrikant.k8s.runtime",
        "steps.x imports kubernetes.client",
    ]


_IMPORT_ALL = """
import importlib, json, sys
mods = json.loads(sys.argv[1])
for m in mods:
    importlib.import_module(m)
print(json.dumps(sorted(sys.modules)))
"""


def test_importing_the_whole_core_loads_no_adapter(tmp_path):
    """Transitive imports too: a fresh interpreter imports every core module, then no adapter is loaded."""
    # Not importable as modules: the CLI entry point runs on import, migrations and helper scripts are
    # loaded by alembic and run by path.
    skip = ("__main__", "migrations", "scripts")
    mods = [f"{PACKAGE}.{m}" if m else PACKAGE for m, _ in _core_files() if not set(m.split(".")) & set(skip)]
    # The child starts with a bare environment (nothing inherited); HOME must exist because the core
    # resolves its home on import (``fabrikant.config``).
    proc = subprocess.run(
        [sys.executable, "-c", _IMPORT_ALL, json.dumps(mods)],
        capture_output=True,
        text=True,
        env={"FABRIKANT_NO_ENV_FILE": "1", "HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )
    assert proc.returncode == 0, f"import child failed ({proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
    loaded = json.loads(proc.stdout.strip().splitlines()[-1])
    adapters = [f"{PACKAGE}.{a}" for a in ADAPTERS] + list(ADAPTER_LIBRARIES)
    assert [m for m in loaded if _within(m, tuple(adapters))] == []
