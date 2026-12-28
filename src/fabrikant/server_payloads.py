"""Compatibility alias for :mod:`fabrikant.server.payloads`."""

from __future__ import annotations

import sys

from .server import payloads as _module

sys.modules[__name__] = _module
