"""淡蓝白界面主题。"""

from __future__ import annotations

BG = "#eef6ff"
CARD = "#ffffff"
CARD_ALT = "#f7fbff"
BORDER = "#d7e7f7"
TEXT = "#1f2d3d"
MUTED = "#6b7d90"
ACCENT = "#3b82f6"
ACCENT_DARK = "#2563eb"
OK = "#1f9d55"
WARN = "#b7791f"
ERROR = "#c53030"

STYLESHEET = f"""
QWidget {{
    background: {BG};
    color: {TEXT};
    font-family: "Noto Sans CJK SC", "Source Han Sans SC", "Microsoft YaHei", sans-serif;
    font-size: 13px;
}}
QMainWindow, QDialog {{ background: {BG}; }}
QLabel {{ background: transparent; }}
QWidget#Metric {{ background: transparent; }}
QFrame#Card {{
    background: {CARD};
    border: 1px solid {BORDER};
    border-radius: 10px;
}}
QLabel#Title {{ font-size: 18px; font-weight: 600; color: {TEXT}; }}
QLabel#SectionTitle {{ font-size: 14px; font-weight: 600; color: {TEXT}; }}
QLabel#Muted {{ color: {MUTED}; }}
QLabel#Badge {{
    background: #e3f0ff; color: {ACCENT_DARK};
    border-radius: 8px; padding: 2px 8px; font-size: 12px;
}}
QPushButton {{
    background: {CARD};
    border: 1px solid {BORDER};
    border-radius: 7px;
    padding: 6px 14px;
    color: {TEXT};
}}
QPushButton:hover {{ background: #e8f2ff; border-color: #b9d7f5; }}
QPushButton:pressed {{ background: #d8e9ff; }}
QPushButton:disabled {{ color: #9aabbd; background: #f3f7fb; }}
QPushButton#Primary {{
    background: {ACCENT}; color: white; border: none; font-weight: 600;
    padding: 7px 18px;
}}
QPushButton#Primary:hover {{ background: {ACCENT_DARK}; }}
QPushButton#Gear {{
    background: {CARD}; border: 1px solid {BORDER}; border-radius: 9px;
    font-size: 18px; padding: 2px 8px;
}}
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {{
    background: {CARD}; border: 1px solid {BORDER}; border-radius: 6px;
    padding: 5px 8px; selection-background-color: {ACCENT};
}}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {{
    border-color: {ACCENT};
}}
QTextEdit {{
    background: {CARD}; border: 1px solid {BORDER}; border-radius: 8px;
    padding: 8px; color: {TEXT};
}}
QTableWidget {{
    background: {CARD}; border: 1px solid {BORDER}; border-radius: 8px;
    gridline-color: #edf4fb; selection-background-color: #dcecff;
    selection-color: {TEXT};
}}
QHeaderView::section {{
    background: {CARD_ALT}; color: {MUTED}; border: none;
    border-bottom: 1px solid {BORDER}; padding: 6px;
}}
QListWidget {{
    background: {CARD}; border: 1px solid {BORDER}; border-radius: 9px;
    outline: 0; padding: 6px;
}}
QListWidget::item {{ padding: 10px 12px; border-radius: 6px; color: {TEXT}; }}
QListWidget::item:selected {{ background: #dcecff; color: {ACCENT_DARK}; }}
QScrollArea {{ background: transparent; border: none; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QGroupBox {{
    background: {CARD}; border: 1px solid {BORDER}; border-radius: 9px;
    margin-top: 14px; padding-top: 10px;
}}
QGroupBox::title {{
    subcontrol-origin: margin; left: 12px; padding: 0 4px;
    color: {MUTED}; font-weight: 600;
}}
QCheckBox {{ spacing: 7px; background: transparent; }}
QTabWidget::pane {{ border: none; }}
"""
