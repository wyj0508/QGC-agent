"""Compatibility import. Implementation lives in qgc_agent.perception.telemetry."""

import sys

from .perception import telemetry as _implementation

sys.modules[__name__] = _implementation
