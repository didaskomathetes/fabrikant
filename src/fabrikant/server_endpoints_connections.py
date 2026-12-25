"""Compatibility alias for :mod:`fabrikant.server.endpoints_connections`."""

from __future__ import annotations

import sys

from .server import endpoints_connections as _module

sys.modules[__name__] = _module
