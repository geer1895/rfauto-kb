# The optional model layer

Nothing in design-kb calls a model unless you configure one, and nothing is
sent anywhere unless you configured where. With no `[models]` section in
`dkb.toml` the package is a purely local, deterministic tool.

## Model endpoints

`dkb caption` and `dkb extract` talk to an OpenAI-compatible chat endpoint: a
local server (Ollama, LM Studio, vLLM, an Open WebUI gateway) or a hosted
one. Which one, if any, is your setting:

```toml
[models]
chat_base_url = "http://localhost:11434/v1"
chat_model = "qwen2.5:14b"
chat_api_key_env = "MY_KEY_ENV"   # name of the env var holding the key, not the key
# vision_base_url = "..."         # optional: a separate endpoint for pictures
# vision_model = "..."
```

The key itself is read from that environment variable at the moment of a
call and is never stored in the library or written to disk. The client is the
standard library's `urllib`: no SDK, nothing that can make a call nobody
asked for.

## The review queue

1. `dkb caption <image-asset-id>` sends the picture to the vision endpoint
   and asks for a description; `dkb extract <asset-id> --field "f0: centre
   frequency"` sends a passage (first 12,000 characters) and asks for named
   fields.
2. What comes back is **checked against the asset** before anything is
   stored. An extracted value is kept only if the quote the model gives as
   its evidence appears in the document, word for word (case, whitespace and
   surrounding punctuation ignored); everything else is written down as
   rejected, with the reason. A caption cannot be checked that way, and its
   record says so.
3. The result waits in the review queue: `dkb review list`, then
   `dkb review approve <id>` or `dkb review reject <id> --reason "..."`.

Nothing a model said is searchable until approved. Approval turns the
checked content into an asset of its own — level 4, method `llm`, with the
review (prompt hash, model, evidence, rejections) attached as provenance. A
wrong answer costs a glance, never a search result.

The same verbatim-quote rule extends to whole synthesized answers via
`dkb verify --file CLAIMS.json` and MCP's `dkb_verify_citations` tool: every
cited `asset_id` and `quote` (and optional `expected_path`) is checked against
the asset's text or structured fields before numbers or rules are relied upon.

## Vectors

`dkb embed` gives every text asset a vector; `dkb similar "..."` returns the
nearest by cosine similarity. Two encoders:

- **`hashing`** (default): the built-in word-hashing encoder, standard
  library only, nothing installed or downloaded. Each word is hashed into one
  of 256 slots, so two texts are close when they share words — the rarer the
  more. It is not semantic ("power divider" and "Wilkinson" are strangers to
  it); it earns its keep where word search is too strict.
- **A local ONNX model**: a folder holding `model.onnx` and `tokenizer.json`
  (or `onnx/model.onnx` and `onnx/tokenizer.json`, e.g. an exported
  sentence-embedding model such as `multilingual-e5-small`). Needs the
  `vectors` extra (`pip install 'design-kb[vectors]'`); nothing is ever
  downloaded at run time — the model is where you put it.

```toml
[models]
vector_encoder = "hashing"          # or the model folder's path
# reranker = "/path/to/bge-reranker-v2-m3-onnx"  # optional local ONNX cross-encoder
```

The encoder's name is stored with every vector (packed as float32), and
vectors from different encoders are never mixed. Both an asset's title and its
body are combined (truncated to 4,000 characters, then tokenized up to the
model's `max_length`) before encoding, and `dkb embed` includes figures alongside
sections, tables, rules and design runs.

When vectors for `vector_encoder` are present in the library, `dkb search`,
`dkb context`, and the MCP tools automatically run **hybrid retrieval**: near-duplicate
clones are collapsed, word and vector rankings are combined by coverage-weighted
reciprocal rank fusion (`--mode word` switches back to lexical matching alone,
and `--mode vector` uses vectors only), and if `reranker` is configured, the top
hybrid candidates are rescored locally on CPU.

## Promotions

`dkb promote <asset-id> --note "why"` records your judgement that a design or
point is good. Promoted designs come first in prior packs and context packs.
This is your judgement, recorded as yours — the library judges nothing
itself.
