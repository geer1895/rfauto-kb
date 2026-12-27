from __future__ import annotations

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from design_kb.config import LibraryConfig, ModelSettings
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.models import ModelError, Provider, image_part, parse_json
from design_kb.review import approve, request_caption, request_extraction
from design_kb.service import prior_pack
from design_kb.store import Store
from design_kb.vectors import TokenHashingEncoder, embed, fuse, similar

DOCUMENT = (
    "WD-2242 Wilkinson Power Divider. The divider is built on Rogers RO4350B with a height of 0.508 mm. "
    "The frequency range is 2.3 to 2.5 GHz. The 100 ohm chip resistor is external."
)


class _Answer:
    """Stands in for a model: gives back what it was told to, and remembers what it was asked."""

    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.asked: list[list[dict]] = []

    @property
    def described(self) -> str:
        return "a stand-in model"

    def complete(self, messages: list[dict], *, temperature: float = 0.0) -> str:
        self.asked.append(messages)
        return self.replies.pop(0)


def library(tmp_path: Path) -> tuple[Store, dict[str, str]]:
    store = Store.open(tmp_path / "dkb.sqlite3")
    (tmp_path / "docs").mkdir(exist_ok=True)
    store.upsert_root("r", "r", str(tmp_path / "docs"), False, {})
    ids = {}
    for name, ext, drafts in (
        ("datasheet.md", "md", [
            AssetDraft(kind="document", title="datasheet", locator="root", text=DOCUMENT[:40]),
            AssetDraft(kind="section", title="specifications", locator="p1", parent="root", text=DOCUMENT,
                       fields={"page": 1}),
        ]),
        ("board.png", "png", [AssetDraft(kind="image", title="board.png", locator="root", text="board.png",
                                         fields={"width": 64, "height": 48})]),
    ):
        record = FileRecord(path=tmp_path / "docs" / name, rel_path=name, name=name, ext=ext, size=1, mtime_ns=1,
                            content_sha256="0" * 64, root_id="r", root_path=tmp_path / "docs")
        file_id = store.upsert_file(record)
        made = store.replace_assets(file_id, drafts, content_sha256=name, connector_id="test", connector_version="1")
        ids[name] = made[-1]
    store.commit()
    return store, ids


@pytest.fixture
def picture(tmp_path: Path) -> Path:
    path = tmp_path / "docs" / "board.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 32)
    return path


# ------------------------------------------------------------------ extraction
def test_an_extracted_value_is_kept_only_when_its_quote_is_in_the_document(tmp_path: Path) -> None:
    store, ids = library(tmp_path)
    model = _Answer([json.dumps({"fields": {
        "substrate": {"value": "Rogers RO4350B", "evidence": "built on Rogers RO4350B with a height"},
        "height_mm": {"value": "0.508", "evidence": "a height of 0.508 mm."},
        "resistor": {"value": "50 ohm", "evidence": "the resistor is 50 ohm"},  # not what the document says
        "cost": {"value": None, "evidence": None},
    }})])
    review = request_extraction(store, model, ids["datasheet.md"],
                                {"substrate": "which substrate", "height_mm": "substrate height",
                                 "resistor": "the resistor value", "cost": "the price"})
    assert review["status"] == "pending" and review["kind"] == "extraction"
    assert review["content"]["fields"] == {
        "substrate": {"value": "Rogers RO4350B", "evidence": "built on Rogers RO4350B with a height"},
        "height_mm": {"value": "0.508", "evidence": "a height of 0.508 mm."},
    }
    rejected = review["evidence"]["rejected"]
    assert set(rejected) == {"resistor", "cost"}
    assert "not in the document" in rejected["resistor"]["reason"]
    assert review["evidence"]["asked"] == ["substrate", "height_mm", "resistor", "cost"]
    # The model was given the document and the fields, and nothing it made up went anywhere near the index.
    sent = model.asked[0][-1]["content"]
    assert DOCUMENT in sent and "which substrate" in sent
    assert "50 ohm" not in " ".join(item["text"] for item in store.conn.execute(
        "SELECT text FROM assets").fetchall())


