from __future__ import annotations

import csv
import json
from datetime import date

import duckdb
import pytest
from conftest import make_xlsx

from moyung.engine import PipelineError, run, validate
from moyung.pipeline import SpecError, parse_spec
from moyung.workbook import Workbook


def _spec(**parts) -> object:
    base = {"sources": {}, "steps": [], "outputs": {}}
    base.update(parts)
    return parse_spec(json.dumps(base))


def _src(sheet: str, anchor: str, role: str = "f", rows: int = 1) -> dict:
    return {
        "file_role": role,
        "sheet": {"name": sheet},
        "region": {"header_anchor": [anchor], "header_rows": rows},
    }


_ORDERS = [
    ["Order", "Item", "Qty"],
    ["o1", "pen", 2],
    ["o2", "ink", 1],
    ["o3", "pen", 5],
    ["o4", "pad", 3],
]
_ITEMS = [
    ["Item", "Group", "Price"],
    ["pen", "write", 1.5],
    ["ink", "write", 4.0],
    ["pad", "paper", 2.0],
]


@pytest.fixture
def book() -> Workbook:
    return Workbook.open(make_xlsx({"Orders": _ORDERS, "Items": _ITEMS}))


def _pipeline() -> object:
    return _spec(
        sources={"orders": _src("Orders", "Order"), "items": _src("Items", "Group")},
        steps=[
            {
                "id": "joined",
                "node": "join",
                "inputs": ["orders", "items"],
                "config": {"on": ["Item"], "how": "left"},
            },
            {
                "id": "valued",
                "node": "derive",
                "inputs": ["joined"],
                "config": {"name": "Value", "expr": "Qty * Price"},
            },
            {
                "id": "by_group",
                "node": "group_by",
                "inputs": ["valued"],
                "config": {
                    "by": ["Group"],
                    "aggs": [{"name": "Value", "fn": "sum", "column": "Value"}],
                },
            },
        ],
        outputs={"detail": {"input": "valued"}, "summary": {"input": "by_group", "format": "csv"}},
    )


def test_validate_with_files_gives_every_schema(book) -> None:
    rep = validate(_pipeline(), {"f": book})
    assert rep.ok and not rep.issues
    assert [c.name for c in rep.schemas["valued"]] == [
        "Order",
        "Item",
        "Qty",
        "Group",
        "Price",
        "Value",
    ]
    assert [c.name for c in rep.schemas["by_group"]] == ["Group", "Value"]
    assert rep.text().startswith("validate: ok, 5 tables known")


def test_validate_without_files_checks_only_the_steps_own_settings() -> None:
    rep = validate(_pipeline())
    assert rep.ok and rep.schemas == {}
    assert "no files given" in rep.warnings[0]
    bad = _spec(
        sources={"a": _src("S", "x")},
        steps=[
            {"id": "s1", "node": "nope", "inputs": ["a"]},
            {"id": "s2", "node": "select", "inputs": ["a"], "config": {"colums": ["x"]}},
        ],
    )
    rep = validate(bad)
    assert [i.where for i in rep.issues] == ["steps.s1", "steps.s2"]
    assert "unknown node 'nope'" in rep.issues[0].message


def test_validate_lists_independent_problems_together(book) -> None:
    spec = _spec(
        sources={"orders": _src("Orders", "Order"), "gone": _src("Nope", "x")},
        steps=[
            {"id": "a", "node": "select", "inputs": ["orders"], "config": {"columns": ["zzz"]}},
            {"id": "b", "node": "filter", "inputs": ["orders"], "config": {"where": "Order > 5"}},
            {"id": "c", "node": "select", "inputs": ["gone"], "config": {"columns": ["x"]}},
            {"id": "d", "node": "select", "inputs": ["a"], "config": {"columns": ["x"]}},
        ],
    )
    rep = validate(spec, {"f": book})
    where = [i.where for i in rep.issues]
    assert "sources.gone" in where and "steps.a" in where and "steps.b" in where
    assert "steps.c" not in where and "steps.d" not in where


def test_validate_file_problems(book) -> None:
    spec = _spec(sources={"a": _src("Orders", "Order", role="other")})
    rep = validate(spec, {"f": book})
    assert "no file for file_role 'other'; files given: f" in rep.issues[0].message
    rep = validate(spec, {"other": b"not an excel file"})
    assert rep.issues[0].where == "sources.a" and "other" in rep.issues[0].message


def test_validate_expect_columns_presence(book) -> None:
    src = _src("Items", "Group")
    src["expect_columns"] = [
        {"match": "GROUP"},
        {"match_regex": "^Missing", "required": False},
        {"match": "Weight"},
        {"match_regex": "^Pri", "type": "float"},
    ]
    rep = validate(_spec(sources={"orders": src}), {"f": book})
    assert [i.message[:34] for i in rep.issues] == ["required column 'Weight' not found"]
    assert not rep.warnings


