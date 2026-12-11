"""PyQt5 界面页面模块。

每个页面只负责展示和发出信号；网络、模型、控制与 Skill 操作由 Runtime 在
后台线程执行，通过 MainWindow 的 Qt signal 回到主线程。
"""

from .api_view import ApiView
from .chat import ChatView
from .connection import ConnectionView
from .logs import LogView
from .settings import SettingsDialog
from .skills import SkillsView
from .telemetry import TelemetryView

__all__ = [
    "ApiView", "ChatView", "ConnectionView", "LogView", "SettingsDialog",
    "SkillsView", "TelemetryView",
]
