# Privacy and security

## What is read

Only the folders you register as roots. They are opened for reading — never
for writing, never renamed, never moved. While a scan runs, the process
carries a write guard (an audit hook) that makes any attempt to write into a
root raise an error before the operating system is asked; it covers connector
code and every library a connector calls into, and it cannot be removed once
installed. Two special cases go further:

- **NDA roots.** A root registered with `--nda` is never exported (below),
  whatever is selected.
- **Ansys projects.** The `ansys` connector reads a project only when you
  switch `ansys_read` on. It then works on a **copy** of the project in the
  library's scratch folder, and starts AEDT with that scratch folder as its
  working directory — the tool drops a log file named after the machine into
  its working directory, so it lands inside the library, never beside your
  project. Reading needs an AEDT installation and a licence; without them the
  file is registered with a note saying so.

## What is written, and where

Everything design-kb writes lives in one library folder: the database, the
full-text index, the configuration, derived by-products (extracted figures,
OCR text), a rotating log, and a scratch folder that is removed after each
file. Point `--home` at an empty folder and you can see the whole footprint;
delete it and everything is gone. Nothing is written outside the library.

## What never leaves the machine

- No telemetry, no update checks, no phone-home of any kind.
- No model is called unless you configured an endpoint; with no `[models]`
  section nothing is sent anywhere, ever.
- OCR runs in-process, on the machine; its models ship inside the package —
  nothing is downloaded at run time, so an offline machine loses nothing.
- Vector encoders are either the built-in hashing one or a model from a
  folder on this machine. Nothing downloads a model.
- Exports are written only where you point `--out`.

## Exports: scrubbed, checked, refused

`dkb export` writes the selected assets (not the original files) after two
passes:

1. **Scrubbing.** User folders in paths, e-mail addresses, Windows shares,
   IP and MAC addresses, secrets written into configuration (`api_key = ...`),
   private keys, drive paths and intranet-style host names are replaced with
   placeholders. A user name seen in a user folder anywhere in the export is
   learned from the whole export and removed wherever it stands on its own.
2. **Checking.** The scrubbed result is scanned again with the same
   patterns; while the check still recognises anything, **the pack is not
   written** and the command exits 1 naming what it found. `--force` writes
   anyway, and the manifest records that it was forced.

The manifest records which patterns ran and what was dropped, so a reader
knows what the check was worth. Catalog-only assets (a file's name and size,
nothing more) are skipped: the name alone may say too much.

A root marked NDA never enters an export, and the manifest counts what was
skipped for it. The pack is still a guard, not a guarantee: a pattern only
catches what it recognises. Read the manifest, and spot-check the Markdown
before sending a pack anywhere.

## The same scanner over this repository

The scanner (`design_kb.security`) is also how this repository's own tests
keep machine details out of the open-source tree; the release documents
(README, docs, CHANGELOG) are scanned by a test on every run.

## Where the risks actually are

- **A non-loopback MCP bind.** `dkb mcp --host <something else>` exposes
  every indexed file to the network; the command warns. Keep it on the
  loopback interface unless you know what you are doing.
- **Untrusted files.** Files are parsed by libraries; a maliciously crafted
  file could in principle exploit a bug in one of them. Scans of untrusted
  material are best run with the write guard (default) and, for real
  paranoia, in a disposable user account. Nothing is ever executed: scripts
  and notebooks are read as text, pickled array objects are never unpickled.
- **Model endpoints see what you send.** `dkb caption` sends a picture;
  `dkb extract` sends up to 12,000 characters of a passage. If your endpoint
  is hosted elsewhere, that content leaves the machine — that is the one
  channel out, and it exists only when you configure it.

## `.rfkb-pack v4` Security Whitepaper (`v3.0.0rc1`)

`design_kb.federated_privacy` implements a pure-stdlib, tamper-proof,
privacy-preserving exchange archive (`rfkb.pack.v4`, zero new mandatory
dependencies) backed by RFC 8032 Ed25519 (`design_kb.ed25519_pure`) and
verified against five adversarial attack classes (`tests/test_wave_w20_privacy_attacks.py`):

1. **k-Anonymity & Differencing Defense (`k_min >= 5`)**: exports group records
   by quasi-identifiers `(template, band_bucket, substrate_family)`, reject any
   `k_min < 5` (including `bool` inputs), suppress entire buckets smaller than
   `k_min`, and recursively strip dimensional physical keys and path/identifier
   fields (`strip_dimensional_fields`, `dimensionless_only=True`).
2. **`(epsilon, delta)`-DP Budget Accounting (`PrivacyBudgetLedger`)**: injects
   calibrated Laplace (`delta = 0`) or Gaussian (`delta > 0`) noise and checks
   cumulative spend **before** writing any file. Exhausting either epsilon or
   delta raises `PrivacyBudgetExceededError` with **0 bytes written**.
3. **Ed25519 Authenticity & Archive Hardening (`verify_rfkb_pack_v4`)**:
   verifies 32-byte public key and 64-byte signature lengths, enforces
   `signed_member == "manifest.json"`, requires `aggregates.json` in
   `manifest["files"]`, validates SHA-256 and byte sizes of every member, and
   rejects duplicate member names, unexpected extras, and zip-slip traversal
   paths (`is_safe_rfpack_path`). Any failed check raises `PackVerificationError`
   with zero rows written to `pack_priors`.
4. **Dual-Layer `roots.nda = 1` Isolation**: SQL `NOT EXISTS` filters plus
   in-memory `nda_asset_ids(store)` guards exclude NDA assets across
   `export_rfkb_pack_v4`, `export_pack`, `physics_factory_index`, and
   `lineage_calibration_bridge` (`0` leaked bytes verified).
5. **Residual Secret Scrub & 0-Byte Write Refusal**: `clean_and_scan` runs
   before atomic archive replacement; any residual finding raises
   `RuntimeError` and leaves zero bytes on disk without echoing raw secrets.