@pytest.mark.parametrize(
    "value,want,ok",
    [
        (7, "int", True),
        (7, "float", True),
        (7.5, "float", True),
        (7.5, "int", False),
        ("x", "text", True),
        ("x", "float", False),
        (7, "text", False),
        (date(2026, 1, 2), "date", True),
        (date(2026, 1, 2), "datetime", False),
        (True, "bool", True),
        (True, "int", False),
    ],
)
def test_expect_columns_type_is_checked_for_each_kind_of_column(value, want, ok) -> None:
    book = make_xlsx({"T": [["Key", "V"], ["a", value], ["b", value]]})
    src = _src("T", "Key")
    src["expect_columns"] = [{"match": "V", "type": want}]
    rep = validate(_spec(sources={"t": src}), {"f": book})
    assert rep.ok is ok, rep.text()
    if not ok:
        assert f"expect_columns 'V' says {want}" in rep.issues[0].message


def test_expect_columns_type_failure_blocks_run_and_applies_to_every_regex_hit(tmp_path) -> None:
    book = make_xlsx({"T": [["Key", "P1", "P2"], ["a", 1, "x"], ["b", 2, "y"]]})
    src = _src("T", "Key")
    src["expect_columns"] = [{"match_regex": r"^P\d$", "type": "float"}]
    spec = _spec(sources={"t": src}, outputs={"o": {"input": "t"}})
    rep = run(spec, {"f": book}, tmp_path)
    assert rep.status == "failed" and "'P2' is VARCHAR" in rep.issues[0].message
    assert len(rep.issues) == 1
    assert list(tmp_path.iterdir()) == []


def test_validate_catches_sandbox_and_unsafe_config(book) -> None:
    spec = _spec(
        sources={"orders": _src("Orders", "Order")},
        steps=[
            {
                "id": "a",
                "node": "filter",
                "inputs": ["orders"],
                "config": {"where": "(SELECT 1) = 1"},
            },
            {
                "id": "b",
                "node": "derive",
                "inputs": ["orders"],
                "config": {"name": "x", "expr": "read_text('f')"},
            },
        ],
    )
    rep = validate(spec, {"f": book})
    assert [i.where for i in rep.issues] == ["steps.a", "steps.b"]


def test_run_writes_parquet_and_csv_and_reports(book, tmp_path) -> None:
    rep = run(_pipeline(), {"f": book}, tmp_path)
    assert rep.status == "ok" and not rep.issues
    assert sorted(p.name for p in tmp_path.iterdir()) == ["detail.parquet", "summary.csv"]
    got = (
        duckdb.connect()
        .execute(f"select * from read_parquet('{(tmp_path / 'detail.parquet').as_posix()}')")
        .fetchall()
    )
    assert got == [
        ("o1", "pen", 2, "write", 1.5, 3.0),
        ("o2", "ink", 1, "write", 4.0, 4.0),
        ("o3", "pen", 5, "write", 1.5, 7.5),
        ("o4", "pad", 3, "paper", 2.0, 6.0),
    ]
    with open(tmp_path / "summary.csv", newline="", encoding="utf-8") as f:
        assert list(csv.reader(f)) == [["Group", "Value"], ["write", "14.5"], ["paper", "6.0"]]
    assert [(n.id, n.rows_in, n.rows_out) for n in rep.nodes] == [
        ("orders", 0, 4),
        ("items", 0, 3),
        ("joined", 7, 4),
        ("valued", 4, 4),
        ("by_group", 4, 2),
    ]
    assert [(o.name, o.rows, o.columns) for o in rep.outputs] == [
        ("detail", 4, 6),
        ("summary", 2, 2),
    ]
    assert "wrote" in rep.text() and "joined|join|7->4 rows" in rep.text()


def test_run_report_carries_each_nodes_output_schema(book, tmp_path) -> None:
    rep = run(_pipeline(), {"f": book}, tmp_path)
    by_id = {n.id: n for n in rep.nodes}
    assert by_id["valued"].schema_out == (
        "Order VARCHAR",
        "Item VARCHAR",
        "Qty BIGINT",
        "Group VARCHAR",
        "Price DOUBLE",
        "Value DOUBLE",
    )
    assert by_id["by_group"].schema_out == ("Group VARCHAR", "Value DOUBLE")
    assert len(by_id["orders"].schema_out) == 3


def test_run_summary_is_one_history_line(book, tmp_path) -> None:
    rep = run(_pipeline(), {"f": book}, tmp_path)
    s = rep.summary("2026-11-19T08:30:00+00:00")
    assert s.status == "ok" and s.at == "2026-11-19T08:30:00+00:00"
    assert s.rows == {"detail": 4, "summary": 2} and s.checks_failed == ()
    spec = _spec(
        sources={"orders": _src("Orders", "Order")},
        outputs={},
        checks={
            "no_blank_items": {
                "kind": "not_null",
                "table": "orders",
                "columns": ["Item"],
            }
        },
    )
    blank = _ORDERS[:1] + [["o1", None, 2]] + _ORDERS[2:]
    rep = run(spec, {"f": Workbook.open(make_xlsx({"Orders": blank}))}, tmp_path)
    assert rep.status == "failed"
    assert rep.summary("x").checks_failed == ("no_blank_items",)


