"""read_region: turn a spec `Source` into a duckdb table, finding the table by its header text.

Sheet and header text are matched ignoring letter case and spacing; more than one candidate
is an error that lists them. Judging shifted/drift/missing per source is `rebind`.
"""

from __future__ import annotations

import codecs
import csv
import itertools
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Literal

import duckdb

from moyung.inspect.encode import column_names, few, text_key
from moyung.inspect.regions import Region, SheetGrid, detect_regions
from moyung.nodes.base import Column, NodeError, Relation, Schema, quote, sql_text
from moyung.tablefile import TableFile
from moyung.workbook import Workbook

if TYPE_CHECKING:
    from moyung.pipeline import ColumnExpect, Source

type How = Literal["name", "name_like", "fallback", "name_regex"]
_BIGINT = (-(2**63), 2**63 - 1)
_HEADER_SEARCH = 12


def _find_sheet(wb: Workbook, source: Source) -> tuple[str, How]:
    """The sheet and how it was found: "name", "name_like" or "fallback"."""
    ref = source.sheet
    names = [s.name for s in wb.sheets]
    for how, want in (("name", ref.name), ("name_like", ref.name_like)):
        if want is None:
            continue
        hits = [n for n in names if n == want] or [
            n for n in names if text_key(n) == text_key(want)
        ]
        if len(hits) > 1:
            raise NodeError(f"sheet {want!r} matches several sheets: {few(hits, 5)}")
        if hits:
            return hits[0], how
    if ref.fallback_contains:
        keys = [text_key(t) for t in ref.fallback_contains]
        hits = [s.name for s in wb.sheets if _has_all(wb.values(s.name), keys)]
        if len(hits) > 1:
            raise NodeError(
                f"no sheet is named {ref.name or ref.name_like!r}, and {len(hits)} sheets hold "
                f"all of {ref.fallback_contains}: {few(hits, 5)}"
            )
        if hits:
            return hits[0], "fallback"
    wanted = ref.name or ref.name_like or ref.fallback_contains
    raise NodeError(f"no sheet matches {wanted!r}; sheets: {few(names, 8)}")


def _has_all(values, keys: list[str]) -> bool:
    texts = {text_key(v) for row in values for v in row if isinstance(v, str)}
    return all(any(k in t for t in texts) for k in keys)


def _header(wb: Workbook, g: SheetGrid, sheet: str, source: Source) -> tuple[int, Region]:
    """First table whose header rows hold every anchor text, as (header top row, table).

    A text may repeat elsewhere on the sheet (side tables), so each table is judged only by
    the cells inside its own columns.
    """
    rows = source.region.header_rows
    anchors = [text_key(a) for a in source.region.header_anchor]
    found = False
    has_text = False
    for reg in detect_regions(wb, sheet, g):
        top, left, bottom, right = reg.box
        for r in range(top, min(bottom, top + _HEADER_SEARCH) + 1):
            texts = {
                text_key(lbl)
                for rr in range(r, r + rows)
                for c in range(left, right + 1)
                if (lbl := g.label(rr, c)) is not None
            }
            if all(a in texts for a in anchors):
                return r, reg
    for r in range(len(g.values)):
        texts = {text_key(lbl) for c in range(len(g.values[r])) if (lbl := g.label(r, c))}
        has_text = has_text or bool(texts)
        found = found or all(a in texts for a in anchors)
    if not has_text:
        raise NodeError(
            f"sheet {sheet!r} is empty, so the header {source.region.header_anchor} is not there"
        )
    if found:
        raise NodeError(
            f"header {source.region.header_anchor} is on sheet {sheet!r} but not inside a table; "
            "a table needs at least two columns, so a single column is never one. "
            "Check the table with sheet_regions"
        )
    raise NodeError(
        f"header {source.region.header_anchor} not found on sheet {sheet!r}; "
        "check the texts with find_text and the table with sheet_regions"
    )


def _unique(names: list[str]) -> list[str]:
    seen: set[str] = set()
    out = []
    for n in names:
        new, k = n, 1
        while new.casefold() in seen:
            k += 1
            new = f"{n} ({k})"
        seen.add(new.casefold())
        out.append(new)
    return out


