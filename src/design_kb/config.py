"""Library configuration: where the roots are and how ingestion behaves."""

from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

HOME_ENV = "DKB_HOME"
CONFIG_NAME = "dkb.toml"

DEFAULT_EXCLUDE_DIRS = (
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache",
    ".ruff_cache", ".pytest_cache",
)


def default_home() -> Path:
    value = os.environ.get(HOME_ENV)
    if value:
        return Path(value).expanduser()
    return Path.home() / ".design-kb"


@dataclass
class RootConfig:
    """A folder on disk that gets scanned. Never written to."""

    name: str
    path: Path
    exclude: list[str] = field(default_factory=list)  # glob patterns, posix separators
    nda: bool = False  # sensitive: its contents are never exported

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "path": str(self.path), "exclude": list(self.exclude),
                "nda": self.nda}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RootConfig:
        return cls(
            name=str(data["name"]),
            path=Path(str(data["path"])),
            exclude=[str(p) for p in data.get("exclude", [])],
            nda=_coerce_bool(f"roots.{data['name']}.nda", data.get("nda", False)),
        )


@dataclass
class AttachedLibraryConfig:
    """Another local design-kb library mounted read-only for federated queries."""

    name: str
    path: Path
    allow_nda: bool = False
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": str(self.path),
            "allow_nda": self.allow_nda,
            "enabled": self.enabled,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AttachedLibraryConfig:
        if not isinstance(data, dict):
            raise ValueError(
                f"attached_libraries entry must be a table, got {type(data).__name__}"
            )
        name = str(data.get("name") or "").strip()
        if not name:
            raise ValueError("attached_libraries entry requires a non-empty 'name'")
        raw_path = str(data.get("path") or "").strip()
        if not raw_path:
            raise ValueError(f"attached_libraries.{name} requires a non-empty 'path'")
        return cls(
            name=name,
            path=Path(raw_path),
            allow_nda=_coerce_bool(
                f"attached_libraries.{name}.allow_nda", data.get("allow_nda", False)
            ),
            enabled=_coerce_bool(
                f"attached_libraries.{name}.enabled", data.get("enabled", True)
            ),
        )


@dataclass
class IngestSettings:
    batch_size: int = 50
    max_file_mb: int = 512
    # Bounds of the table connector (CSV, TSV): what it reads of one table at most.
    table_max_mb: int = 64
    table_max_rows: int = 2_000_000
    archive_max_members: int = 5000
    archive_max_total_mb: int = 4096  # unpacked size of what is written to disk
    archive_max_hash_mb: int = 2048  # unpacked size of what is only hashed, per archive
    archive_depth: int = 2
    exclude_dirs: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDE_DIRS))
    # Reading the text in pictures and scanned pages. Does nothing until the ocr extra is installed.
    ocr: bool = True
    ocr_max_pages: int = 200  # per PDF
    ocr_max_pixels: int = 20_000_000  # a larger picture is scaled down before it is read
    doc_budget_s: int = 300  # per document, for the slow passes: tables, recognition
    # The program that converts DOC, PPT, XLS and RTF (LibreOffice's soffice). Found on the PATH when empty.
    office_converter: str = ""
    # Reading Ansys projects through AEDT (needs PyAEDT and Ansys Electronics Desktop). Off: it starts AEDT.
    ansys_read: bool = False
    ansys_version: str = ""  # e.g. "2025.1"; the newest installed when empty
    ansys_timeout_s: int = 900
    ansys_copy_mb: int = 500  # a project with larger results is not copied for reading
    # Reading PDFs: "default" (the built-in reader) or "docling" (the optional Docling backend,
    # which needs the docling extra and a local folder of model artifacts; nothing is downloaded).
    pdf_backend: str = "default"
    docling_artifacts_dir: str = ""
    # On-demand single-file AEDT reads via `dkb read` / `dkb_read_file` (excluded from connector stamp).
    # Requires `ansys_read = true` as well unless overridden one-shot with `--allow-aedt` / `allow_aedt`.
    ansys_agent_read: bool = False
    # Optional rfauto-contract physics audit during S-parameter ingestion (defaults off).
    contract_check: bool = False
    # Opt-in rasterization & curve digitization of PDF figures during scan (defaults off).
    digitize_pdf_figures: bool = False


@dataclass
class ModelSettings:
    """Where a text model and a vision model can be reached, if anywhere. OpenAI-compatible endpoints.

    There is no default: without these nothing in the package talks to a model.
    The API key is never stored; the name of the environment variable that holds it is.
    """

    chat_base_url: str = ""
    chat_model: str = ""
    chat_api_key_env: str = ""
    vision_base_url: str = ""  # empty: the chat endpoint is asked for pictures too
    vision_model: str = ""
    vector_encoder: str = ""  # empty: the built-in word-hashing encoder
    reranker: str = ""  # empty: off; else folder holding a local ONNX cross-encoder
    # Where vectors are looked up: empty (an approximate index when its extra is installed, else the
    # exact in-memory scan), "flat" (always the exact scan), "usearch" or "sqlite-vec".
    vector_index: str = ""
    # Preferred ONNX Runtime execution provider: empty/"cpu", "dml", "cuda", "coreml", "openvino", or "auto".
    onnx_provider: str = ""