def test_run_creates_the_output_directory_and_overwrites(book, tmp_path) -> None:
    out = tmp_path / "a" / "b"
    assert run(_pipeline(), {"f": book}, out).status == "ok"
    first = (out / "detail.parquet").stat().st_size
    assert run(_pipeline(), {"f": book}, out).status == "ok"
    assert (out / "detail.parquet").stat().st_size == first
    assert sorted(p.name for p in out.iterdir()) == ["detail.parquet", "summary.csv"]


def test_run_accepts_paths_and_bytes(tmp_path) -> None:
    data = make_xlsx({"Orders": _ORDERS})
    (tmp_path / "in.xlsx").write_bytes(data)
    spec = _spec(sources={"o": _src("Orders", "Order")}, outputs={"o": {"input": "o"}})
    assert run(spec, {"f": tmp_path / "in.xlsx"}, tmp_path / "o1").status == "ok"
    assert run(spec, {"f": str(tmp_path / "in.xlsx")}, tmp_path / "o2").status == "ok"
    assert run(spec, {"f": data}, tmp_path / "o3").status == "ok"


def test_run_text_values_and_odd_names_survive_the_round_trip(tmp_path) -> None:
    rows = [["it's", 'a "q"', "JAN|PKG"], ['é中, "x"\nline', None, 1.5], ["b", "c", None]]
    wb = Workbook.open(make_xlsx({"S": rows}))
    spec = _spec(
        sources={"s": _src("S", "it's")},
        outputs={"p": {"input": "s"}, "c": {"input": "s", "format": "csv"}},
    )
    assert run(spec, {"f": wb}, tmp_path).status == "ok"
    con = duckdb.connect()
    got = con.execute(
        f"select * from read_parquet('{(tmp_path / 'p.parquet').as_posix()}')"
    ).fetchall()
    assert got == [('é中, "x"\nline', None, 1.5), ("b", "c", None)]
    assert [
        d[0]
        for d in con.execute(
            f"select * from read_parquet('{(tmp_path / 'p.parquet').as_posix()}')"
        ).description
    ] == [
        "it's",
        'a "q"',
        "JAN|PKG",
    ]
    with open(tmp_path / "c.csv", newline="", encoding="utf-8") as f:
        assert list(csv.reader(f))[1] == ['é中, "x"\nline', "", "1.5"]


def test_failed_run_writes_nothing_and_reports_all(book, tmp_path) -> None:
    spec = _spec(
        sources={"orders": _src("Orders", "Order")},
        steps=[
            {"id": "ok", "node": "select", "inputs": ["orders"], "config": {"columns": ["Order"]}},
            {"id": "bad", "node": "select", "inputs": ["orders"], "config": {"columns": ["zzz"]}},
        ],
        outputs={"good": {"input": "ok"}},
    )
    rep = run(spec, {"f": book}, tmp_path)
    assert rep.status == "failed" and rep.outputs == ()
    assert [i.where for i in rep.issues] == ["steps.bad"]
    assert list(tmp_path.iterdir()) == []


def test_a_cast_error_midway_leaves_earlier_outputs_unwritten(tmp_path) -> None:
    wb = Workbook.open(make_xlsx({"S": [["k", "v"], ["a", "1"], ["b", "x"]]}))
    spec = _spec(
        sources={"s": _src("S", "k")},
        steps=[
            {
                "id": "c",
                "node": "cast",
                "inputs": ["s"],
                "config": {"types": {"v": "integer"}, "strict": True},
            }
        ],
        outputs={"first": {"input": "s"}, "second": {"input": "c"}},
    )
    rep = run(spec, {"f": wb}, tmp_path)
    assert rep.status == "failed" and "steps.c" in rep.issues[0].where
    assert list(tmp_path.iterdir()) == []


def test_a_step_that_fails_at_run_lists_no_followup_noise(tmp_path) -> None:
    wb = Workbook.open(make_xlsx({"S": [["k", "v"], ["a", "1"], ["b", "x"]]}))
    spec = _spec(
        sources={"s": _src("S", "k")},
        steps=[
            {
                "id": "c",
                "node": "cast",
                "inputs": ["s"],
                "config": {"types": {"v": "integer"}, "strict": True},
            },
            {
                "id": "d",
                "node": "derive",
                "inputs": ["c"],
                "config": {"name": "w", "expr": "v * 2"},
            },
        ],
        outputs={"o": {"input": "d"}},
    )
    assert validate(spec, {"f": wb}).ok
    rep = run(spec, {"f": wb}, tmp_path)
    assert rep.status == "failed"
    assert [i.where for i in rep.issues] == ["steps.c"]
    assert list(tmp_path.iterdir()) == []