def _type(values: list[object]) -> str:
    """duckdb type for a column. Mixed kinds become text, so nothing is lost or guessed."""
    kinds = {type(v) for v in values}
    if not kinds or kinds == {str}:
        return "VARCHAR"
    if kinds == {int} and all(_BIGINT[0] <= v <= _BIGINT[1] for v in values):  # type: ignore[operator]
        return "BIGINT"
    if kinds <= {int, float} and float in kinds:
        return "DOUBLE"
    one = {
        bool: "BOOLEAN",
        time: "TIME",
        timedelta: "INTERVAL",
        date: "DATE",
        datetime: "TIMESTAMP",
    }
    if len(kinds) == 1 and (only := next(iter(kinds))) in one:
        return one[only]
    if kinds == {date, datetime}:
        return "TIMESTAMP"
    return "VARCHAR"


@dataclass(frozen=True)
class Location:
    """Where a source table sits in one workbook. Rows and columns are 0-based."""

    sheet: str
    how: How
    header: int
    left: int
    right: int
    names: tuple[str, ...]
    grid: SheetGrid
    last: int
    below: int
    errors: int
    data_in_header: int | None = None
    merged: int = 0


def locate(wb: Workbook, source: Source) -> Location:
    """Find the sheet and the table of a spec source; no cell values are loaded into duckdb."""
    if source.sheet.name_regex is not None:
        raise NodeError("a name_regex source has several sheets; use locate_all")
    sheet, how = _find_sheet(wb, source)
    return _locate_in(wb, source, sheet, how)


def matching_sheets(wb: Workbook, source: Source) -> list[str]:
    """Sheet names selected by name_regex, in workbook order."""
    pattern = source.sheet.name_regex
    if pattern is None:
        return []
    return [s.name for s in wb.sheets if re.fullmatch(pattern, s.name)]


def locate_all(wb: Workbook, source: Source) -> list[Location]:
    """Find every table in workbook order, failing rather than dropping a bad sheet. Kept per
    source settings in `wb.memo`: a workbook never changes under its hash."""
    key = "locate_all:" + source.model_dump_json()
    with wb.memo_lock:
        hit = wb.memo.get(key)
    if hit is None:
        hit = _locate_all(wb, source)
        with wb.memo_lock:
            wb.memo[key] = hit
    return list(hit)


def _locate_all(wb: Workbook, source: Source) -> list[Location]:
    if source.sheet.name_regex is None:
        return [locate(wb, source)]
    pattern = source.sheet.name_regex
    matches = matching_sheets(wb, source)
    if not matches:
        names = [s.name for s in wb.sheets]
        raise NodeError(f"no sheet matches {pattern!r}; sheets: {few(names, 8)}")
    locations, errors = [], []
    for sheet in matches:
        try:
            locations.append(_locate_in(wb, source, sheet, "name_regex"))
        except NodeError as e:
            errors.append(f"{sheet}: {e}")
    if errors:
        others = few([e.split(": ", 1)[0] for e in errors[1:]], 6)
        more = f"; the same on sheet(s) {others}" if len(errors) > 1 else ""
        raise NodeError(f"{len(errors)} sheet(s) failed. {errors[0]}{more}")
    return locations


def _locate_in(wb: Workbook, source: Source, sheet: str, how: How) -> Location:
    g = SheetGrid(wb, sheet)
    top, reg = _header(wb, g, sheet, source)
    _, left, _, right = reg.box
    hdr = tuple(range(top, top + source.region.header_rows))
    shape = Region(reg.box, hdr, hdr[-1] + 1, (), (), "rows", (), ())
    names = tuple(_unique(column_names(g, shape, sep_safe=False)))
    last, below = _table_end(g, hdr[-1], left, right, source.region.blank_gap)
    bad = wb.error_cells(sheet) or frozenset()
    errors = sum(1 for r, c in bad if hdr[-1] < r <= last and left <= c <= right)
    deep = reg.data_start if len(hdr) > 1 and hdr[-1] >= reg.data_start else None
    merged = sum(
        1
        for r0, c0, r1, c1 in wb.merged(sheet)
        if r1 > r0 and hdr[-1] < r0 <= last and c0 <= right and c1 >= left
    )
    return Location(sheet, how, top, left, right, names, g, last, below, errors, deep, merged)


def _table_end(g: SheetGrid, header_last: int, left: int, right: int, gap: int) -> tuple[int, int]:
    """(last row of the table, filled rows after it). The table stops at `gap` empty rows."""
    last, blank = header_last, 0
    stop = len(g.values)
    for r in range(header_last + 1, len(g.values)):
        if any((r, c) in g.filled for c in range(left, right + 1)):
            last, blank = r, 0
        else:
            blank += 1
            if blank >= gap:
                stop = r + 1
                break
    below = sum(
        1
        for r in range(stop, len(g.values))
        if any((r, c) in g.filled for c in range(left, right + 1))
    )
    return last, below