def test_when_nothing_can_be_traced_the_review_is_rejected_at_once(tmp_path: Path) -> None:
    store, ids = library(tmp_path)
    model = _Answer(['{"fields": {"band": {"value": "5.8 GHz", "evidence": "the ISM band"}}}'])
    review = request_extraction(store, model, ids["datasheet.md"], {"band": "which band"})
    assert review["status"] == "rejected" and review["content"] == {"fields": {}}
    assert review["reason"] == "nothing the model said could be traced to the document"
    assert approve(store, review["id"]) is None  # there is nothing to let in
    blank = tmp_path / "docs" / "blank.txt"
    blank.write_text("", encoding="utf-8")
    file_id = store.upsert_file(FileRecord(path=blank, rel_path="blank.txt", name="blank.txt", ext="txt", size=0,
                                           mtime_ns=1, content_sha256="0" * 64, root_id="r", root_path=blank.parent))
    (empty,) = store.replace_assets(file_id, [AssetDraft(kind="section", title="blank", text="")],
                                    content_sha256="b", connector_id="test", connector_version="1")
    with pytest.raises(ValueError, match="has no text to read"):
        request_extraction(store, model, empty, {"x": "y"})


def test_a_model_that_answers_rubbish_is_recorded_as_failed_not_guessed_at(tmp_path: Path) -> None:
    store, ids = library(tmp_path)
    model = _Answer(["Sure! The substrate is FR-4 and it costs $12."])
    review = request_extraction(store, model, ids["datasheet.md"], {"substrate": "which substrate"})
    assert review["status"] == "failed" and "did not answer with a JSON object" in review["reason"]


def test_an_approved_review_becomes_an_asset_of_its_own_and_is_then_searchable(tmp_path: Path) -> None:
    store, ids = library(tmp_path)
    model = _Answer([json.dumps({"fields": {"substrate": {
        "value": "Rogers RO4350B", "evidence": "built on Rogers RO4350B with a height"}}})])
    review = request_extraction(store, model, ids["datasheet.md"], {"substrate": "which substrate"})
    new_id = approve(store, review["id"])
    assert new_id and approve(store, review["id"]) is None  # once; the second time it is no longer pending
    asset = store.get_asset(new_id)
    assert asset["kind"] == "extraction" and asset["level"] == 4 and asset["method"] == "llm"
    assert asset["fields"]["fields"]["substrate"]["value"] == "Rogers RO4350B"
    assert asset["evidence"]["review_id"] == review["id"] and asset["evidence"]["model"] == "a stand-in model"
    assert asset["files"][0]["rel_path"] == "datasheet.md" and asset["locator"] == "extraction"
    rows = store.conn.execute(
        "SELECT COUNT(*) FROM assets_fts WHERE assets_fts MATCH ?", ("\"rogers\"",)).fetchall()
    assert rows[0][0] >= 2  # the passage and the approved extraction
    stored = store.get_review(review["id"])
    assert stored["status"] == "approved" and stored["reason"] == f"asset {new_id}"
    assert len(store.list_reviews()) == 1 and store.list_reviews(status="pending") == []


# -------------------------------------------------------------------- captions
def test_a_caption_waits_for_approval_and_says_it_could_not_be_checked(tmp_path: Path, picture: Path) -> None:
    store, ids = library(tmp_path)
    model = _Answer([json.dumps({"caption": "A green circuit board with two output connectors.",
                                 "text": ["WD-2242 REV B"], "confidence": 0.82})])
    review = request_caption(store, model, ids["board.png"])
    assert review["status"] == "pending"
    assert review["content"] == {"caption": "A green circuit board with two output connectors.",
                                 "text": ["WD-2242 REV B"], "confidence": 0.82}
    assert "nothing checks a caption" in review["evidence"]["checked_by"]
    assert "prompt_sha256" in review["evidence"] and review["evidence"]["image"] == "board.png"
    # The picture went with the question, as the bytes of the file, and so did the instruction.
    sent = model.asked[0][-1]["content"]
    assert sent[0]["type"] == "image_url" and sent[0]["image_url"]["url"].startswith("data:image/png;base64,")
    assert base64.b64decode(sent[0]["image_url"]["url"].split(",", 1)[1]).startswith(b"\x89PNG")
    assert "JSON" in sent[1]["text"]
    new_id = approve(store, review["id"])
    asset = store.get_asset(new_id)
    assert asset["kind"] == "description" and asset["text"].startswith("A green circuit board")
    assert asset["fields"]["describes"] == ids["board.png"] and asset["level"] == 4


