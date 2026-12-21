"""Vectors: optional, and never quiet about which encoder made them.

A vector is only as good as the encoder behind it, so the encoder's name is
stored with every vector and nothing pretends two encoders are interchangeable.

Two encoders ship:

- :class:`TokenHashingEncoder`: the standard library only, nothing to install,
  nothing downloaded. Each word is hashed into one of a fixed number of slots,
  so two texts are close when they share words, the rarer the more. It is not
  semantic: "power divider" and "Wilkinson" are strangers to it. It earns its
  keep where word search is too strict, by ranking texts that share most of
  the question's words even when they lack one.
- :class:`OnnxEncoder`: a sentence-embedding model exported to ONNX, loaded
  from a folder on this machine. It needs the ``vectors`` extra. Nothing is
  ever downloaded at run time: the model is where the user put it.

Search by vector and search by words are combined by reciprocal rank fusion
(:func:`fuse`), which needs no scores to be comparable.

At rank time the vectors are looked up through the index backend configured
under ``[models] vector_index`` (see :mod:`design_kb.vector_index`): the exact
in-memory scan by default, or a disk-backed approximate index whose health is
checked against this table on every open.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
from array import array
from collections.abc import Iterable, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol

from .config import CONFIG_NAME, LibraryConfig
from .store import Store, _chunks
from .textutil import tokenize
from .vector_index import cached_backend, db_home, invalidate_index

HASH_SLOTS = 256
MAX_EMBED_CHARS = 4000
DEFAULT_EMBED_KINDS = (
    "section", "document", "table", "figure", "image", "vector", "description", "extraction",
    "rule", "template", "recipe", "sensitivity_ranking", "verified_design", "design_run", "design_point",
)
_ONNX_CANDIDATES = (
    "model.onnx",
    "model_quantized.onnx",
    "model_int8.onnx",
    "model_qint8_avx512_vnni.onnx",
    "onnx/model.onnx",
    "onnx/model_quantized.onnx",
    "onnx/model_int8.onnx",
    "onnx/model_qint8_avx512_vnni.onnx",
)
_TOKENIZER_CANDIDATES = ("tokenizer.json", "onnx/tokenizer.json")


class Encoder(Protocol):
    name: str
    dim: int

    def encode(self, texts: list[str]) -> list[list[float]]: ...

    def encode_queries(self, texts: list[str]) -> list[list[float]]: ...

    def encode_passages(self, texts: list[str]) -> list[list[float]]: ...


class TokenHashingEncoder:
    """Words hashed into fixed slots. Deterministic, offline, and no more than word overlap."""

    name = "token-hashing-" + str(HASH_SLOTS) + "-v1"
    dim = HASH_SLOTS

    def encode(self, texts: list[str]) -> list[list[float]]:
        out = []
        for text in texts:
            vector = [0.0] * HASH_SLOTS
            for token in tokenize(text[:MAX_EMBED_CHARS]):
                if len(token) < 2:
                    continue
                digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
                slot = int.from_bytes(digest[:4], "little") % HASH_SLOTS
                vector[slot] += 1.0 if digest[4] & 1 else -1.0
            out.append(_unit(vector))
        return out

    def encode_queries(self, texts: list[str]) -> list[list[float]]:
        return self.encode(texts)

    def encode_passages(self, texts: list[str]) -> list[list[float]]:
        return self.encode(texts)


_ONNX_PROVIDER_ALIASES: dict[str, str] = {
    "dml": "DmlExecutionProvider",
    "directml": "DmlExecutionProvider",
    "cuda": "CUDAExecutionProvider",
    "coreml": "CoreMLExecutionProvider",
    "openvino": "OpenVINOExecutionProvider",
}
_ONNX_AUTO_ORDER: tuple[str, ...] = (
    "CUDAExecutionProvider",
    "DmlExecutionProvider",
    "CoreMLExecutionProvider",
    "OpenVINOExecutionProvider",
)


def resolve_onnx_providers(onnxruntime_mod: Any, preference: str = "") -> list[str]:
    """Resolve ONNX Runtime execution providers strictly against available ones, with CPU fallback."""
    raw = (preference or os.environ.get("DKB_ONNX_PROVIDER", "")).strip().lower()
    if not raw or raw == "cpu":
        return ["CPUExecutionProvider"]
    try:
        available = list(onnxruntime_mod.get_available_providers())
    except Exception:
        available = []
    avail_set = set(available)
    if raw == "auto":
        candidates = [ep for ep in _ONNX_AUTO_ORDER if ep in avail_set]
    else:
        mapped = _ONNX_PROVIDER_ALIASES.get(raw)
        candidates = [mapped] if (mapped and mapped in avail_set) else []
    if "CPUExecutionProvider" not in candidates:
        candidates.append("CPUExecutionProvider")
    return candidates


def _onnx_session_options(onnxruntime: Any) -> Any:
    """Create tuned CPU SessionOptions with graph optimizations and bounded thread count."""
    opts = onnxruntime.SessionOptions()
    opts.graph_optimization_level = onnxruntime.GraphOptimizationLevel.ORT_ENABLE_ALL
    opts.intra_op_num_threads = max(1, (os.cpu_count() or 2) // 2)
    return opts


def _cache_get(store: Store, cache_key: str) -> bytes | None:
    getter = getattr(store, "get_cached_inference", None)
    if not callable(getter):
        return None
    try:
        return getter(cache_key)
    except sqlite3.OperationalError:
        return None


def _cache_set(store: Store, cache_key: str, kind: str, model_id: str, value_blob: bytes) -> None:
    setter = getattr(store, "set_cached_inference", None)
    if not callable(setter):
        return
    conn = getattr(store, "conn", None)
    was_in_tx = bool(getattr(conn, "in_transaction", False))
    try:
        setter(cache_key, kind, model_id, value_blob)
        if not was_in_tx:
            store.commit()
    except sqlite3.OperationalError:
        return


def _find_first(folder: Path, candidates: tuple[str, ...]) -> Path | None:
    for rel in candidates:
        path = folder / rel
        if path.is_file():
            return path
    return None


_SPECIAL_TOKENS = frozenset({"<s>", "</s>", "<pad>", "[CLS]", "[SEP]", "[PAD]", "<unk>"})


class OnnxEncoder:
    """A sentence-embedding model in ONNX form, from a folder that holds ``model.onnx`` and ``tokenizer.json``."""

    def __init__(self, model_dir: Path, *, provider: str = "") -> None:
        try:
            import numpy as np
            import onnxruntime
            import tokenizers
        except ImportError as exc:
            raise RuntimeError(
                "reading a local embedding model needs onnxruntime, tokenizers and numpy "
                '(pip install -e ".[vectors]")'
            ) from exc
        folder = Path(model_dir)
        model_path = _find_first(folder, _ONNX_CANDIDATES)
        tokenizer_path = _find_first(folder, _TOKENIZER_CANDIDATES)
        if model_path is None or tokenizer_path is None:
            raise FileNotFoundError(
                f"not an embedding model folder (model.onnx and tokenizer.json): {folder}"
            )
        meta: dict[str, Any] = {}
        meta_path = folder / "dkb_encoder.json"
        if meta_path.is_file():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self._np = np
        self.tokenizer = tokenizers.Tokenizer.from_file(str(tokenizer_path))
        self.session = onnxruntime.InferenceSession(
            str(model_path),
            sess_options=_onnx_session_options(onnxruntime),
            providers=resolve_onnx_providers(onnxruntime, provider),
        )
        self.active_providers = list(self.session.get_providers())
        self.name = str(meta.get("name") or f"onnx:{folder.name}")
        self.max_length = int(meta.get("max_length") or 256)
        self.pooling = str(meta.get("pooling") or "mean").lower()
        is_e5 = bool(re.search(r"(?:^|[-_/.])e5(?:[-_/.]|$)", folder.name.lower()))
        self.query_prefix = str(meta.get("query_prefix") if "query_prefix" in meta else ("query: " if is_e5 else ""))
        self.passage_prefix = str(
            meta.get("passage_prefix") if "passage_prefix" in meta else ("passage: " if is_e5 else "")
        )
        self.tokenizer.enable_truncation(max_length=self.max_length)
        self._pad_id = self._resolve_pad_id()
        self._special_ids = self._resolve_special_ids()
        self._output_names = [o.name for o in self.session.get_outputs()]
        self._out_name = self._output_names[0]
        self._input_names = {given.name for given in self.session.get_inputs()}
        self.dim = self._resolve_dim(folder)

    @property
    def supports_sparse(self) -> bool:
        return "sparse_vecs" in getattr(self, "_output_names", ())

    @property
    def supports_colbert(self) -> bool:
        return "colbert_vecs" in getattr(self, "_output_names", ())

    @property
    def supports_multi_head(self) -> bool:
        return self.supports_sparse or self.supports_colbert

    @property
    def token_embedding_space(self) -> str:
        """Projection space emitted by ``encode_token_embeddings`` by default."""
        return "colbert" if self.supports_colbert else "dense"

    def _resolve_pad_id(self) -> int:
        for tok in ("<pad>", "[PAD]"):
            tid = self.tokenizer.token_to_id(tok)
            if tid is not None:
                return int(tid)
        return 0

    def _resolve_special_ids(self) -> frozenset[int]:
        ids: set[int] = set()
        for tok in _SPECIAL_TOKENS:
            tid = self.tokenizer.token_to_id(tok)
            if tid is not None:
                ids.add(int(tid))
        return frozenset(ids)

    def _resolve_dim(self, folder: Path) -> int:
        out_shape = self.session.get_outputs()[0].shape
        if isinstance(out_shape[-1], int) and out_shape[-1] > 0:
            return int(out_shape[-1])
        for cfg_rel in ("config.json", "onnx/config.json"):
            cfg = folder / cfg_rel
            if cfg.is_file():
                data = json.loads(cfg.read_text(encoding="utf-8"))
                if isinstance(data.get("hidden_size"), int):
                    return int(data["hidden_size"])
        return len(self._encode_raw(["probe"])[0])

    def _build_feeds(
        self,
        texts: list[str],
        *,
        max_length: int | None = None,
        char_limit: int | None = MAX_EMBED_CHARS,
    ) -> tuple[list[Any], Any, dict[str, Any]]:
        np = self._np
        effective_max = self.max_length if max_length is None else int(max_length)
        inputs = [text[:char_limit] for text in texts] if char_limit is not None else texts
        encoded = self.tokenizer.encode_batch(inputs)
        width = min(effective_max, max((len(item.ids) for item in encoded), default=1) or 1)
        ids = np.asarray(
            [item.ids[:width] + [self._pad_id] * (width - len(item.ids[:width])) for item in encoded],
            dtype=np.int64,
        )
        mask_rows = []
        for item in encoded:
            raw_mask = getattr(item, "attention_mask", None)
            if raw_mask is not None and len(raw_mask) >= min(len(item.ids), width):
                m_row = [int(v) for v in list(raw_mask)[:width]]
                m_row.extend([0] * (width - len(m_row)))
            else:
                valid = min(len(item.ids), width)
                m_row = [1] * valid + [0] * (width - valid)
            mask_rows.append(m_row)
        mask = np.asarray(mask_rows, dtype=np.int64)
        feeds: dict[str, Any] = {}
        if "input_ids" in self._input_names:
            feeds["input_ids"] = ids
        if "attention_mask" in self._input_names:
            feeds["attention_mask"] = mask
        if "token_type_ids" in self._input_names:
            feeds["token_type_ids"] = np.asarray(
                [
                    (list(getattr(item, "type_ids", None) or [0] * len(item.ids))[:width])
                    + [0] * (width - min(len(item.ids), width))
                    for item in encoded
                ],
                dtype=np.int64,
            )
        return encoded, mask, feeds

    def _pool_dense(self, hidden: Any, mask: Any) -> list[list[float]]:
        np = self._np
        arr = np.asarray(hidden, dtype=np.float32)
        if arr.ndim == 2:
            pooled = arr
        elif self.pooling == "cls":
            pooled = arr[:, 0, :]
        else:
            attention = mask.astype(np.float32)[:, :, None]
            pooled = (arr * attention).sum(axis=1) / np.maximum(attention.sum(axis=1), 1e-9)
        norms = np.linalg.norm(pooled, axis=1, keepdims=True)
        normalized = pooled / np.maximum(norms, 1e-12)
        return normalized.tolist()

    def _encode_raw(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        _encoded, mask, feeds = self._build_feeds(texts)
        hidden = self.session.run([self._out_name], feeds)[0]
        return self._pool_dense(hidden, mask)

    def encode_multi_head(
        self,
        texts: list[str],
        *,
        return_sparse: bool = True,
        return_colbert: bool = False,
        max_length: int | None = None,
        top_sparse: int = 128,
    ) -> dict[str, Any]:
        """Run the ONNX session once to obtain dense, optional sparse, and optional ColBERT heads."""
        want_sparse = bool(return_sparse and self.supports_sparse)
        want_colbert = bool(return_colbert and self.supports_colbert)
        if not texts:
            empty: dict[str, Any] = {"dense": []}
            if want_sparse:
                empty["sparse"] = []
            if want_colbert:
                empty["colbert"] = []
            return empty

        requested = [self._out_name]
        if want_sparse and "sparse_vecs" not in requested:
            requested.append("sparse_vecs")
        if want_colbert and "colbert_vecs" not in requested:
            requested.append("colbert_vecs")

        restore_trunc = max_length is not None and int(max_length) != self.max_length
        if restore_trunc:
            self.tokenizer.enable_truncation(max_length=int(max_length))
        try:
            encoded, mask, feeds = self._build_feeds(texts, max_length=max_length)
            raw_outputs = self.session.run(requested, feeds)
        finally:
            if restore_trunc:
                self.tokenizer.enable_truncation(max_length=self.max_length)

        np = self._np
        out_map = dict(zip(requested, raw_outputs, strict=True))
        result: dict[str, Any] = {
            "dense": self._pool_dense(out_map[self._out_name], mask),
        }
        special_ids = getattr(self, "_special_ids", None)
        if special_ids is None:
            special_ids = self._resolve_special_ids()

        if want_sparse:
            sparse_tensor = np.asarray(out_map["sparse_vecs"], dtype=np.float32)
            sparse_rows: list[dict[str, float]] = []
            for row_idx, item in enumerate(encoded):
                weights = sparse_tensor[row_idx].reshape(-1)
                limit_pos = min(len(item.ids), len(weights), int(mask.shape[1]))
                row_map: dict[str, float] = {}
                for pos in range(limit_pos):
                    if int(mask[row_idx, pos]) == 0:
                        continue
                    tid = int(item.ids[pos])
                    if tid in special_ids:
                        continue
                    w = float(weights[pos])
                    if w <= 0.0:
                        continue
                    tok = self.tokenizer.id_to_token(tid)
                    if not tok or tok in _SPECIAL_TOKENS:
                        continue
                    norm_tok = tok.replace("\u2581", "").strip().lower()
                    if not norm_tok:
                        continue
                    prev = row_map.get(norm_tok, 0.0)
                    if w > prev:
                        row_map[norm_tok] = w
                top_items = sorted(row_map.items(), key=lambda kv: (-kv[1], kv[0]))[:top_sparse]
                sparse_rows.append({tok: round(val, 6) for tok, val in top_items})
            result["sparse"] = sparse_rows

        if want_colbert:
            colbert_tensor = np.asarray(out_map["colbert_vecs"], dtype=np.float32)
            colbert_rows: list[list[list[float]]] = []
            for row_idx, item in enumerate(encoded):
                mat = colbert_tensor[row_idx]
                limit_pos = min(len(item.ids), int(mat.shape[0]), int(mask.shape[1]))
                keep_pos = [
                    pos
                    for pos in range(limit_pos)
                    if int(mask[row_idx, pos]) != 0 and int(item.ids[pos]) not in special_ids
                ]
                if not keep_pos:
                    colbert_rows.append([])
                    continue
                kept = mat[keep_pos]
                norms = np.linalg.norm(kept, axis=1, keepdims=True)
                normalized = kept / np.maximum(norms, 1e-12)
                colbert_rows.append(normalized.tolist())
            result["colbert"] = colbert_rows

        return result

    def encode_token_embeddings(
        self,
        text: str,
        *,
        max_length: int = 4096,
        prefer_space: str = "auto",
    ) -> tuple[list[tuple[int, int]], list[list[float]]]:
        """Return ``(char_offsets, token_vectors)`` from a single ONNX pass for late chunking."""
        space = (prefer_space or "auto").strip().lower()
        if space not in ("auto", "dense", "colbert"):
            raise ValueError(f"unknown prefer_space {prefer_space!r}; expected auto, dense, or colbert")
        if space == "colbert":
            if not self.supports_colbert:
                raise RuntimeError(
                    f"encoder {self.name} does not expose a 'colbert_vecs' output head"
                )
            out_name = "colbert_vecs"
        elif space == "dense":
            out_name = self._out_name
        else:
            out_name = "colbert_vecs" if self.supports_colbert else self._out_name
        if not text:
            return [], []
        restore_trunc = int(max_length) != self.max_length
        if restore_trunc:
            self.tokenizer.enable_truncation(max_length=int(max_length))
        try:
            encoded, mask, feeds = self._build_feeds([text], max_length=max_length, char_limit=None)
            raw = self.session.run([out_name], feeds)[0]
        finally:
            if restore_trunc:
                self.tokenizer.enable_truncation(max_length=self.max_length)

        np = self._np
        arr = np.asarray(raw, dtype=np.float32)
        if arr.ndim != 3:
            raise RuntimeError(
                f"encoder {self.name} output {out_name!r} has {arr.ndim} dimensions; "
                "token embeddings require a 3D tensor"
            )
        item = encoded[0]
        raw_offsets = list(getattr(item, "offsets", None) or [])
        special_ids = getattr(self, "_special_ids", None)
        if special_ids is None:
            special_ids = self._resolve_special_ids()
        limit_pos = min(len(item.ids), int(arr.shape[1]), int(mask.shape[1]), len(raw_offsets))
        offsets: list[tuple[int, int]] = []
        keep_pos: list[int] = []
        for pos in range(limit_pos):
            if int(mask[0, pos]) == 0:
                continue
            if int(item.ids[pos]) in special_ids:
                continue
            off_s, off_e = raw_offsets[pos]
            offsets.append((int(off_s), int(off_e)))
            keep_pos.append(pos)
        if not keep_pos:
            return [], []
        return offsets, arr[0, keep_pos, :].tolist()

    def encode(self, texts: list[str]) -> list[list[float]]:
        return self.encode_passages(texts)

    def encode_queries(self, texts: list[str]) -> list[list[float]]:
        prefixed = [self.query_prefix + t for t in texts] if self.query_prefix else texts
        return self._encode_raw(prefixed)

    def encode_passages(self, texts: list[str]) -> list[list[float]]:
        prefixed = [self.passage_prefix + t for t in texts] if self.passage_prefix else texts
        return self._encode_raw(prefixed)


def encoder_from(spec: str, *, provider: str = "") -> Encoder:
    """``"hashing"`` for the built-in one; anything else is a folder that holds a model."""
    if spec in ("hashing", "token-hashing", ""):
        return TokenHashingEncoder()
    return OnnxEncoder(Path(spec).expanduser(), provider=provider)


@lru_cache(maxsize=4)
def encoder_cached(spec: str, provider: str = "") -> Encoder:
    """Reuse a loaded encoder across queries within the same process."""
    return encoder_from(spec, provider=provider)


class Reranker(Protocol):
    name: str

    def score(self, query: str, passages: list[str]) -> list[float]: ...


class OnnxReranker:
    """A cross-encoder reranker in ONNX form, loaded strictly from a local folder."""

    def __init__(self, model_dir: Path, *, provider: str = "") -> None:
        try:
            import numpy as np
            import onnxruntime
            import tokenizers
        except ImportError as exc:
            raise RuntimeError(
                "reading a local reranker model needs onnxruntime, tokenizers and numpy "
                '(pip install -e ".[vectors]")'
            ) from exc
        folder = Path(model_dir)
        model_path = _find_first(folder, _ONNX_CANDIDATES)
        tokenizer_path = _find_first(folder, _TOKENIZER_CANDIDATES)
        if model_path is None or tokenizer_path is None:
            raise FileNotFoundError(
                f"not a reranker model folder (model.onnx and tokenizer.json): {folder}"
            )
        meta: dict[str, Any] = {}
        meta_path = folder / "dkb_reranker.json"
        if meta_path.is_file():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self._np = np
        self.name = str(meta.get("name") or f"onnx:{folder.name}")
        self.max_length = int(meta.get("max_length") or 256)
        self.tokenizer = tokenizers.Tokenizer.from_file(str(tokenizer_path))
        self.tokenizer.enable_truncation(max_length=self.max_length)
        self.session = onnxruntime.InferenceSession(
            str(model_path),
            sess_options=_onnx_session_options(onnxruntime),
            providers=resolve_onnx_providers(onnxruntime, provider),
        )
        self.active_providers = list(self.session.get_providers())
        self._input_names = {given.name for given in self.session.get_inputs()}
        self._out_name = self.session.get_outputs()[0].name
        self._pad_id = 1
        for tok in ("<pad>", "[PAD]"):
            tid = self.tokenizer.token_to_id(tok)
            if tid is not None:
                self._pad_id = int(tid)
                break

    def score(self, query: str, passages: list[str], *, batch: int = 16) -> list[float]:
        """Score ``(query, passage)`` pairs and return relevance probabilities in ``(0, 1)``."""
        if not passages:
            return []
        np = self._np
        out: list[float] = []
        for start in range(0, len(passages), batch):
            pairs = [(query, p[:MAX_EMBED_CHARS]) for p in passages[start : start + batch]]
            encoded = self.tokenizer.encode_batch(pairs)
            width = min(self.max_length, max((len(item.ids) for item in encoded), default=1) or 1)
            ids = np.asarray(
                [item.ids[:width] + [self._pad_id] * (width - len(item.ids[:width])) for item in encoded],
                dtype=np.int64,
            )
            mask_rows = []
            for item in encoded:
                raw_mask = getattr(item, "attention_mask", None)
                if raw_mask is not None and len(raw_mask) >= min(len(item.ids), width):
                    m_row = [int(v) for v in list(raw_mask)[:width]]
                    m_row.extend([0] * (width - len(m_row)))
                else:
                    valid = min(len(item.ids), width)
                    m_row = [1] * valid + [0] * (width - valid)
                mask_rows.append(m_row)
            mask = np.asarray(mask_rows, dtype=np.int64)
            feeds: dict[str, Any] = {}
            if "input_ids" in self._input_names:
                feeds["input_ids"] = ids
            if "attention_mask" in self._input_names:
                feeds["attention_mask"] = mask
            if "token_type_ids" in self._input_names:
                feeds["token_type_ids"] = np.asarray(
                    [
                        (list(getattr(item, "type_ids", None) or [0] * len(item.ids))[:width])
                        + [0] * (width - min(len(item.ids), width))
                        for item in encoded
                    ],
                    dtype=np.int64,
                )
            raw_logits = np.asarray(self.session.run([self._out_name], feeds)[0], dtype=np.float32)
            if raw_logits.ndim == 2 and raw_logits.shape[1] == 2:
                # Binary classification logits [neg, pos]: sigmoid(pos - neg) equals softmax[:, 1].
                logits = raw_logits[:, 1] - raw_logits[:, 0]
            else:
                logits = raw_logits.reshape(-1)
            probs = 1.0 / (1.0 + np.exp(-np.clip(logits, -30.0, 30.0)))
            out.extend(float(val) for val in probs)
        return out


def reranker_from(spec: str, *, provider: str = "") -> Reranker | None:
    """Return a local ONNX cross-encoder reranker, or None when unconfigured."""
    cleaned = (spec or "").strip()
    if not cleaned:
        return None
    return OnnxReranker(Path(cleaned).expanduser(), provider=provider)


@lru_cache(maxsize=4)
def reranker_cached(spec: str, provider: str = "") -> Reranker | None:
    """Reuse a loaded reranker across queries within the same process."""
    return reranker_from(spec, provider=provider)


def _encode_queries(encoder: Encoder, texts: list[str]) -> list[list[float]]:
    if hasattr(encoder, "encode_queries"):
        return encoder.encode_queries(texts)
    return encoder.encode(texts)


def _encode_passages(encoder: Encoder, texts: list[str]) -> list[list[float]]:
    if hasattr(encoder, "encode_passages"):
        return encoder.encode_passages(texts)
    return encoder.encode(texts)


def embed(
    store: Store,
    encoder: Encoder,
    kinds: Sequence[str],
    *,
    batch: int = 16,
    roots: Sequence[str] | None = None,
    exclude_exts: Sequence[str] | None = None,
    max_file_assets: int | None = None,
    limit: int | None = None,
    skip_copies: bool = True,
) -> int:
    """Give every asset of these kinds that has none a vector from this encoder. Returns how many were made.

    Assets marked as copies of another (``dkb dedup mark``) are left out unless ``skip_copies``
    is False: they are the same text as the asset standing for them, so its vector is theirs.
    """
    done = 0
    wrote = False
    cache: dict[bytes, bytes] = {}
    cache_cap = 50_000
    try:
        while True:
            fetch = min(500, limit - done) if limit is not None else 500
            if fetch <= 0:
                return done
            pending = store.assets_without_vector(
                encoder.name,
                kinds,
                limit=fetch,
                roots=roots,
                exclude_exts=exclude_exts,
                max_file_assets=max_file_assets,
                skip_copies=skip_copies,
            )
            if not pending:
                return done
            unique_missing: dict[bytes, str] = {}
            digests: list[bytes] = []
            for _aid, text in pending:
                digest = hashlib.blake2b(text.encode("utf-8", errors="replace"), digest_size=16).digest()
                digests.append(digest)
                if digest not in cache and digest not in unique_missing:
                    unique_missing[digest] = text
            batch_vecs: dict[bytes, list[float]] = {}
            if unique_missing:
                # Bucket by character length so batches minimize padding overhead on CPU inference.
                items = sorted(unique_missing.items(), key=lambda kv: len(kv[1]))
                for start in range(0, len(items), batch):
                    chunk = items[start : start + batch]
                    vectors = _encode_passages(encoder, [text for _dig, text in chunk])
                    for (digest, _text), vector in zip(chunk, vectors, strict=True):
                        batch_vecs[digest] = vector
                        if len(cache) < cache_cap:
                            cache[digest] = array("f", vector).tobytes()
            for (asset_id, _text), digest in zip(pending, digests, strict=True):
                if digest in batch_vecs:
                    vec = batch_vecs[digest]
                else:
                    buf = array("f")
                    buf.frombytes(cache[digest])
                    vec = buf.tolist()
                store.set_vector(asset_id, encoder.name, vec)
            done += len(pending)
            wrote = True
            store.commit()
    finally:
        if wrote:
            # The vector index is derived from these rows: drop the warm copy and
            # the health sidecar, so the next rank rebuilds from the table. The
            # rebuild is lazy - the one cost of embed() is a cold first query.
            invalidate_index(store, encoder.name)


# Routing rules for the vector index (see vector_index.py for the backends).
_ANN_OVERSEARCH = 4  # candidates fetched per query: k * 4, filtered before truncation
_ANN_MIN_CANDIDATES = 64  # a library at most this big is searched exhaustively anyway
_EXACT_ALLOWED_CAP = 2000  # a filter over at most this many ids is answered by scanning them
_EXACT_ALLOWED_SHARE = 0.02  # ... and only while that is at most 2% of the index
_EXACT_ALLOWED_FLOOR = 64  # ... but never below this, so small libraries never bother with ANN

_spec_cache: dict[Path, tuple[tuple[int, int], str]] = {}


def _vector_index_spec(store: Store) -> str:
    """The ``[models] vector_index`` setting for this library.

    Read once per version of the config file; the empty default means auto.
    """
    home = db_home(store)
    if home is None:
        return "flat"
    path = home / CONFIG_NAME
    try:
        info = path.stat()
        key = (info.st_mtime_ns, info.st_size)
    except OSError:
        key = (0, 0)
    cached = _spec_cache.get(path)
    if cached is not None and cached[0] == key:
        return cached[1]
    spec = str(LibraryConfig.load(home).models.vector_index or "")
    _spec_cache[path] = (key, spec)
    return spec


def _exact_allowed_threshold(total: int) -> int:
    """When a filter keeps at most this many ids, those vectors are fetched from
    the table and scanned exactly instead of searching the index: correct, and
    cheap precisely because the set is small. The bound is the smaller of 2000
    ids and 2% of the index, but never below 64 - a library that small is
    searched exhaustively anyway.
    """
    return min(_EXACT_ALLOWED_CAP, max(_EXACT_ALLOWED_FLOOR, int(total * _EXACT_ALLOWED_SHARE)))


def _rank_allowed_exactly(
    store: Store, encoder_name: str, probe: Sequence[float], allowed_ids: set[str], k: int
) -> list[tuple[str, float]]:
    """Rank exactly the allowed ids' vectors, fetched from the table in chunks.

    Same output as filtering the full exact scan; scores are float32 like the
    matrix path, so a fourth decimal can differ from it in the last place.
    """
    rows: list[Any] = []
    for chunk in _chunks(list(allowed_ids)):
        marks = ",".join("?" * len(chunk))
        rows.extend(
            store.conn.execute(
                f"SELECT asset_id, dim, vector FROM asset_vectors WHERE encoder = ? "
                f"AND asset_id IN ({marks}) ORDER BY rowid",
                (encoder_name, *chunk),
            ).fetchall()
        )
    if not rows:
        return []
    try:
        import numpy as np
    except ImportError:
        np = None  # type: ignore[assignment]
    scored: list[tuple[str, float]] = []
    for row in rows:
        asset_id = row["asset_id"]
        dim = int(row["dim"])
        if dim != len(probe):
            raise ValueError(
                f"stored vector for {asset_id} has dimension {dim}, encoder {encoder_name} expects {len(probe)}"
            )
        buf = bytes(row["vector"])
        if np is not None and not Store._is_json_blob(buf, dim):
            sim = float(np.asarray(probe, dtype=np.float32) @ np.frombuffer(buf, dtype=np.float32))
        else:
            vec = Store._decode_vector(buf, dim)
            sim = float(sum(a * b for a, b in zip(probe, vec, strict=True)))
        if sim > 0.0:
            scored.append((asset_id, sim))
    scored.sort(key=lambda item: -item[1])
    return [(asset_id, round(sim, 4)) for asset_id, sim in scored[:k]]


def _rank_exactly(
    store: Store, encoder_name: str, probe: Sequence[float], k: int, allowed_ids: set[str] | None
) -> list[tuple[str, float]]:
    """The exact in-memory scan, unchanged: a matrix multiply when numpy is
    installed, per-vector dot products otherwise."""
    mat_pair = store.vector_matrix(encoder_name)
    if mat_pair is not None:
        ids, matrix = mat_pair
        if not ids:
            return []
        try:
            import numpy as np
        except ImportError:
            np = None  # type: ignore[assignment]
        if np is not None:
            scores = matrix @ np.asarray(probe, dtype=np.float32)
            if allowed_ids is not None:
                keep_indices = [idx for idx, aid in enumerate(ids) if aid in allowed_ids and float(scores[idx]) > 0.0]
                keep_indices.sort(key=lambda idx: -float(scores[idx]))
                return [(ids[idx], round(float(scores[idx]), 4)) for idx in keep_indices[:k]]
            positive = np.flatnonzero(scores > 0.0)
            if len(positive) == 0:
                return []
            if len(positive) > k:
                top_local = np.argpartition(scores[positive], -k)[-k:]
                chosen = positive[top_local]
            else:
                chosen = positive
            order = sorted(chosen.tolist(), key=lambda idx: -float(scores[idx]))
            return [(ids[idx], round(float(scores[idx]), 4)) for idx in order]
        # Pure-Python fallback when numpy is absent even if a cached matrix exists.
        scored_fb: list[tuple[str, float]] = []
        for idx, asset_id in enumerate(ids):
            if allowed_ids is not None and asset_id not in allowed_ids:
                continue
            row_vec = matrix[idx]
            sim = float(sum(float(a) * float(b) for a, b in zip(probe, row_vec, strict=True)))
            if sim > 0.0:
                scored_fb.append((asset_id, round(sim, 4)))
        scored_fb.sort(key=lambda item: -item[1])
        return scored_fb[:k]

    stored = store.vectors(encoder_name)
    if not stored:
        return []
    scored = []
    for asset_id, vec in stored:
        if allowed_ids is not None and asset_id not in allowed_ids:
            continue
        sim = float(sum(a * b for a, b in zip(probe, vec, strict=True)))
        if sim > 0.0:
            scored.append((asset_id, round(sim, 4)))
    scored.sort(key=lambda item: -item[1])
    return scored[:k]


def vector_rank(
    store: Store,
    encoder: Encoder,
    text: str,
    *,
    k: int = 60,
    allowed_ids: set[str] | None = None,
) -> list[tuple[str, float]]:
    """Return ``[(asset_id, similarity), ...]`` ordered nearest-first for positive cosine scores.

    The lookup goes through the configured index backend - ``[models]
    vector_index`` in ``dkb.toml``: empty (auto: exact below 10k, ``int8-mmap``
    between 10k and 200k, and optional ANN extras above 200k), ``flat``,
    ``int8-mmap``, ``binary-int8``, ``usearch`` or ``sqlite-vec``. An
    approximate backend is asked for ``k * 4`` candidates (at least 64) and the
    hits are filtered and truncated afterwards, which keeps recall@k above 0.995
    against the exact scan. When ``allowed_ids`` is small - at most 2000 ids
    and at most 2% of the index, never fewer than 64 - those vectors are read
    from the table and scanned exactly instead.
    """
    if not text.strip():
        return []
    q_hash = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()
    cache_key = f"qemb:{encoder.name}:{q_hash}"
    probe: list[float] | None = None
    cached_blob = _cache_get(store, cache_key)
    if cached_blob is not None and len(cached_blob) == int(encoder.dim) * 4:
        buf = array("f")
        buf.frombytes(cached_blob)
        probe = buf.tolist()
    if probe is None:
        probe = _encode_queries(encoder, [text])[0]
        if len(probe) == int(encoder.dim):
            _cache_set(store, cache_key, "query_embedding", encoder.name, array("f", probe).tobytes())
    total = store.vector_count(encoder.name)
    if total == 0:
        return []
    if allowed_ids is not None:
        total_allowed = len(allowed_ids)
        if total_allowed == 0:
            return []
        if total_allowed <= _exact_allowed_threshold(total):
            return _rank_allowed_exactly(store, encoder.name, probe, allowed_ids, k)
    spec = _vector_index_spec(store)
    try:
        backend = cached_backend(store, spec, encoder_name=encoder.name, dim=encoder.dim)
    except ImportError:
        if spec.strip().lower() in ("", "int8-mmap", "binary-int8"):
            backend = None
        else:
            raise
    if backend is None:
        return _rank_exactly(store, encoder.name, probe, k, allowed_ids)
    # Dynamically expand ANN fetch multiplier under allowed_ids filtering.
    mult = _ANN_OVERSEARCH
    if allowed_ids is not None and total > 0:
        frac = len(allowed_ids) / total
        if frac > 0:
            mult = max(mult, min(64, int(math.ceil(_ANN_OVERSEARCH / frac))))
    candidates = min(max(int(k) * mult, _ANN_MIN_CANDIDATES), total)
    scored = [
        (asset_id, sim)
        for asset_id, sim in backend.query(probe, candidates, allowed_ids)
        if sim > 0.0
    ]
    if allowed_ids is not None and len(scored) < k and candidates < total:
        candidates = min(total, max(candidates * 4, _ANN_MIN_CANDIDATES))
        scored = [
            (asset_id, sim)
            for asset_id, sim in backend.query(probe, candidates, allowed_ids)
            if sim > 0.0
        ]
    scored.sort(key=lambda item: -item[1])
    return [(asset_id, round(sim, 4)) for asset_id, sim in scored[:k]]


def similar(store: Store, encoder: Encoder, text: str, k: int = 10) -> list[dict[str, Any]]:
    """The assets whose vectors lie closest to the question's. Vectors are stored unit-length."""
    ranked = vector_rank(store, encoder, text, k=k)
    out = []
    for asset_id, closeness in ranked:
        asset = store.get_asset(asset_id)
        if asset is None:
            continue
        out.append({
            "asset_id": asset_id,
            "kind": asset["kind"],
            "title": asset["title"],
            "locator": asset["locator"],
            "similarity": closeness,
            "files": [{"root": item["root"], "path": item["rel_path"]} for item in asset["files"][:3]],
        })
    return out


def fuse(
    rankings: Iterable[Sequence[str]],
    k: int = 10,
    *,
    rrf_k: int = 60,
    weights: Sequence[float] | None = None,
) -> list[tuple[str, float]]:
    """Reciprocal rank fusion: every ranking votes for what it puts first; no score has to be comparable."""
    ranking_list = list(rankings)
    weight_list = list(weights) if weights is not None else [1.0] * len(ranking_list)
    votes: dict[str, float] = {}
    for ranking, weight in zip(ranking_list, weight_list, strict=True):
        for position, item in enumerate(ranking):
            votes[item] = votes.get(item, 0.0) + float(weight) / (rrf_k + position + 1)
    return sorted(votes.items(), key=lambda item: -item[1])[:k]


def _unit(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(value * value for value in vector))
    return [value / norm for value in vector] if norm > 0 else vector