def expect_hits(want: ColumnExpect, names: Sequence[str]) -> list[str]:
    """The column names an `expect_columns` entry matches (`match` ignores letter case)."""
    if want.match is not None:
        return [n for n in names if n.casefold() == want.match.casefold()]
    rx = re.compile(want.match_regex or "")
    return [n for n in names if rx.search(n)]


_FITS: dict[str, tuple[str, ...]] = {
    "text": ("VARCHAR",),
    "int": ("BIGINT",),
    "float": ("DOUBLE", "BIGINT"),
    "date": ("DATE",),
    "datetime": ("TIMESTAMP",),
    "bool": ("BOOLEAN",),
}


def accepted_types(want: str) -> tuple[str, ...]:
    """The duckdb types an `expect_columns` type accepts, for messages."""
    return _FITS[want]


def type_fits(want: str, actual: str) -> bool:
    """Whether a column read as duckdb type `actual` satisfies an `expect_columns` type.
    Parquet also brings DECIMAL(p,s) (a `float`) and TIMESTAMP variants (a `datetime`)."""
    if actual in _FITS[want]:
        return True
    return (want == "float" and actual.startswith("DECIMAL")) or (
        want == "datetime" and actual.startswith("TIMESTAMP")
    )


def missing_required(source: Source, names: Sequence[str]) -> list[ColumnExpect]:
    """The `required` expect_columns entries that match none of the table's columns."""
    return [w for w in source.expect_columns if w.required and not expect_hits(w, names)]


def expect_label(want: ColumnExpect) -> str:
    return repr(want.match) if want.match is not None else f"/{want.match_regex}/"


def read_region(
    wb: Workbook, source: Source, con: duckdb.DuckDBPyConnection, name: str
) -> Relation:
    """Locate every sheet selected by the source, then read them into one table."""
    return read_locations(locate_all(wb, source), source, con, name)


def read_locations(
    locs: list[Location], source: Source, con: duckdb.DuckDBPyConnection, name: str
) -> Relation:
    """Read a source, stacking regex-selected sheets and recording each row's sheet name."""
    if source.sheet.name_regex is None:
        return read_location(locs[0], source, con, name)
    sheet_column = source.sheet.sheet_column
    assert sheet_column is not None
    for loc in locs:
        for col in loc.names:
            if col.casefold() == sheet_column.casefold():
                raise NodeError(
                    f"sheet_column {sheet_column!r} clashes with table column {col!r} "
                    f"on sheet {loc.sheet!r}"
                )
    parts = [f"__{name}_{i}" for i in range(len(locs))]
    con.execute(f"DROP TABLE IF EXISTS {quote(name)}")
    representatives: dict[str, str] = {}
    for loc in locs:
        for col in loc.names:
            representatives.setdefault(col.casefold(), col)
    try:
        selections = []
        for i, (loc, part) in enumerate(zip(locs, parts, strict=True)):
            read_location(loc, source, con, part)
            selections.append(
                f"SELECT ? AS {quote(sheet_column)}, {i} AS __k, "
                f"row_number() OVER () AS __r, * FROM {quote(part)}"
            )
        types: dict[str, set[str]] = {}
        for part in parts:
            for row in con.execute(f"DESCRIBE SELECT * FROM {quote(part)}").fetchall():
                col, typ = row[:2]
                types.setdefault(col.casefold(), set()).add(typ)
        text_columns = {
            representatives[key]
            for key, kinds in types.items()
            if len(kinds) > 1 and not kinds <= {"BIGINT", "DOUBLE"}
        }
        if text_columns:
            for i, (loc, part) in enumerate(zip(locs, parts, strict=True)):
                columns = ", ".join(
                    f"CAST({quote(col)} AS VARCHAR) AS {quote(col)}"
                    if representatives[col.casefold()] in text_columns
                    else quote(col)
                    for col in loc.names
                )
                selections[i] = (
                    f"SELECT ? AS {quote(sheet_column)}, {i} AS __k, "
                    f"row_number() OVER () AS __r, {columns} FROM {quote(part)}"
                )
        con.execute(
            f"CREATE TABLE {quote(name)} AS SELECT * EXCLUDE (__k, __r) FROM ("
            + " UNION ALL BY NAME ".join(selections)
            + ") ORDER BY __k, __r",
            [loc.sheet for loc in locs],
        )
        return con.table(name)
    finally:
        for part in parts:
            con.execute(f"DROP TABLE IF EXISTS {quote(part)}")