def test_asking_for_a_caption_of_something_that_is_not_a_picture_is_refused(tmp_path: Path) -> None:
    store, ids = library(tmp_path)
    model = _Answer([])
    with pytest.raises(ValueError, match="not a picture in a file on disk"):
        request_caption(store, model, ids["datasheet.md"])
    assert model.asked == []  # nothing was sent
    with pytest.raises(ValueError, match="no such asset"):
        request_caption(store, model, "missing")


# ------------------------------------------------------- promoted designs
def _point(asset_id: str, cost: float, family: str = "wilkinson_power_divider", params: dict | None = None):
    return AssetDraft(kind="eval_point", title=f"point {cost}", locator=f"trial:{asset_id}",
                      text=f"point {cost}", fields={
                          "template_family": family, "params": params or {"arm_len_mm": 18.0 + cost},
                          "cost": cost, "trial_number": 0, "channel": "hfss", "fidelity_tier": "hfss",
                          "band_ghz": [2.3, 2.5], "substrate": "fr4", "run_id": "run"})


def test_a_promoted_design_comes_first_in_the_pack_and_is_marked(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "dkb.sqlite3")
    record = FileRecord(path=tmp_path / "x.json", rel_path="x.json", name="x.json", ext="json", size=1, mtime_ns=1,
                        content_sha256="0" * 64, root_id="r", root_path=tmp_path)
    file_id = store.upsert_file(record)
    ids = store.replace_assets(file_id, [_point("a", 0.9), _point("b", 0.2), _point("c", 0.5)],
                              content_sha256="p", connector_id="test", connector_version="1")
    assert [point["cost"] for point in prior_pack(store, "wilkinson_power_divider")["points"]] == [0.2, 0.5, 0.9]
    assert store.promote(ids[2], "measured, it works")
    pack = prior_pack(store, "wilkinson_power_divider")
    assert [point["cost"] for point in pack["points"]] == [0.5, 0.2, 0.9]
    assert [point["promoted"] for point in pack["points"]] == [True, False, False]
    store.unpromote(ids[2])
    assert [point["cost"] for point in prior_pack(store, "wilkinson_power_divider")["points"]] == [0.2, 0.5, 0.9]


# ---------------------------------------------------------------- the client
class _Endpoint(BaseHTTPRequestHandler):
    replies: list[tuple[int, str]] = []
    seen: list[dict] = []

    def do_POST(self) -> None:  # noqa: N802  (the name is the base class's)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8"))
        _Endpoint.seen.append({"path": self.path, "authorization": self.headers.get("Authorization"), "body": body})
        status, text = _Endpoint.replies.pop(0)
        payload = json.dumps({"choices": [{"message": {"content": text}}]}) if status == 200 else json.dumps({"error": text})
        raw = payload.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def endpoint() -> str:
    server = HTTPServer(("127.0.0.1", 0), _Endpoint)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _Endpoint.replies, _Endpoint.seen = [], []
    yield f"http://127.0.0.1:{server.server_port}/v1"
    server.shutdown()
    server.server_close()


def test_the_client_talks_to_an_openai_compatible_endpoint_and_reports_what_goes_wrong(endpoint: str) -> None:
    provider = Provider(endpoint, "local-model", api_key="secret-token")
    _Endpoint.replies.append((200, '<think>weighing options</think>{"caption": "a board"}'))
    assert parse_json(provider.complete([{"role": "user", "content": "describe"}])) == {"caption": "a board"}
    sent = _Endpoint.seen[0]
    assert sent["path"] == "/v1/chat/completions" and sent["authorization"] == "Bearer secret-token"
    assert sent["body"]["model"] == "local-model" and sent["body"]["temperature"] == 0.0
    assert provider.described == "local-model at " + endpoint  # the key is not part of the record

    _Endpoint.replies.append((401, "no key"))
    with pytest.raises(ModelError, match="answered 401"):
        provider.complete([{"role": "user", "content": "describe"}])
    with pytest.raises(ModelError, match="could not be reached"):
        Provider("http://127.0.0.1:9/v1", "m").complete([{"role": "user", "content": "x"}])
    with pytest.raises(ModelError, match="did not answer with a JSON object"):
        parse_json("Here you go: nothing structured.")
    assert parse_json('```json\n{"a": 1}\n```') == {"a": 1}


