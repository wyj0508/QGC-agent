"""Compatibility import. Implementation lives in qgc_agent.control.qgc_ops."""

import sys

from .control import qgc_ops as _implementation

sys.modules[__name__] = _implementation
