"""Compatibility re-exports for contract parameter metrics & dialog."""

from workbench.view_state import compute_symbol_metrics
from workbench.views.symbol_dialog import SymbolEditorDialog, open_symbol_dialog

__all__ = ["SymbolEditorDialog", "compute_symbol_metrics", "open_symbol_dialog"]