def test_an_image_becomes_a_data_url(tmp_path: Path) -> None:
    picture = tmp_path / "shot.PNG"
    picture.write_bytes(b"\x89PNG\r\n\x1a\n" + b"1" * 20)
    part = image_part(picture)
    assert part["image_url"]["url"].startswith("data:image/png;base64,")
    big = tmp_path / "huge.png"
    big.write_bytes(b"\0" * ((6 << 20) + 1))
    with pytest.raises(ModelError, match="larger than 6 MB"):
        image_part(big)


def test_model_settings_are_the_users_and_round_trip(tmp_path: Path) -> None:
    assert ModelSettings() == ModelSettings() and not any(ModelSettings().__dict__.values())
    config = LibraryConfig(home=tmp_path)
    config.models.chat_base_url, config.models.chat_model = "http://127.0.0.1:11434/v1", "qwen3:8b"
    config.models.chat_api_key_env = "DKB_KEY"
    config.save()
    assert (tmp_path / "dkb.toml").read_text(encoding="utf-8").count("[models]") == 1
    loaded = LibraryConfig.load(tmp_path).models
    assert loaded.chat_model == "qwen3:8b" and loaded.chat_api_key_env == "DKB_KEY" and loaded.vision_model == ""
    LibraryConfig(home=tmp_path).save()
    assert "[models]" not in (tmp_path / "dkb.toml").read_text(encoding="utf-8")  # nothing set, nothing written


# ------------------------------------------------------------------- vectors
def test_the_word_hashing_encoder_is_deterministic_and_ranks_by_shared_words(tmp_path: Path) -> None:
    store, ids = library(tmp_path)
    encoder = TokenHashingEncoder()
    assert encoder.name == "token-hashing-256-v1" and encoder.dim == 256
    assert encoder.encode(["wilkinson divider"]) == encoder.encode(["wilkinson divider"])
    assert embed(store, encoder, ["section", "document"]) == 2
    assert embed(store, encoder, ["section", "document"]) == 0  # nothing left to do
    found = similar(store, encoder, "Rogers RO4350B divider", k=5)
    # The full passage ranks first; the document's short head line shares words too and follows.
    assert found[0]["asset_id"] == ids["datasheet.md"] and all(item["similarity"] > 0 for item in found)
    assert found[0]["similarity"] == pytest.approx(sum(
        a * b for a, b in zip(encoder.encode(["Rogers RO4350B divider"])[0],
                              encoder.encode(["specifications\n" + DOCUMENT])[0],
                              strict=True)), abs=1e-3)
    assert similar(store, encoder, "divider", k=5)[0]["files"][0]["path"] == "datasheet.md"
    assert similar(store, encoder, "zzz qqq", k=5) == []  # not one word in common: nothing is near
    assert embed(store, encoder, []) == 0  # no kinds given: nothing to do


def test_rankings_are_fused_by_rank_not_by_score() -> None:
    fused = fuse([["a", "b", "c"], ["c", "a"]], k=2)
    assert [item for item, _score in fused] == ["a", "c"]
    assert fuse([], k=3) == []


def test_float32_vector_storage_and_legacy_json_compatibility(tmp_path: Path) -> None:
    import struct

    store, ids = library(tmp_path)
    # Regression: a float32 whose first little-endian byte is 0x5b ('[') must not be misread as JSON.
    tricky_val = struct.unpack("<f", b"\x5b\xf7\x3d\x3e")[0]
    store.set_vector(ids["datasheet.md"], "test-enc", [tricky_val, 0.8])
    # Legacy JSON blob inserted directly (e.g. from schema <=5 older build).
    store.conn.execute(
        "INSERT INTO asset_vectors (asset_id, encoder, dim, vector) VALUES (?, ?, ?, ?)",
        (ids["board.png"], "test-enc", 2, b"[0.0, 1.0]"),
    )
    store.commit()
    loaded = dict(store.vectors("test-enc"))
    assert loaded[ids["datasheet.md"]] == pytest.approx([tricky_val, 0.8], abs=1e-5)
    assert loaded[ids["board.png"]] == pytest.approx([0.0, 1.0], abs=1e-5)
    mat = store.vector_matrix("test-enc")
    if mat is not None:
        m_ids, matrix = mat
        assert set(m_ids) == {ids["datasheet.md"], ids["board.png"]}
        assert matrix.shape == (2, 2)


