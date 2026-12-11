"""Compatibility import. Implementation lives in qgc_agent.interfaces.mcp_server."""

import sys

from .interfaces import mcp_server as _implementation

if __name__ == "__main__":
    raise SystemExit(_implementation.main())
else:
    sys.modules[__name__] = _implementation
