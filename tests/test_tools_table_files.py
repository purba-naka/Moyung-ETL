from __future__ import annotations

import inspect
import io
import tempfile
from pathlib import Path

import duckdb
import pytest
from test_tools import Provider

from moyung.state import Job, new_state
from moyung.tools import JobTools

CSV = b"Item,Qty\npen,2\nink,1\npad,3\n"
JSONA = b'[{"Item":"pen","Qty":2},{"Item":"ink","Qty":1}]'
JSONL = b'{"Item":"pen","Qty":2}\n{"Item":"ink","Qty":1}\n'
LATIN1 = b"a,b\n1,caf\xe9\n"


def _parquet() -> bytes:
    path = Path(tempfile.mkdtemp()) / "t.parquet"
    duckdb.sql(f"COPY (SELECT 'pen' Item, 2 Qty) TO '{path.as_posix()}' (FORMAT PARQUET)")
    return path.read_bytes()


FILES = {
    "csv": ("sales.csv", CSV),
    "tsv": ("sales.tsv", CSV.replace(b",", b"\t")),
    "json": ("sales.json", JSONA),
    "jsonl": ("sales.jsonl", JSONL),
    "parquet": ("sales.parquet", _parquet()),
}
FORMAT_IN_MESSAGE = {"tsv": "csv"}
SHEET_TOOLS = {
    "sheet_regions": {"file": "F1", "sheet": "S1"},
    "render_range": {"file": "F1", "ref": "S1", "range": "A1:B3"},
    "find_text": {"file": "F1", "query": "pen"},
    "compare_sheets": {"file": "F1", "a": "x", "b": "y"},
    "formula_lineage": {"file": "F1"},
    "propose_datasets": {"file": "F1"},
}
REGION_TOOLS = {
    "profile_region": {"file": "F1", "ref": "F1"},
    "sample_data": {"file": "F1", "ref": "F1"},
}


def _tools(tmp_path, filename, data, second=None):
    blobs = {"c": data, "d": second if second is not None else data}
    tools = JobTools(Job(new_state("j")), Provider(blobs), tmp_path / "out")
    assert "registered" in tools.add_file("c", filename, "f")["text"]
    return tools


def _refused(tmp_path, filename, data):
    tools = JobTools(Job(new_state("j")), Provider({"c": data}), tmp_path / "out")
    return tools.add_file("c", filename, "f")


def _call(tools, name, given):
    fn = getattr(tools, name)
    params = inspect.signature(fn).parameters
    return fn(**{k: v for k, v in given.items() if k in params})


@pytest.mark.parametrize("kind", FILES)
class TestEveryKind:
    def test_list_files_names_the_kind(self, tmp_path, kind):
        text = _tools(tmp_path, *FILES[kind]).list_files()["text"]
        assert text.startswith("F1|")
        assert text.rstrip().endswith(("csv", "parquet", "json", "jsonl"))

    def test_workbook_map_shows_the_columns(self, tmp_path, kind):
        text = _tools(tmp_path, *FILES[kind]).workbook_map("F1")["text"]
        assert "columns" in text and "Item" in text and "Qty" in text

    @pytest.mark.parametrize("tool", list(SHEET_TOOLS))
    def test_a_sheet_tool_refuses_with_the_way_forward(self, tmp_path, kind, tool):
        result = _call(_tools(tmp_path, *FILES[kind]), tool, SHEET_TOOLS[tool])
        assert "no sheets or regions" in result["error"]
        assert "workbook_map" in result["error"]
        assert FORMAT_IN_MESSAGE.get(kind, kind) in result["error"]

    @pytest.mark.parametrize("tool", list(REGION_TOOLS))
    def test_a_region_tool_reads_the_whole_file(self, tmp_path, kind, tool):
        result = _call(_tools(tmp_path, *FILES[kind]), tool, REGION_TOOLS[tool])
        assert "error" not in result
        assert result["text"].startswith("F1 (") and "Item" in result["text"]
        assert "pen" in result["text"]

    @pytest.mark.parametrize("tool", list(REGION_TOOLS))
    def test_a_region_tool_refuses_a_region_id_on_a_table_file(self, tmp_path, kind, tool):
        given = {**REGION_TOOLS[tool], "ref": "F1.S1.R1"}
        result = _call(_tools(tmp_path, *FILES[kind]), tool, given)
        assert "no regions" in result["error"] and "'F1'" in result["error"]

    def test_a_full_profile_counts_every_row(self, tmp_path, kind):
        text = _tools(tmp_path, *FILES[kind]).profile_region("F1", "F1")["text"]
        rows = {"json": 2, "jsonl": 2, "parquet": 1}.get(kind, 3)
        assert f"{rows} data rows" in text and "basis all rows" in text

    def test_the_file_can_be_found_by_position_id_or_name(self, tmp_path, kind):
        tools = _tools(tmp_path, *FILES[kind])
        refs = ("F1", "f1", "c", FILES[kind][0])
        assert len({tools.workbook_map(ref)["text"] for ref in refs}) == 1

    def test_a_second_file_of_the_same_kind_is_F2(self, tmp_path, kind):
        tools = _tools(tmp_path, *FILES[kind])
        suffix = FILES[kind][0].split(".")[-1]
        tools.add_file("d", f"other.{suffix}", "g")
        assert tools.list_files()["text"].count("\nF2|") == 1

    def test_ml_candidates_profiles_the_table(self, tmp_path, kind):
        text = _tools(tmp_path, *FILES[kind]).ml_candidates("F1")["text"]
        assert "Item|VARCHAR" in text and "Qty|BIGINT" in text