@dataclass
class SearchSettings:
    """Query-time search options."""

    query_expansion: bool = True  # bilingual RF/EM synonym recall in hybrid/word search
    synonyms_file: str = ""  # optional path (relative to library home or absolute) to extra synonym groups


@dataclass
class DedupSettings:
    """Near-duplicate records: which copies of one text are folded behind a canonical asset."""

    # The share of distinct words two texts of one kind must hold in common to count as copies
    # (0.5–1.0).
    similarity: float = 0.9
    # A shorter text is not compared for nearness — too little to tell a copy from a passage on
    # the same subject — and only groups as an exact copy: same kind, title and words.
    min_chars: int = 200


def _coerce_bool(key: str, value: Any) -> bool:
    if isinstance(value, bool):
        return value
    raise ValueError(f"config option {key!r} must be a boolean, got {type(value).__name__}")


def _coerce_int(key: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"config option {key!r} must be an integer, got {type(value).__name__}")
    return value


def _coerce_float(key: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"config option {key!r} must be a number, got {type(value).__name__}")
    return float(value)


def _coerce_ingest_value(key: str, current: Any, value: Any) -> Any:
    if isinstance(current, bool):
        return _coerce_bool(f"ingest.{key}", value)
    if isinstance(current, int):
        return _coerce_int(f"ingest.{key}", value)
    if isinstance(current, float):
        return _coerce_float(f"ingest.{key}", value)
    if isinstance(current, str):
        if not isinstance(value, str):
            raise ValueError(f"config option 'ingest.{key}' must be a string, got {type(value).__name__}")
        return value
    if isinstance(current, list):
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError(f"config option 'ingest.{key}' must be a list of strings")
        return list(value)
    return value


