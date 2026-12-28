"""Compatibility alias for :mod:`fabrikant.server.handler_base`."""

from __future__ import annotations

import sys

from .server import handler_base as _module

sys.modules[__name__] = _module
