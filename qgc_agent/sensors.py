"""Compatibility import. Implementation lives in qgc_agent.perception.sensors."""

import sys

from .perception import sensors as _implementation

sys.modules[__name__] = _implementation
