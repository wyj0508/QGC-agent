"""Compatibility import. Implementation lives in qgc_agent.views.ui."""

import sys

from .views import ui as _implementation

if __name__ == "__main__":
    _implementation.main()
else:
    sys.modules[__name__] = _implementation
