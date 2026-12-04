"""Text views that read a table into duckdb the way a pipeline does: full profile, sample rows,
and which columns of two tables share values. They live apart from `encode` because they need
duckdb, `profile`, `sample` and `relate`, which `encode` must not import.
"""

from __future__ import annotations

from collections import OrderedDict
from datetime import UTC, datetime

import duckdb

from moyung.inspect.encode import (
    _box,
    _check_budget,
    _clip,
    _fit,
    _fmt,
    _name,
    _paging,
    _region,
    _rows,
    few,
)
from moyung.nodes.base import NodeError, connect, quote
from moyung.pipeline import Source
from moyung.profile import column_line, profile_table
from moyung.relate import relate
from moyung.sample import sample_table
from moyung.tablefile import TableFile
from moyung.workbook import Workbook, WorkbookError


def _stamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


REGION_CACHE_SIZE = 8


def _region_source(wb: Workbook, file_id: str, ref: str) -> Source:
    from moyung.synth import source_from_region

    return Source.model_validate(source_from_region(wb, file_id, ref, "profile"))


def load_region(wb: Workbook, file_id: str, ref: str, con: duckdb.DuckDBPyConnection) -> str:
    """Read one detected table into `con` as it is when a pipeline reads it (same column names
    and types), and return the table name. Raises WorkbookError for a note or KPI block."""
    from moyung.nodes.source import locate_all, read_locations

    label, *_ = _region(wb, file_id, ref)
    source = _region_source(wb, file_id, ref)
    try:
        read_locations(locate_all(wb, source), source, con, "profiled")
    except (NodeError, duckdb.Error) as e:
        raise WorkbookError(f"{label}: {str(e).splitlines()[0]}") from None
    return "profiled"


def region_cursor(wb: Workbook, file_id: str, ref: str) -> duckdb.DuckDBPyConnection:
    """A new connection to a database that holds the region as table `profiled`, read once
    per workbook hash and source settings and kept for the last REGION_CACHE_SIZE regions.
    Callers only read the table and close the cursor; it is safe to use from several threads."""
    key = f"{wb.sha256}|{file_id}|{ref}|{_region_source(wb, file_id, ref).model_dump_json()}"
    with wb.memo_lock:
        cache: OrderedDict[str, duckdb.DuckDBPyConnection] = wb.memo.setdefault(
            "region_dbs", OrderedDict()
        )
        if (base := cache.get(key)) is not None:
            cache.move_to_end(key)
            return base.cursor()
    base = connect()
    try:
        load_region(wb, file_id, ref, base)
    except BaseException:
        base.close()
        raise
    with wb.memo_lock:
        if (won := cache.get(key)) is not None:
            base.close()
            base = won
        cache[key] = base
        cache.move_to_end(key)
        while len(cache) > REGION_CACHE_SIZE:
            cache.popitem(last=False)
        return base.cursor()


def _side_label(f: Workbook | TableFile, file_id: str, ref: str) -> str:
    return f"{file_id} ({f.format})" if isinstance(f, TableFile) else _region(f, file_id, ref)[0]


def _load_side(
    f: Workbook | TableFile, file_id: str, ref: str, con: duckdb.DuckDBPyConnection
) -> str:
    """One side of `relate_tables`: a workbook region, or a whole CSV/Parquet/JSON file read
    with the kind's default settings (the delimiter is detected)."""
    if not isinstance(f, TableFile):
        return load_region(f, file_id, ref, con)
    from moyung.nodes.source import read_table_file

    try:
        read_table_file(f, Source(kind=f.format, file_role="relate"), con, "profiled")
    except (NodeError, duckdb.Error) as e:
        raise WorkbookError(f"{file_id}: {str(e).splitlines()[0]}") from None
    return "profiled"


def _profile_body(head: str, prof: dict, offset: int, budget: int) -> dict:
    keys = prof["key_candidates"]
    if prof["rows"]:
        head += "; key candidates: " + (
            ", ".join("+".join(_name(n) for n in k) for k in keys[:5]) if keys else "none"
        )
    body = [_clip(f"{c['name']}: {column_line(c, prof['rows'])}") for c in prof["columns"]]
    if not prof["rows"]:
        body = [f"{c['name']}: no data" for c in prof["columns"]]
    return _fit(head, body, offset, budget)


def profile_table_file(tf: TableFile, file_id: str, offset: int, budget: int) -> dict:
    """`profile_region` depth full for a whole CSV, Parquet or JSON file, read the way a source
    of that kind reads it (the CSV delimiter is detected)."""
    _paging(offset)
    _check_budget(budget)
    con = connect(read_paths=[tf.path])
    try:
        prof = profile_table(con, _load_side(tf, file_id, "", con))
    finally:
        con.close()
    head = (
        f"{_side_label(tf, file_id, '')}: {prof['rows']} data rows, {len(prof['columns'])} "
        f"columns, duplicate rows {prof['duplicate_rows']}, basis all rows, "
        f"sha {tf.sha256[:12]}, at {_stamp()}"
    )
    return _profile_body(head, prof, offset, budget)


def profile_full(wb: Workbook, file_id: str, ref: str, offset: int, budget: int) -> dict:
    label, _, region, _ = _region(wb, file_id, ref)
    con = region_cursor(wb, file_id, ref)
    try:
        prof = profile_table(con, "profiled")
    finally:
        con.close()
    head = (
        f"{label} {_box(region.box)}: {prof['rows']} data rows, {len(prof['columns'])} columns, "
        f"duplicate rows {prof['duplicate_rows']}, basis all rows, sha {wb.sha256[:12]}, "
        f"at {_stamp()}"
        + (
            f"; total rows {_rows(sorted(region.total_rows), 6)} included in these numbers "
            "(a pipeline reads them as data too)"
            if region.total_rows
            else ""
        )
    )
    return _profile_body(head, prof, offset, budget)


