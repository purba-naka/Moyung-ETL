from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest
from conftest import make_xlsx

import moyung.nodes.source as source_mod
from moyung.inspect import tables
from moyung.inspect.encode import profile_region
from moyung.inspect.tables import sample_data
from moyung.workbook import Workbook


def _sheet(month: int, odd: bool = False) -> list[list]:
    rows = [["id", "city", "amount", "day"]]
    for i in range(1, 13):
        amount = "n/a" if odd and i == 3 else i * 1.5
        rows.append([month * 100 + i, "AB"[i % 2], amount, date(2026, month, i)])
    return rows


_DATA = make_xlsx({f"M{m:02d}": _sheet(m, odd=m == 2) for m in (1, 2, 3)})


def _wb() -> Workbook:
    return Workbook.open(_DATA)


def _calls(wb: Workbook) -> list[str]:
    args = [
        {"strategy": "head"},
        {"strategy": "tail"},
        {"strategy": "random", "seed": 1},
        {"strategy": "stratified", "column": "city"},
        {"strategy": "where", "where": "id > 200"},
        {"strategy": "nulls", "column": "amount"},
        {"strategy": "duplicates"},
    ]
    out = [sample_data(wb, "F1", "F1.S1.R1", n=5, **a) for a in args]
    out.append(profile_region(wb, "F1", "F1.S1.R1", depth="full"))
    return [re.sub(r", at [0-9TZ:-]+", "", o["text"]) for o in out]


def test_warm_results_match_cold_and_skip_reading(monkeypatch):
    cold = _calls(_wb())
    assert "sheet" in cold[0].splitlines()[1]
    wb = _wb()
    first = _calls(wb)
    reads = []
    real = source_mod.read_location
    monkeypatch.setattr(source_mod, "read_location", lambda *a: reads.append(1) or real(*a))
    assert _calls(wb) == first == cold
    assert reads == []


def test_mixed_column_is_text_like_a_pipeline_reads_it():
    line = next(
        x
        for x in profile_region(_wb(), "F1", "F1.S1.R1", depth="full")["text"].splitlines()
        if x.startswith("amount:")
    )
    assert "VARCHAR" in line


def test_other_source_settings_get_their_own_entry(monkeypatch):
    wb = _wb()
    sample_data(wb, "F1", "F1.S1.R1")
    real = tables._region_source

    def changed(*a):
        s = real(*a)
        region = s.region.model_copy(update={"end": "until_blank_rows(3)"})
        return s.model_copy(update={"region": region})

    monkeypatch.setattr(tables, "_region_source", changed)
    sample_data(wb, "F1", "F1.S1.R1")
    assert len(wb.memo["region_dbs"]) == 2


def test_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(tables, "REGION_CACHE_SIZE", 1)
    wb = Workbook.open(make_xlsx({"A": _sheet(1), "Z": [["k", "v"], ["x", 1], ["y", 2]]}))
    sample_data(wb, "F1", "F1.S1.R1")
    sample_data(wb, "F1", "F1.S2.R1")
    assert len(wb.memo["region_dbs"]) == 1


def test_parallel_calls_agree():
    wb = _wb()
    with ThreadPoolExecutor(4) as pool:
        got = list(pool.map(lambda _: _calls(wb), range(8)))
    assert all(g == got[0] for g in got)
    assert got[0] == _calls(_wb())


@pytest.mark.slow
def test_benchmark_150_sheets():
    sheets = {
        f"D{s:03d}": [[f"c{j}" for j in range(28)]]
        + [[s * 1000 + i] + [i * 0.5 + j for j in range(1, 28)] for i in range(550)]
        for s in range(150)
    }
    wb = Workbook.open(make_xlsx(sheets))
    for ref in ("F1.S1.R1",):
        t0 = time.perf_counter()
        sample_data(wb, "F1", ref, n=5)
        t1 = time.perf_counter()
        sample_data(wb, "F1", ref, strategy="random", n=5)
        profile_region(wb, "F1", ref, depth="full")
        t2 = time.perf_counter()
        print(f"cold {t1 - t0:.2f}s warm(sample+profile) {t2 - t1:.2f}s")
        assert "82500" in sample_data(wb, "F1", ref)["text"].splitlines()[0]
        t3 = time.perf_counter()
        sample_data(wb, "F1", ref, strategy="tail", n=5)
        assert time.perf_counter() - t3 < 0.3
