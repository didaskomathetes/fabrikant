"""Compatibility alias for :mod:`fabrikant.retry.triggers`."""

from __future__ import annotations

import importlib
import sys
from collections.abc import Callable
from typing import Any

sys.modules[__name__] = importlib.import_module("fabrikant.retry.triggers")

#: Type-checker surface: the alias serves the attributes of the target module.
__getattr__: Callable[[str], Any]
