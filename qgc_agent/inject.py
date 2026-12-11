"""Compatibility import. Implementation lives in qgc_agent.platform_link.inject."""

import sys

from .platform_link import inject as _implementation

sys.modules[__name__] = _implementation
