"""Compatibility alias for :mod:`fabrikant.server.endpoints_runs`."""

from __future__ import annotations

import sys

from .server import endpoints_runs as _module

sys.modules[__name__] = _module