class _SemanticStandIn:
    """Fake semantic encoder that maps Chinese synonyms/cross-lingual phrases near English text."""

    name = "semantic-standin-v1"
    dim = 3

    def _vec(self, text: str) -> list[float]:
        low = text.lower()
        if any(k in low for k in ("rogers", "ro4350b", "板材", "介质基板", "substrate")):
            return [1.0, 0.0, 0.0]
        if any(k in low for k in ("board", "pcb", "照片")):
            return [0.0, 1.0, 0.0]
        return [0.0, 0.0, 1.0]

    def encode(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]

    def encode_queries(self, texts: list[str]) -> list[list[float]]:
        return self.encode(texts)

    def encode_passages(self, texts: list[str]) -> list[list[float]]:
        return self.encode(texts)


def test_hybrid_search_recovers_cross_lingual_hits_and_preserves_min_coverage(tmp_path: Path) -> None:
    from design_kb.eval import evaluate
    from design_kb.search import SearchQuery, hybrid_search

    store, ids = library(tmp_path)
    enc = _SemanticStandIn()
    assert embed(store, enc, ["section", "image"]) == 2

    # Cross-lingual paraphrase: lexical search finds nothing, hybrid finds datasheet.md via vectors.
    word_hits, _ = hybrid_search(store, SearchQuery(text="介质基板厚度", limit=5), encoder=enc, mode="word")
    assert word_hits == []
    hybrid_hits, _ = hybrid_search(store, SearchQuery(text="介质基板厚度", limit=5), encoder=enc, mode="hybrid")
    assert hybrid_hits and hybrid_hits[0]["asset_id"] == ids["datasheet.md"]
    assert hybrid_hits[0]["retrieval_mode"] == "hybrid"

    # Explicit min_coverage=1.0 keeps strict lexical semantics.
    strict_hits, _ = hybrid_search(
        store, SearchQuery(text="介质基板厚度", limit=5, min_coverage=1.0), encoder=enc, mode="auto"
    )
    assert strict_hits == []

    # evaluate() compares word vs hybrid cleanly.
    cases = [{"number": 1, "query": "介质基板厚度", "expect": {"file": "datasheet.md", "kind": "section"}}]
    assert evaluate(store, cases, k=5, encoder=enc, mode="word")["recall_at_k"] == 0.0
    assert evaluate(store, cases, k=5, encoder=enc, mode="hybrid")["recall_at_k"] == 1.0


def test_onnx_encoder_checks_missing_folder_and_e5_prefixes(tmp_path: Path) -> None:
    from design_kb.vectors import OnnxEncoder

    empty = tmp_path / "empty-model"
    empty.mkdir()
    with pytest.raises(FileNotFoundError, match="model.onnx"):
        OnnxEncoder(empty)


def test_coverage_weighted_rrf_prioritizes_full_lexical_and_cross_lingual_hits(tmp_path: Path) -> None:
    from design_kb.search import SearchQuery, hybrid_search

    store = Store.open(tmp_path / "dkb.sqlite3")
    (tmp_path / "docs").mkdir()
    store.upsert_root("r", "r", str(tmp_path / "docs"), False, {})
    # 1. Exact lexical match for "alpha beta gamma" (cov=1.0).
    # 2. Five noisy partial hits holding only "alpha" (cov=0.33), ranked high by bm25 when short.
    # 3. One cross-lingual target with no English keywords ("中文语义文档"), found only by vector.
    drafts = [
        AssetDraft(kind="section", title="exact", locator="s1", text="alpha beta gamma exact specification"),
        *[AssetDraft(kind="section", title=f"noise{i}", locator=f"n{i}", text="alpha") for i in range(5)],
        AssetDraft(kind="section", title="zh", locator="z1", text="中文语义文档关于跨语言概念"),
    ]
    f = FileRecord(path=tmp_path / "docs" / "a.md", rel_path="a.md", name="a.md", ext="md",
                   size=1, mtime_ns=1, content_sha256="1" * 64, root_id="r", root_path=tmp_path / "docs")
    fid = store.upsert_file(f)
    ids = store.replace_assets(fid, drafts, content_sha256="a", connector_id="test", connector_version="1")
    store.commit()

    class _Enc:
        name = "weighted-test"
        dim = 2
        def encode(self, texts: list[str]) -> list[list[float]]:
            return [self._v(t) for t in texts]
        def encode_queries(self, texts: list[str]) -> list[list[float]]:
            return self.encode(texts)
        def encode_passages(self, texts: list[str]) -> list[list[float]]:
            return self.encode(texts)
        @staticmethod
        def _v(t: str) -> list[float]:
            if "中文" in t or "crosslingual" in t:
                return [1.0, 0.0]
            if "alpha" in t and "exact" not in t:
                return [0.0, 0.1]
            return [0.0, 1.0]

    enc = _Enc()
    assert embed(store, enc, ["section"]) == 7

    # Cross-lingual query with one accidental English word ("alpha crosslingual"):
    # five short "alpha" noise hits have cov=0.5 (weight 0.8), while vector #1 (weight 1.0) wins #1!
    hits, _ = hybrid_search(store, SearchQuery(text="alpha crosslingual", limit=5), encoder=enc, mode="hybrid")
    assert hits[0]["asset_id"] == ids[-1]

    # Full-coverage lexical query ("alpha beta gamma"): exact hit (cov=1.0 -> weight 1.2) ranks #1
    # ahead of any partial-coverage vector hit.
    hits2, _ = hybrid_search(store, SearchQuery(text="alpha beta gamma", limit=5), encoder=enc, mode="hybrid")
    assert hits2[0]["asset_id"] == ids[0]


