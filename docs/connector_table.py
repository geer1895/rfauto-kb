"""Print the built-in connector table as Markdown, for docs/connectors.md.

Run from the repository root::

    python -m docs.connector_table

or by path from anywhere::

    python docs/connector_table.py

Everything in the table's first four columns (id, extensions, optional
libraries, followed settings, triggers) is read from the connector classes at
run time through ``design_kb.connectors.BUILTIN``. Two facts are not declared
on the classes and cannot be derived at run time without executing connector
code, so they live in the labelled mapping below, maintained by hand against
the source: the best level a connector reaches, and a one-line description.
``tests/test_docs.py`` asserts that the table between the markers in
``docs/connectors.md`` equals what this module prints, so a connector change
that is not reflected here fails a test.
"""

from __future__ import annotations

import sys
from pathlib import Path

try:
    from design_kb.connectors import BUILTIN
except ImportError:  # run by path in a checkout that has not installed the package
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
    from design_kb.connectors import BUILTIN

# --- hand-maintained facts (NOT derived at run time) -------------------------
# level: the highest level of the assets the connector writes, on a machine
#   that has every library it names (see docs/architecture.md for the levels).
#   "L1/L3" and similar mean it depends on what is installed.
# depth: honest verification depth label for the connector.
# about: what the connector reports, in one line.
DETAILS: dict[str, dict[str, str]] = {
    "rfauto_run": {
        "level": "L1",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "a tuning-run folder (its meta.json is the trigger) as a design run with its points and curves",
    },
    "rfauto_knowledge": {
        "level": "L1",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "knowledge files of the same tuning tool: templates, rules, verified designs, sensitivity rankings",
    },
    "rfauto_point": {
        "level": "L1",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "an S-parameter table recorded next to such a run, as a curve plus its folder's points",
    },
    "rfauto_helm": {
        "level": "L1",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "rfauto-helm run.json (v3.0 certificate/plugins), exact_adjoint_helm gradients.json, and portable .rfpack.zip bundles",
    },
    "pdf": {
        "level": "L1-L3",
        "depth": "Optional Extra",
        "about": "pages, headings, tables and figures; scanned pages go through text recognition (ocr extra); "
                 "or read through IBM Docling when pdf_backend is \"docling\" and its artifacts folder exists (docling extra)",
    },
    "epub": {
        "level": "L3",
        "depth": "Optional Extra",
        "about": "chapters, headings, tables, figures (steps aside when beautifulsoup4 is missing)",
    },
    "html": {
        "level": "L3",
        "depth": "Optional Extra",
        "about": "headings, paragraphs, tables and figures of a page (steps aside when beautifulsoup4 is missing)",
    },
    "docx": {
        "level": "L3",
        "depth": "Optional Extra",
        "about": "Word documents: headings, paragraphs, tables (python-docx)",
    },
    "pptx": {
        "level": "L3",
        "depth": "Optional Extra",
        "about": "slide decks: slide text, tables, speaker notes (python-pptx)",
    },
    "xlsx": {
        "level": "L1",
        "depth": "Optional Extra",
        "about": "workbooks: sheets read as tables with their cell ranges (openpyxl)",
    },
    "office_legacy": {
        "level": "L3",
        "depth": "Vendor / External CLI",
        "about": "old formats (DOC, PPT, XLS, RTF, OpenDocument) converted with LibreOffice, then read like the modern ones",
    },
    "image": {
        "level": "L1-L3",
        "depth": "Optional Extra",
        "about": "bitmap pictures; the text in them is read by the OCR engine when it is installed",
    },
    "svg": {
        "level": "L1",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "vector drawings, including the text they contain",
    },
    "cad": {
        "level": "L1",
        "depth": "HEADER_STATS",
        "about": "CAD files: format, units, parts and quantities; binary .x_t/.sat/.3mf inspected by header/stats only, no geometry is measured",
    },
    "ansys": {
        "level": "L1-L2",
        "depth": "Static Header/Text Parsed",
        "about": "Ansys electronics projects (.aedt/.aedtz/.hfss): zero-AEDT static L1 text parsing by default, optional L2 PyAEDT read on a copy when ansys_read is on",
    },
    "ads": {
        "level": "L1",
        "depth": "ASCII_SNIFF",
        "about": "Keysight ADS workspaces (.wrk), text schematics (.dsn), and 64 KB ASCII-sniffed dataset headers (.ds) without an ADS runtime",
    },
    "text": {
        "level": "L1/L3",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "plain text files, and Markdown as documents with sections",
    },
    "structured": {
        "level": "L1",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "YAML, JSON and TOML files as records",
    },
    "zip": {
        "level": "L1",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "ZIP-family archives: one entry each, members written to scratch and processed by their own connectors",
    },
    "tar": {
        "level": "L1",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "TAR-family archives (.tar, .tgz, .tar.gz, .tar.bz2, .tar.xz): safe extraction rejecting links and traversal paths",
    },
    "netlist": {
        "level": "L1",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "SPICE-family netlists: subcircuits and models; Verilog-A modules; Liberty cells",
    },
    "cst": {
        "level": "L1",
        "depth": "CATALOG_ONLY",
        "about": "CST Studio Suite files: text .par/.mcs/.mod parsed statically; binary .cst/.mws/.sig/.mod cataloged with folder hints",
    },
    "sonnet": {
        "level": "L1",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "Sonnet EM text project files (.son): box size, dielectric stackup, metal layers, ports, and frequency sweeps without a vendor license",
    },
    "gds": {
        "level": "L1",
        "depth": "Optional Extra",
        "about": "GDSII walked record-by-record and OASIS through gdstk: cells, references, layers, unit, extent "
                 "and drawn coverage per top layer (OASIS needs the gds extra)",
    },
    "hdl": {
        "level": "L1",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "Verilog, SystemVerilog and VHDL sources: the module and its ports and parameters",
    },
    "constraints": {
        "level": "L1",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "digital sidecar files (SDC, SDF, SPEF, LEF/DEF, UPF, SAIF, VCD) as constraint records; an OASIS "
                 "layout lands here as a record when the gds extra is not installed",
    },
    "sparam_file": {
        "level": "L1",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "Touchstone (1.x/2.0, arbitrary .sNp via pattern), CITIfile, MDIF, and Keysight X-parameters/P2D (.xnp/.p2d): format, ports, extremes, bandwidth, reciprocity, and singular value",
    },
    "antenna": {
        "level": "L1",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "Antenna far-field patterns (.ffd, .ffe, .msi, .pln, .pat): peak gain, main lobe, HPBW, front-to-back, SLL, XPD, and compact E/H-plane polar cuts",
    },
    "ibis": {
        "level": "L1",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "IBIS SI/package models (.ibs): version, component, package RLC, pins, diff pins, and buffer/fixture models",
    },
    "instrument_trace": {
        "level": "L1",
        "depth": "Static Header/Text Parsed",
        "about": "Lab instrument traces: Tektronix .isf, LeCroy/R&S .trc, Tektronix/Rigol .wfm, and spectrum analyzer ASCII .spa",
    },
    "table": {
        "level": "L1",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "CSV and TSV tables with their columns, types and row counts",
    },
    "array": {
        "level": "L1",
        "depth": "Optional Extra",
        "about": "NPY, NPZ, HDF5, MAT and Parquet arrays: shapes and dtypes from the headers, and count, min, max and "
                 "mean of numeric arrays within a value budget; NPY/NPZ need numpy even for the header",
    },
    "script": {
        "level": "L1",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "scripts and notebooks (Python, MATLAB, Tcl, shell, ...): functions, classes and structure",
    },
    "kicad": {
        "level": "L1",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "KiCad boards, schematics, symbol and footprint libraries: title block, nets, footprints",
    },
    "eagle": {
        "level": "L1",
        "depth": "CATALOG_ONLY",
        "about": "Eagle XML boards and schematics; binary Altium documents (.schdoc/.pcbdoc/.prjpcb) are catalog-only with a note",
    },
    "gerber": {
        "level": "L1",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "Gerber layers: format, file function, apertures",
    },
    "excellon": {
        "level": "L1",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "Excellon drill files: stated units, tools and hole counts",
    },
    "ipc356": {
        "level": "L1",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "IPC-D-356 netlists: parameters, references, nets",
    },
    "ipc2581": {
        "level": "L1",
        "depth": "Full Parsed & Dialect-Tested",
        "about": "IPC-2581 PCB exchange files (.cvg/.xml): board revision, dielectric stackup (thickness/Dk/Df), impedance constraints, components, and nets",
    },
    "odb": {
        "level": "L1",
        "depth": "MANIFEST_ONLY",
        "about": "ODB++ archives: job, units, steps and layers by name (manifest/directory listing only)",
    },
    "catalog": {
        "level": "L0",
        "depth": "Catalog + Hints Only",
        "about": "anything no connector claimed: one catalog entry (name, folder, type, size, hash, neighbours) so the file stays findable",
    },
}

