"""Compatibility import. Implementation lives in qgc_agent.platform_link.nfqueue."""

import sys

from .platform_link import nfqueue as _implementation

sys.modules[__name__] = _implementation
