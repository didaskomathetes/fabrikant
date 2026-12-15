"""The registry of environment variables (``fabrikant.config.ENV_VARS``, #105) matches the code.

What this can't see: names assembled from anything but a literal ``FABRIKANT_`` prefix, a new ending under an
existing prefix (``FABRIKANT_LLM_<NAME>_…``), variables read by step plugins or specs, and variables that don't
start with ``FABRIKANT_`` (e.g. ``GITHUB_TOKEN``). Descriptions and most defaults are not compared with the code.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from fabrikant import config, egress, oidc, sandbox

REPO = Path(__file__).resolve().parents[1]
PYTHON_ROOTS = (REPO / "src" / "fabrikant", REPO / "scripts")
# Files whose `$FABRIKANT_…` are read from the environment.
TEXT_FILES = [
    *(REPO / "scripts").glob("*.sh"),
    *(REPO / "src" / "fabrikant" / "templates").glob("*.yaml"),
    *(p for p in (REPO / "deploy").rglob("*") if p.is_file()),
    REPO / "Dockerfile",
]
SHELL_LOCALS = {"FABRIKANT_DIR"}  # variables a script sets for itself
NAME = re.compile(r"FABRIKANT_[A-Z0-9_]*[A-Z0-9]")
PREFIX = re.compile(r"FABRIKANT_([A-Z0-9]+_)*")


def python_references(source: str) -> tuple[set[str], set[str]]:
    """``(names, prefixes)``: string literals that are a variable name, or the start of one."""
    names, prefixes = set(), set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if NAME.fullmatch(node.value):
                names.add(node.value)
            elif PREFIX.fullmatch(node.value):
                prefixes.add(node.value)
    return names, prefixes


#: Heading in config.py where the registry starts.
REGISTRY_MARKER = "# --- Registry of environment variables"

#: Removed variables the code still reads on purpose (never accepted, only rejected with a hint):
#: ``FABRIKANT_RUN_STORE`` and ``FABRIKANT_SESSIONLOG`` are read by ``config.reject_run_store_env`` (#62).
REMOVED_READ_ON_PURPOSE = set(config.REMOVED_RUN_STORE_ENVS)


@pytest.fixture(scope="module")
def _code_references() -> tuple[set[str], set[str]]:
    """The source scan once per module: it reads every Python/shell/YAML file, which dominates the file's runtime."""
    return code_references()


def code_references() -> tuple[set[str], set[str]]:
    names: set[str] = set()
    prefixes: set[str] = set()
    for root in PYTHON_ROOTS:
        for path in root.rglob("*.py"):
            if "messages" in path.parts:  # translated prose
                continue
            source = path.read_text(encoding="utf-8")
            if path == REPO / "src" / "fabrikant" / "config.py":
                assert REGISTRY_MARKER in source, "the registry's own names would count as reads"
                source = source.split(REGISTRY_MARKER)[0]
            found, starts = python_references(source)
            names |= found
            prefixes |= starts
    for path in TEXT_FILES:
        names |= (
            set(re.findall(r"\$\{?(FABRIKANT_[A-Z0-9_]*[A-Z0-9])", path.read_text(encoding="utf-8"))) - SHELL_LOCALS
        )
    return names, prefixes


def unregistered(names: set[str], prefixes: set[str]) -> list[str]:
    """Names without a registry entry, and name prefixes no entry starts with."""
    names = names - REMOVED_READ_ON_PURPOSE
    missing = [name for name in names if config.find_env_var(name) is None]
    missing += [p for p in prefixes if p != "FABRIKANT_" and not any(v.name.startswith(p) for v in config.ENV_VARS)]
    return sorted(missing)


def test_every_variable_the_code_reads_is_registered(_code_references):
    assert unregistered(*_code_references) == [], "add them to ENV_VARS in fabrikant/config.py"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('os.environ.get("FABRIKANT_NEW_SETTING")', ["FABRIKANT_NEW_SETTING"]),
        ('os.environ.get(f"FABRIKANT_NEW_{kind}")', ["FABRIKANT_NEW_"]),
        ('os.environ.get(f"FABRIKANT_LLM_{name}_URL"); os.environ.get("FABRIKANT_HOME")', []),
    ],
)
def test_the_check_notices_an_unregistered_variable(source, expected):
    assert unregistered(*python_references(source)) == expected


def test_no_entry_is_left_over(_code_references):
    """Every entry is still read somewhere. Not checked for names under a prefix the code builds names from
    (families, sandbox and OIDC settings): a removed one of those goes unnoticed."""
    names, prefixes = _code_references
    stale = [
        v.name
        for v in config.ENV_VARS
        if v.name not in names and not any(v.name.startswith(p) for p in prefixes if p != "FABRIKANT_")
    ]
    assert stale == []


def test_every_oidc_setting_is_registered():
    """Their names are built from a prefix, which the scan can't resolve."""
    registered = {v.name for v in config.ENV_VARS}
    assert {f"FABRIKANT_OIDC_{key}" for key in oidc._ENV_KEYS} <= registered


def test_names_are_unique_and_families_match_concrete_names():
    names = [v.name for v in config.ENV_VARS]
    assert len(names) == len(set(names))
    family = config.find_env_var("FABRIKANT_LLM_LLAMA_CPP_KEY")
    assert family is not None and family.name == "FABRIKANT_LLM_<NAME>_KEY" and family.secret
    exact = config.find_env_var("FABRIKANT_LLM_KEY")
    assert exact is not None and exact.name == "FABRIKANT_LLM_KEY"
    assert config.find_env_var("FABRIKANT_UNKNOWN") is None


def test_credentials_are_marked_secret():
    unmarked = [v.name for v in config.ENV_VARS if re.search(r"(TOKEN|KEY|SECRET|PASSWORD)$", v.name) and not v.secret]
    assert unmarked == []


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("FABRIKANT_PORT", config.DEFAULT_PORT),
        ("FABRIKANT_HOST", config.DEFAULT_HOST),
        ("FABRIKANT_WORKERS", config.DEFAULT_WORKERS),
        ("FABRIKANT_LAUNCHER", config.DEFAULT_LAUNCHER),
        ("FABRIKANT_EGRESS_PORT", egress.DEFAULT_PORT),
        ("FABRIKANT_EGRESS_MAX_CLIENTS", egress.DEFAULT_MAX_CLIENTS),
        ("FABRIKANT_EGRESS_IDLE_TIMEOUT", egress.DEFAULT_IDLE_TIMEOUT),
        ("FABRIKANT_SANDBOX_IMAGE", sandbox.DEFAULT_IMAGE),
        ("FABRIKANT_SANDBOX_MEMORY", sandbox.DEFAULT_MEMORY),
        ("FABRIKANT_SANDBOX_CPUS", sandbox.DEFAULT_CPUS),
        ("FABRIKANT_SANDBOX_PIDS_LIMIT", sandbox.DEFAULT_PIDS_LIMIT),
        ("FABRIKANT_SANDBOX_NETWORK", sandbox.DEFAULT_NETWORK),
        ("FABRIKANT_SANDBOX_WORK_SIZE", sandbox.DEFAULT_WORK_SIZE),
    ],
)
def test_documented_defaults_match_the_code(name, value):
    entry = config.find_env_var(name)
    assert entry is not None and entry.default == f"`{value}`"


def test_env_example_names_every_operator_setting():
    example = (REPO / "fabrikant.env.example").read_text(encoding="utf-8")
    named = set(re.findall(r"FABRIKANT_[A-Z0-9_]+", example))
    missing = [v.name for v in config.ENV_VARS if not v.internal and "<NAME>" not in v.name and v.name not in named]
    assert missing == []
