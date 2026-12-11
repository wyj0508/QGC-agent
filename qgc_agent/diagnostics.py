"""Compatibility import. Implementation lives in qgc_agent.operations.diagnostics."""

import sys

from .operations import diagnostics as _implementation

sys.modules[__name__] = _implementation
