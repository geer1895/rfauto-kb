"""Built-in and entry-point RF engineering memory analyzers (``design_kb.analyzers``)."""

from __future__ import annotations

from .datasheet_compare import (
    DatasheetCompareAnalyzer,
    compare_digitized_curve,
    compare_parts,
    datasheet_compare_analyzer,
)
from .dimensionless import (
    DimensionlessAnalyzer,
    compute_buckingham_pi_vector,
    compute_invariants,
    dimensionless_analyzer,
    search_buckingham_pi_analogs,
    search_dimensionless_analogs,
)
from .failure_radar import (
    FailureRadarAnalyzer,
    build_failure_radar,
    check_candidate_risk,
    failure_radar_analyzer,
)
from .fidelity_bias import (
    FidelityBiasAnalyzer,
    build_fidelity_bias_profile,
    fidelity_bias_analyzer,
)
from .plot_digitizer import (
    PlotDigitizerAnalyzer,
    digitize_image_multitrace,
    digitize_image_plot,
    digitize_smith_points,
    digitize_svg_plot,
    export_digitized_touchstone,
    plot_digitizer_analyzer,
    search_by_digitized_plot,
)
from .registry import (
    ENTRY_POINT_GROUP,
    AnalyzerPlugin,
    AnalyzerRegistry,
    build_analyzer_registry,
    load_entry_points,
    optional_available,
)
from .worked_case import (
    WorkedCaseAnalyzer,
    build_worked_case,
    distill_run_logs,
    worked_case_analyzer,
)

BUILTIN_ANALYZERS: tuple[AnalyzerPlugin, ...] = (
    datasheet_compare_analyzer,
    dimensionless_analyzer,
    failure_radar_analyzer,
    fidelity_bias_analyzer,
    plot_digitizer_analyzer,
    worked_case_analyzer,
)

analyzer_registry: AnalyzerRegistry = build_analyzer_registry(
    BUILTIN_ANALYZERS,
    extra=load_entry_points(ENTRY_POINT_GROUP),
)

__all__ = [
    "AnalyzerPlugin",
    "AnalyzerRegistry",
    "BUILTIN_ANALYZERS",
    "DatasheetCompareAnalyzer",
    "DimensionlessAnalyzer",
    "ENTRY_POINT_GROUP",
    "FailureRadarAnalyzer",
    "FidelityBiasAnalyzer",
    "PlotDigitizerAnalyzer",
    "WorkedCaseAnalyzer",
    "analyzer_registry",
    "build_analyzer_registry",
    "build_failure_radar",
    "build_fidelity_bias_profile",
    "build_worked_case",
    "check_candidate_risk",
    "compare_digitized_curve",
    "compare_parts",
    "compute_buckingham_pi_vector",
    "compute_invariants",
    "datasheet_compare_analyzer",
    "digitize_image_multitrace",
    "digitize_image_plot",
    "digitize_smith_points",
    "digitize_svg_plot",
    "dimensionless_analyzer",
    "distill_run_logs",
    "export_digitized_touchstone",
    "failure_radar_analyzer",
    "fidelity_bias_analyzer",
    "load_entry_points",
    "optional_available",
    "plot_digitizer_analyzer",
    "search_buckingham_pi_analogs",
    "search_by_digitized_plot",
    "search_dimensionless_analogs",
    "worked_case_analyzer",
]