class TestBrokenTableFiles:
    @pytest.mark.parametrize(
        "tool", ["workbook_map", "ml_candidates", "profile_region", "sample_data"]
    )
    def test_a_latin1_csv_registers_and_reads_as_a_clean_error(self, tmp_path, tool):
        fn = getattr(_tools(tmp_path, "s.csv", LATIN1), tool)
        result = fn("F1", "F1") if tool in REGION_TOOLS else fn("F1")
        assert "internal error" not in result["error"] and "save it as UTF-8" in result["error"]

    def test_a_latin1_csv_is_never_an_exception(self, tmp_path):
        tools = _tools(tmp_path, "s.csv", LATIN1)
        assert isinstance(tools.workbook_map("F1"), dict)
        assert isinstance(tools.ml_candidates("F1"), dict)

    @pytest.mark.parametrize(
        "name, data, needle",
        [
            ("s.csv", b"\xff\xfea\x00,\x00b\x00\n\x00", "UTF-8"),
            ("s.csv", b"", "empty"),
            ("s.csv", b"a\x00b", "looks binary"),
            ("s.parquet", CSV, "not a Parquet file"),
            ("s.xlsx", CSV, "not a readable Excel file"),
            ("s.json", b'{"a":1}', "array of objects"),
            ("s.json", b'[{"a":1}', "cut off"),
            ("s.jsonl", b"[1]", "should start with {"),
        ],
    )
    def test_a_file_that_cannot_be_opened_is_refused_when_it_is_registered(
        self, tmp_path, name, data, needle
    ):
        result = _refused(tmp_path, name, data)
        assert "cannot be opened" in result["error"] and needle in result["error"]

    def test_a_refused_file_leaves_the_job_without_files(self, tmp_path):
        tools = JobTools(Job(new_state("j")), Provider({"c": b""}), tmp_path / "out")
        tools.add_file("c", "s.csv", "f")
        assert tools.job.state.files == []

    def test_a_workbook_named_csv_is_refused_without_an_internal_error(self, tmp_path):
        import openpyxl

        buf = io.BytesIO()
        wb = openpyxl.Workbook()
        wb.active.append(["a", "b"])
        wb.save(buf)
        result = _refused(tmp_path, "s.csv", buf.getvalue())
        assert "internal error" not in str(result.get("error", ""))


class TestRelateAndSourceNeedRegionIds:
    def test_a_file_id_is_not_a_region_id_for_source_for_region(self, tmp_path):
        tools = _tools(tmp_path, *FILES["csv"])
        result = _call(tools, "source_for_region", {"region_id": "F1"})
        assert "not a region id" in result["error"]

    def test_relate_tables_accepts_two_table_files(self, tmp_path):
        tools = _tools(tmp_path, *FILES["csv"])
        tools.add_file("d", "more.csv", "g")
        result = tools.relate_tables("F1", "F2")
        assert "error" not in result and result["text"].startswith("F1 (csv)")

    def test_relate_tables_with_one_table_file_against_itself_is_refused(self, tmp_path):
        result = _tools(tmp_path, *FILES["csv"]).relate_tables("F1", "F1")
        assert "two different tables" in result["error"]

    def test_a_region_id_on_a_table_file_is_refused(self, tmp_path):
        tools = _tools(tmp_path, *FILES["csv"])
        tools.add_file("d", "more.csv", "g")
        assert "give just F1" in tools.relate_tables("F1.S1.R1", "F2")["error"]

    def test_a_bare_workbook_id_is_still_not_a_region_id(self, tmp_path):
        from conftest import make_xlsx

        book = make_xlsx({"Sales": [["Item", "Qty"], ["pen", 2], ["ink", 1], ["pad", 3]]})
        tools = _tools(tmp_path, *FILES["csv"], second=book)
        assert "registered" in tools.add_file("d", "book.xlsx", "g")["text"]
        assert "not a region id" in tools.relate_tables("F1", "F2")["error"]
