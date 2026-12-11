"""Compatibility import. Implementation lives in qgc_agent.algorithms.geometry."""

import sys

from .algorithms import geometry as _implementation

sys.modules[__name__] = _implementation
