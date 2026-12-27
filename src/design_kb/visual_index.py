"""ColPali / ColQwen2.5-style visual page multi-vector indexing and MaxSim search.

Zero top-level optional dependencies: ``PIL`` (Pillow) and ``pypdfium2`` are
lazy-imported only inside functions that use them, and patch matrices are
packed/unpacked as little-endian IEEE 754 float32 via stdlib :mod:`array`.
"""

from __future__ import annotations

import base64
import hashlib
import io
import ipaddress
import json
import math
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from array import array
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from .store import Store

_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+")

# Visual keyword hints so deterministic queries can resonate with spatial grid
# descriptors (R/G/B/luminance/edges) even without attached text hints.
_COLOR_CUES: dict[str, tuple[float, float, float, float]] = {
    "red": (1.0, -0.5, -0.5, 0.0),
    "crimson": (1.0, -0.5, -0.5, 0.0),
    "红": (1.0, -0.5, -0.5, 0.0),
    "红色": (1.0, -0.5, -0.5, 0.0),
    "green": (-0.5, 1.0, -0.5, 0.0),
    "lime": (-0.4, 1.0, -0.5, 0.0),
    "绿": (-0.5, 1.0, -0.5, 0.0),
    "绿色": (-0.5, 1.0, -0.5, 0.0),
    "blue": (-0.5, -0.5, 1.0, 0.0),
    "navy": (-0.5, -0.5, 1.0, -0.2),
    "cyan": (-0.5, 0.6, 0.8, 0.0),
    "蓝": (-0.5, -0.5, 1.0, 0.0),
    "蓝色": (-0.5, -0.5, 1.0, 0.0),
    "dark": (-0.4, -0.4, -0.4, -1.0),
    "black": (-0.5, -0.5, -0.5, -1.0),
    "黑": (-0.5, -0.5, -0.5, -1.0),
    "黑色": (-0.5, -0.5, -0.5, -1.0),
    "bright": (0.4, 0.4, 0.4, 1.0),
    "white": (0.4, 0.4, 0.4, 1.0),
    "白": (0.4, 0.4, 0.4, 1.0),
    "白色": (0.4, 0.4, 0.4, 1.0),
}


@runtime_checkable
class VisualPageEncoder(Protocol):
    """Protocol for multi-vector visual page and query encoders."""

    name: str
    patch_dim: int

    def encode_image_bytes(self, image_bytes: bytes) -> list[list[float]]: ...

    def encode_query(self, text: str) -> list[list[float]]: ...


def _l2_normalize(vec: Sequence[float]) -> list[float]:
    norm_sq = sum(float(v) * float(v) for v in vec)
    if norm_sq <= 1e-24 or not math.isfinite(norm_sq):
        return [0.0 for _ in vec]
    inv = 1.0 / math.sqrt(norm_sq)
    return [float(v) * inv for v in vec]


def _hash_add(vec: list[float], token: str, weight: float = 1.0, start_dim: int = 8) -> None:
    """Deterministically scatter-add a token hash into ``vec[start_dim:]``."""
    dim = len(vec) - start_dim
    if dim <= 0:
        start_dim = 0
        dim = len(vec)
    digest = hashlib.blake2b(token.encode("utf-8"), digest_size=32).digest()
    for i in range(0, len(digest), 4):
        idx = start_dim + (int.from_bytes(digest[i : i + 2], "little") % dim)
        sign = 1.0 if (digest[i + 2] & 1) == 0 else -1.0
        mag = 0.5 + (digest[i + 3] / 255.0) * 0.5
        vec[idx] += weight * sign * mag


def _tokenize_text(text: str) -> list[str]:
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall((text or "").lower()):
        if "\u4e00" <= raw[0] <= "\u9fff":
            if len(raw) == 1:
                tokens.append(raw)
            else:
                for i in range(len(raw) - 1):
                    tokens.append(raw[i : i + 2])
                tokens.extend(raw)
        else:
            tokens.append(raw)
    return tokens


def pack_patches(patches: Sequence[Sequence[float]]) -> bytes:
    """Pack a 2D patch matrix into little-endian IEEE 754 float32 bytes."""
    if not patches:
        return b""
    dim = len(patches[0])
    if dim <= 0:
        raise ValueError("patch vectors must be non-empty")
    flat: list[float] = []
    for row in patches:
        if len(row) != dim:
            raise ValueError(f"inconsistent patch dimension: expected {dim}, got {len(row)}")
        flat.extend(float(v) for v in row)
    arr = array("f", flat)
    if sys.byteorder != "little":
        arr.byteswap()
    return arr.tobytes()


