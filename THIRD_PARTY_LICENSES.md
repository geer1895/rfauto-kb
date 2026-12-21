# Third-Party Licenses & Attribution

`design-kb` (`rfauto-kb`) is licensed under the **Apache License 2.0** (`LICENSE`).
All runtime dependencies and optional extras use permissive licenses compatible with
Apache-2.0 distribution, and no GPL/AGPL/LGPL code is vendored or required.

## Core Runtime Dependencies

| Package | License | Purpose |
| :--- | :--- | :--- |
| `typer` | MIT | Command-line interface (`dkb`) |
| `pyyaml` | MIT | YAML parsing for recipes, rules, and records |

## Optional Extras (Permissive Only)

| Extra | Packages | License(s) |
| :--- | :--- | :--- |
| `mcp` | `mcp` | MIT |
| `docs` | `pdfplumber`, `pypdf`, `python-docx`, `python-pptx`, `openpyxl`, `beautifulsoup4`, `pillow` | MIT / BSD-3-Clause / HPND |
| `ocr` | `pypdfium2`, `rapidocr-onnxruntime` | Apache-2.0 / BSD-3-Clause |
| `ansys` | `pyaedt` | MIT (requires licensed AEDT installed by user) |
| `data` | `numpy`, `h5py`, `pyarrow`, `scipy` | BSD-3-Clause / Apache-2.0 |
| `vectors` | `onnxruntime`, `tokenizers`, `numpy` | MIT / Apache-2.0 / BSD-3-Clause |
| `ann` | `usearch`, `sqlite-vec` | Apache-2.0 / MIT |
| `docling` | `docling` | MIT (requires user-supplied local artifacts) |
| `gds` | `gdstk` | BSL-1.0 |

## Ecosystem Assets

- `assets/rfauto-ecosystem-{light,dark}.svg` and `assets/rfauto-ecosystem-zh-{light,dark}.svg`
  are shared from the RFAuto open-source ecosystem (`Apache-2.0`).

## Notes

- No model weights are bundled or downloaded at runtime.
- No external CDN scripts, stylesheets, or fonts are loaded by the local web UI.
