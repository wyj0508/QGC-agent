"""Compatibility import. Implementation lives in qgc_agent.protocol.rules."""

import sys

from .protocol import rules as _implementation

sys.modules[__name__] = _implementation