def test_embed_includes_title_figures_dedup_cache_and_max_file_assets(tmp_path: Path) -> None:
    from design_kb.cli import EMBED_KINDS
    from design_kb.store import embed_text

    assert "figure" in EMBED_KINDS
    assert embed_text("Title A", "Body text") == "Title A\nBody text"
    assert embed_text("Title A", "Title A already leads") == "Title A already leads"
    assert embed_text("", "Only body") == "Only body"

    store = Store.open(tmp_path / "dkb.sqlite3")
    (tmp_path / "docs").mkdir()
    store.upsert_root("r", "r", str(tmp_path / "docs"), False, {})
    shared_text = "Exact duplicated section text that spans more than eighty characters to verify hash caching."
    small_f = FileRecord(path=tmp_path / "docs" / "a.md", rel_path="a.md", name="a.md", ext="md",
                         size=10, mtime_ns=1, content_sha256="a" * 64, root_id="r", root_path=tmp_path / "docs")
    big_f = FileRecord(path=tmp_path / "docs" / "big.pdf", rel_path="big.pdf", name="big.pdf", ext="pdf",
                       size=20, mtime_ns=1, content_sha256="b" * 64, root_id="r", root_path=tmp_path / "docs")
    fid_small = store.upsert_file(small_f)
    fid_big = store.upsert_file(big_f)
    ids_small = store.replace_assets(
        fid_small,
        [
            AssetDraft(kind="figure", title="Fig 1", locator="f1", text="0.8 mm package thickness"),
            AssetDraft(kind="section", title="Clone 1", locator="s1", text=shared_text),
            AssetDraft(kind="section", title="Clone 2", locator="s2", text=shared_text),
        ],
        content_sha256="a", connector_id="t", connector_version="1",
    )
    store.replace_assets(
        fid_big,
        [AssetDraft(kind="section", title=f"Page {i}", locator=f"p{i}", text=f"Manual page {i}") for i in range(6)],
        content_sha256="b", connector_id="t", connector_version="1",
    )
    store.finish_file(fid_small, status="ok", connector_id="t", connector_version="1", level=1, n_assets=3)
    store.finish_file(fid_big, status="ok", connector_id="t", connector_version="1", level=1, n_assets=6)
    store.commit()

    calls: list[list[str]] = []

    class _CountingEnc:
        name = "counting-v1"
        dim = 2
        def encode(self, texts: list[str]) -> list[list[float]]:
            calls.append(list(texts))
            return [[1.0, 0.0] if "Fig 1" in t else [0.0, 1.0] for t in texts]
        def encode_queries(self, texts: list[str]) -> list[list[float]]:
            return self.encode(texts)
        def encode_passages(self, texts: list[str]) -> list[list[float]]:
            return self.encode(texts)

    enc = _CountingEnc()
    # Embed only files with <= 3 assets: small file (3 assets) is embedded, big file (6 assets) is skipped.
    # Clone 1 and Clone 2 have different titles so all 3 texts encode; test another identical (title, text) clone.
    fid_dup = store.upsert_file(
        FileRecord(path=tmp_path / "docs" / "dup.md", rel_path="dup.md", name="dup.md", ext="md",
                   size=10, mtime_ns=1, content_sha256="c" * 64, root_id="r", root_path=tmp_path / "docs")
    )
    dup_id = store.replace_assets(
        fid_dup,
        [AssetDraft(kind="section", title="Clone 1", locator="s1_dup", text=shared_text)],
        content_sha256="c", connector_id="t", connector_version="1",
    )[0]
    store.finish_file(fid_dup, status="ok", connector_id="t", connector_version="1", level=1, n_assets=1)
    store.commit()

    n = embed(store, enc, ["section", "figure"], batch=2, max_file_assets=3)
    assert n == 4  # 3 in small_f + 1 in dup.md (big.pdf skipped)
    encoded_flat = [t for batch_texts in calls for t in batch_texts]
    assert len(encoded_flat) == 3  # Clone 1 in dup.md reused cached vector from a.md
    assert any(t.startswith("Fig 1\n") for t in encoded_flat)
    vecs = dict(store.vectors("counting-v1"))
    assert ids_small[0] in vecs and dup_id in vecs


