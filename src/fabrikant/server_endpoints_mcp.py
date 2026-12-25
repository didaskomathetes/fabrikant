"""Compatibility alias for :mod:`fabrikant.server.endpoints_mcp`."""

from __future__ import annotations

import sys

from .server import endpoints_mcp as _module

sys.modules[__name__] = _module
