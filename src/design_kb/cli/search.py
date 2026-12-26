"""Inspection, retrieval, embedding, and waveform-search CLI commands."""

from __future__ import annotations

import csv
import math
import time
from collections import defaultdict
from pathlib import Path
from typing import Annotated, Any

import typer

from ..formats import FAMILY_ORDER, family_of
from ..search import SearchQuery, parse_where, rebuild_fts, run_stats
from .common import (
    EMBED_KINDS,
    JsonFlag,
    Session,
    _configured_encoder,
    _configured_reranker,
    _emit,
    _indent,
    _n,
)


def _load_curve_file(path: Path) -> tuple[list[float], list[float] | None, list[float] | None, int | None]:
    """Load (freqs_hz, s11_db, s21_db, n_ports) from a Touchstone or S-parameter CSV file."""
    from ..readers.sparams_csv import parse_port_column
    from ..readers.touchstone import (
        _FREQ_MULTIPLIER,
        _MAX_BYTES,
        TouchstoneInfo,
        _detect_1x_layout,
        iter_points_1x,
        iter_points_2x,
        parse_touchstone_stream,
        ports_from_name,
    )
    from ..textutil import decode_touchstone_bytes
    from ..waveforms import _pair_to_db_phase, _to_finite_float, is_touchstone_ext

    if not path.is_file():
        raise FileNotFoundError(f"curve file does not exist: {path}")
    ext = path.suffix.lstrip(".").lower()

    if is_touchstone_ext(ext):
        with open(path, "rb") as handle:
            raw = handle.read(_MAX_BYTES)
        text = decode_touchstone_bytes(raw)
        hint = ports_from_name(path.name)
        parsed = parse_touchstone_stream(text, n_ports_hint=hint)
        option = parsed.get("option") or {"freq_unit": "GHZ", "parameter": "S", "format": "MA"}
        parameter = str(option.get("parameter") or "S").upper()
        data_format = str(option.get("format") or "MA").upper()
        freq_unit = str(option.get("freq_unit") or "GHZ").upper()
        if parameter != "S" or data_format not in ("DB", "MA", "RI"):
            raise ValueError(f"unsupported Touchstone option: parameter={parameter}, format={data_format}")
        freq_mult = _FREQ_MULTIPLIER.get(freq_unit, 1.0)
        if parsed.get("version_2"):
            point_iter, meta2 = iter_points_2x(parsed)
            if not meta2.get("assembled") or not meta2.get("n_ports"):
                raise ValueError("could not assemble Touchstone 2.0 points")
            n_ports = int(meta2["n_ports"])
        else:
            rows = parsed.get("network_rows") or []
            if not rows:
                raise ValueError("Touchstone file has no data rows")
            n_ports_opt, _lines, _guessed, filler_rows, _noise = _detect_1x_layout(rows, hint)
            if n_ports_opt is None:
                raise ValueError("could not detect port count in Touchstone file")
            n_ports = int(n_ports_opt)
            info = TouchstoneInfo(
                n_ports=n_ports,
                n_ports_from_name=hint,
                freq_unit=freq_unit,
                freq_multiplier=freq_mult,
                parameter=parameter,
                data_format=data_format,
                columns=len(rows[0]),
                version_2=False,
            )
            parsed["_filler_rows"] = filler_rows
            point_iter, _ = iter_points_1x(parsed, info)
        freqs_hz: list[float] = []
        s11_db: list[float] = []
        s21_db: list[float] = []
        saw_s11 = False
        saw_s21 = False
        for freq_hz, names, pairs in point_iter:
            if not math.isfinite(freq_hz):
                continue
            by_name = {n.lower(): p for n, p in zip(names, pairs, strict=True)}
            p11 = by_name.get("s11") or by_name.get("s1_1")
            p21 = (by_name.get("s21") or by_name.get("s2_1")) if n_ports >= 2 else None
            if p11 is None and p21 is None:
                continue
            freqs_hz.append(float(freq_hz))
            if p11 is not None:
                db11, _ = _pair_to_db_phase(p11[0], p11[1], data_format)
                s11_db.append(db11)
                saw_s11 = True
            else:
                s11_db.append(math.nan)
            if p21 is not None:
                db21, _ = _pair_to_db_phase(p21[0], p21[1], data_format)
                s21_db.append(db21)
                saw_s21 = True
            else:
                s21_db.append(math.nan)
        if len(freqs_hz) < 2 or not (saw_s11 or saw_s21):
            raise ValueError("curve file does not contain at least 2 S11/S21 frequency points")
        return freqs_hz, (s11_db if saw_s11 else None), (s21_db if saw_s21 else None), n_ports

    if ext == "csv":
        from ..readers.sparams_csv import _open_vna_text

        with _open_vna_text(path) as handle:
            reader = csv.reader(handle)
            headers = next(reader, None)
            if not headers:
                raise ValueError("CSV curve file is empty")
            headers = [c.strip() for c in headers]
            freq_idx = 0
            freq_scale: float | None = 1.0
            for idx, col in enumerate(headers):
                low = col.lower()
                if low in ("freq_hz", "frequency_hz", "f_hz"):
                    freq_idx, freq_scale = idx, 1.0
                    break
                if low in ("freq_ghz", "frequency_ghz", "f_ghz"):
                    freq_idx, freq_scale = idx, 1e9
                    break
                if low in ("freq_mhz", "frequency_mhz", "f_mhz"):
                    freq_idx, freq_scale = idx, 1e6
                    break
                if low in ("freq_khz", "frequency_khz", "f_khz"):
                    freq_idx, freq_scale = idx, 1e3
                    break
                if low in ("freq", "frequency"):
                    freq_idx, freq_scale = idx, None
                    break
            re_cols: dict[tuple[int, int], int] = {}
            im_cols: dict[tuple[int, int], int] = {}
            mag_cols: dict[tuple[int, int], int] = {}
            db_cols: dict[tuple[int, int], int] = {}
            max_port = 0
            for idx, col in enumerate(headers):
                parsed_col = parse_port_column(col)
                if parsed_col is None:
                    continue
                prefix, i, j = parsed_col
                max_port = max(max_port, i, j)
                if prefix == "re":
                    re_cols[(i, j)] = idx
                elif prefix == "im":
                    im_cols[(i, j)] = idx
                elif prefix == "mag":
                    mag_cols[(i, j)] = idx
                elif prefix == "db":
                    db_cols[(i, j)] = idx
            has_s11_ri = (1, 1) in re_cols and (1, 1) in im_cols
            has_s11_db = (1, 1) in db_cols
            has_s11_mag = (1, 1) in mag_cols
            has_s21_ri = (2, 1) in re_cols and (2, 1) in im_cols
            has_s21_db = (2, 1) in db_cols
            has_s21_mag = (2, 1) in mag_cols
            if not (has_s11_ri or has_s11_db or has_s11_mag or has_s21_ri or has_s21_db or has_s21_mag):
                raise ValueError("CSV curve file must contain S11/S21 columns (re/im, db, or mag)")
            freqs_hz = []
            s11_db = []
            s21_db = []
            saw_s11 = False
            saw_s21 = False
            for row in reader:
                if len(row) <= freq_idx:
                    continue
                f_val = _to_finite_float(row[freq_idx])
                if f_val is None:
                    continue
                freqs_hz.append(f_val)
                if has_s11_ri and len(row) > max(re_cols[(1, 1)], im_cols[(1, 1)]):
                    rv = _to_finite_float(row[re_cols[(1, 1)]])
                    iv = _to_finite_float(row[im_cols[(1, 1)]])
                    if rv is not None and iv is not None:
                        db, _ = _pair_to_db_phase(rv, iv, "RI")
                        s11_db.append(db)
                        saw_s11 = True
                    else:
                        s11_db.append(math.nan)
                elif has_s11_db and len(row) > db_cols[(1, 1)]:
                    dv = _to_finite_float(row[db_cols[(1, 1)]])
                    s11_db.append(dv if dv is not None else math.nan)
                    saw_s11 = saw_s11 or (dv is not None)
                elif has_s11_mag and len(row) > mag_cols[(1, 1)]:
                    mv = _to_finite_float(row[mag_cols[(1, 1)]])
                    if mv is not None and mv > 0:
                        s11_db.append(20.0 * math.log10(mv))
                        saw_s11 = True
                    else:
                        s11_db.append(math.nan)
                else:
                    s11_db.append(math.nan)
                if has_s21_ri and len(row) > max(re_cols[(2, 1)], im_cols[(2, 1)]):
                    rv = _to_finite_float(row[re_cols[(2, 1)]])
                    iv = _to_finite_float(row[im_cols[(2, 1)]])
                    if rv is not None and iv is not None:
                        db, _ = _pair_to_db_phase(rv, iv, "RI")
                        s21_db.append(db)
                        saw_s21 = True
                    else:
                        s21_db.append(math.nan)
                elif has_s21_db and len(row) > db_cols[(2, 1)]:
                    dv = _to_finite_float(row[db_cols[(2, 1)]])
                    s21_db.append(dv if dv is not None else math.nan)
                    saw_s21 = saw_s21 or (dv is not None)
                elif has_s21_mag and len(row) > mag_cols[(2, 1)]:
                    mv = _to_finite_float(row[mag_cols[(2, 1)]])
                    if mv is not None and mv > 0:
                        s21_db.append(20.0 * math.log10(mv))
                        saw_s21 = True
                    else:
                        s21_db.append(math.nan)
                else:
                    s21_db.append(math.nan)
        if len(freqs_hz) < 2 or not (saw_s11 or saw_s21):
            raise ValueError("CSV curve file does not contain at least 2 S11/S21 frequency points")
        if freq_scale is None:
            # Bare 'freq'/'frequency': infer unit by order of magnitude (matching finder._load_csv_sparams).
            max_f = max(abs(f) for f in freqs_hz)
            if max_f >= 1e6:
                inferred_scale = 1.0
            elif max_f >= 1e3:
                inferred_scale = 1e6
            else:
                inferred_scale = 1e9
        else:
            inferred_scale = freq_scale
        freqs_hz = [f * inferred_scale for f in freqs_hz]
        return freqs_hz, (s11_db if saw_s11 else None), (s21_db if saw_s21 else None), (max_port or None)

    raise ValueError(f"unsupported curve file format '.{ext}' (expected Touchstone .sNp/.ts or .csv)")


