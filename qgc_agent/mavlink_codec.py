"""Compatibility import. Implementation lives in qgc_agent.protocol.mavlink_codec."""

import sys

from .protocol import mavlink_codec as _implementation

sys.modules[__name__] = _implementation
