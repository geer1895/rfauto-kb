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
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, Protocol

from .store import Store
from .textutil import tokenize

HASH_SLOTS = 256
MAX_EMBED_CHARS = 4000


class Encoder(Protocol):
    name: str
    dim: int

    def encode(self, texts: list[str]) -> list[list[float]]: ...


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


class OnnxEncoder:
    """A sentence-embedding model in ONNX form, from a folder that holds ``model.onnx`` and ``tokenizer.json``."""

    def __init__(self, model_dir: Path) -> None:
        try:
            import onnxruntime
            import tokenizers
        except ImportError as exc:
            raise RuntimeError(
                "reading a local embedding model needs onnxruntime and tokenizers "
                "(pip install design-kb[vectors])"
            ) from exc
        folder = Path(model_dir)
        if not (folder / "model.onnx").is_file() or not (folder / "tokenizer.json").is_file():
            raise FileNotFoundError(f"not an embedding model folder (model.onnx and tokenizer.json): {folder}")
        self._tokenizers = tokenizers
        self.tokenizer = tokenizers.Tokenizer.from_file(str(folder / "tokenizer.json"))
        self.session = onnxruntime.InferenceSession(
            str(folder / "model.onnx"), providers=["CPUExecutionProvider"]
        )
        self.name = f"onnx:{folder.name}"
        self.dim = int(self.session.get_outputs()[0].shape[-1])

    def encode(self, texts: list[str]) -> list[list[float]]:
        import numpy as np

        encoded = self.tokenizer.encode_batch([text[:MAX_EMBED_CHARS] for text in texts])
        pad_id = self.tokenizer.token_to_id("[PAD]") or 0
        width = min(128, max(len(item.ids) for item in encoded) or 1)
        ids = [item.ids[:width] + [pad_id] * (width - len(item.ids[:width])) for item in encoded]
        mask = [[1.0] * min(len(item.ids), width) + [0.0] * (width - min(len(item.ids), width)) for item in encoded]
        feeds: dict[str, Any] = {}
        for given in self.session.get_inputs():
            if given.name in ("input_ids",):
                feeds[given.name] = ids
            elif given.name in ("attention_mask",):
                feeds[given.name] = mask
            elif given.name in ("token_type_ids",):
                feeds[given.name] = [[0] * width for _ in ids]
        hidden = self.session.run(None, feeds)[0]
        attention = np.asarray(mask)[:, :, None]
        pooled = (hidden * attention).sum(axis=1) / np.maximum(attention.sum(axis=1), 1e-9)
        return [_unit([float(value) for value in row]) for row in pooled]


def encoder_from(spec: str) -> Encoder:
    """``"hashing"`` for the built-in one; anything else is a folder that holds a model."""
    if spec in ("hashing", "token-hashing", ""):
        return TokenHashingEncoder()
    return OnnxEncoder(Path(spec).expanduser())


def embed(store: Store, encoder: Encoder, kinds: Sequence[str], *, batch: int = 64) -> int:
    """Give every asset of these kinds that has none a vector from this encoder. Returns how many were made."""
    done = 0
    while True:
        pending = store.assets_without_vector(encoder.name, kinds, limit=500)
        if not pending:
            return done
        for start in range(0, len(pending), batch):
            chunk = pending[start:start + batch]
            for (asset_id, _text), vector in zip(chunk, encoder.encode([text for _id, text in chunk]), strict=True):
                store.set_vector(asset_id, encoder.name, vector)
            done += len(chunk)
        store.commit()


def similar(store: Store, encoder: Encoder, text: str, k: int = 10) -> list[dict[str, Any]]:
    """The assets whose vectors lie closest to the question's. Vectors are stored unit-length."""
    stored = store.vectors(encoder.name)
    if not stored:
        return []
    probe = encoder.encode([text])[0]
    try:
        import numpy as np

        matrix = np.asarray([vector for _id, vector in stored])
        scores = matrix @ np.asarray(probe)
        order = sorted(range(len(stored)), key=lambda index: -float(scores[index]))[:k]
    except ImportError:
        order = sorted(range(len(stored)), key=lambda index: -sum(a * b for a, b in zip(probe, stored[index][1], strict=True))
                       )[:k]
    out = []
    for index in order:
        asset = store.get_asset(stored[index][0])
        if asset is None:
            continue
        closeness = round(float(sum(a * b for a, b in zip(probe, stored[index][1], strict=True))), 4)
        if closeness <= 0:
            break  # ranked by closeness: nothing after this is near the question at all
        out.append({"asset_id": stored[index][0], "kind": asset["kind"], "title": asset["title"],
                    "locator": asset["locator"], "similarity": closeness,
                    "files": [{"root": item["root"], "path": item["rel_path"]} for item in asset["files"][:3]]})
    return out


def fuse(rankings: Iterable[Sequence[str]], k: int = 10) -> list[tuple[str, float]]:
    """Reciprocal rank fusion: every ranking votes for what it puts first; no score has to be comparable."""
    votes: dict[str, float] = {}
    for ranking in rankings:
        for position, item in enumerate(ranking):
            votes[item] = votes.get(item, 0.0) + 1.0 / (60 + position + 1)
    return sorted(votes.items(), key=lambda item: -item[1])[:k]


def _unit(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(value * value for value in vector))
    return [value / norm for value in vector] if norm > 0 else vector