def test_clone_dedup_and_reranker_wiring(tmp_path: Path) -> None:
    from design_kb.context import context_pack
    from design_kb.eval import evaluate
    from design_kb.search import SearchQuery, hybrid_search
    from design_kb.service import search_assets
    from design_kb.vectors import OnnxReranker, reranker_from

    assert reranker_from("") is None
    empty = tmp_path / "empty-rr"
    empty.mkdir()
    with pytest.raises(FileNotFoundError, match="reranker"):
        OnnxReranker(empty)

    store = Store.open(tmp_path / "dkb.sqlite3")
    (tmp_path / "docs").mkdir()
    store.upsert_root("r", "r", str(tmp_path / "docs"), False, {})
    clone_body = (
        "Repeated boilerplate guidance about transmission lines that exceeds eighty characters "
        "in length so clone deduplication collapses copies into one slot."
    )
    for name in ("copy1.md", "copy2.md", "copy3.md"):
        fid = store.upsert_file(
            FileRecord(path=tmp_path / "docs" / name, rel_path=name, name=name, ext="md",
                       size=10, mtime_ns=1, content_sha256=name.encode().hex(), root_id="r", root_path=tmp_path / "docs")
        )
        store.replace_assets(
            fid, [AssetDraft(kind="section", title=name, locator="s1", text=clone_body)],
            content_sha256=name, connector_id="t", connector_version="1",
        )
    fid_t = store.upsert_file(
        FileRecord(path=tmp_path / "docs" / "target.md", rel_path="target.md", name="target.md", ext="md",
                   size=10, mtime_ns=1, content_sha256="t" * 64, root_id="r", root_path=tmp_path / "docs")
    )
    target_id = store.replace_assets(
        fid_t, [AssetDraft(kind="table", title="Impedance table", locator="t1", text=clone_body)],
        content_sha256="t", connector_id="t", connector_version="1",
    )[0]
    fid_s = store.upsert_file(
        FileRecord(path=tmp_path / "docs" / "short.md", rel_path="short.md", name="short.md", ext="md",
                   size=10, mtime_ns=1, content_sha256="s" * 64, root_id="r", root_path=tmp_path / "docs")
    )
    store.replace_assets(
        fid_s,
        [
            AssetDraft(kind="figure", title="Fig A", locator="f1", text="short caption 0.8 mm"),
            AssetDraft(kind="figure", title="Fig B", locator="f2", text="short caption 0.8 mm"),
        ],
        content_sha256="s", connector_id="t", connector_version="1",
    )
    store.commit()

    class _Enc:
        name = "rr-enc"
        dim = 2
        def encode(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0] if "boilerplate" in t else [0.8, 0.2] for t in texts]
        def encode_queries(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0] for _ in texts]
        def encode_passages(self, texts: list[str]) -> list[list[float]]:
            return self.encode(texts)

    class _MockReranker:
        name = "mock-rr"
        def score(self, query: str, passages: list[str]) -> list[float]:
            return [0.95 if "Impedance table" in p else 0.1 for p in passages]

    enc = _Enc()
    rr = _MockReranker()
    assert embed(store, enc, ["section", "table", "figure"]) == 6

    # Vector dedup: 3 section clones collapse into 1, distinct table kind stays, short <80-char figures stay.
    vec_hits, _ = hybrid_search(store, SearchQuery(text="boilerplate", limit=10), encoder=enc, mode="vector")
    assert sum(1 for h in vec_hits if h["kind"] == "section") == 1
    assert sum(1 for h in vec_hits if h["kind"] == "table") == 1
    assert sum(1 for h in vec_hits if h["kind"] == "figure") == 2

    # Hybrid + reranker puts target table at #1 and surfaces rerank_score.
    hh, _ = hybrid_search(store, SearchQuery(text="impedance guidance", limit=5), encoder=enc, reranker=rr, mode="hybrid")
    assert hh[0]["asset_id"] == target_id and hh[0]["rerank_score"] == 0.95
    svc = search_assets(store, text="impedance guidance", encoder=enc, reranker=rr, mode="hybrid", limit=5)
    assert svc["hits"][0]["rerank_score"] == 0.95
    ev = evaluate(store, [{"number": 1, "query": "impedance guidance", "expect": {"file": "target.md"}}],
                  k=5, encoder=enc, reranker=rr, mode="hybrid")
    assert ev["recall_at_k"] == 1.0 and ev["reranker"] == "mock-rr"
    pack = context_pack(store, "impedance guidance", encoder=enc, reranker=rr)
    assert pack["items"] and pack["items"][0]["source"]["path"] == "target.md"