def test_a_failing_write_removes_the_files_already_written(book, tmp_path) -> None:
    spec = _spec(
        sources={"orders": _src("Orders", "Order")},
        outputs={"one": {"input": "orders"}, "two": {"input": "orders"}},
    )
    (tmp_path / "two.parquet.part").mkdir()
    rep = run(spec, {"f": book}, tmp_path)
    assert rep.status == "failed" and rep.issues[0].where == "outputs.two"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["two.parquet.part"]
    assert not (tmp_path / "one.parquet").exists() and not (tmp_path / "one.parquet.part").exists()


def test_a_failed_run_keeps_the_previous_good_output(book, tmp_path) -> None:
    good = _spec(sources={"o": _src("Orders", "Order")}, outputs={"o": {"input": "o"}})
    assert run(good, {"f": book}, tmp_path).status == "ok"
    before = (tmp_path / "o.parquet").read_bytes()
    broken = _spec(
        sources={"o": _src("Orders", "Order")},
        steps=[{"id": "x", "node": "select", "inputs": ["o"], "config": {"columns": ["zzz"]}}],
        outputs={"o": {"input": "o"}},
    )
    assert run(broken, {"f": book}, tmp_path).status == "failed"
    assert (tmp_path / "o.parquet").read_bytes() == before


def test_run_cannot_start_without_files_dict_or_with_a_file_as_out_dir(book, tmp_path) -> None:
    spec = _spec(sources={"o": _src("Orders", "Order")})
    with pytest.raises(PipelineError, match="files must be a dict"):
        run(spec, [book], tmp_path)  # type: ignore[arg-type]
    (tmp_path / "f").write_text("x")
    with pytest.raises(PipelineError, match="cannot use"):
        run(spec, {"f": book}, tmp_path / "f")


def test_a_run_can_only_write_inside_out_dir(book, tmp_path) -> None:
    from moyung.nodes.base import connect

    out = tmp_path / "out"
    out.mkdir()
    con = connect(out)
    con.execute("create table t as select 1 as a")
    con.execute(f"COPY t TO '{(out / 'inside.csv').as_posix()}' (FORMAT CSV)")
    for outside in (tmp_path / "up.csv", out / ".." / "esc.csv", tmp_path / "out2.csv"):
        with pytest.raises(Exception, match="(?i)permission|disabled|not allowed"):
            con.execute(f"COPY t TO '{outside.as_posix()}' (FORMAT CSV)")
    with pytest.raises(Exception, match="(?i)cannot|disabled"):
        con.execute(f"SET allowed_directories=['{tmp_path.as_posix()}']")
    assert not (tmp_path / "up.csv").exists() and not (tmp_path / "esc.csv").exists()


@pytest.mark.parametrize(
    "name", ["con", "NUL", "com1", "Lpt9", "aux", "prn", "__x", "a b", "a/b", "..", "a.b", ""]
)
def test_output_names_cannot_become_bad_file_names(name: str) -> None:
    with pytest.raises(SpecError):
        _spec(sources={"s": _src("S", "x")}, outputs={name: {"input": "s"}})


def test_names_that_differ_only_in_case_are_refused() -> None:
    with pytest.raises(SpecError, match="differ only in letter case"):
        _spec(sources={"Data": _src("S", "x"), "data": _src("S", "x")})
    with pytest.raises(SpecError, match="would be the same file"):
        _spec(sources={"s": _src("S", "x")}, outputs={"Out": {"input": "s"}, "out": {"input": "s"}})
    with pytest.raises(SpecError, match="differ only in letter case"):
        _spec(
            sources={"data": _src("S", "x")},
            steps=[
                {"id": "DATA", "node": "select", "inputs": ["data"], "config": {"columns": ["x"]}}
            ],
        )


def test_a_spec_cannot_name_a_relation_with_the_helper_prefix() -> None:
    with pytest.raises(SpecError):
        _spec(sources={"__v1": _src("S", "x")})
    with pytest.raises(SpecError):
        _spec(sources={"s": _src("S", "x")}, outputs={"a" * 65: {"input": "s"}})


def test_two_files_one_run(tmp_path) -> None:
    a = Workbook.open(make_xlsx({"S": [["k", "v"], ["a", 1], ["b", 2]]}))
    b = Workbook.open(make_xlsx({"T": [["k", "w"], ["a", 10], ["c", 30]]}))
    spec = _spec(
        sources={"left": _src("S", "k", role="jan"), "right": _src("T", "k", role="feb")},
        steps=[
            {
                "id": "j",
                "node": "join",
                "inputs": ["left", "right"],
                "config": {"on": ["k"], "how": "full"},
            }
        ],
        outputs={"j": {"input": "j", "format": "csv"}},
    )
    rep = run(spec, {"jan": a, "feb": b}, tmp_path)
    assert rep.status == "ok"
    with open(tmp_path / "j.csv", newline="", encoding="utf-8") as f:
        assert list(csv.reader(f)) == [
            ["k", "v", "w"],
            ["a", "1", "10"],
            ["b", "2", ""],
            ["c", "", "30"],
        ]


