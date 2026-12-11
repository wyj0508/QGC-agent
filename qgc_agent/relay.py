"""Compatibility import. Implementation lives in qgc_agent.transport.relay."""

import sys

from .transport import relay as _implementation

sys.modules[__name__] = _implementation
