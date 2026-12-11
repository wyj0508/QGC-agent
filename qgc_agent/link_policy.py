"""Compatibility import. Implementation lives in qgc_agent.platform_link.link_policy."""

import sys

from .platform_link import link_policy as _implementation

sys.modules[__name__] = _implementation
