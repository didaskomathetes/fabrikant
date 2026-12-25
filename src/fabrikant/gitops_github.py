"""Compatibility alias for :mod:`fabrikant.gitops.github`."""

from __future__ import annotations

import importlib
import sys
from collections.abc import Callable
from typing import Any

sys.modules[__name__] = importlib.import_module("fabrikant.gitops.github")

#: Type-checker surface: the alias serves the attributes of the target module.
__getattr__: Callable[[str], Any]
