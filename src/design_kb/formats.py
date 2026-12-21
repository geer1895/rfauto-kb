"""Which family of content each file extension belongs to.

The family only groups files in the coverage report; it never decides how a
file is processed. That is the connector registry's job. An extension with no
connector is still cataloged and reported under its family, which is how the
coverage report shows what is missing.
"""

from __future__ import annotations

FAMILIES: dict[str, tuple[str, ...]] = {
    "document": (
        "pdf", "docx", "doc", "dot", "docm", "pptx", "ppt", "pps", "xlsx", "xls", "xlsm",
        "md", "markdown", "txt", "text", "rst", "log", "adoc", "org", "html", "htm", "epub",
        "rtf", "odt", "odp", "ods", "wpd", "wb2", "chm", "mobi",
    ),
    "image": ("png", "jpg", "jpeg", "tif", "tiff", "bmp", "gif", "webp", "svg", "heic"),
    "s_param": ("s1p", "s2p", "s3p", "s4p", "s5p", "s6p", "s7p", "s8p", "snp", "ts",
                "cit", "cta", "cft", "mdf", "xnp", "p2d"),
    "netlist": (
        "sp", "spi", "cir", "ckt", "net", "spice", "mod", "lib", "scs", "cdl", "dspf",
        "va", "vams", "asc", "sub", "spf",
    ),
    "digital": (
        "v", "sv", "vhd", "vhdl", "sdc", "sdf", "spef", "lef", "def", "gds", "gds2",
        "oas", "vcd", "upf", "saif",
    ),
    "pcb": (
        "kicad_sch", "kicad_pcb", "kicad_pro", "kicad_sym", "kicad_mod", "kicad_wks",
        "schdoc", "pcbdoc", "prjpcb", "brd", "sch", "pcb", "gbr", "gtl", "gbl", "gts", "gbs",
        "gto", "gbo", "gtp", "gbp", "gko", "gm1", "gm2", "gm3",
        "g1", "g2", "g3", "g4", "g5", "g6", "pho", "art",
        "drl", "xln", "exc", "ncd",
        "x2", "ipc356", "cvg", "odb", "ibs",
    ),
    "script": ("py", "ipynb", "m", "vbs", "ael", "il", "skl", "tcl", "js", "ps1", "sh",
               "bat"),
    "config": ("yaml", "yml", "toml", "json", "jsonl", "ini", "cfg", "xml"),
    "em_project": (
        "aedt", "aedtz", "aedb", "hfss", "cst", "mws", "par", "sig", "mod", "mcs", "mph",
        "son", "wrk", "dsn", "ds", "ffd", "ffe", "msi", "pln", "pat",
    ),
    "cad": (
        "step", "stp", "iges", "igs", "stl", "obj", "ply", "3mf", "dxf", "dwg", "x_t",
        "x_b", "sat", "sab", "fcstd", "wrl",
    ),
    "data": ("csv", "tsv", "parquet", "h5", "hdf5", "mat", "tdms", "npy", "npz", "isf", "trc", "wfm", "spa"),
    "archive": ("zip", "7z", "rar", "tar", "gz", "tgz", "bz2", "xz", "jar", "whl", "egg", "xpi", "vsix", "skprj", "zap"),
}

_BY_EXT: dict[str, str] = {
    ext: family for family, exts in FAMILIES.items() for ext in exts
}


def family_of(ext: str) -> str:
    """Family name for a lowercase extension, or ``"other"``."""
    return _BY_EXT.get(ext.lstrip(".").lower(), "other")


# Family display order in the coverage report.
FAMILY_ORDER: tuple[str, ...] = (
    "document", "image", "s_param", "netlist", "digital", "pcb", "script", "config",
    "em_project", "cad", "data", "archive", "other",
)
