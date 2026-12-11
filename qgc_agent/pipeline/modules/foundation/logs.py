"""运行日志。"""

from ...contract import Module


MODULES = {
    "logs": Module('foundation', 'events.recent', '近期运行日志', (), 'array', ()),
}