# --- derived at run time -----------------------------------------------------


def _extensions(plugin: object) -> str:
    exts = tuple(plugin.extensions)  # type: ignore[attr-defined]
    if not exts:
        if tuple(getattr(plugin, "triggers", ())):
            return "*(by trigger)*"
        return "*(anything; fallback)*"
    return ", ".join(f".{ext}" for ext in exts)


def _optional(plugin: object) -> str:
    names = tuple(getattr(plugin, "optional", ()))
    if names:
        return ", ".join(f"`{name}`" for name in names)
    return "--"


def _settings(plugin: object) -> str:
    names = tuple(getattr(plugin, "settings", ()))
    if names:
        return ", ".join(f"`{name}`" for name in names)
    return "--"


def _trigger(plugin: object) -> str:
    names = tuple(getattr(plugin, "triggers", ()))
    if names:
        return ", ".join(f"`{name}`" for name in names)
    return "--"


def table() -> str:
    """The table the docs carry, as Markdown lines."""
    lines = [
        "| id | reads | optional libraries | settings it follows | trigger file | best level | verification depth | what it reports |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for plugin in BUILTIN:
        ident = plugin.id  # type: ignore[attr-defined]
        detail = DETAILS.get(ident)
        if detail is None:  # a new connector must come with a maintained description
            raise SystemExit(
                f"docs/connector_table.py has no entry for connector '{ident}'; "
                "add its level, depth and a one-line description to DETAILS."
            )
        lines.append(
            f"| `{ident}` | {_extensions(plugin)} | {_optional(plugin)} | {_settings(plugin)} "
            f"| {_trigger(plugin)} | {detail['level']} | {detail['depth']} | {detail['about']} |"
        )
    return "\n".join(lines)


if __name__ == "__main__":
    print(table())