def test_two_files_with_the_same_layout_are_unioned(tmp_path) -> None:
    jan = make_xlsx({"Data": [["k", "v"], ["a", 1], ["b", 2]]})
    feb = make_xlsx({"Data": [["k", "v"], ["c", 3], ["d", 4]]})
    spec = _spec(
        sources={"m1": _src("Data", "k", role="jan"), "m2": _src("Data", "k", role="feb")},
        steps=[
            {
                "id": "all",
                "node": "union",
                "inputs": ["m1", "m2"],
                "config": {"source_column": "month"},
            }
        ],
        outputs={"all": {"input": "all", "format": "csv"}},
    )
    files = {"jan": jan, "feb": feb}
    assert validate(spec, files).ok
    rep = run(spec, files, tmp_path)
    assert rep.status == "ok"
    with open(tmp_path / "all.csv", newline="", encoding="utf-8") as f:
        assert list(csv.reader(f)) == [
            ["k", "v", "month"],
            ["a", "1", "0"],
            ["b", "2", "0"],
            ["c", "3", "1"],
            ["d", "4", "1"],
        ]
    assert [n.id for n in rep.nodes if n.kind == "source"] == ["m1", "m2"]


def test_row_order_survives_a_whole_pipeline_on_a_large_sheet(tmp_path) -> None:
    n = 20000
    rows = [["id", "grp", "v"], *[[i, i % 7, float(i)] for i in range(n)]]
    wb = Workbook.open(make_xlsx({"S": rows}))
    spec = _spec(
        sources={"s": _src("S", "id")},
        steps=[
            {"id": "f", "node": "filter", "inputs": ["s"], "config": {"where": "v >= 0"}},
            {
                "id": "d",
                "node": "derive",
                "inputs": ["f"],
                "config": {"name": "w", "expr": "v * 2"},
            },
            {"id": "u", "node": "union", "inputs": ["d", "d"], "config": {"source_column": "src"}},
            {"id": "k", "node": "dedupe", "inputs": ["u"], "config": {"keys": ["id"]}},
        ],
        outputs={"k": {"input": "k"}},
    )
    rep = run(spec, {"f": wb}, tmp_path)
    assert rep.status == "ok", rep.text()
    got = (
        duckdb.connect()
        .execute(f"select id from read_parquet('{(tmp_path / 'k.parquet').as_posix()}')")
        .fetchall()
    )
    assert [r[0] for r in got] == list(range(n))


def test_a_date_column_and_empty_cells_reach_the_file(tmp_path) -> None:
    rows = [["day", "n"], [date(2026, 1, 2), 1], [date(2026, 1, 3), None]]
    wb = Workbook.open(make_xlsx({"S": rows}))
    spec = _spec(sources={"s": _src("S", "day")}, outputs={"s": {"input": "s"}})
    assert run(spec, {"f": wb}, tmp_path).status == "ok"
    got = (
        duckdb.connect()
        .execute(f"select * from read_parquet('{(tmp_path / 's.parquet').as_posix()}')")
        .fetchall()
    )
    assert [r[0] for r in got] == [date(2026, 1, 2), date(2026, 1, 3)] and got[1][1] is None


def test_hugeint_to_parquet_gets_a_warning(tmp_path) -> None:
    wb = Workbook.open(make_xlsx({"S": [["k", "v"], ["a", 1]]}))
    spec = _spec(
        sources={"s": _src("S", "k")},
        steps=[
            {
                "id": "p",
                "node": "pivot",
                "inputs": ["s"],
                "config": {"column": "k", "value": "v", "values": ["a"]},
            }
        ],
        outputs={"p": {"input": "p"}},
    )
    rep = run(spec, {"f": wb}, tmp_path)
    assert rep.status == "ok" and any("HUGEINT" in w for w in rep.warnings)


@pytest.mark.sample
def test_sample_pipeline_runs_end_to_end(sample_path, tmp_path) -> None:
    spec = _spec(
        sources={
            "pkg": {
                "file_role": "b",
                "sheet": {"name_like": "(N) PKG"},
                "region": {"header_anchor": ["TANGGAL", "Phonska 1"], "header_rows": 2},
            }
        },
        steps=[
            {
                "id": "days",
                "node": "drop_rows",
                "inputs": ["pkg"],
                "config": {"column": "TANGGAL", "keep_type": "date"},
            }
        ],
        outputs={"days": {"input": "days"}},
    )
    wb = Workbook.open(sample_path)
    assert validate(spec, {"b": wb}).ok
    rep = run(spec, {"b": wb}, tmp_path)
    assert rep.status == "ok" and rep.nodes[-1].rows_out == 730