def unpack_patches(blob: bytes | memoryview, patch_dim: int) -> list[list[float]]:
    """Unpack little-endian IEEE 754 float32 bytes into a 2D list of floats."""
    if isinstance(patch_dim, bool) or not isinstance(patch_dim, int) or patch_dim <= 0:
        raise ValueError(f"patch_dim must be a positive integer, got {patch_dim!r}")
    buf = bytes(blob)
    if not buf:
        return []
    row_bytes = 4 * patch_dim
    if len(buf) % row_bytes != 0:
        raise ValueError(
            f"patches_blob length {len(buf)} is not divisible by 4 * patch_dim ({row_bytes})"
        )
    arr = array("f")
    arr.frombytes(buf)
    if sys.byteorder != "little":
        arr.byteswap()
    values = arr.tolist()
    return [values[i : i + patch_dim] for i in range(0, len(values), patch_dim)]


def maxsim_score(
    query_patches: Sequence[Sequence[float]],
    doc_patches: Sequence[Sequence[float]],
) -> float:
    """Compute mean-normalized ColBERT MaxSim between query and document patches."""
    if not query_patches or not doc_patches:
        return 0.0
    total = 0.0
    for q in query_patches:
        best = -math.inf
        for d in doc_patches:
            if len(q) != len(d):
                continue
            dot = sum(a * b for a, b in zip(q, d, strict=True))
            if dot > best:
                best = dot
        if math.isfinite(best):
            total += best
    return total / len(query_patches)


