"""Compatibility alias for :mod:`fabrikant.server.streaming`."""

from __future__ import annotations

import sys

from .server import streaming as _module

sys.modules[__name__] = _module