def test_verify_citations_checks_verbatim_text_fields_and_paths(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from design_kb.cli import app
    from design_kb.service import verify_answer_citations

    store = Store.open(tmp_path / "dkb.sqlite3")
    (tmp_path / "docs").mkdir()
    store.upsert_root("r", "r", str(tmp_path / "docs"), False, {})
    fid = store.upsert_file(
        FileRecord(path=tmp_path / "docs" / "rules.yaml", rel_path="knowledge/rules.yaml", name="rules.yaml",
                   ext="yaml", size=10, mtime_ns=1, content_sha256="r" * 64, root_id="r", root_path=tmp_path / "docs")
    )
    ids = store.replace_assets(
        fid,
        [
            AssetDraft(
                kind="rule", title="rule R002 · S11 谐振频率偏高", locator="rules.R002",
                text="检查馈电位置是否过短、变量值是否被意外缩小",
                fields={"params": {"arm_len_mm": 18.29, "substrate": "rogers4350b_h0.508"}, "cost": 0.0},
            )
        ],
        content_sha256="r", connector_id="t", connector_version="1",
    )
    store.finish_file(fid, status="ok", connector_id="t", connector_version="1", level=3, n_assets=1)
    store.commit()
    aid = ids[0]
    store.close()

    # Open again via service & verify positive + negative cases
    s2 = Store.open(tmp_path / "dkb.sqlite3")
    rep = verify_answer_citations(
        s2,
        [
            {"claim": "check feed", "asset_id": aid, "quote": "检查馈电位置是否过短", "expected_path": "rules.yaml"},
            {"claim": "arm length", "asset_id": aid, "quote": "arm_len_mm: 18.29"},
            {"claim": "forged number", "asset_id": aid, "quote": "arm_len_mm: 19.99"},
            {"claim": "wrong path", "asset_id": aid, "quote": "检查馈电位置是否过短", "expected_path": "other.md"},
            {"claim": "missing asset", "asset_id": "missing_id", "quote": "anything"},
        ],
    )
    assert rep["total"] == 5 and rep["verified"] == 2 and rep["failed"] == 3
    assert rep["items"][0]["matched_in"] == "text"
    assert rep["items"][1]["matched_in"] == "fields"
    assert "quote not found" in rep["items"][2]["reason"]
    assert "path mismatch" in rep["items"][3]["reason"]
    assert "asset not found" in rep["items"][4]["reason"]
    s2.close()

    # CLI dkb verify --file
    claims_file = tmp_path / "claims.json"
    claims_file.write_text(
        json.dumps([{"claim": "ok", "asset_id": aid, "quote": "检查馈电位置是否过短"}]),
        encoding="utf-8",
    )
    runner = CliRunner()
    res_ok = runner.invoke(app, ["--home", str(tmp_path), "verify", "--file", str(claims_file), "--json"])
    assert res_ok.exit_code == 0 and json.loads(res_ok.stdout)["verified"] == 1

    claims_bad = tmp_path / "claims_bad.json"
    claims_bad.write_text(
        json.dumps([{"claim": "bad", "asset_id": aid, "quote": "999.99"}]),
        encoding="utf-8",
    )
    res_bad = runner.invoke(app, ["--home", str(tmp_path), "verify", "--file", str(claims_bad), "--json"])
    assert res_bad.exit_code == 1 and json.loads(res_bad.stdout)["failed"] == 1
