"""Compatibility import. Implementation lives in qgc_agent.operations.sim."""

import sys

from .operations import sim as _implementation

sys.modules[__name__] = _implementation
