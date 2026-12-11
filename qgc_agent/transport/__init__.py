"""链路传输后端。

- ``nfqueue``：正式透明后端，filter hook + NFQUEUE 原位观察/放行。
- ``udp``：仅用于迁移和测试的内部 UDP 转发后端，**不是**透明链路证据。
"""

from .nfqueue_backend import NFQueueTransport
from .udp_backend import UdpTransport

__all__ = ["NFQueueTransport", "UdpTransport"]