class DeterministicVisualPatchEncoder:
    """Offline spatial-grid visual descriptor with optional text-hint hashing."""

    def __init__(self, grid: int = 4, patch_dim: int = 32) -> None:
        if isinstance(grid, bool) or not isinstance(grid, int) or grid < 1:
            raise ValueError(f"grid must be >= 1, got {grid!r}")
        if isinstance(patch_dim, bool) or not isinstance(patch_dim, int) or patch_dim < 8:
            raise ValueError(f"patch_dim must be >= 8, got {patch_dim!r}")
        self.grid = grid
        self.patch_dim = patch_dim
        self.name = f"deterministic-grid-{grid}x{grid}-d{patch_dim}"

    def _encode_cell_pixels(
        self,
        pixels: list[tuple[int, int, int]],
        cell_r: int,
        cell_c: int,
        text_tokens: list[str],
    ) -> list[float]:
        vec = [0.0] * self.patch_dim
        n = len(pixels)
        if n == 0:
            return vec
        sum_r = sum_g = sum_b = 0.0
        sum_luma = sum_luma_sq = 0.0
        dark_cnt = bright_cnt = 0
        for r, g, b in pixels:
            rn, gn, bn = r / 255.0, g / 255.0, b / 255.0
            sum_r += rn
            sum_g += gn
            sum_b += bn
            luma = 0.299 * rn + 0.587 * gn + 0.114 * bn
            sum_luma += luma
            sum_luma_sq += luma * luma
            if luma < 0.25:
                dark_cnt += 1
            elif luma > 0.85:
                bright_cnt += 1
        mr, mg, mb = sum_r / n, sum_g / n, sum_b / n
        ml = sum_luma / n
        var_l = max(0.0, (sum_luma_sq / n) - ml * ml)
        std_l = math.sqrt(var_l)

        # Centered color channels [0..2], centered luminance [3], contrast [4],
        # dark/bright ratios [5..6], spatial position encoding [7].
        vec[0] = (mr - 0.5) * 2.0
        vec[1] = (mg - 0.5) * 2.0
        vec[2] = (mb - 0.5) * 2.0
        vec[3] = (ml - 0.5) * 2.0
        vec[4] = min(1.0, std_l * 3.0)
        vec[5] = dark_cnt / n
        vec[6] = bright_cnt / n
        if self.grid > 1:
            pos = ((cell_r * self.grid + cell_c) / (self.grid * self.grid - 1)) * 2.0 - 1.0
        else:
            pos = 0.0
        vec[7] = pos * 0.25

        # Dominant-color token hashes in the hashed tail so queries like "blue"
        # align strongly even when only pure pixel content is present.
        if mr - max(mg, mb) > 0.12:
            _hash_add(vec, "cue:red", weight=0.65)
        if mg - max(mr, mb) > 0.12:
            _hash_add(vec, "cue:green", weight=0.65)
        if mb - max(mr, mg) > 0.12:
            _hash_add(vec, "cue:blue", weight=0.65)
        if dark_cnt / n > 0.45:
            _hash_add(vec, "cue:dark", weight=0.5)
        if bright_cnt / n > 0.65:
            _hash_add(vec, "cue:bright", weight=0.4)

        for tok in text_tokens:
            _hash_add(vec, f"tok:{tok}", weight=0.8)

        return _l2_normalize(vec)

    def _encode_raw_bytes(self, image_bytes: bytes, text_tokens: list[str]) -> list[list[float]]:
        n_cells = self.grid * self.grid
        data = image_bytes or b"\x00"
        chunk_len = max(1, math.ceil(len(data) / n_cells))
        patches: list[list[float]] = []
        for idx in range(n_cells):
            slice_bytes = data[idx * chunk_len : (idx + 1) * chunk_len]
            if not slice_bytes:
                slice_bytes = data[-1:]
            vec = [0.0] * self.patch_dim
            mean_b = sum(slice_bytes) / (len(slice_bytes) * 255.0)
            vec[3] = (mean_b - 0.5) * 2.0
            for b_pos, val in enumerate(slice_bytes[:64]):
                vec[8 + ((b_pos + val) % (self.patch_dim - 8))] += (val / 255.0) - 0.5
            for tok in text_tokens:
                _hash_add(vec, f"tok:{tok}", weight=0.8)
            patches.append(_l2_normalize(vec))
        return patches

    def encode_image_bytes(self, image_bytes: bytes, *, text_hint: str = "") -> list[list[float]]:
        text_tokens = _tokenize_text(text_hint)
        try:
            from PIL import Image
        except ImportError:
            return self._encode_raw_bytes(image_bytes, text_tokens)

        try:
            with Image.open(io.BytesIO(image_bytes)) as img:
                rgb = img.convert("RGB")
                # Downscale huge pages so pure-Python grid descriptors stay fast.
                max_side = max(self.grid * 32, 128)
                if rgb.width > max_side or rgb.height > max_side:
                    rgb.thumbnail((max_side, max_side))
                w, h = rgb.size
                raw_iter = rgb.get_flattened_data() if hasattr(rgb, "get_flattened_data") else rgb.getdata()
                raw = list(raw_iter)
        except Exception:
            return self._encode_raw_bytes(image_bytes, text_tokens)

        patches: list[list[float]] = []
        for r_idx in range(self.grid):
            y0 = (r_idx * h) // self.grid
            y1 = max(y0 + 1, ((r_idx + 1) * h) // self.grid)
            for c_idx in range(self.grid):
                x0 = (c_idx * w) // self.grid
                x1 = max(x0 + 1, ((c_idx + 1) * w) // self.grid)
                cell_px: list[tuple[int, int, int]] = []
                for y in range(y0, min(y1, h)):
                    row_off = y * w
                    cell_px.extend(raw[row_off + x0 : row_off + min(x1, w)])
                patches.append(self._encode_cell_pixels(cell_px, r_idx, c_idx, text_tokens))
        return patches

    def encode_query(self, text: str) -> list[list[float]]:
        tokens = _tokenize_text(text)
        if not tokens:
            return [[0.0] * self.patch_dim]
        patches: list[list[float]] = []
        for tok in tokens:
            vec = [0.0] * self.patch_dim
            cue = _COLOR_CUES.get(tok)
            if cue is not None:
                vec[0], vec[1], vec[2], vec[3] = cue
                # Also activate the matching semantic cue tag used in image encoding.
                if tok in ("red", "crimson", "红", "红色"):
                    _hash_add(vec, "cue:red", weight=1.0)
                elif tok in ("green", "lime", "绿", "绿色"):
                    _hash_add(vec, "cue:green", weight=1.0)
                elif tok in ("blue", "navy", "cyan", "蓝", "蓝色"):
                    _hash_add(vec, "cue:blue", weight=1.0)
                elif tok in ("dark", "black", "黑", "黑色"):
                    _hash_add(vec, "cue:dark", weight=1.0)
                elif tok in ("bright", "white", "白", "白色"):
                    _hash_add(vec, "cue:bright", weight=1.0)
            _hash_add(vec, f"tok:{tok}", weight=1.0)
            patches.append(_l2_normalize(vec))
        return patches


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    lower = host.strip().lower().strip("[]")
    if lower == "localhost":
        return True
    try:
        return ipaddress.ip_address(lower).is_loopback
    except ValueError:
        return False


class ExternalVlmVisualEncoder:
    """Adapter for a user-supplied local ColPali / ColQwen2.5 HTTP encoder endpoint."""

    def __init__(
        self,
        endpoint_url: str,
        *,
        model_name: str = "colqwen2.5",
        timeout_s: float = 30.0,
        allow_remote: bool = False,
        patch_dim: int = 128,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        parsed = urllib.parse.urlparse(endpoint_url)
        if parsed.scheme not in ("http", "https"):
            raise ValueError(
                f"endpoint_url must use http or https scheme, got {parsed.scheme!r}"
            )
        if not parsed.hostname:
            raise ValueError(f"endpoint_url is missing a hostname: {endpoint_url!r}")
        if not allow_remote and not _is_loopback_host(parsed.hostname):
            raise ValueError(
                f"refusing non-loopback visual encoder URL {parsed.hostname!r}; "
                "pass allow_remote=True to opt in explicitly"
            )
        self.endpoint_url = endpoint_url
        self.model_name = model_name
        self.timeout_s = float(timeout_s)
        self.allow_remote = bool(allow_remote)
        self.patch_dim = int(patch_dim)
        self.name = f"external:{model_name}"
        self._headers = dict(headers or {})

    def _post_json(self, payload: dict[str, Any]) -> list[list[float]]:
        data = json.dumps(payload).encode("utf-8")
        req_headers = {"Content-Type": "application/json", **self._headers}
        req = urllib.request.Request(self.endpoint_url, data=data, headers=req_headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                body = resp.read().decode("utf-8")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"visual encoder request failed: {exc}") from exc
        parsed = json.loads(body)
        raw = parsed.get("patches")
        if raw is None:
            raw = parsed.get("embeddings")
        if not isinstance(raw, list) or not raw:
            raise RuntimeError("visual encoder response must contain non-empty 'patches' or 'embeddings'")
        matrix = [[float(v) for v in row] for row in raw]
        dim = len(matrix[0])
        if dim <= 0 or any(len(row) != dim for row in matrix):
            raise RuntimeError("visual encoder returned inconsistent patch dimensions")
        self.patch_dim = dim
        return matrix

    def encode_image_bytes(self, image_bytes: bytes) -> list[list[float]]:
        b64 = base64.b64encode(image_bytes).decode("ascii")
        return self._post_json({"model": self.model_name, "kind": "image", "image_b64": b64})

    def encode_query(self, text: str) -> list[list[float]]:
        return self._post_json({"model": self.model_name, "kind": "query", "query": str(text)})


def _resolve_file_input(store: Store, file_id_or_path: str | Path) -> tuple[str, Path | None]:
    if isinstance(file_id_or_path, str):
        row = store.get_file_by_id(file_id_or_path)
        if row is not None:
            root = store.get_root(row["root_id"])
            if root is not None:
                return str(row["file_id"]), Path(root["path"]) / str(row["rel_path"])
            return str(row["file_id"]), None
    path = Path(file_id_or_path)
    key = path.resolve().as_posix() if path.exists() else str(path)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return f"path:{digest}", path


def _image_dimensions(image_bytes: bytes) -> tuple[int | None, int | None]:
    try:
        from PIL import Image
    except ImportError:
        return None, None
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            return int(img.width), int(img.height)
    except Exception:
        return None, None


def _encode_with_optional_hint(
    encoder: VisualPageEncoder,
    image_bytes: bytes,
    text_hint: str,
) -> list[list[float]]:
    if text_hint and isinstance(encoder, DeterministicVisualPatchEncoder):
        return encoder.encode_image_bytes(image_bytes, text_hint=text_hint)
    return encoder.encode_image_bytes(image_bytes)


def index_visual_pages(
    store: Store,
    file_id_or_path: str | Path,
    *,
    encoder: VisualPageEncoder | None = None,
    max_pages: int = 50,
    text_hints: Mapping[int, str] | None = None,
    render_scale: float = 1.5,
) -> dict[str, Any]:
    """Index image or PDF pages into ``visual_page_index`` as multi-patch matrices."""
    enc = encoder if encoder is not None else DeterministicVisualPatchEncoder()
    file_id, path = _resolve_file_input(store, file_id_or_path)
    if path is None or not path.is_file():
        return {
            "status": "missing",
            "file_id": file_id,
            "encoder": enc.name,
            "pages_indexed": 0,
            "error": f"file not found: {path}",
            "derived": True,
            "not_a_solver_result": True,
        }

    ext = path.suffix.lower()
    hints = text_hints or {}
    page_ids: list[str] = []

    if ext in _IMAGE_EXTS:
        raw = path.read_bytes()
        width, height = _image_dimensions(raw)
        patches = _encode_with_optional_hint(enc, raw, str(hints.get(1, "")))
        blob = pack_patches(patches)
        page_id = f"{file_id}:p1"
        dim = len(patches[0]) if patches else enc.patch_dim
        store.upsert_visual_page(
            page_id=page_id,
            file_id=file_id,
            page_no=1,
            encoder=enc.name,
            patches_blob=blob,
            width=width,
            height=height,
            n_patches=len(patches),
            patch_dim=dim,
            meta={"source_name": path.name, "ext": ext.lstrip(".")},
        )
        store.conn.commit()
        page_ids.append(page_id)
        return {
            "status": "ok",
            "file_id": file_id,
            "encoder": enc.name,
            "pages_indexed": 1,
            "page_ids": page_ids,
            "derived": True,
            "not_a_solver_result": True,
        }

    if ext == ".pdf":
        try:
            import pypdfium2 as pdfium
        except ImportError:
            return {
                "status": "unavailable",
                "file_id": file_id,
                "encoder": enc.name,
                "pages_indexed": 0,
                "reason": "pypdfium2 is not installed; cannot render PDF pages",
                "derived": True,
                "not_a_solver_result": True,
            }
        try:
            from PIL import Image  # noqa: F401
        except ImportError:
            return {
                "status": "unavailable",
                "file_id": file_id,
                "encoder": enc.name,
                "pages_indexed": 0,
                "reason": "Pillow is not installed; cannot encode rendered PDF pages",
                "derived": True,
                "not_a_solver_result": True,
            }

        fh = open(path, "rb")
        try:
            pdf = pdfium.PdfDocument(fh, autoclose=True)
        except Exception:
            fh.close()
            raise
        try:
            limit = max(0, min(len(pdf), int(max_pages)))
            for idx in range(limit):
                page_no = idx + 1
                page = pdf[idx]
                pil_img = page.render(scale=render_scale).to_pil()
                buf = io.BytesIO()
                pil_img.save(buf, format="PNG")
                png_bytes = buf.getvalue()
                patches = _encode_with_optional_hint(enc, png_bytes, str(hints.get(page_no, "")))
                blob = pack_patches(patches)
                page_id = f"{file_id}:p{page_no}"
                dim = len(patches[0]) if patches else enc.patch_dim
                store.upsert_visual_page(
                    page_id=page_id,
                    file_id=file_id,
                    page_no=page_no,
                    encoder=enc.name,
                    patches_blob=blob,
                    width=int(pil_img.width),
                    height=int(pil_img.height),
                    n_patches=len(patches),
                    patch_dim=dim,
                    meta={"source_name": path.name, "ext": "pdf"},
                )
                page_ids.append(page_id)
        finally:
            close = getattr(pdf, "close", None)
            if callable(close):
                close()
        store.conn.commit()
        return {
            "status": "ok",
            "file_id": file_id,
            "encoder": enc.name,
            "pages_indexed": len(page_ids),
            "page_ids": page_ids,
            "derived": True,
            "not_a_solver_result": True,
        }

    return {
        "status": "unsupported",
        "file_id": file_id,
        "encoder": enc.name,
        "pages_indexed": 0,
        "reason": f"unsupported file extension for visual indexing: {ext or '(none)'}",
        "derived": True,
        "not_a_solver_result": True,
    }


def search_visual_pages(
    store: Store,
    query_text: str,
    *,
    encoder: VisualPageEncoder | None = None,
    top_k: int = 10,
    file_id: str | None = None,
) -> dict[str, Any]:
    """Rank indexed visual pages using exact ColBERT MaxSim over patch matrices."""
    enc = encoder if encoder is not None else DeterministicVisualPatchEncoder()
    query_patches = enc.encode_query(query_text)
    rows = store.visual_pages(encoder=enc.name, file_id=file_id)

    hits: list[dict[str, Any]] = []
    for row in rows:
        patch_dim = int(row.get("patch_dim") or 0)
        if patch_dim <= 0:
            continue
        doc_patches = unpack_patches(row["patches_blob"], patch_dim)
        score = maxsim_score(query_patches, doc_patches)
        hits.append(
            {
                "page_id": str(row["page_id"]),
                "file_id": str(row["file_id"]),
                "page_no": int(row["page_no"]),
                "encoder": str(row["encoder"]),
                "score": round(score, 6),
                "width": row.get("width"),
                "height": row.get("height"),
                "n_patches": int(row.get("n_patches") or len(doc_patches)),
                "patch_dim": patch_dim,
                "meta": row.get("meta") or {},
            }
        )

    hits.sort(key=lambda item: (-item["score"], item["file_id"], item["page_no"], item["page_id"]))
    return {
        "hits": hits[: max(0, int(top_k))],
        "n_pages_searched": len(rows),
        "encoder": enc.name,
        "derived": True,
        "not_a_solver_result": True,
    }
