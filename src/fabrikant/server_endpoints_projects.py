"""Compatibility alias for :mod:`fabrikant.server.endpoints_projects`."""

from __future__ import annotations

import sys

from .server import endpoints_projects as _module

sys.modules[__name__] = _module
