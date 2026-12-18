"""OnlineTrader-aligned Qt stylesheet for the WH_Helper Workbench shell."""

from __future__ import annotations


STYLE = """
QWidget {
    color: #162236;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 13px;
}
QWidget#tradingWorkspace {
    background: #f4f7fb;
}
QWidget#tradingWorkspace[strategyRunning="true"] {
    background: #e3f5eb;
}
QWidget#workspacePage, QScrollArea#workbenchScroll, QTabWidget::pane {
    background: #fafcff;
    border: 0;
}
QWidget#tradingWorkspace[strategyRunning="true"] QWidget#workspacePage,
QWidget#tradingWorkspace[strategyRunning="true"] QScrollArea#workbenchScroll,
QWidget#tradingWorkspace[strategyRunning="true"] QTabWidget::pane {
    background: #eef9f2;
}
QFrame#workspaceTop {
    background: #fafdff;
    border-bottom: 1px solid #d7e1ef;
}
QWidget#tradingWorkspace[strategyRunning="true"] QFrame#workspaceTop {
    background: #d4f0e1;
    border-bottom: 1px solid #9bd8b7;
}
QLabel#brand {
    color: #111d30;
    font-size: 18px;
    font-weight: 700;
    padding-right: 4px;
}
QLabel#brandVersion {
    color: #5b6d84;
    font-size: 12px;
    padding-right: 4px;
}
QLabel#topStatus {
    font-size: 12px;
    color: #314057;
    padding-right: 4px;
}
QFrame#headerDivider {
    background: #dbe5f2;
    max-height: 1px;
}
QLabel#workspaceTitle {
    font-size: 22px;
    font-weight: 700;
    color: #101a2b;
    padding: 1px 0 4px;
}
QLabel#statusDot {
    border-radius: 4px;
    background: #94a3b8;
}
QLabel#statusDot[state="ok"] { background: #16a34a; }
QLabel#statusDot[state="warn"] { background: #d97706; }
QLabel#statusDot[state="error"] { background: #dc2626; }
QLabel#statusDot[state="idle"] { background: #94a3b8; }

QGroupBox {
    background: #ffffff;
    border: 1px solid #d8e2ef;
    border-radius: 8px;
    margin-top: 12px;
    font-weight: 600;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 9px;
    padding: 0 4px;
    color: #2d435e;
}
QGroupBox QWidget {
    font-weight: normal;
}
QGroupBox#workspaceCard {
    background: #ffffff;
    margin-top: 0;
    padding-top: 26px;
}
QGroupBox#workspaceCard::title {
    subcontrol-origin: padding;
    top: 9px;
    left: 12px;
    padding: 0 0 0 8px;
    border-left: 3px solid #2b7bf4;
    color: #111c2e;
    font-size: 14px;
    font-weight: 700;
}

QFrame#workspaceFunds {
    background: #f7faff;
    border: 1px solid #d8e3f2;
    border-radius: 8px;
}
QWidget#tradingWorkspace[strategyRunning="true"] QFrame#workspaceFunds {
    background: #e6f7ee;
    border: 1px solid #a9dfc0;
}
QLabel#fundMetric {
    color: #172438;
    font-size: 12px;
    font-weight: 600;
    padding: 2px 6px;
}
QFrame#fundDivider {
    background: #d5e0ef;
    max-width: 1px;
}
QFrame#workspaceAlert {
    background: #fff3d6;
    border: 1px solid #f0c36d;
    border-radius: 8px;
}
QFrame#workspaceAlert[level="error"] {
    background: #feecec;
    border: 1px solid #f4b4b4;
}
QLabel#alertBannerText {
    color: #945215;
    font-size: 12px;
    font-weight: 700;
    padding: 2px 4px;
}
QFrame#workspaceAlert[level="error"] QLabel#alertBannerText {
    color: #b42318;
}
QPushButton#resumePauseBtn {
    background: #ffffff;
    border-color: #d97706;
    color: #945215;
    font-weight: 700;
    padding: 3px 10px;
}
QFrame#workspaceAlert[level="error"] QPushButton#resumePauseBtn {
    border-color: #dc2626;
    color: #b42318;
}
QSplitter::handle {
    background: transparent;
}

QTabBar::tab {
    background: #eff4fa;
    color: #43546b;
    border: 1px solid #dee7f2;
    padding: 7px 13px;
}
QTabBar::tab:selected {
    background: #e4efff;
    color: #075de5;
    font-weight: 600;
}
QTabWidget#workspaceNavigation::pane {
    background: #fafcff;
    border: 1px solid #e3eaf4;
    border-radius: 9px;
}
QWidget#tradingWorkspace[strategyRunning="true"] QTabWidget#workspaceNavigation::pane {
    background: #eef9f2;
    border: 1px solid #b7e4cb;
}
QTabWidget#workspaceSection::pane {
    border-top: 1px solid #e4ebf4;
}
QTabWidget#workspaceSection > QTabBar::tab {
    background: transparent;
    color: #34465e;
    border: 0;
    border-bottom: 2px solid transparent;
    padding: 8px 15px;
}
QTabWidget#workspaceSection > QTabBar::tab:hover {
    background: #eef5ff;
}
QTabWidget#workspaceSection > QTabBar::tab:selected {
    color: #075de5;
    border-bottom-color: #0963f7;
    font-weight: 700;
}

QPushButton {
    background: #ffffff;
    color: #253750;
    border: 1px solid #d4e0ef;
    border-radius: 6px;
    padding: 5px 11px;
}
QPushButton:hover {
    background: #eef5ff;
    border-color: #a7c8fa;
}
QPushButton:pressed {
    background: #dceaff;
}
QPushButton:focus {
    border-color: #4388f5;
}
QPushButton:disabled {
    color: #6a7b91;
    background: #f0f3f8;
    border-color: #e1e8f1;
}
QPushButton#strategyStart, QPushButton#strategyPause {
    font-weight: 700;
    padding: 6px 14px;
}
QPushButton#strategyStart {
    background: #0963f7;
    color: #ffffff;
    border-color: #0963f7;
}
QPushButton#strategyStart:hover {
    background: #074fc8;
    border-color: #074fc8;
}
QPushButton#strategyPause {
    background: #fff7f2;
    border-color: #e8a082;
    color: #a03816;
}
QPushButton#strategyPause:hover {
    background: #ffece0;
    border-color: #d47550;
}
QPushButton#strategyStart:disabled, QPushButton#strategyPause:disabled {
    background: #ebf0f7;
    color: #657891;
    border-color: #dce5f0;
}
QPushButton#workspaceAccount {
    background: #e8f1ff;
    border-color: #d5e5ff;
    color: #1459b9;
    font-weight: 600;
    padding: 3px 10px;
}
QPushButton#workspaceAccount:hover {
    background: #dceaff;
}
QPushButton#workspaceAccount[connState="ok"] {
    background: #dff4e6;
    border-color: #9bd8b7;
    color: #107041;
}
QPushButton#workspaceAccount[connState="ok"]:hover {
    background: #cdecd8;
}
QPushButton#workspaceAccount[connState="warn"] {
    background: #fff3d6;
    border-color: #f0c36d;
    color: #945215;
}
QPushButton#workspaceAccount[connState="warn"]:hover {
    background: #ffe8b3;
}
QPushButton#workspaceAccount[connState="error"] {
    background: #feecec;
    border-color: #f4b4b4;
    color: #b42318;
}
QPushButton#workspaceAccount[connState="error"]:hover {
    background: #fddbdb;
}

QLineEdit, QSpinBox, QComboBox {
    background: #ffffff;
    border: 1px solid #d3dfed;
    border-radius: 5px;
    padding: 3px 6px;
}
QLineEdit:focus, QSpinBox:focus, QComboBox:focus {
    border-color: #4388f5;
}
QTableWidget {
    background: #ffffff;
    alternate-background-color: #f9fbfe;
    border: 1px solid #e0e8f3;
    border-radius: 6px;
    selection-background-color: #dceaff;
    selection-color: #172438;
    outline: 0;
}
QTableWidget::item {
    padding: 3px 7px;
    border-bottom: 1px solid #edf2f8;
}
QTableWidget::item:selected, QTableWidget::item:selected:!active {
    background: #dceaff;
    color: #172438;
    border-bottom: 1px solid #d5e6ff;
}
QHeaderView::section {
    background: #eff4fa;
    color: #33455d;
    border: 0;
    border-bottom: 1px solid #e0e8f3;
    padding: 6px 6px;
    font-weight: 600;
}
QTableWidget#dashboardGrid {
    border: 0;
}

QLabel#decisionStatus {
    background: #e7f1ff;
    color: #084caf;
    border-radius: 6px;
    font-size: 15px;
    font-weight: 700;
    padding: 8px 11px;
}
QLabel#decisionStatus[tone="protect"] {
    background: #dff4e6;
    color: #107041;
}
QLabel#decisionStatus[tone="warn"] {
    background: #fff1d3;
    color: #945215;
}
QLabel#decisionStatus[tone="idle"] {
    background: #f1f5f9;
    color: #475569;
}
QLabel#workspaceDetail {
    color: #26384f;
    padding: 2px 3px;
}
QFrame#decisionField {
    background: #f4f8fd;
    border-radius: 4px;
}
QLabel#decisionValue {
    font-weight: 600;
    color: #152640;
}
QLabel#decisionReason {
    background: #f1f7ff;
    border: 1px solid #dceafe;
    border-radius: 6px;
    padding: 8px 10px;
    color: #2a4363;
}
QLabel#chartTitle {
    font-size: 14px;
    font-weight: 700;
}
QLabel#chartSource, QLabel#workspaceNote {
    color: #5b6d84;
    font-size: 12px;
}
QLabel#homeModeBadge {
    color: #214da5;
    background: #eaf1ff;
    border-radius: 4px;
    padding: 2px 8px;
    font-size: 12px;
    font-weight: 600;
}
QLabel#homeModeBadge[live="true"] {
    color: #7c4c08;
    background: #fff3df;
}
QTextEdit#runtimeLog, QPlainTextEdit#runtimeLog {
    background: #1d202a;
    color: #e4ebfa;
    border: 1px solid #394355;
    border-radius: 6px;
    font-family: Consolas, "Courier New", monospace;
    font-size: 12px;
}
QStatusBar {
    background: #f5f8fc;
    border-top: 1px solid #dbe5f2;
}
QStatusBar QLabel {
    color: #485b75;
    padding: 2px 8px;
}
"""
