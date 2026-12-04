"""One handle per Excel file: fast values from calamine, formulas and styles from openpyxl.

Coordinates are 0-based (row, col) everywhere, the same as calamine.
"""

from __future__ import annotations

import hashlib
import html
import io
import os
import posixpath
import re
import threading
import warnings
import zipfile
import zlib
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal
from xml.etree import ElementTree as ET

import openpyxl
from python_calamine import CalamineError, CalamineWorkbook, SheetVisibleEnum

type Cell = str | int | float | bool | date | datetime | time | timedelta | None
type Grid = tuple[tuple[Cell, ...], ...]
type Visibility = Literal["visible", "hidden", "very_hidden"]


def _visibility(v: SheetVisibleEnum) -> Visibility:
    if v == SheetVisibleEnum.Visible:
        return "visible"
    return "hidden" if v == SheetVisibleEnum.Hidden else "very_hidden"


_CACHE_SIZE = 4
_MAX_CELLS = 25_000_000
_MAX_PART = 400_000_000
_ZIP_ERRORS = (zipfile.BadZipFile, zlib.error, ET.ParseError, KeyError)
_NS_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_NS_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_NS_PKG = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_CELL = re.compile(rb'<c r="([A-Z]+)(\d+)"([^>]*)><([fvi])')
_ERROR_CELL = re.compile(rb't="e"')
_FORMULA = re.compile(rb'<c r="([A-Z]+)(\d+)"[^>]*><f([^>]*?)(?:/>|>([^<]*)</f>)')
_SHARED_ID = re.compile(rb'\bsi="(\d+)"')


def _read_part(z: zipfile.ZipFile, name: str) -> bytes:
    if z.getinfo(name).file_size > _MAX_PART:
        raise WorkbookError(f"{name} is larger than {_MAX_PART // 10**6} MB unpacked")
    return z.read(name)


