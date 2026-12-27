# Connectors

A connector knows how to read one family of files and yield assets. Everything
else in the package is format-independent: the pipeline routes files to
connectors, the store writes what they yield, search indexes it.

- A connector never writes next to the source file. Scratch and by-products go
  inside the library folder.
- A connector reports what a file records. It must not compute physics, and it
  must not guess: a value it derived is labelled as derived (`derived`,
  `derived_method` fields).
- A file no connector claims is still cataloged (level 0): findable by name,
  folder, type, size, hash and neighbours.

## The built-in connectors

Optional libraries are the import names a connector reads through; they come
with the extras on [the installation page](quickstart.md#install). A connector
whose library is missing steps aside and the file falls back to a catalog
entry. *Settings it follows* are the `[ingest]` keys that change what the
connector reports; changing one makes the next scan read those files again.
*Best level* is the level it reaches when everything it needs is installed
(see [architecture](architecture.md#the-five-levels)).

The table below is generated from the registry by
`docs/connector_table.py`; `tests/test_docs.py` fails when the file and the
script disagree.

<!-- BEGIN GENERATED CONNECTOR TABLE (docs/connector_table.py) -->
| id | reads | optional libraries | settings it follows | trigger file | best level | verification depth | what it reports |
|---|---|---|---|---|---|---|---|
| `rfauto_run` | *(by trigger)* | -- | -- | `meta.json` | L1 | Full Parsed & Dialect-Tested | a tuning-run folder (its meta.json is the trigger) as a design run with its points and curves |
| `rfauto_knowledge` | .yaml, .yml, .json | -- | -- | -- | L1 | Full Parsed & Dialect-Tested | knowledge files of the same tuning tool: templates, rules, verified designs, sensitivity rankings |
| `rfauto_point` | .csv | -- | -- | `sparams.csv`, `sparameters.csv`, `s_params.csv` | L1 | Full Parsed & Dialect-Tested | an S-parameter table recorded next to such a run, as a curve plus its folder's points |
| `rfauto_helm` | .zip | -- | -- | `run.json`, `gradients.json`, `load_pull_receipt.json`, `layout_ports.json` | L1 | Full Parsed & Dialect-Tested | rfauto-helm run.json (v3.0 certificate/plugins), exact_adjoint_helm gradients.json, and portable .rfpack.zip bundles |
| `pdf` | .pdf | `pypdfium2`, `pdfplumber`, `pypdf`, `rapidocr_onnxruntime`, `docling` | `ocr`, `ocr_max_pages`, `ocr_max_pixels`, `pdf_backend`, `docling_artifacts_dir`, `doc_budget_s`, `digitize_pdf_figures` | -- | L1-L3 | Optional Extra | pages, headings, tables and figures; scanned pages go through text recognition (ocr extra); or read through IBM Docling when pdf_backend is "docling" and its artifacts folder exists (docling extra) |
| `epub` | .epub | `bs4`, `lxml` | -- | -- | L3 | Optional Extra | chapters, headings, tables, figures (steps aside when beautifulsoup4 is missing) |
| `html` | .html, .htm | `bs4`, `lxml` | -- | -- | L3 | Optional Extra | headings, paragraphs, tables and figures of a page (steps aside when beautifulsoup4 is missing) |
| `docx` | .docx | `docx` | -- | -- | L3 | Optional Extra | Word documents: headings, paragraphs, tables (python-docx) |
| `pptx` | .pptx | `pptx` | -- | -- | L3 | Optional Extra | slide decks: slide text, tables, speaker notes (python-pptx) |
| `xlsx` | .xlsx | `openpyxl` | -- | -- | L1 | Optional Extra | workbooks: sheets read as tables with their cell ranges (openpyxl) |
| `office_legacy` | .doc, .dot, .docm, .rtf, .odt, .wpd, .ppt, .pps, .odp, .xls, .xlsm, .ods, .wb2 | `docx`, `pptx`, `openpyxl` | `office_converter` | -- | L3 | Vendor / External CLI | old formats (DOC, PPT, XLS, RTF, OpenDocument) converted with LibreOffice, then read like the modern ones |
| `image` | .png, .jpg, .jpeg, .tif, .tiff, .bmp, .gif, .webp | `PIL`, `rapidocr_onnxruntime` | `ocr`, `ocr_max_pixels` | -- | L1-L3 | Optional Extra | bitmap pictures; the text in them is read by the OCR engine when it is installed |
| `svg` | .svg | -- | -- | -- | L1 | Full Parsed & Dialect-Tested | vector drawings, including the text they contain |
| `cad` | .step, .stp, .iges, .igs, .stl, .obj, .ply, .3mf, .dxf, .dwg, .x_t, .x_b, .sat, .sab, .fcstd, .wrl | -- | -- | -- | L1 | HEADER_STATS | CAD files: format, units, parts and quantities; binary .x_t/.sat/.3mf inspected by header/stats only, no geometry is measured |
| `gds` | .gds, .gds2, .oas | `gdstk` | -- | -- | L1 | Optional Extra | GDSII walked record-by-record and OASIS through gdstk: cells, references, layers, unit, extent and drawn coverage per top layer (OASIS needs the gds extra) |
| `ansys` | .aedt, .aedtz, .hfss | `pyaedt`, `ansys.aedt.core` | `ansys_read`, `ansys_version` | -- | L1-L2 | Static Header/Text Parsed | Ansys electronics projects (.aedt/.aedtz/.hfss): zero-AEDT static L1 text parsing by default, optional L2 PyAEDT read on a copy when ansys_read is on |
| `ads` | .wrk, .dsn, .ds, .subst | -- | -- | -- | L1 | ASCII_SNIFF | Keysight ADS workspaces (.wrk), text schematics (.dsn), and 64 KB ASCII-sniffed dataset headers (.ds) without an ADS runtime |
| `sonnet` | .son | -- | -- | -- | L1 | Full Parsed & Dialect-Tested | Sonnet EM text project files (.son): box size, dielectric stackup, metal layers, ports, and frequency sweeps without a vendor license |
| `sparam_file` | .s1p, .s2p, .s3p, .s4p, .s5p, .s6p, .s7p, .s8p, .snp, .ts, .cti, .cit, .cta, .cft, .mdf, .xnp, .p2d | -- | `contract_check` | -- | L1 | Full Parsed & Dialect-Tested | Touchstone (1.x/2.0, arbitrary .sNp via pattern), CITIfile, MDIF, and Keysight X-parameters/P2D (.xnp/.p2d): format, ports, extremes, bandwidth, reciprocity, and singular value |
| `antenna` | .ffd, .ffe, .msi, .pln, .pat | -- | -- | -- | L1 | Full Parsed & Dialect-Tested | Antenna far-field patterns (.ffd, .ffe, .msi, .pln, .pat): peak gain, main lobe, HPBW, front-to-back, SLL, XPD, and compact E/H-plane polar cuts |
| `ibis` | .ibs | -- | -- | -- | L1 | Full Parsed & Dialect-Tested | IBIS SI/package models (.ibs): version, component, package RLC, pins, diff pins, and buffer/fixture models |
| `instrument_trace` | .isf, .trc, .wfm, .spa | -- | -- | -- | L1 | Static Header/Text Parsed | Lab instrument traces: Tektronix .isf, LeCroy/R&S .trc, Tektronix/Rigol .wfm, and spectrum analyzer ASCII .spa |
| `netlist` | .sp, .spi, .cir, .ckt, .net, .spice, .mod, .lib, .scs, .cdl, .dspf, .va, .vams, .asc, .sub, .spf | -- | -- | -- | L1 | Full Parsed & Dialect-Tested | SPICE-family netlists: subcircuits and models; Verilog-A modules; Liberty cells |
| `cst` | .cst, .mws, .par, .sig, .mod, .mcs | -- | -- | -- | L1 | CATALOG_ONLY | CST Studio Suite files: text .par/.mcs/.mod parsed statically; binary .cst/.mws/.sig/.mod cataloged with folder hints |
| `hdl` | .v, .sv, .vhd, .vhdl | -- | -- | -- | L1 | Full Parsed & Dialect-Tested | Verilog, SystemVerilog and VHDL sources: the module and its ports and parameters |
| `constraints` | .sdc, .sdf, .spef, .lef, .def, .upf, .saif, .vcd, .gds, .gds2, .oas | -- | -- | -- | L1 | Full Parsed & Dialect-Tested | digital sidecar files (SDC, SDF, SPEF, LEF/DEF, UPF, SAIF, VCD) as constraint records; an OASIS layout lands here as a record when the gds extra is not installed |
| `script` | .py, .ipynb, .m, .vbs, .ael, .il, .skl, .tcl, .js, .ps1, .sh, .bat | -- | -- | -- | L1 | Full Parsed & Dialect-Tested | scripts and notebooks (Python, MATLAB, Tcl, shell, ...): functions, classes and structure |
| `table` | .csv, .tsv | -- | `table_max_mb`, `table_max_rows` | -- | L1 | Full Parsed & Dialect-Tested | CSV and TSV tables with their columns, types and row counts |
| `array` | .npy, .npz, .parquet, .h5, .hdf5, .mat | `numpy`, `h5py`, `scipy.io`, `pyarrow.parquet`, `fastparquet`, `polars` | -- | -- | L1 | Optional Extra | NPY, NPZ, HDF5, MAT and Parquet arrays: shapes and dtypes from the headers, and count, min, max and mean of numeric arrays within a value budget; NPY/NPZ need numpy even for the header |
| `kicad` | .kicad_pcb, .kicad_sch, .kicad_sym, .kicad_mod, .kicad_wks | -- | -- | -- | L1 | Full Parsed & Dialect-Tested | KiCad boards, schematics, symbol and footprint libraries: title block, nets, footprints |
| `eagle` | .schdoc, .pcbdoc, .prjpcb, .brd, .sch | -- | -- | -- | L1 | CATALOG_ONLY | Eagle XML boards and schematics; binary Altium documents (.schdoc/.pcbdoc/.prjpcb) are catalog-only with a note |
| `gerber` | .gbr, .gtl, .gbl, .gts, .gbs, .gto, .gbo, .gtp, .gbp, .gko, .gm1, .gm2, .gm3, .g1, .g2, .g3, .g4, .g5, .g6, .x2, .pho, .art | -- | -- | -- | L1 | Full Parsed & Dialect-Tested | Gerber layers: format, file function, apertures |
| `excellon` | .drl, .xln, .exc, .ncd | -- | -- | -- | L1 | Full Parsed & Dialect-Tested | Excellon drill files: stated units, tools and hole counts |
| `ipc356` | .ipc356 | -- | -- | -- | L1 | Full Parsed & Dialect-Tested | IPC-D-356 netlists: parameters, references, nets |
| `ipc2581` | .cvg, .xml | -- | -- | -- | L1 | Full Parsed & Dialect-Tested | IPC-2581 PCB exchange files (.cvg/.xml): board revision, dielectric stackup (thickness/Dk/Df), impedance constraints, components, and nets |
| `odb` | .odb | -- | -- | -- | L1 | MANIFEST_ONLY | ODB++ archives: job, units, steps and layers by name (manifest/directory listing only) |
| `text` | .md, .markdown, .txt, .text, .rst, .log, .adoc, .org | -- | -- | -- | L1/L3 | Full Parsed & Dialect-Tested | plain text files, and Markdown as documents with sections |
| `structured` | .yaml, .yml, .json, .toml | -- | -- | -- | L1 | Full Parsed & Dialect-Tested | YAML, JSON and TOML files as records |
| `zip` | .zip, .jar, .whl, .egg, .xpi, .vsix, .skprj, .zap | -- | -- | -- | L1 | Full Parsed & Dialect-Tested | ZIP-family archives: one entry each, members written to scratch and processed by their own connectors |
| `tar` | .tar, .tgz, .gz, .bz2, .xz | -- | -- | -- | L1 | Full Parsed & Dialect-Tested | TAR-family archives (.tar, .tgz, .tar.gz, .tar.bz2, .tar.xz): safe extraction rejecting links and traversal paths |
| `catalog` | *(anything; fallback)* | -- | -- | -- | L0 | Catalog + Hints Only | anything no connector claimed: one catalog entry (name, folder, type, size, hash, neighbours) so the file stays findable |
<!-- END GENERATED CONNECTOR TABLE -->

## Triggers: folders owned by one file

Two entries above have no extensions: they are found through a *trigger*, a
file name such as `meta.json`. When a folder holds one, that file is processed
first, and the connector may claim the folder's other files (they are listed
and watched for change, but never read on their own) or leave whole subfolders
out. This is how a folder-shaped record — a tuning-run directory, say —
becomes one asset instead of hundreds of stray files.

## Order

Built-ins are tried in the order of the table above. Connectors that share an
extension are each asked in turn, and one that does not recognise the file
steps aside (`accepts`); the next one is tried, and the catalog is last.
Third-party connectors register through the `design_kb.connectors` entry-point
group and are appended after the built-ins.

## What happens when an optional library appears later

Every file records which connector read it and which optional libraries that
connector had at the time. Installing a library (or setting an ingest setting
a connector follows) changes that record, so the next ordinary `dkb scan`
re-reads the affected files. You never need `--force` for this; `--force` is
for re-reading everything regardless.

## CST Studio Suite notes

- Exported Touchstone (`.sNp`), CSV and ASCII tables are already parsed by
  `sparam_file` and `table`.
- `cst` parses text `.par`, `.mcs` and CST VBA `.mod` files statically and
  registers binary `.cst`, `.mws`, `.sig` and binary `.mod` files with
  `runtime_required: true` and sibling folder hints (`Model/`, `Result/`,
  `Export/`). SPICE `.mod` files continue to route to `netlist`.
- Live reading of binary `.cst` projects (parameters, materials, ports,
  boundary conditions, mesh, S-parameters and optimizer history) is designed
  to mirror the Ansys connector (`ansys.py`): copy the project to library scratch
  and invoke CST's automation interface on a machine with CST installed. That
  runtime bridge is left unimplemented here because no CST installation is
  available on the test machine to verify it.
