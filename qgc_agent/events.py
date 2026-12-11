"""Compatibility import. Implementation lives in qgc_agent.protocol.events."""

import sys

from .protocol import events as _implementation

sys.modules[__name__] = _implementation
