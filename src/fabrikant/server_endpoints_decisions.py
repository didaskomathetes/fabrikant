"""Compatibility alias for :mod:`fabrikant.server.endpoints_decisions`."""

from __future__ import annotations

import sys

from .server import endpoints_decisions as _module

sys.modules[__name__] = _module