def _as_text(v: object) -> str | None:
    """A cell in a text column, written the way Excel shows it: TRUE, and 30:00:00 for a
    duration (Python would say True and '1 day, 6:00:00')."""
    if v is None or isinstance(v, str):
        return v
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, timedelta):
        s = int(v.total_seconds())
        sign, s = ("-", -s) if s < 0 else ("", s)
        return f"{sign}{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"
    return str(v)


def read_location(
    loc: Location, source: Source, con: duckdb.DuckDBPyConnection, name: str
) -> Relation:
    """Load the table a spec source points at as table `name` in `con`, header joined as
    `PARENT|LEAF`. Cell values keep their type when a column has one kind; a column with
    mixed kinds (a `JAN` label among dates) is text. Formulas without a cached value are NULL.
    """
    g, left, right, names = loc.grid, loc.left, loc.right, list(loc.names)
    hdr = tuple(range(loc.header, loc.header + source.region.header_rows))

    last = loc.last
    rows = [g.row(r, left, right) for r in range(hdr[-1] + 1, last + 1)]

    cols = [list(c) for c in zip(*rows, strict=True)][: len(names)] if rows else [[] for _ in names]
    types = [_type([v for v in col if v is not None]) for col in cols]
    cols = [
        [_as_text(v) for v in col] if t == "VARCHAR" else col
        for col, t in zip(cols, types, strict=True)
    ]
    con.execute(f"DROP TABLE IF EXISTS {quote(name)}")
    con.execute(
        f"CREATE TABLE {quote(name)} ("
        + ", ".join(f"{quote(n)} {t}" for n, t in zip(names, types, strict=True))
        + ")"
    )
    if rows:
        con.execute(
            f"INSERT INTO {quote(name)} SELECT " + ", ".join(f"unnest(?::{t}[])" for t in types),
            cols,
        )
    return con.table(name)


_CSV_TYPES = {
    "text": "VARCHAR",
    "int": "BIGINT",
    "float": "DOUBLE",
    "date": "DATE",
    "datetime": "TIMESTAMP",
    "bool": "BOOLEAN",
}
_WIDEN_TO_BIGINT = {"TINYINT", "SMALLINT", "INTEGER", "UTINYINT", "USMALLINT", "UINTEGER"}
_WIDEN_TO_DOUBLE = {"FLOAT"}
_TO_TEXT = {"JSON"}
_TARGET = (
    {k: "BIGINT" for k in _WIDEN_TO_BIGINT}
    | {k: "DOUBLE" for k in _WIDEN_TO_DOUBLE}
    | {k: "VARCHAR" for k in _TO_TEXT}
)


def read_table_file(
    tf: TableFile, source: Source, con: duckdb.DuckDBPyConnection, name: str
) -> Relation:
    """Load a CSV, Parquet, JSON (an array of objects) or JSONL file as table `name`. Column
    types are the engine's: narrow integers read as BIGINT and FLOAT as DOUBLE, so a check or
    `expect_columns` means the same for every kind of source."""
    reader, sniff = _reader_sql(tf, source)
    try:
        if sniff:
            _refuse_dropped_lines(con, tf, sniff)
        return _create_table(con, name, reader)
    except duckdb.Error as e:
        raise table_file_error(e, tf) from None


def describe_table_file(
    tf: TableFile, source: Source, con: duckdb.DuckDBPyConnection
) -> tuple[Schema, int]:
    """The columns (as `read_table_file` would type them) and row count of a table file,
    without loading it into a table. Same checks and errors as `read_table_file`."""
    reader, sniff = _reader_sql(tf, source)
    try:
        if sniff:
            _refuse_dropped_lines(con, tf, sniff)
        columns = tuple(
            Column(row[0], _TARGET.get(row[1], row[1]))
            for row in con.execute(f"DESCRIBE SELECT * FROM {reader}").fetchall()
        )
        rows = con.execute(f"SELECT count(*) FROM {reader}").fetchone()[0]
        return columns, rows
    except duckdb.Error as e:
        raise table_file_error(e, tf) from None


