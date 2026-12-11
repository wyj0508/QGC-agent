"""Compatibility import. Implementation lives in qgc_agent.platform_link.link_helper."""

import sys

from .platform_link import link_helper as _implementation

if __name__ == "__main__":
    raise SystemExit(_implementation.main())
else:
    sys.modules[__name__] = _implementation