@dataclass
class LibraryConfig:
    home: Path
    roots: list[RootConfig] = field(default_factory=list)
    ingest: IngestSettings = field(default_factory=IngestSettings)
    connectors_disabled: list[str] = field(default_factory=list)
    models: ModelSettings = field(default_factory=ModelSettings)
    search: SearchSettings = field(default_factory=SearchSettings)
    dedup: DedupSettings = field(default_factory=DedupSettings)
    # Substrate constants a person attested, by the name designs record for the substrate (or by the
    # material part of it): name -> {"er": ..., "h_mm": ...}. The library never looks these up itself.
    substrates: dict[str, dict[str, float]] = field(default_factory=dict)
    # Optional feature flag overrides: feature_id -> bool.
    features: dict[str, bool] = field(default_factory=dict)
    # Optional read-only peer libraries for multi-library federation.
    attached_libraries: list[AttachedLibraryConfig] = field(default_factory=list)

    @property
    def path(self) -> Path:
        return self.home / CONFIG_NAME

    @classmethod
    def load(cls, home: str | Path | None = None) -> LibraryConfig:
        home_path = Path(home).expanduser() if home else default_home()
        config = cls(home=home_path)
        if config.path.is_file():
            from .textutil import read_text_auto

            raw = tomllib.loads(read_text_auto(config.path))
            config.roots = [RootConfig.from_dict(r) for r in raw.get("roots", [])]
            ingest = raw.get("ingest", {})
            for key in IngestSettings.__dataclass_fields__:
                if key in ingest:
                    current = getattr(config.ingest, key)
                    setattr(config.ingest, key, _coerce_ingest_value(key, current, ingest[key]))
            config.connectors_disabled = [str(x) for x in raw.get("connectors", {}).get("disabled", [])]
            for key in ModelSettings.__dataclass_fields__:
                if key in raw.get("models", {}):
                    setattr(config.models, key, str(raw["models"][key]))
            search_raw = raw.get("search", {})
            if "query_expansion" in search_raw:
                config.search.query_expansion = _coerce_bool(
                    "search.query_expansion", search_raw["query_expansion"]
                )
            if "synonyms_file" in search_raw:
                config.search.synonyms_file = str(search_raw["synonyms_file"])
            dedup_raw = raw.get("dedup", {})
            for key in DedupSettings.__dataclass_fields__:
                if key in dedup_raw:
                    current = getattr(config.dedup, key)
                    if isinstance(current, int) and not isinstance(current, bool):
                        setattr(config.dedup, key, _coerce_int(f"dedup.{key}", dedup_raw[key]))
                    else:
                        setattr(config.dedup, key, _coerce_float(f"dedup.{key}", dedup_raw[key]))
            for name, entry in raw.get("substrates", {}).items():
                numbers = {
                    key: float(entry[key])
                    for key in ("er", "h_mm")
                    if isinstance(entry, dict)
                    and isinstance(entry.get(key), (int, float))
                    and not isinstance(entry.get(key), bool)
                }
                if numbers:
                    config.substrates[str(name)] = numbers
            features_raw = raw.get("features")
            if features_raw is not None:
                if not isinstance(features_raw, dict):
                    raise ValueError(
                        f"config section 'features' must be a table, got {type(features_raw).__name__}"
                    )
                for key, value in features_raw.items():
                    config.features[str(key)] = _coerce_bool(f"features.{key}", value)
            attached_raw = raw.get("attached_libraries", [])
            if attached_raw is not None:
                if not isinstance(attached_raw, list):
                    raise ValueError(
                        "config section 'attached_libraries' must be a list of tables, "
                        f"got {type(attached_raw).__name__}"
                    )
                config.attached_libraries = [
                    AttachedLibraryConfig.from_dict(entry) for entry in attached_raw
                ]
        return config

    def save(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)

        def quote(value: Any) -> str:
            # JSON string syntax is valid TOML basic-string syntax for these values.
            return json.dumps(str(value), ensure_ascii=False)

        lines = ["# design-kb library configuration. Written by `dkb`; edit freely.", ""]
        ingest = asdict(self.ingest)
        lines.append("[ingest]")
        for key, value in ingest.items():
            if isinstance(value, bool):
                lines.append(f"{key} = {'true' if value else 'false'}")
            elif isinstance(value, (int, float)):
                lines.append(f"{key} = {value}")
            elif isinstance(value, str):
                lines.append(f"{key} = {quote(value)}")
            else:
                lines.append(f"{key} = [{', '.join(quote(v) for v in value)}]")
        lines += ["", "[connectors]", f"disabled = [{', '.join(quote(v) for v in self.connectors_disabled)}]"]
        if any(asdict(self.models).values()):
            lines += ["", "[models]"]
            lines += [f"{key} = {quote(value)}" for key, value in asdict(self.models).items() if value]
        if not self.search.query_expansion or self.search.synonyms_file:
            lines += ["", "[search]", f"query_expansion = {'true' if self.search.query_expansion else 'false'}"]
            if self.search.synonyms_file:
                lines.append(f"synonyms_file = {quote(self.search.synonyms_file)}")
        dedup = asdict(self.dedup)
        if dedup != asdict(DedupSettings()):
            lines += ["", "[dedup]"]
            lines += [f"{key} = {value}" for key, value in dedup.items()]
        for name, numbers in self.substrates.items():
            lines += ["", f"[substrates.{quote(name)}]"]
            lines += [f"{key} = {value}" for key, value in numbers.items()]
        if self.features:
            lines += ["", "[features]"]
            for key in sorted(self.features):
                val = _coerce_bool(f"features.{key}", self.features[key])
                toml_key = key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else quote(key)
                lines.append(f"{toml_key} = {'true' if val else 'false'}")
        for root in self.roots:
            lines += ["", "[[roots]]", f"name = {quote(root.name)}",
                      f"path = {quote(root.path)}", f"nda = {'true' if root.nda else 'false'}",
                      f"exclude = [{', '.join(quote(p) for p in root.exclude)}]"]
        for attached in self.attached_libraries:
            lines += [
                "",
                "[[attached_libraries]]",
                f"name = {quote(attached.name)}",
                f"path = {quote(attached.path)}",
                f"allow_nda = {'true' if attached.allow_nda else 'false'}",
                f"enabled = {'true' if attached.enabled else 'false'}",
            ]
        payload = "\n".join(lines) + "\n"
        tmp = self.home / f".{CONFIG_NAME}.{os.getpid()}.tmp"
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.path)

    def root(self, name: str) -> RootConfig | None:
        for candidate in self.roots:
            if candidate.name == name:
                return candidate
        return None

    def feature_enabled(self, feature_id: str) -> bool:
        """Return whether ``feature_id`` is enabled for this library config and environment."""
        from .features import is_feature_enabled

        return is_feature_enabled(feature_id, config=self)

    def set_feature(self, feature_id: str, enabled: bool) -> None:
        """Set a validated feature flag override on this config (does not write to disk)."""
        if not isinstance(feature_id, str) or not feature_id.strip():
            raise ValueError("feature_id must be a non-empty string")
        if not isinstance(enabled, bool):
            raise ValueError(
                f"feature value for {feature_id!r} must be a boolean, got {type(enabled).__name__}"
            )
        from .features import known_feature_ids

        fid = feature_id.strip()
        if fid not in known_feature_ids():
            raise ValueError(f"unknown feature: {fid!r}")
        self.features[fid] = enabled