@pytest.mark.parametrize(
    "head", [["Ton", "Ton", "Ton (2)"], ["Ton", "TON", "ton"], ["a", "A", "a (2)"]]
)
def test_duplicate_headers_in_any_case_load_with_unique_names(head, tmp_path) -> None:
    f = make_xlsx({"S": [head, [1, 2, 3]]})
    spec = _spec(
        sources={"s": _src("S", head[0])},
        outputs={"o": {"input": "s", "format": "csv"}},
    )
    rep = validate(spec, {"f": f})
    assert rep.ok, rep.text()
    assert len({c.casefold() for c in (c.name for c in rep.schemas["s"])}) == 3
    assert run(spec, {"f": f}, tmp_path).status == "ok"


def test_group_by_output_name_clashing_only_in_case_is_caught_by_validate() -> None:
    f = make_xlsx({"S": [["Key", "Ton"], ["a", 1], ["a", 2]]})
    spec = _spec(
        sources={"s": _src("S", "Key")},
        steps=[
            {
                "id": "g",
                "node": "group_by",
                "inputs": ["s"],
                "config": {"by": ["Key"], "aggs": [{"name": "TON", "fn": "sum", "column": "Ton"}]},
            },
        ],
    )
    assert validate(spec, {"f": f}).ok
    spec2 = _spec(
        sources={"s": _src("S", "Key")},
        steps=[
            {
                "id": "g",
                "node": "group_by",
                "inputs": ["s"],
                "config": {"by": ["Key"], "aggs": [{"name": "key", "fn": "count_rows"}]},
            },
        ],
    )
    assert "twice" in validate(spec2, {"f": f}).text()


def test_wrong_input_count_is_caught_even_without_known_schemas() -> None:
    spec = _spec(
        sources={"s": _src("S", "a")},
        steps=[
            {"id": "j", "node": "join", "inputs": ["s"], "config": {"on": ["a"], "how": "left"}}
        ],
    )
    rep = validate(spec)
    assert not rep.ok
    assert "input" in rep.text()


def test_validate_text_names_the_columns_and_bad_files_become_an_issue() -> None:
    f = make_xlsx({"S": [["Key", "Ton"], ["a", 1]]})
    spec = _spec(sources={"s": _src("S", "Key")})
    assert "s: Key, Ton" in validate(spec, {"f": f}).text()
    rep = validate(spec, ["x"])  # type: ignore[arg-type]
    assert not rep.ok and rep.issues[0].where == "files"


def test_run_without_hitl_is_unchanged(book, tmp_path) -> None:
    assert run(_pipeline(), {"f": book}, tmp_path).status == "ok"


def test_run_refused_until_checkpoint_approved(book, tmp_path) -> None:
    from moyung.hitl import HitlPolicy, HitlState, approve

    s = HitlState()
    with pytest.raises(PipelineError) as e:
        run(_pipeline(), {"f": book}, tmp_path / "out", hitl=s)
    assert [i.where for i in e.value.issues] == ["hitl.after_propose_datasets"]
    assert not (tmp_path / "out").exists()
    s = approve(s, "after_propose_datasets", "dina")
    assert run(_pipeline(), {"f": book}, tmp_path / "out", hitl=s).status == "ok"
    both = HitlState(
        policy=HitlPolicy(
            checkpoints={"after_propose_datasets": "required", "after_spec": "required"}
        )
    )
    with pytest.raises(PipelineError) as e:
        run(_pipeline(), {"f": book}, tmp_path, hitl=both)
    assert len(e.value.issues) == 2


def test_run_refuses_stale_approval(book, tmp_path) -> None:
    from moyung.hitl import HitlState, approve

    s = approve(HitlState(), "after_propose_datasets", "dina", ref="v1")
    assert run(_pipeline(), {"f": book}, tmp_path, hitl=s, ref="v1").status == "ok"
    with pytest.raises(PipelineError, match="approved for 'v1'"):
        run(_pipeline(), {"f": book}, tmp_path, hitl=s, ref="v2")


def test_run_wrong_argument_types_raise_pipeline_error_not_attribute_error(book, tmp_path) -> None:
    for kw, where in (
        ({"hitl": "yes"}, "hitl"),
        ({"hitl": {}}, "hitl"),
    ):
        with pytest.raises(PipelineError) as e:
            run(_pipeline(), {"f": book}, tmp_path, **kw)
        assert e.value.issues[0].where == where
    for bad in (None, 5, b"x"):
        with pytest.raises(PipelineError) as e:
            run(_pipeline(), {"f": book}, bad)
        assert e.value.issues[0].where == "out_dir"