def _cell(v: object) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return _name(v)
    return _fmt(v)


def sample_data(
    wb: Workbook | TableFile,
    file_id: str,
    ref: str,
    strategy: str = "head",
    n: int = 10,
    seed: int = 0,
    column: str = "",
    where: str = "",
    offset: int = 0,
    budget: int = 24_000,
) -> dict:
    """Show real rows of one table (region id from sheet_regions), picked by a strategy, to
    check a guess before writing a step. Use after profile_region.

    strategy: head, tail, head_tail (half each), random (same rows for the same `seed`),
    stratified (up to n rows per value of `column`; the first line lists group sizes),
    where (rows where the condition `where` is true, such as `"amount" < 0`; same rules as the
    filter step), nulls (rows where `column` is empty), duplicates (rows that occur more than
    once). `n` is rows (1-1000; per group for stratified). `wb` may be a CSV, Parquet or JSON
    file, read whole as a source of that kind reads it. A strategy the table cannot serve
    is an error. Rows are read as a pipeline reads them; lines are `a|b|c` under the column
    names. The first line says what was picked, how many rows matched, the file hash and time.
    `budget` caps the text in chars; `offset` continues a page of rows.
    """
    _paging(offset)
    _check_budget(budget)
    if isinstance(wb, TableFile):
        label = _side_label(wb, file_id, ref)
    else:
        name, _, region, _ = _region(wb, file_id, ref)
        label = f"{name} {_box(region.box)}"
    if isinstance(wb, TableFile):
        con = connect(read_paths=[wb.path])
        try:
            table = _load_side(wb, file_id, ref, con)
        except BaseException:
            con.close()
            raise
    else:
        con = region_cursor(wb, file_id, ref)
        table = "profiled"
    try:
        got = sample_table(con, table, strategy, n, seed, column or None, where or None)
    except NodeError as e:
        raise WorkbookError(str(e)) from None
    finally:
        con.close()
    head = f"{label}: {got['basis']}, sha {wb.sha256[:12]}, at {_stamp()}"
    if "groups" in got:
        sizes = ",".join(f"{_name(k)}:{v}" for k, v in got["groups"].items())
        head += f"; group sizes {few(sizes.split(','), 12)}"
    body = ["|".join(_name(c) for c in got["columns"])]
    body += [_clip("|".join(_cell(v) for v in row)) for row in got["rows"]]
    return _fit(head, body, offset, budget)


def relate_tables(
    wb_a: Workbook,
    file_a: str,
    ref_a: str,
    wb_b: Workbook,
    file_b: str,
    ref_b: str,
    offset: int = 0,
    budget: int = 24_000,
) -> dict:
    """Which columns of two tables share values: candidates for a join. Read both the way a
    pipeline reads them; columns are paired only within a type family (numbers, text, dates).

    One line per pair, best first: `cust_id -> id: N:1, shared 2 values; 1 of 3 cust_id values
    not in id, 2 of 4 id values not in cust_id`. Cardinality N:1 = many rows of the first
    table per row of the second (a lookup); N:M means both sides repeat and a join multiplies
    rows. `+n after trim/case` = more values match when spaces and letter case are ignored.
    `X lacking: 'a', 'b'` = a few values of column X the other column does not hold.
    Evidence only: confirm a join with the person before writing it.
    """
    _paging(offset)
    _check_budget(budget)
    sides = [(wb_a, file_a, ref_a), (wb_b, file_b, ref_b)]
    label_a, label_b = (_side_label(*s) for s in sides)
    if (wb_a.sha256, ref_a) == (wb_b.sha256, ref_b):
        raise WorkbookError("relate_tables needs two different tables")
    con = connect(read_paths=[f.path for f, _, _ in sides if isinstance(f, TableFile)])
    try:
        for (f, fid, ref), alias in zip(sides, ("__a", "__b"), strict=True):
            con.execute(f"ALTER TABLE {quote(_load_side(f, fid, ref, con))} RENAME TO {alias}")
        rows_a = con.execute("SELECT count(*) FROM __a").fetchall()[0][0]
        rows_b = con.execute("SELECT count(*) FROM __b").fetchall()[0][0]
        got = relate(con, "__a", "__b")
    finally:
        con.close()
    when = _stamp()
    shas = sorted({wb_a.sha256[:12], wb_b.sha256[:12]})
    head = (
        f"{label_a} ({rows_a} rows) vs {label_b} ({rows_b} rows): {len(got['pairs'])} column "
        f"pair(s) share values"
        + (
            f" (compared {got['checked']} of {got['pairs_total']} pairs)"
            if got["checked"] < got["pairs_total"]
            else ""
        )
        + f", sha {','.join(shas)}, at {when}"
    )
    body = [_pair_line(p) for p in got["pairs"]]
    if not body:
        body = ["no column pair shares a value (exact or ignoring spaces and letter case)"]
    return _fit(head, body, offset, budget)


def _pair_line(p: dict) -> str:
    a, b = _name(p["a"]), _name(p["b"])
    line = (
        f"{a} -> {b}: {p['cardinality']}, shared {p['overlap']} values; "
        f"{p['a_missing']} of {p['a_distinct']} {a} values not in {b}, "
        f"{p['b_missing']} of {p['b_distinct']} {b} values not in {a}"
    )
    if (more := p["overlap_folded"] - p["overlap"]) > 0:
        line += f"; +{more} after trim/case"
    for side, name in (("a_unmatched", a), ("b_unmatched", b)):
        if p[side]:
            shown = ", ".join(repr(_name(v)) for v in p[side])
            line += f"; {name} lacking: {shown}"
    return _clip(line)
