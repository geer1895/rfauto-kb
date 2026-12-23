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