def test_issues_beyond_the_cap_are_counted_not_dropped_silently(book) -> None:
    from moyung.engine import _MAX_ISSUES

    steps = [
        {"id": f"f{i}", "node": "filter", "inputs": ["orders"], "config": {"where": "nope > 1"}}
        for i in range(_MAX_ISSUES + 7)
    ]
    rep = validate(_spec(sources={"orders": _src("Orders", "Order")}, steps=steps), {"f": book})
    assert len(rep.issues) == _MAX_ISSUES + 1
    assert (
        rep.issues[-1].where == "report" and "7 more problem(s) not shown" in rep.issues[-1].message
    )
    assert "7 more problem(s)" in rep.text()


def test_a_long_issue_message_is_cut_with_dots(book) -> None:
    from moyung.engine import _MAX_MESSAGE, _State

    st = _State()
    st.issue("x", "y" * 1000)
    assert len(st.issues[0].message) == _MAX_MESSAGE and st.issues[0].message.endswith("...")
    st2 = _State()
    st2.issue("x", "short")
    assert st2.issues[0].message == "short"


def _stat_notes(spec, book, tmp_path):
    rep = run(spec, {"f": book}, tmp_path)
    assert rep.status == "ok", rep.text()
    return {n.id: n.note for n in rep.nodes}, rep


def test_run_report_says_why_rows_were_lost_only_where_the_count_changed(tmp_path) -> None:
    book = make_xlsx(
        {"S": [["Item", "Qty"], ["pen", 2], ["pen", 2], ["ink", None], ["Total", 9], ["pad", 0]]}
    )
    src = _src("S", "Qty")
    steps = [
        {
            "id": "nolabel",
            "node": "drop_rows",
            "inputs": ["s"],
            "config": {"blank": False, "column": "Item", "drop_regex": "^Total$"},
        },
        {"id": "pos", "node": "filter", "inputs": ["nolabel"], "config": {"where": "Qty > 0"}},
        {"id": "uniq", "node": "dedupe", "inputs": ["pos"], "config": {"keys": ["Item"]}},
        {"id": "same", "node": "select", "inputs": ["uniq"], "config": {"columns": ["Item"]}},
    ]
    notes, rep = _stat_notes(_spec(sources={"s": src}, steps=steps), book, tmp_path)
    assert notes["s"] == "" and notes["same"] == ""
    assert notes["nolabel"] == "dropped: Item matching /^Total$/"
    assert notes["pos"] == "kept rows where Qty > 0"
    assert notes["uniq"] == "repeated rows dropped (same Item)"
    assert "    kept rows where Qty > 0" in rep.text()
    assert "same|select" in rep.text() and rep.text().count("    ") >= 3


def test_run_report_notes_for_join_group_pivot_union_unpivot(tmp_path) -> None:
    book = make_xlsx(
        {
            "A": [["K", "V"], ["a", 1], ["b", 2], ["z", 3]],
            "B": [["K", "W"], ["a", 10], ["b", 20]],
            "Wide": [["Id", "Jan", "Feb"], ["x", 1, None], ["y", 2, 3]],
        }
    )
    srcs = {"a": _src("A", "V"), "b": _src("B", "W"), "w": _src("Wide", "Jan")}
    steps = [
        {"id": "j", "node": "join", "inputs": ["a", "b"], "config": {"on": ["K"], "how": "inner"}},
        {
            "id": "g",
            "node": "group_by",
            "inputs": ["a"],
            "config": {"by": [], "aggs": [{"name": "T", "fn": "sum", "column": "V"}]},
        },
        {
            "id": "u",
            "node": "unpivot",
            "inputs": ["w"],
            "config": {"keep": ["Id"], "columns": ["Jan", "Feb"]},
        },
        {"id": "un", "node": "union", "inputs": ["a", "a"], "config": {"distinct": True}},
    ]
    notes, _ = _stat_notes(_spec(sources=srcs, steps=steps), book, tmp_path)
    assert "inner join: rows with no match on either side are dropped" in notes["j"]
    assert notes["g"] == "one row per the whole table"
    assert notes["u"] == "one row per value column; empty values give no row"
    assert notes["un"] == "inputs stacked; repeated rows dropped"


def test_a_step_that_kept_every_row_has_no_note(tmp_path) -> None:
    book = make_xlsx({"S": [["Item", "Qty"], ["pen", 2], ["ink", 3]]})
    steps = [{"id": "all", "node": "filter", "inputs": ["s"], "config": {"where": "Qty > 0"}}]
    notes, rep = _stat_notes(_spec(sources={"s": _src("S", "Qty")}, steps=steps), book, tmp_path)
    assert notes["all"] == "" and "kept rows" not in rep.text()


def test_more_header_rows_than_the_table_has_warns_that_data_became_names():
    wb = Workbook.open(make_xlsx({"S": [["Item", "N"], ["a", 1], ["b", 2], ["c", 3]]}))
    deep = validate(_spec(sources={"s": _src("S", "Item", rows=3)}), {"f": wb})
    assert any("header_rows 3" in w and "became column names" in w for w in deep.warnings)
    fine = validate(_spec(sources={"s": _src("S", "Item")}), {"f": wb})
    assert not any("header_rows" in w for w in fine.warnings)