def _reader_sql(tf: TableFile, source: Source) -> tuple[str, str | None]:
    """The duckdb reader expression for a table file, and the sniff query for a csv."""
    path = sql_text(tf.path.as_posix())
    sniff = None
    if tf.format == "parquet":
        reader = f"read_parquet({path})"
    elif tf.format == "json":
        reader = f"read_json({path}, format = 'array')"
    elif tf.format == "jsonl":
        reader = f"read_json({path}, format = 'newline_delimited')"
    else:
        options = f", delim = {sql_text(source.delimiter)}" if source.delimiter else ""
        if source.decimal != ".":
            options += f", decimal_separator = {sql_text(source.decimal)}"
        if source.types:
            pairs = ", ".join(
                f"{sql_text(column)}: {sql_text(_CSV_TYPES[kind])}"
                for column, kind in source.types.items()
            )
            options += f", types = {{{pairs}}}"
        header = "true" if source.header else "false"
        reader = f"read_csv({path}, header = {header}{options})"
        sniff = f"sniff_csv({path}, header = {header}{options})"
    return reader, sniff


_NOT_UTF8 = re.compile(r"CSV Error on Line: (\d+)(?s:.*?)Invalid unicode")


def table_file_error(e: duckdb.Error, tf: TableFile) -> NodeError:
    """A duckdb read error as a short NodeError, without the file path."""
    text = str(e).replace(tf.path.as_posix(), "<file>")
    if m := _NOT_UTF8.search(text):
        return NodeError(
            f"Invalid unicode on line {m[1]}: the file is not UTF-8 text; save it as UTF-8"
        )
    return NodeError(text)


def duplicate_headers(tf: TableFile, source: Source, con: duckdb.DuckDBPyConnection) -> list[str]:
    """Header names of a csv that appear more than once (letter case ignored). duckdb renames
    the copies (`a_1`), so a step that reads `a` may get another column than the author meant."""
    if tf.format != "csv" or not source.header:
        return []
    path = sql_text(tf.path.as_posix())
    delim = f", delim = {sql_text(source.delimiter)}" if source.delimiter else ""
    delimiter, skip = con.execute(
        f"SELECT Delimiter, SkipRows FROM sniff_csv({path}, header = true{delim})"
    ).fetchall()[0]
    with tf.path.open(encoding="utf-8-sig", errors="replace", newline="") as f:
        rows = csv.reader(f, delimiter=delimiter or ",")
        header = next(itertools.islice(rows, skip, None), [])
    keys = [n.strip().casefold() for n in header]
    return list(
        dict.fromkeys(n.strip() for n, k in zip(header, keys, strict=True) if keys.count(k) > 1)
    )


def _head_lines(path, skip: int) -> tuple[list[str], list[str]]:
    """The first `skip` lines and the lines after them, reading only until two of the latter
    are not blank (all `_refuse_dropped_lines` needs to know). Same split and decoding as
    reading the whole file; a line that may be cut by the end of a chunk is never used."""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    text, lines, eof = "", [], False
    with path.open("rb") as f:
        while not eof:
            chunk = f.read(1 << 16)
            eof = not chunk
            text += decoder.decode(chunk, final=eof)
            lines = text.splitlines()
            if not eof:
                lines = lines[:-1]
            if len(lines) >= skip and sum(bool(x.strip()) for x in lines[skip:]) >= 2:
                break
    return lines[:skip], lines[skip:]


def _refuse_dropped_lines(con: duckdb.DuckDBPyConnection, tf: TableFile, sniff: str) -> None:
    delimiter, skip = con.execute(f"SELECT Delimiter, SkipRows FROM {sniff}").fetchall()[0]
    if not skip:
        return
    lines, rest = _head_lines(tf.path, skip)
    header_only = sum(bool(line.strip()) for line in rest) <= 1
    lost = [
        (i + 1, line)
        for i, line in enumerate(lines)
        if delimiter in line or (header_only and line.strip())
    ]
    if lost:
        number, line = lost[0]
        raise NodeError(
            f"the csv reader would skip {len(lost)} line(s) at the top that hold data "
            f"(line {number}: {line[:60]!r}) because the rows below have another number of "
            "fields; make every row have as many fields as the header"
        )


def _create_table(con: duckdb.DuckDBPyConnection, name: str, reader: str) -> Relation:
    described = con.execute(f"DESCRIBE SELECT * FROM {reader}").fetchall()
    columns = []
    for column, kind in ((row[0], row[1]) for row in described):
        target = _TARGET.get(kind)
        columns.append(
            f"CAST({quote(column)} AS {target}) AS {quote(column)}" if target else quote(column)
        )
    con.execute(f"DROP TABLE IF EXISTS {quote(name)}")
    con.execute(f"CREATE TABLE {quote(name)} AS SELECT {', '.join(columns)} FROM {reader}")
    return con.table(name)
