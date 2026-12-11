"""Compatibility import. Implementation lives in qgc_agent.platform_link.netctl."""

import sys

from .platform_link import netctl as _implementation

sys.modules[__name__] = _implementation