def _sheet_paths(data: bytes) -> dict[str, str]:
    """Sheet name -> worksheet XML path inside the zip. Chartsheets are left out."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        book = ET.fromstring(_read_part(z, "xl/workbook.xml"))
        rels = ET.fromstring(_read_part(z, "xl/_rels/workbook.xml.rels"))
    target = {r.get("Id"): r.get("Target", "") for r in rels.iter(f"{_NS_PKG}Relationship")}
    out: dict[str, str] = {}
    for s in book.iter(f"{_NS_MAIN}sheet"):
        t = target.get(s.get(f"{_NS_REL}id"), "")
        path = t.lstrip("/") if t.startswith("/") else posixpath.normpath(f"xl/{t}")
        if "worksheets/" in path:
            out[s.get("name", "")] = path
    return out


def col_index(letters: str | bytes) -> int:
    """Excel column letters -> 0-based index (A -> 0, AA -> 26)."""
    n = 0
    for ch in letters.encode() if isinstance(letters, str) else letters:
        n = n * 26 + ch - 64
    return n - 1


class WorkbookError(ValueError):
    """A problem with the input file or a bad sheet name. Tools turn this into an error dict."""


@dataclass(frozen=True, slots=True)
class _Scan:
    formulas: frozenset[tuple[int, int]]
    errors: frozenset[tuple[int, int]]
    cells: int


def _scan_sheet(xml: bytes) -> _Scan:
    formulas: set[tuple[int, int]] = set()
    errors: set[tuple[int, int]] = set()
    letters: dict[bytes, int] = {}
    max_row = max_col = 0
    for m in _CELL.finditer(xml):
        row = int(m[2])
        col = letters.get(m[1])
        if col is None:
            col = letters[m[1]] = col_index(m[1])
        if m[4] == b"f":
            formulas.add((row - 1, col))
        if _ERROR_CELL.search(m[3]):
            errors.add((row - 1, col))
        max_row, max_col = max(max_row, row), max(max_col, col + 1)
    return _Scan(frozenset(formulas), frozenset(errors), max_row * max_col)


def _formula_texts(xml: bytes):
    shared: dict[bytes, str] = {}
    for m in _FORMULA.finditer(xml):
        body = m[4]
        si = _SHARED_ID.search(m[3]) if b't="shared"' in m[3] else None
        if body:
            text = body.decode("utf-8", "replace")
            if "&" in text:
                text = html.unescape(text)
            if si:
                shared[si[1]] = text
        elif si and si[1] in shared:
            text = shared[si[1]]
        else:
            continue
        yield int(m[2]) - 1, col_index(m[1]), text


@dataclass(frozen=True, slots=True)
class DefinedName:
    name: str
    refers_to: str
    sheet: str | None


@dataclass(frozen=True, slots=True)
class Sheet:
    name: str
    visible: Visibility


@dataclass(frozen=True, slots=True)
class CellMeta:
    formula: str | None = None
    bold: bool = False
    fill: bool = False
    border: bool = False
    number_format: str | None = None


def _normalize(value: object) -> Cell:
    if value == "":
        return None
    if isinstance(value, float) and value.is_integer() and abs(value) < 2**63:
        return int(value)
    return value  # type: ignore[return-value]


class Workbook:
    """Use `Workbook.open`. Each sheet is parsed lazily, once, and the result is cached."""

    def __init__(self, data: bytes, sha256: str) -> None:
        self.sha256 = sha256
        self._data = data
        try:
            self._cal = CalamineWorkbook.from_filelike(io.BytesIO(data))
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                self._xlsx = "xl/workbook.xml" in z.namelist()
        except zipfile.BadZipFile:
            self._xlsx = False
        except CalamineError as e:
            raise WorkbookError(f"not a readable Excel file: {e}") from e
        self.sheets: tuple[Sheet, ...] = tuple(
            Sheet(m.name, _visibility(m.visible)) for m in self._cal.sheets_metadata
        )
        self._names = {s.name for s in self.sheets}
        self._cal_lock = threading.Lock()
        self._values: dict[str, Grid] = {}
        self._merged: dict[str, tuple[tuple[int, int, int, int], ...]] = {}
        self._meta: dict[str, dict[tuple[int, int], CellMeta]] = {}
        self._scans: dict[str, _Scan] = {}
        self._texts: dict[str, dict[tuple[int, int], str]] = {}
        self._names_def: tuple[DefinedName, ...] | None = None
        self.memo: dict[str, Any] = {}
        self.memo_lock = threading.Lock()
        self._paths: dict[str, str] | None = None
        self._opx: openpyxl.Workbook | None = None

    @classmethod
    def open(cls, source: str | os.PathLike[str] | bytes) -> Workbook:
        """Open an Excel file from a path or from its bytes. Raises WorkbookError if unreadable."""
        if isinstance(source, bytes):
            data = source
        else:
            try:
                data = Path(source).read_bytes()
            except (OSError, TypeError, ValueError) as e:
                raise WorkbookError(f"cannot read file: {e}") from e
        sha = hashlib.sha256(data).hexdigest()
        if (wb := _cache.get(sha)) is not None:
            _cache.move_to_end(sha)
            return wb
        wb = cls(data, sha)
        _cache[sha] = wb
        if len(_cache) > _CACHE_SIZE:
            _cache.popitem(last=False)
        return wb

    def _check(self, sheet: str) -> None:
        if sheet not in self._names:
            names = ", ".join(s.name for s in self.sheets[:5])
            more = f",+{len(self.sheets) - 5}" if len(self.sheets) > 5 else ""
            raise WorkbookError(f"no sheet named {sheet!r}; sheets: {names}{more}")

    def _scan(self, sheet: str) -> _Scan | None:
        """Formula positions and cell count from the sheet XML. None when not an .xlsx."""
        self._check(sheet)
        if not self._xlsx:
            return None
        if sheet not in self._scans:
            try:
                if self._paths is None:
                    self._paths = _sheet_paths(self._data)
                path = self._paths.get(sheet)
                if path is None:
                    self._scans[sheet] = _Scan(frozenset(), frozenset(), 0)
                else:
                    with zipfile.ZipFile(io.BytesIO(self._data)) as z:
                        self._scans[sheet] = _scan_sheet(_read_part(z, path))
            except _ZIP_ERRORS as e:
                raise WorkbookError(f"damaged file, cannot read sheet {sheet!r}: {e!r}") from e
        return self._scans[sheet]

    def formula_cells(self, sheet: str) -> frozenset[tuple[int, int]] | None:
        """Positions of formula cells, read straight from the sheet XML. None for .xls.

        calamine shows a formula with no cached value as an empty cell, so `values`
        alone can make a calculated sheet look empty. This fills that gap without
        paying for openpyxl.
        """
        scan = self._scan(sheet)
        return None if scan is None else scan.formulas

    def error_cells(self, sheet: str) -> frozenset[tuple[int, int]] | None:
        """Positions of cells that hold an Excel error (#DIV/0!, #N/A, ...), from the sheet XML.
        None for .xls. calamine shows them as empty text, so they read as NULL everywhere;
        this is how a run can say that some of those NULLs were errors."""
        scan = self._scan(sheet)
        return None if scan is None else scan.errors

    def formulas(self, sheet: str) -> dict[tuple[int, int], str] | None:
        """Formula text per cell, straight from the sheet XML (no `=`). None for .xls.

        A shared formula repeats its first cell's text for every cell in the group, so
        relative references in those copies are not shifted. That is fine for finding
        which sheets a formula reads, which is what this is for. Costs about as much as
        `formula_cells` and far less than `meta`.
        """
        scan = self._scan(sheet)
        if scan is None:
            return None
        if sheet not in self._texts:
            path = (self._paths or {}).get(sheet)
            try:
                if path is None:
                    self._texts[sheet] = {}
                else:
                    with zipfile.ZipFile(io.BytesIO(self._data)) as z:
                        xml = _read_part(z, path)
                    self._texts[sheet] = {(r, c): t for r, c, t in _formula_texts(xml)}
            except _ZIP_ERRORS as e:
                raise WorkbookError(f"damaged file, cannot read sheet {sheet!r}: {e!r}") from e
        return self._texts[sheet]

    def defined_names(self) -> tuple[DefinedName, ...]:
        """Named ranges and formulas from workbook.xml. Empty for .xls."""
        if self._names_def is None:
            out: list[DefinedName] = []
            if self._xlsx:
                try:
                    with zipfile.ZipFile(io.BytesIO(self._data)) as z:
                        book = ET.fromstring(_read_part(z, "xl/workbook.xml"))
                except _ZIP_ERRORS as e:
                    raise WorkbookError(f"damaged file, cannot read names: {e!r}") from e
                for d in book.iter(f"{_NS_MAIN}definedName"):
                    local = d.get("localSheetId")
                    sheet = None
                    if local:
                        try:
                            i = int(local)
                        except ValueError:
                            i = -1
                        if not 0 <= i < len(self.sheets):
                            raise WorkbookError(
                                f"damaged file: defined name {d.get('name', '')!r} "
                                f"has bad localSheetId {local!r}"
                            )
                        sheet = self.sheets[i].name
                    out.append(DefinedName(d.get("name", ""), (d.text or "").strip(), sheet))
            self._names_def = tuple(out)
        return self._names_def

    def values(self, sheet: str) -> Grid:
        """Cell values starting at A1. Rows can have different lengths; missing = None."""
        scan = self._scan(sheet)
        if sheet not in self._values:
            if scan is not None and scan.cells > _MAX_CELLS:
                raise WorkbookError(
                    f"sheet {sheet!r} spans {scan.cells:,} cells from A1 to its last cell "
                    f"(limit {_MAX_CELLS:,}); a stray value far from the data is the usual cause"
                )
            try:
                with self._cal_lock:
                    cs = self._cal.get_sheet_by_name(sheet)
                    rows = cs.to_python(skip_empty_area=False)
            except CalamineError as e:
                raise WorkbookError(f"damaged file, cannot read sheet {sheet!r}: {e!r}") from e
            self._values[sheet] = tuple(tuple(_normalize(v) for v in row) for row in rows)
        return self._values[sheet]

    def merged(self, sheet: str) -> tuple[tuple[int, int, int, int], ...]:
        """Merged ranges as (row0, col0, row1, col1), inclusive."""
        self._check(sheet)
        if sheet not in self._merged:
            try:
                with self._cal_lock:
                    ranges = self._cal.get_sheet_by_name(sheet).merged_cell_ranges or []
            except CalamineError as e:
                raise WorkbookError(f"damaged file, cannot read sheet {sheet!r}: {e!r}") from e
            self._merged[sheet] = tuple(sorted((r0, c0, r1, c1) for (r0, c0), (r1, c1) in ranges))
        return self._merged[sheet]

    def meta(self, sheet: str) -> dict[tuple[int, int], CellMeta]:
        """Formula and basic style per cell. Plain cells are left out.

        This loads openpyxl, which is about 15x slower than calamine, so only call it
        when a tool really needs formulas or styles.
        """
        self._check(sheet)
        if sheet in self._meta:
            return self._meta[sheet]
        if not self._xlsx:
            raise WorkbookError("formulas and styles need an .xlsx/.xlsm file")
        rows = self.values(sheet)
        formulas = self.formula_cells(sheet) or frozenset()
        out: dict[tuple[int, int], CellMeta] = {}
        if rows or formulas:
            max_row = max([len(rows), *(r + 1 for r, _ in formulas)])
            max_col = max([*map(len, rows), *(c + 1 for _, c in formulas)])
            bounds = {"max_row": max_row, "max_col": max_col}
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                ws = self._openpyxl()[sheet]
                for r, row in enumerate(ws.iter_rows(min_row=1, min_col=1, **bounds)):
                    for c, cell in enumerate(row):
                        if (m := _cell_meta(cell)) is not None:
                            out[(r, c)] = m
        self._meta[sheet] = out
        return out

    def _openpyxl(self) -> openpyxl.Workbook:
        if self._opx is None:
            self._opx = openpyxl.load_workbook(
                io.BytesIO(self._data), read_only=True, data_only=False
            )
        return self._opx


def _cell_meta(cell: object) -> CellMeta | None:
    if cell.font is None:
        return None
    formula = None
    if cell.data_type == "f":
        v = cell.value
        formula = getattr(v, "text", None) or str(v)
    f = cell.fill
    b = cell.border
    meta = CellMeta(
        formula=formula,
        bold=bool(cell.font.b),
        fill=f.tagname == "gradientFill" or f.fill_type not in (None, "none"),
        border=any(s is not None and s.style for s in (b.left, b.right, b.top, b.bottom)),
        number_format=None if cell.number_format == "General" else cell.number_format,
    )
    return None if meta == _PLAIN else meta


_PLAIN = CellMeta()
_cache: OrderedDict[str, Workbook] = OrderedDict()
