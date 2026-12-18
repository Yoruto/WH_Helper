"""Pure-rendering Workbench view components."""

from workbench.views.common import configure_table, repolish
from workbench.views.diagnostics_view import DiagnosticsSectionView
from workbench.views.header_bar import WorkbenchHeaderBar
from workbench.views.orders_view import OrdersSectionView
from workbench.views.strategy_view import StrategySectionView
from workbench.views.workspace_view import WorkspaceSectionView

__all__ = [
    "DiagnosticsSectionView",
    "OrdersSectionView",
    "StrategySectionView",
    "WorkbenchHeaderBar",
    "WorkspaceSectionView",
    "configure_table",
    "repolish",
]