def _show_note(session: Session, note_id: str, json_output: bool) -> None:
    note = session.store().get_note(note_id)
    if note is None:
        typer.secho(f"no such note: note:{note_id}", err=True)
        raise typer.Exit(code=1)
    if json_output:
        _emit({"asset_id": f"note:{note_id}", "kind": "design_note", **note}, True)
        return
    typer.echo(
        f"[design_note] {note['claim']}  status {note['status']}  by {note['origin']}"
        + (f" ({note['model']})" if note["model"] else "")
    )
    typer.echo(
        f"  scope: template {note['scope_template'] or '(any)'} · band {note['scope_band'] or '(any)'}"
        f" · valid from {note['valid_at']}"
    )
    if note["invalid_at"]:
        typer.echo(
            f"  no longer takes part since {note['invalid_at']}"
            + (f", replaced by {note['superseded_by']}" if note["superseded_by"] else "")
        )
    if note["reason"]:
        typer.echo(f"  reason: {note['reason']}")
    typer.echo("  evidence:")
    for item in note["evidence"]:
        typer.echo(
            f"    {item['asset_id']}{' (no longer in the library)' if not item['in_library'] else ''}: "
            f"{item['quote']}"
        )


def register(app: typer.Typer) -> None:
    """Attach inspection, search, embedding, and waveform commands."""

    @app.command()
    def status(ctx: typer.Context, json_output: JsonFlag = False) -> None:
        """Counts of what is in the library."""
        session: Session = ctx.obj
        try:
            data = session.store(require_existing=True).status()
        finally:
            session.close()
        if json_output:
            _emit(data, True)
            return
        typer.echo(f"files {_n(data['files'])}  assets {_n(data['assets'])}")
        typer.echo("files by status: " + ", ".join(f"{k} {_n(v)}" for k, v in data["files_by_status"].items()))
        typer.echo("files by level:  " + ", ".join(f"L{k} {_n(v)}" for k, v in data["files_by_level"].items()))
        typer.echo("assets by kind:  " + ", ".join(f"{k} {_n(v)}" for k, v in data["assets_by_kind"].items()))

    @app.command()
    def coverage(
        ctx: typer.Context,
        root: Annotated[str | None, typer.Argument(help="Root name; default: every root.")] = None,
        json_output: JsonFlag = False,
    ) -> None:
        """How far each kind of file was understood, and which kinds still have no connector."""
        session: Session = ctx.obj
        try:
            store = session.store()
            if root is None:
                per_ext: dict[str, dict[str, Any]] = {}
                for row in store.list_roots():
                    for ext, stat in store.coverage(row["id"])["per_ext"].items():
                        merged = per_ext.setdefault(
                            ext,
                            {"ext": ext, "count": 0, "max_level": 0, "by_status": {}, "by_level": {}},
                        )
                        merged["count"] += stat["count"]
                        merged["max_level"] = max(merged["max_level"], stat["max_level"])
                        for key in ("by_status", "by_level"):
                            for name, count in stat[key].items():
                                merged[key][name] = merged[key].get(name, 0) + count
            else:
                record = store.get_root(root)
                if record is None:
                    typer.secho(f"unknown root: {root}", err=True)
                    raise typer.Exit(code=1)
                per_ext = store.coverage(record["id"])["per_ext"]
        finally:
            session.close()
        families: dict[str, dict[str, Any]] = {}
        for ext, stat in per_ext.items():
            family = family_of(ext)
            bucket = families.setdefault(
                family,
                {"files": 0, "by_level": defaultdict(int), "by_status": defaultdict(int)},
            )
            bucket["files"] += stat["count"]
            for key in ("by_level", "by_status"):
                for name, count in stat[key].items():
                    bucket[key][name] += count
        if json_output:
            _emit(
                {
                    "families": {
                        name: {
                            "files": bucket["files"],
                            "by_level": dict(bucket["by_level"]),
                            "by_status": dict(bucket["by_status"]),
                        }
                        for name, bucket in families.items()
                    },
                    "per_extension": per_ext,
                },
                True,
            )
            return
        typer.echo(f"{'family':12s} {'files':>8s}  levels (ok files)            status")
        for name in (*FAMILY_ORDER, *(f for f in families if f not in FAMILY_ORDER)):
            bucket = families.get(name)
            if not bucket:
                continue
            levels = "  ".join(f"L{level} {_n(bucket['by_level'].get(level, 0))}" for level in "01234")
            state = ", ".join(f"{k} {_n(v)}" for k, v in sorted(bucket["by_status"].items()))
            typer.echo(f"{name:12s} {_n(bucket['files']):>8s}  {levels}  {state}")
        waiting = sorted(
            ((ext, stat["count"]) for ext, stat in per_ext.items() if stat["max_level"] == 0),
            key=lambda item: -item[1],
        )
        if waiting:
            shown = ", ".join(f".{ext or '(none)'} {count}" for ext, count in waiting[:25])
            more = "" if len(waiting) <= 25 else f"  … and {len(waiting) - 25} more"
            typer.echo(f"\nno connector yet (level 0): {shown}{more}")

    @app.command()
    def stats(
        ctx: typer.Context,
        by: Annotated[str, typer.Option("--by", help="Field to group by, e.g. fidelity_tier.")],
        kind: Annotated[list[str] | None, typer.Option("--kind", help="Asset kind. Repeatable.")] = None,
        root: Annotated[list[str] | None, typer.Option("--root", help="Root name. Repeatable.")] = None,
        where: Annotated[
            list[str] | None,
            typer.Option("--where", help="Field condition, e.g. real_solver=true. Repeatable."),
        ] = None,
        json_output: JsonFlag = False,
    ) -> None:
        """Count what a filter matches, grouped by one field. Missing values are kept."""
        session: Session = ctx.obj
        try:
            conditions = [parse_where(item) for item in (where or [])]
            groups = run_stats(
                session.store(),
                SearchQuery(kinds=list(kind or []), roots=list(root or []), where=conditions),
                by,
            )
        except ValueError as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        finally:
            session.close()
        if json_output:
            _emit({"by": by, "groups": groups}, True)
            return
        total = sum(group["count"] for group in groups)
        width = max((len(str(group["value"])) for group in groups), default=4)
        for group in groups:
            value = "(not recorded)" if group["value"] is None else str(group["value"])
            typer.echo(
                f"{value:{width}s}  {_n(group['count']):>10s}  {group['count'] / total:6.1%}" if total else value
            )
        typer.echo(f"{'total':{width}s}  {_n(total):>10s}")

    @app.command()
    def search(
        ctx: typer.Context,
        query: Annotated[str | None, typer.Argument(help="Free text. Omit to filter only.")] = None,
        kind: Annotated[list[str] | None, typer.Option("--kind", help="Asset kind. Repeatable.")] = None,
        root: Annotated[list[str] | None, typer.Option("--root", help="Root name. Repeatable.")] = None,
        ext: Annotated[list[str] | None, typer.Option("--ext", help="File extension. Repeatable.")] = None,
        where: Annotated[
            list[str] | None,
            typer.Option("--where", help="Field condition, e.g. template=wilkinson or f0_ghz>=2. Repeatable."),
        ] = None,
        limit: Annotated[int, typer.Option("--limit")] = 20,
        offset: Annotated[int, typer.Option("--offset")] = 0,
        min_coverage: Annotated[
            float,
            typer.Option("--min-coverage", help="Keep only hits holding at least this share of the words (1 = every word)."),
        ] = 0.0,
        mode: Annotated[
            str,
            typer.Option("--mode", help="Retrieval mode: auto (hybrid when vectors exist), word, vector, or hybrid."),
        ] = "auto",
        expand: Annotated[
            bool | None,
            typer.Option("--expand/--no-expand", help="Use RF bilingual synonym query expansion (default: from config)."),
        ] = None,
        graph: Annotated[
            bool,
            typer.Option("--graph", help="Also list what the relations lead to from the best hits (after them)."),
        ] = False,
        use_daemon: Annotated[
            bool,
            typer.Option("--daemon", help="Route query through the local hot-memory daemon if running."),
        ] = False,
        explain: Annotated[
            bool,
            typer.Option("--explain", help="Include Retrieval X-Ray stage timings and score breakdown."),
        ] = False,
        sparse: Annotated[
            bool,
            typer.Option("--sparse", help="Include sparse lexical multi-head retrieval when indexed."),
        ] = False,
        colbert: Annotated[
            bool,
            typer.Option("--colbert", help="Apply ColBERT MaxSim reranking when supported by the encoder."),
        ] = False,
        attach_lib: Annotated[
            list[Path] | None,
            typer.Option("--attach-lib", help="Read-only peer library folder or sqlite DB for federated search. Repeatable."),
        ] = None,
        include_nda: Annotated[
            bool,
            typer.Option(
                "--include-nda",
                help="Local CLI only: include roots marked --nda (refused with --attach-lib).",
            ),
        ] = False,
        json_output: JsonFlag = False,
    ) -> None:
        """Search the library. Uses hybrid word + vector ranking when vectors are available."""
        from ..search import hybrid_search
        from ..synonyms import load_library_synonyms

        if include_nda and attach_lib:
            typer.secho("--include-nda cannot be combined with --attach-lib.", err=True)
            raise typer.Exit(code=2)

        session: Session = ctx.obj
        try:
            conditions = [parse_where(item) for item in (where or [])]
            cfg = session.config()
            use_expand = cfg.search.query_expansion if expand is None else expand
            served_by_daemon = False
            hits: list[dict[str, Any]] = []
            total = 0
            linked: list[dict[str, Any]] = []
            xray: dict[str, Any] | None = None
            fed_meta: dict[str, Any] | None = None
            nda_roots_excluded = 0
            if (
                use_daemon
                and not include_nda
                and not explain
                and not sparse
                and not colbert
                and not attach_lib
            ):
                from ..daemon import rpc_call

                params: dict[str, Any] = {
                    "query": query,
                    "kinds": list(kind or []),
                    "roots": list(root or []),
                    "exts": list(ext or []),
                    "where": [list(cond) for cond in conditions],
                    "limit": limit,
                    "offset": offset,
                    "min_coverage": min_coverage,
                    "mode": mode,
                    "expand": use_expand,
                    "graph_expand": graph,
                    "full": True,
                }
                try:
                    resp = rpc_call(cfg.home, "search", params, timeout=15.0)
                except Exception:
                    resp = None
                if isinstance(resp, dict) and resp.get("ok") and isinstance(resp.get("result"), dict):
                    res = resp["result"]
                    hits = list(res.get("hits") or [])
                    total = int(res.get("total") or 0)
                    linked = list(res.get("linked") or [])
                    served_by_daemon = True
            if not served_by_daemon:
                encoder = _configured_encoder(cfg) if mode != "word" else None
                reranker = _configured_reranker(cfg) if mode != "word" else None
                extra_synonyms = load_library_synonyms(cfg) if use_expand else ()
                store = session.store()
                sq = SearchQuery(
                    text=query,
                    kinds=list(kind or []),
                    roots=list(root or []),
                    exts=list(ext or []),
                    where=conditions,
                    limit=limit,
                    offset=offset,
                    min_coverage=min_coverage,
                    exclude_nda=not include_nda,
                )
                if attach_lib:
                    from ..federation import AttachedLibrarySpec
                    from ..service import federated_search_assets

                    specs: list[AttachedLibrarySpec] = []
                    used_aliases: set[str] = set()
                    for idx, raw_p in enumerate(attach_lib, start=1):
                        base_alias = raw_p.stem if raw_p.suffix else (raw_p.name or f"lib{idx}")
                        alias = base_alias
                        suffix_n = 2
                        while alias in used_aliases:
                            alias = f"{base_alias}_{suffix_n}"
                            suffix_n += 1
                        used_aliases.add(alias)
                        specs.append(AttachedLibrarySpec(name=alias, path=raw_p, allow_nda=False, enabled=True))
                    fed = federated_search_assets(
                        store,
                        sq,
                        specs,
                        mode=mode,
                        limit=limit,
                        encoder=encoder,
                        reranker=reranker,
                        expand=use_expand,
                    )
                    hits = list(fed.get("hits") or [])
                    total = int(fed.get("total") or 0)
                    fed_meta = {
                        "federated": True,
                        "libraries": fed.get("libraries") or [],
                        "errors": fed.get("errors") or [],
                    }
                    linked = []
                elif explain:
                    from ..service import explain_search_query

                    explained = explain_search_query(
                        store,
                        sq,
                        encoder=encoder,
                        reranker=reranker,
                        mode=mode,
                        expand=use_expand,
                        extra_synonyms=extra_synonyms,
                        use_sparse=sparse,
                        use_colbert=colbert,
                    )
                    hits = list(explained.get("hits") or [])
                    total = int(explained.get("total") or 0)
                    xray = explained.get("xray") or {}
                else:
                    hits, total = hybrid_search(
                        store,
                        sq,
                        encoder=encoder,
                        reranker=reranker,
                        mode=mode,
                        expand=use_expand,
                        extra_synonyms=extra_synonyms,
                        use_sparse=sparse,
                        use_colbert=colbert,
                    )
                linked = []
                if graph and hits:
                    from ..search import related_hits

                    linked = related_hits(store, hits, query, kinds=list(kind or []), roots=list(root or []))
                if total == 0 and not include_nda:
                    row_nda = store.conn.execute("SELECT COUNT(*) FROM roots WHERE nda != 0").fetchone()
                    nda_roots_excluded = int(row_nda[0]) if row_nda else 0
        except (ValueError, RuntimeError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2) from exc
        finally:
            session.close()
        if json_output:
            payload: dict[str, Any] = {"total": total, "hits": hits, "linked": linked}
            if xray is not None:
                payload["xray"] = xray
            if fed_meta is not None:
                payload.update(fed_meta)
            if nda_roots_excluded > 0:
                payload["nda_roots_excluded"] = nda_roots_excluded
            _emit(payload, True)
            return
        typer.echo(f"{_n(total)} hit(s); showing {len(hits)}")
        if nda_roots_excluded > 0:
            typer.echo(
                f"note: {nda_roots_excluded} NDA root(s) excluded by default; "
                "pass --include-nda for local-only search."
            )
        if xray is not None:
            stages = xray.get("stages_ms") or {}
            stage_str = ", ".join(f"{k}={v:.2f}ms" for k, v in stages.items()) if isinstance(stages, dict) else ""
            typer.echo(f"xray: mode={xray.get('mode', mode)}  total_ms={xray.get('total_ms', '?')}  {stage_str}")
        for index, hit in enumerate(hits, start=offset + 1):
            where_ = hit["files"][0] if hit.get("files") else {}
            location = f"{where_.get('root', '?')}:{where_.get('rel_path', '?')}"
            lib_tag = f" @{hit['library_alias']}" if hit.get("library_alias") else ""
            cov = hit.get("covered")
            held = f", {cov['terms']}/{cov['of']} words" if cov else ""
            sim = f", sim {hit['similarity']:.3f}" if "similarity" in hit else ""
            rr = f", rr {hit['rerank_score']:.3f}" if "rerank_score" in hit else ""
            typer.echo(f"\n{index}. [{hit['kind']}]{lib_tag} {hit['title']}  (L{hit['level']}, {hit['method']}{held}{sim}{rr})")
            typer.echo(f"   {location}  {hit['locator']}  id={hit['asset_id']}")
            if hit["snippet"]:
                typer.echo(f"   {hit['snippet']}")
        if linked:
            typer.echo(f"\nreached through the relations from the hits above ({len(linked)}):")
            for hit in linked:
                typer.echo(f"\n  [{hit['kind']}] {hit['title']}  id={hit['asset_id']}")
                for step in hit["graph"]["path"]:
                    typer.echo(f"      {step['rel']}  {step['id']}")

    @app.command()
    def get(
        ctx: typer.Context,
        asset_id: Annotated[str, typer.Argument(help="Asset id from `dkb search`.")],
        include_nda: Annotated[
            bool,
            typer.Option("--include-nda", help="Local CLI only: allow reading assets from roots marked --nda."),
        ] = False,
        json_output: JsonFlag = False,
    ) -> None:
        """Show one asset in full. A design note (its id starts with "note:") is shown the same way."""
        from ..service import get_asset_or_note

        session: Session = ctx.obj
        try:
            store = session.store(require_existing=True)
            if asset_id.startswith("note:") and include_nda:
                _show_note(session, asset_id[len("note:"):], json_output)
                return
            asset = get_asset_or_note(store, asset_id, include_nda=include_nda)
            if asset_id.startswith("note:") and asset is not None:
                _show_note(session, asset_id[len("note:"):], json_output)
                return
        finally:
            session.close()
        if asset is None:
            typer.secho(f"no such asset: {asset_id}", err=True)
            raise typer.Exit(code=1)
        if json_output:
            _emit(asset, True)
            return
        typer.echo(f"[{asset['kind']}] {asset['title']}  level L{asset['level']}  method {asset['method']}")
        for item in asset["files"]:
            typer.echo(f"  file: {item['root']}:{item['rel_path']}")
        if asset["locator"]:
            typer.echo(f"  locator: {asset['locator']}")
        if asset["tags"]:
            typer.echo(f"  tags: {', '.join(asset['tags'])}")
        typer.echo("  fields:")
        typer.echo(_indent(asset["fields"]))
        if asset["text"]:
            typer.echo("  text:")
            typer.echo(_indent(asset["text"], limit=4000))

    @app.command()
    def context(
        ctx: typer.Context,
        query: Annotated[str, typer.Argument(help="A question in plain words, e.g. 'wilkinson @2.4GHz FR-4 hfss'.")],
        budget: Annotated[int, typer.Option("--budget", help="Characters of material to gather.")] = 6000,
        items: Annotated[int, typer.Option("--items", help="At most this many items.")] = 14,
        allow_fake: Annotated[bool, typer.Option("--allow-fake", help="Include stand-in channel points.")] = False,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print the pack as JSON.")] = True,
    ) -> None:
        """Gather the material for one question: runs, recorded points and passages, each with its origin.

        The question is read for a template family, a frequency, a substrate and
        whether real-solver evidence is wanted. What is not recognised is searched
        as free text. The pack says which facets it used.
        """
        from ..context import context_pack

        session: Session = ctx.obj
        try:
            cfg = session.config()
            encoder = _configured_encoder(cfg)
            reranker = _configured_reranker(cfg)
            pack = context_pack(
                session.store(),
                query,
                budget_chars=budget,
                max_items=items,
                allow_fake=allow_fake,
                encoder=encoder,
                reranker=reranker,
            )
        finally:
            session.close()
        _emit(pack, json_output)

    @app.command()
    def embed(
        ctx: typer.Context,
        encoder: Annotated[
            str | None,
            typer.Option("--encoder", help='"hashing", or a folder holding model.onnx and tokenizer.json.'),
        ] = None,
        kind: Annotated[
            list[str] | None,
            typer.Option("--kind", help="Asset kinds to embed; repeatable."),
        ] = None,
        root: Annotated[
            list[str] | None,
            typer.Option("--root", help="Only embed assets belonging to these roots; repeatable."),
        ] = None,
        exclude_ext: Annotated[
            list[str] | None,
            typer.Option("--exclude-ext", help="Skip assets coming from these extensions; repeatable."),
        ] = None,
        max_file_assets: Annotated[
            int | None,
            typer.Option("--max-file-assets", help="Skip assets only present in files exceeding N assets."),
        ] = None,
        limit: Annotated[
            int | None,
            typer.Option("--limit", help="Maximum assets to embed in this run."),
        ] = None,
        include_copies: Annotated[
            bool,
            typer.Option("--include-copies", help="Also embed assets marked as copies of another (dkb dedup mark)."),
        ] = False,
        late_chunking: Annotated[
            bool,
            typer.Option("--late-chunking", help="Run document-level late chunking into a dedicated namespace."),
        ] = False,
        namespace: Annotated[
            str,
            typer.Option("--namespace", help="Vector namespace for --late-chunking (default: late)."),
        ] = "late",
        sparse: Annotated[
            bool,
            typer.Option("--sparse", help="Also compute and store sparse lexical weights."),
        ] = False,
        json_output: JsonFlag = False,
    ) -> None:
        """Give the library's text a vector from an encoder, for hybrid search and `dkb similar`. Optional.

        Assets that `dkb dedup mark` found to be copies of another get none: they are the same text as
        the asset standing for them.
        """
        from ..vectors import embed as embed_assets
        from ..vectors import encoder_cached

        session: Session = ctx.obj
        t0 = time.perf_counter()
        try:
            cfg = session.config()
            spec = encoder or cfg.models.vector_encoder or "hashing"
            prov = cfg.models.onnx_provider
            enc = encoder_cached(spec, provider=prov) if prov else encoder_cached(spec)
            store = session.store()
            if late_chunking:
                from ..service import late_chunk_embed

                late_res = late_chunk_embed(store, enc, namespace=namespace)
                sparse_res = None
                if sparse:
                    from ..service import sparse_embed

                    sparse_res = sparse_embed(store, enc, kinds=kind or EMBED_KINDS, limit=limit)
                store.commit()
                if json_output:
                    payload: dict[str, Any] = {"late_chunking": late_res}
                    if sparse_res is not None:
                        payload["sparse"] = sparse_res
                    _emit(payload, True)
                    return
                typer.echo(f"late chunking ({namespace}) completed in {time.perf_counter() - t0:.2f} s: {late_res}")
                if sparse_res is not None:
                    typer.echo(f"sparse embedded: {sparse_res}")
                return
            made = embed_assets(
                store,
                enc,
                kind or EMBED_KINDS,
                roots=root or None,
                exclude_exts=exclude_ext or None,
                max_file_assets=max_file_assets,
                limit=limit,
                skip_copies=not include_copies,
            )
            sparse_res = None
            if sparse:
                from ..service import sparse_embed

                sparse_res = sparse_embed(store, enc, kinds=kind or EMBED_KINDS, limit=limit)
            left = 0 if include_copies else store.count_copies_without_vector(enc.name, kind or EMBED_KINDS)
            store.commit()
        except (RuntimeError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        if json_output:
            payload = {"embedded": made, "encoder": enc.name, "copies_skipped": left}
            if sparse_res is not None:
                payload["sparse"] = sparse_res
            _emit(payload, True)
            return
        typer.echo(f"{made} asset(s) embedded with {enc.name} in {time.perf_counter() - t0:.2f} s")
        if sparse_res is not None:
            typer.echo(f"sparse embedded: {sparse_res}")
        if left:
            typer.echo(
                f"{left:,} marked copy/copies left without a vector: the asset standing for them carries the text"
            )

    @app.command()
    def similar(
        ctx: typer.Context,
        query: Annotated[str, typer.Argument(help="What is looked for, in plain words.")],
        k: Annotated[int, typer.Option("--k", help="How many to return.")] = 10,
        encoder: Annotated[
            str | None,
            typer.Option("--encoder", help='"hashing", or a folder holding a model.'),
        ] = None,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print JSON.")] = True,
    ) -> None:
        """The assets nearest to a text by vector. Needs `dkb embed` first; never downloads a model."""
        from ..vectors import encoder_from
        from ..vectors import similar as nearest

        session: Session = ctx.obj
        try:
            cfg = session.config()
            spec = encoder or cfg.models.vector_encoder or "hashing"
            prov = cfg.models.onnx_provider
            enc = encoder_from(spec, provider=prov) if prov else encoder_from(spec)
            found = nearest(session.store(), enc, query, k)
        except (RuntimeError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        _emit(found, json_output)

    @app.command("reindex")
    def reindex(ctx: typer.Context) -> None:
        """Rebuild the full-text index from the assets table."""
        session: Session = ctx.obj
        try:
            count = rebuild_fts(session.store())
        finally:
            session.close()
        typer.echo(f"indexed {_n(count)} assets")

    @app.command("wave-features")
    def wave_features(
        ctx: typer.Context,
        asset_id: Annotated[str, typer.Argument(help="Asset id of an indexed S-parameter curve.")],
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print the waveform features as JSON.")] = True,
    ) -> None:
        """Show derived RF waveform features stored for an S-parameter asset."""
        from ..service import waveform_features as get_waveform_features

        session: Session = ctx.obj
        try:
            feats = get_waveform_features(session.store(), asset_id)
        except (ValueError, RuntimeError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        if feats is None:
            typer.secho(f"no waveform features for asset: {asset_id}", err=True)
            raise typer.Exit(code=1)
        if json_output:
            _emit(feats, True)
            return
        typer.echo(f"asset={asset_id}")
        for key, value in feats.items():
            if key == "asset_id":
                continue
            typer.echo(f"  {key}: {value}")

    @app.command("wave-search")
    def wave_search(
        ctx: typer.Context,
        f_min: Annotated[float | None, typer.Option("--f-min", help="Lower band edge in GHz.")] = None,
        f_max: Annotated[float | None, typer.Option("--f-max", help="Upper band edge in GHz.")] = None,
        s11_max: Annotated[float | None, typer.Option("--s11-max", help="Max allowed S11 in dB.")] = None,
        s21_min: Annotated[float | None, typer.Option("--s21-min", help="Min allowed S21 in dB.")] = None,
        s21_max: Annotated[float | None, typer.Option("--s21-max", help="Max allowed S21 in dB.")] = None,
        f_res_min: Annotated[float | None, typer.Option("--f-res-min", help="Min resonance frequency in GHz.")] = None,
        f_res_max: Annotated[float | None, typer.Option("--f-res-max", help="Max resonance frequency in GHz.")] = None,
        fbw_min: Annotated[float | None, typer.Option("--fbw-min", help="Min fractional bandwidth in percent.")] = None,
        q_min: Annotated[float | None, typer.Option("--q-min", help="Min loaded Q factor.")] = None,
        q_max: Annotated[float | None, typer.Option("--q-max", help="Max loaded Q factor.")] = None,
        amp_imb_max: Annotated[float | None, typer.Option("--amp-imb-max", help="Max amplitude imbalance in dB.")] = None,
        phase_diff: Annotated[float | None, typer.Option("--phase-diff", help="Target phase difference in degrees.")] = None,
        isolation_max: Annotated[float | None, typer.Option("--isolation-max", help="Max isolation coupling in dB.")] = None,
        gd_ripple_max: Annotated[float | None, typer.Option("--gd-ripple-max", help="Max group-delay ripple in ns.")] = None,
        curve_file: Annotated[
            Path | None,
            typer.Option("--curve-file", help="Touchstone (.sNp/.ts) or S-parameter CSV query curve."),
        ] = None,
        normalized: Annotated[
            bool,
            typer.Option("--normalized", help="Match cross-band response shape using u = (f - f0) / BW."),
        ] = False,
        kind: Annotated[str, typer.Option("--kind", help="Curve search mode: similar | diagnose.")] = "similar",
        ports: Annotated[int | None, typer.Option("--ports", "--n-ports", help="Required port count.")] = None,
        min_coverage: Annotated[
            float,
            typer.Option("--min-coverage", help="Minimum fraction of the mask band covered for satisfied=True."),
        ] = 0.8,
        allow_out_of_band: Annotated[
            bool,
            typer.Option("--allow-out-of-band", help="Include zero-coverage / endpoint-touch out-of-band candidates."),
        ] = False,
        scale_invariant: Annotated[
            bool,
            typer.Option("--scale-invariant", help="Match normalized f/f_center and fractional bandwidth across bands."),
        ] = False,
        reactance_sign: Annotated[
            str | None,
            typer.Option("--reactance-sign", help="Complex S11 reactance filter: inductive | capacitive."),
        ] = None,
        gamma_re: Annotated[
            float | None,
            typer.Option("--gamma-re", help="Real part of target S11 reflection coefficient on Smith chart."),
        ] = None,
        gamma_im: Annotated[
            float | None,
            typer.Option("--gamma-im", help="Imaginary part of target S11 reflection coefficient on Smith chart."),
        ] = None,
        gamma_radius: Annotated[
            float | None,
            typer.Option("--gamma-radius", help="Max Smith-chart distance |Gamma - Gamma_target|."),
        ] = None,
        include_nda: Annotated[
            bool,
            typer.Option("--include-nda", help="Local CLI only: include waveforms from roots marked --nda."),
        ] = False,
        limit: Annotated[int, typer.Option("--limit", help="Maximum matches to return.")] = 20,
        json_output: JsonFlag = False,
    ) -> None:
        """Search indexed S-parameter waveform signatures by mask, query curve, or derived features."""
        from ..service import search_waveforms_by_features, waveform_search

        feature_filters = {
            "f_res_min_ghz": f_res_min,
            "f_res_max_ghz": f_res_max,
            "fbw_min_pct": fbw_min,
            "q_min": q_min,
            "q_max": q_max,
            "amp_imbalance_max_db": amp_imb_max,
            "phase_diff_target_deg": phase_diff,
            "isolation_max_db": isolation_max,
            "gd_ripple_max_ns": gd_ripple_max,
        }
        has_feature_flags = any(value is not None for value in feature_filters.values())

        session: Session = ctx.obj
        nda_roots_excluded = 0
        try:
            if (gamma_re is None) != (gamma_im is None):
                raise ValueError("--gamma-re and --gamma-im must be supplied together")
            gamma_target = (gamma_re, gamma_im) if (gamma_re is not None and gamma_im is not None) else None
            if has_feature_flags and curve_file is not None:
                raise ValueError("cannot combine --curve-file with derived waveform feature flags")
            store = session.store()
            if has_feature_flags:
                result = search_waveforms_by_features(
                    store,
                    **feature_filters,
                    n_ports=ports,
                    exclude_nda=not include_nda,
                    limit=limit,
                )
            elif curve_file is not None:
                freqs_hz, s11_db, s21_db, detected_ports = _load_curve_file(curve_file)
                result = waveform_search(
                    store,
                    query_freqs_hz=freqs_hz,
                    s11_db=s11_db,
                    s21_db=s21_db,
                    normalized=normalized,
                    scale_invariant=scale_invariant,
                    kind=kind,
                    n_ports=ports if ports is not None else detected_ports,
                    exclude_nda=not include_nda,
                    limit=limit,
                )
            else:
                result = waveform_search(
                    store,
                    f_min_ghz=f_min,
                    f_max_ghz=f_max,
                    s11_max_db=s11_max,
                    s21_min_db=s21_min,
                    s21_max_db=s21_max,
                    n_ports=ports,
                    min_coverage=min_coverage,
                    allow_out_of_band=allow_out_of_band,
                    scale_invariant=scale_invariant,
                    reactance_sign=reactance_sign,
                    gamma_target=gamma_target,
                    gamma_radius=gamma_radius,
                    exclude_nda=not include_nda,
                    limit=limit,
                )
            if not (result.get("hits") or []) and not include_nda:
                row_nda = store.conn.execute("SELECT COUNT(*) FROM roots WHERE nda != 0").fetchone()
                nda_roots_excluded = int(row_nda[0]) if row_nda else 0
                if nda_roots_excluded > 0:
                    result["nda_roots_excluded"] = nda_roots_excluded
        except (ValueError, FileNotFoundError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1 if has_feature_flags else 2) from exc
        finally:
            session.close()
        if json_output:
            _emit(result, True)
            return
        hits = result.get("hits") or []
        typer.echo(f"mode={result.get('mode')}  {len(hits)} hit(s)")
        if nda_roots_excluded > 0:
            typer.echo(
                f"note: {nda_roots_excluded} NDA root(s) excluded by default; "
                "pass --include-nda for local-only search."
            )
        for idx, hit in enumerate(hits, start=1):
            if result.get("mode") == "curve":
                score = hit.get("similarity", hit.get("rmse_db"))
                typer.echo(f"{idx:2d}. {hit.get('asset_id')}  score={score}  ports={hit.get('n_ports')}")
            elif result.get("mode") == "features":
                typer.echo(
                    f"{idx:2d}. {hit.get('asset_id')}  f_res_ghz={hit.get('f_res_ghz')}  "
                    f"fbw_pct={hit.get('fbw_pct')}  loaded_q={hit.get('loaded_q')}"
                )
            else:
                typer.echo(
                    f"{idx:2d}. {hit.get('asset_id')}  violation_db={hit.get('violation_db')}  "
                    f"margin_db={hit.get('margin_db')}  ports={hit.get('n_ports')}"
                )

    @app.command("wave-fingerprint")
    def wave_fingerprint_cmd(
        ctx: typer.Context,
        target: Annotated[str, typer.Argument(help="Touchstone (.sNp/.ts) file path or indexed asset_id.")],
        port_pair: Annotated[str, typer.Option("--port-pair", help="Port pair i,j (e.g. 2,1 or 1,1).")] = "2,1",
        mode: Annotated[str, typer.Option("--mode", help="Mode: auto | s11 | s21.")] = "auto",
        max_poles: Annotated[int, typer.Option("--max-poles", help="Maximum resonant poles.")] = 6,
        max_zeros: Annotated[int, typer.Option("--max-zeros", help="Maximum transmission zeros.")] = 6,
        json_output: Annotated[bool, typer.Option("--json/--no-json", help="Print fingerprint as JSON.")] = True,
    ) -> None:
        """Extract dominant poles, loaded Q, and finite transmission zeros for an S-parameter sweep."""
        from ..service import wave_fingerprint as run_wave_fingerprint

        parts = [p.strip() for p in port_pair.split(",") if p.strip()]
        if len(parts) != 2 or not all(p.isdigit() for p in parts):
            typer.secho(f"invalid --port-pair {port_pair!r} (expected e.g. 2,1)", err=True)
            raise typer.Exit(code=2)
        pair = (int(parts[0]), int(parts[1]))

        session: Session = ctx.obj
        try:
            candidate = Path(target)
            if candidate.is_file():
                session.close()
                report = run_wave_fingerprint(
                    None,
                    target,
                    port_pair=pair,
                    mode=mode,
                    max_poles=max_poles,
                    max_zeros=max_zeros,
                )
            else:
                report = run_wave_fingerprint(
                    session.store(),
                    target,
                    port_pair=pair,
                    mode=mode,
                    max_poles=max_poles,
                    max_zeros=max_zeros,
                )
        except (KeyError, FileNotFoundError, ValueError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=2 if isinstance(exc, ValueError) else 1) from exc
        finally:
            session.close()
        if json_output:
            _emit(report, True)
            return
        summary = report.get("fingerprint_summary") or {}
        typer.echo(
            f"wave-fingerprint: mode={report.get('detected_mode')}  "
            f"poles={summary.get('n_poles', 0)}  zeros={summary.get('n_zeros', 0)}  "
            f"dominant_f0_hz={summary.get('dominant_f0_hz')}  dominant_q={summary.get('dominant_q')}"
        )

    @app.command("tree")
    def tree_cmd(
        ctx: typer.Context,
        path_or_file_id: Annotated[
            str | None,
            typer.Argument(help="Optional file_id or relative path substring to browse."),
        ] = None,
        file_id: Annotated[str | None, typer.Option("--file-id", help="Explicit file_id.")] = None,
        drill: Annotated[str | None, typer.Option("--drill", help="Drill down into a tree node_id.")] = None,
        locator: Annotated[str | None, typer.Option("--locator", help="Drill down by asset locator.")] = None,
        max_depth: Annotated[int, typer.Option("--max-depth", help="Maximum heading tree depth.")] = 3,
        raptor: Annotated[
            bool,
            typer.Option("--raptor", help="Build extractive/RAPTOR summaries for the matched file."),
        ] = False,
        json_output: JsonFlag = False,
    ) -> None:
        """Browse hierarchical document trees, drill down to passages, or build RAPTOR summaries."""
        from ..service import browse_document_tree, drill_down_tree

        session: Session = ctx.obj
        try:
            store = session.store()
            explicit_fid = file_id
            path_q: str | None = None
            if not explicit_fid and path_or_file_id:
                row = store.conn.execute(
                    "SELECT file_id FROM files WHERE file_id = ?", (path_or_file_id,)
                ).fetchone()
                if row is not None:
                    explicit_fid = str(row[0])
                else:
                    path_q = path_or_file_id

            if drill is not None or locator is not None:
                target_fid = explicit_fid
                if not target_fid:
                    preview = browse_document_tree(store, path_query=path_q, max_depth=1, limit_files=1)
                    files = preview.get("files") or []
                    if not files:
                        raise ValueError("no matching file found to drill into")
                    target_fid = str(files[0]["file_id"])
                report = drill_down_tree(store, file_id=target_fid, node_id=drill, locator=locator)
            elif raptor:
                from ..tree_index import build_raptor_summaries

                target_fid = explicit_fid
                if not target_fid:
                    preview = browse_document_tree(store, path_query=path_q, max_depth=1, limit_files=1)
                    files = preview.get("files") or []
                    if not files:
                        raise ValueError("no matching file found for --raptor")
                    target_fid = str(files[0]["file_id"])
                report = build_raptor_summaries(store, target_fid)
            else:
                report = browse_document_tree(
                    store,
                    file_id=explicit_fid,
                    path_query=path_q,
                    max_depth=max_depth,
                )
        except (ValueError, RuntimeError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        if json_output:
            _emit(report, True)
            return
        if drill is not None or locator is not None:
            typer.echo(
                f"node={report.get('node_id') or report.get('locator') or '-'}  "
                f"chunks={len(report.get('chunks') or [])}"
            )
        elif raptor:
            typer.echo(f"raptor summaries built for {report.get('file_id')}: {report.get('nodes_summarized', 0)}")
        else:
            files = report.get("files") or []
            typer.echo(f"{len(files)} file tree(s)")
            for item in files:
                typer.echo(f"  {item.get('file_id')}  {item.get('rel_path', '')}  assets={item.get('n_assets', 0)}")

    @app.command("digitize")
    def digitize_cmd(
        ctx: typer.Context,
        file: Annotated[Path, typer.Argument(help="SVG or raster image plot file.")],
        f_min: Annotated[float, typer.Option("--f-min", help="Left axis frequency in GHz.")],
        f_max: Annotated[float, typer.Option("--f-max", help="Right axis frequency in GHz.")],
        y_min: Annotated[float, typer.Option("--y-min", help="Bottom axis magnitude in dB.")],
        y_max: Annotated[float, typer.Option("--y-max", help="Top axis magnitude in dB.")],
        param: Annotated[str, typer.Option("--param", help="S-parameter trace label (e.g. S11, S21).")] = "S11",
        color: Annotated[
            str,
            typer.Option("--color", help="Trace color: auto | blue | red | green | orange | purple | cyan | dark."),
        ] = "auto",
        search: Annotated[bool, typer.Option("--search", help="Also search indexed waveforms for matches.")] = False,
        limit: Annotated[int, typer.Option("--limit", help="Maximum waveform matches when --search is set.")] = 10,
        out_snp: Annotated[
            Path | None,
            typer.Option("--out-snp", help="Optional Touchstone v1.1 (.s1p or .s2p) output path."),
        ] = None,
        s21_color: Annotated[
            str | None,
            typer.Option("--s21-color", help="Optional S21 trace color for 2-port raster multi-trace export."),
        ] = None,
        asset_id: Annotated[str, typer.Option("--asset-id", help="Optional source asset ID for .sNp headers.")] = "",
        check_hygiene: Annotated[
            bool,
            typer.Option(
                "--check-hygiene/--no-check-hygiene",
                help="Run optional read-only rfauto-contract hygiene check on exported .sNp.",
            ),
        ] = True,
        json_output: JsonFlag = False,
    ) -> None:
        """Digitize an SVG or raster S-parameter plot curve and optionally search or export Touchstone."""
        import hashlib

        session: Session = ctx.obj
        try:
            s21_curve: dict[str, Any] | None = None
            if search:
                from ..service import digitize_plot_and_search

                report = digitize_plot_and_search(
                    session.store(),
                    file,
                    f_min_ghz=f_min,
                    f_max_ghz=f_max,
                    y_min_db=y_min,
                    y_max_db=y_max,
                    param=param,
                    trace_color=color,
                    limit=limit,
                )
            else:
                from ..plot_digitizer import (
                    digitize_image_multitrace,
                    digitize_image_plot,
                    digitize_svg_plot,
                )

                if not file.is_file():
                    raise FileNotFoundError(f"plot file not found: {file}")
                if file.suffix.lower() == ".svg":
                    report = digitize_svg_plot(
                        file,
                        f_min_ghz=f_min,
                        f_max_ghz=f_max,
                        y_min_db=y_min,
                        y_max_db=y_max,
                        param=param,
                    )
                elif s21_color:
                    mt = digitize_image_multitrace(
                        file,
                        f_min_ghz=f_min,
                        f_max_ghz=f_max,
                        y_min_db=y_min,
                        y_max_db=y_max,
                        params=("S11", "S21"),
                        colors={"S11": color, "S21": s21_color},
                    )
                    report = mt["traces"]["S11"]
                    s21_curve = mt["traces"]["S21"]
                else:
                    report = digitize_image_plot(
                        file,
                        f_min_ghz=f_min,
                        f_max_ghz=f_max,
                        y_min_db=y_min,
                        y_max_db=y_max,
                        param=param,
                        trace_color=color,
                    )
            if out_snp is not None:
                from ..plot_digitizer import digitize_image_multitrace, export_digitized_touchstone

                dig_s11 = report.get("digitized") if search else report
                if s21_color and s21_curve is None and file.suffix.lower() != ".svg":
                    mt = digitize_image_multitrace(
                        file,
                        f_min_ghz=f_min,
                        f_max_ghz=f_max,
                        y_min_db=y_min,
                        y_max_db=y_max,
                        params=("S11", "S21"),
                        colors={"S11": color, "S21": s21_color},
                    )
                    dig_s11 = mt["traces"]["S11"]
                    s21_curve = mt["traces"]["S21"]
                src_sha = hashlib.sha256(file.read_bytes()).hexdigest() if file.is_file() else ""
                n_ports = 2 if (s21_curve is not None or out_snp.suffix.lower() == ".s2p") else 1
                snp_res = export_digitized_touchstone(
                    dig_s11 or {},
                    out_snp,
                    n_ports=n_ports,
                    s21_curve=s21_curve,
                    source_asset_id=asset_id,
                    source_sha256=src_sha,
                    check_hygiene=check_hygiene,
                )
                report["touchstone_export"] = snp_res
        except (ValueError, FileNotFoundError, RuntimeError, OSError, ImportError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        if json_output:
            _emit(report, True)
            return
        dig = report.get("digitized") if search else report
        pts = len((dig or {}).get("freqs_ghz") or [])
        typer.echo(f"digitized {pts} point(s) for {param} from {file.name}")
        if search:
            hits = (report.get("search") or {}).get("hits") or []
            typer.echo(f"matches: {len(hits)}")
        if out_snp is not None and isinstance(report.get("touchstone_export"), dict):
            typer.echo(f"touchstone exported: {report['touchstone_export']['out_path']}")

    visual_index_app = typer.Typer(
        no_args_is_help=True,
        help="Index and search visual document pages using patch-based MaxSim scoring.",
    )

    @visual_index_app.command("index")
    def visual_index_cmd(
        ctx: typer.Context,
        path: Annotated[str, typer.Argument(help="File path or indexed file_id.")],
        max_pages: Annotated[int, typer.Option("--max-pages", help="Maximum pages to index.")] = 50,
        json_output: JsonFlag = False,
    ) -> None:
        """Index document pages into the visual patch table."""
        from ..visual_index import index_visual_pages

        session: Session = ctx.obj
        try:
            report = index_visual_pages(session.store(), path, max_pages=max_pages)
        except (ValueError, FileNotFoundError, RuntimeError, OSError, ImportError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        if json_output:
            _emit(report, True)
            return
        typer.echo(f"indexed {report.get('pages_indexed', 0)} visual page(s) from {path}")

    @visual_index_app.command("search")
    def visual_search_cmd(
        ctx: typer.Context,
        query: Annotated[str, typer.Argument(help="Visual page query text.")],
        top_k: Annotated[int, typer.Option("--top-k", help="Maximum pages to return.")] = 10,
        json_output: JsonFlag = False,
    ) -> None:
        """Search indexed visual pages using ColBERT MaxSim patch scoring."""
        from ..service import visual_page_search

        session: Session = ctx.obj
        try:
            report = visual_page_search(session.store(), query, top_k=top_k)
        except (ValueError, RuntimeError, OSError) as exc:
            typer.secho(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        finally:
            session.close()
        if json_output:
            _emit(report, True)
            return
        hits = report.get("hits") or []
        typer.echo(f"{len(hits)} visual page hit(s)")
        for item in hits:
            typer.echo(
                f"  file={item.get('file_id')}  page={item.get('page_no')}  score={item.get('score')}"
            )

    app.add_typer(visual_index_app, name="visual-index")