def test_a_mixed_column_writes_booleans_and_long_durations_the_way_excel_shows_them(tmp_path):
    from datetime import timedelta

    wb = Workbook.open(
        make_xlsx({"S": [["Item", "N", "T"], ["a", True, timedelta(hours=30)], ["b", 2, "x"]]})
    )
    spec = _spec(sources={"s": _src("S", "Item")}, outputs={"o": {"input": "s", "format": "csv"}})
    assert run(spec, {"f": wb}, tmp_path).status == "ok"
    rows = list(csv.reader((tmp_path / "o.csv").open(encoding="utf-8")))
    assert rows[1] == ["a", "TRUE", "30:00:00"]


def test_an_unsupported_cast_is_not_blamed_on_mixed_text():
    from moyung.engine import _explain
    from moyung.pipeline import Step

    con = duckdb.connect()
    with pytest.raises(duckdb.ConversionException) as caught:
        con.execute("SELECT CAST(1 AS DATE)")
    step = Step(id="d", node="derive", inputs=["s"])
    text = _explain(caught.value, step, {})
    assert "mixes text" not in text and "VARCHAR" in text


def test_run_warns_about_a_total_row_and_nan_left_in_an_output(tmp_path) -> None:
    rows = [["Item", "Qty"], ["pen", 2], ["Total", 2]]
    spec = _spec(
        sources={"s": _src("D", "Item")},
        steps=[
            {
                "id": "d",
                "node": "derive",
                "inputs": ["s"],
                "config": {"name": "X", "expr": "CAST('NaN' AS DOUBLE)"},
            }
        ],
        outputs={"o": {"input": "d"}},
    )
    rep = run(spec, {"f": make_xlsx({"D": rows})}, tmp_path)
    text = " ".join(rep.warnings)
    assert rep.status == "ok" and "'X' has 2 NaN" in text and "drop_regex" in text


def test_a_failed_publish_keeps_every_old_output(book, tmp_path) -> None:
    spec = _spec(
        sources={"orders": _src("Orders", "Order")},
        outputs={"one": {"input": "orders"}, "two": {"input": "orders"}},
    )
    (tmp_path / "one.parquet").write_bytes(b"old")
    (tmp_path / "two.parquet").mkdir()
    (tmp_path / "two.parquet" / "x").write_text("x")
    rep = run(spec, {"f": book}, tmp_path)
    assert rep.status == "failed"
    assert "no file was replaced" in rep.issues[0].message
    assert (tmp_path / "one.parquet").read_bytes() == b"old"
    assert not list(tmp_path.glob("*.bak")) and not list(tmp_path.glob("*.part"))


def test_outputs_and_checks_report_how_long_they_took(tmp_path) -> None:
    src = tmp_path / "t.csv"
    src.write_text("id,qty\n1,2\n2,3\n", encoding="utf-8")
    spec = _spec(
        sources={"t": {"kind": "csv", "file_role": "t"}},
        outputs={"o": {"input": "t", "format": "parquet"}},
        checks={"c": {"kind": "row_count", "table": "t", "min": 1}},
    )
    rep = run(spec, {"t": str(src)}, tmp_path / "out")
    assert rep.status == "ok"
    assert rep.outputs[0].seconds > 0
    assert rep.checks[0].seconds > 0
    assert "seconds" in json.loads(rep.model_dump_json())["checks"][0]


def test_unpivot_reports_how_many_empty_cells_it_dropped(tmp_path) -> None:
    src = tmp_path / "t.csv"
    src.write_text("id,a,b\n1,10,\n2,,20\n3,30,31\n4,,\n", encoding="utf-8")
    cfg = {"keep": ["id"], "columns": ["a", "b"]}
    base = {
        "sources": {"t": {"kind": "csv", "file_role": "t"}},
        "steps": [{"id": "long", "node": "unpivot", "inputs": ["t"], "config": cfg}],
    }
    rep = run(_spec(**base), {"t": str(src)}, tmp_path / "o1")
    long = next(n for n in rep.nodes if n.id == "long")
    assert long.facts == {"value_columns": 2, "potential_rows": 8, "nulls_dropped": 4}
    assert (long.rows_in, long.rows_out) == (4, 4)
    base["steps"][0]["config"] = {**cfg, "drop_nulls": False}
    kept = run(_spec(**base), {"t": str(src)}, tmp_path / "o2")
    long = next(n for n in kept.nodes if n.id == "long")
    assert long.facts == {"value_columns": 2, "potential_rows": 8} and long.rows_out == 8
    plain = next(n for n in rep.nodes if n.id == "t")
    assert plain.facts == {}
