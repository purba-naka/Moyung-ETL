"""Connection reuse: parsing and binding share one data-less duckdb, run/validate stay fresh."""

from __future__ import annotations

import json
import threading

import duckdb
import pytest

from moyung.engine import validate
from moyung.nodes import sqlexpr
from moyung.nodes.base import parser_con
from moyung.pipeline import parse_spec


@pytest.fixture
def connects(monkeypatch):
    calls = []
    real = duckdb.connect

    def counting(*a, **k):
        calls.append(1)
        return real(*a, **k)

    monkeypatch.setattr(duckdb, "connect", counting)
    return calls


def _spec(steps: int):
    st, prev = [], "c"
    for i in range(steps):
        st.append({"id": f"s{i}", "node": "filter", "inputs": [prev],
                   "config": {"where": f"qty > {-10 - i}"}})
        prev = f"s{i}"
    return parse_spec(json.dumps({
        "sources": {"c": {"kind": "csv", "file_role": "c"}}, "steps": st,
        "outputs": {"o": {"input": prev, "format": "csv"}}}))


def test_validate_connections_do_not_grow_with_steps(tmp_path, connects):
    f = tmp_path / "c.csv"
    f.write_text("qty\n1\n2\n")
    parser_con().close()  # warm the shared connection
    counts = {}
    for n in (2, 30):
        connects.clear()
        assert validate(_spec(n), {"c": str(f)}).ok
        counts[n] = len(connects)
    assert counts[30] <= counts[2] + 2


def test_parse_cache_hits():
    sqlexpr.check_expression("qty + 1 > 3")
    before = sqlexpr._parse_cached.cache_info()
    sqlexpr.check_expression("qty + 1 > 3")
    after = sqlexpr._parse_cached.cache_info()
    assert after.hits > before.hits and after.misses == before.misses


def test_parser_connection_is_locked_down_and_data_less():
    with parser_con() as con:
        assert con.execute("SELECT current_setting('enable_external_access')").fetchone()[0] is False
        assert con.execute("SELECT current_setting('threads')").fetchone()[0] == 1
        assert con.execute("SELECT current_setting('memory_limit')").fetchone()[0].startswith("244")
        with pytest.raises(duckdb.Error):
            con.execute("SET enable_external_access=true")
        with pytest.raises(duckdb.Error):
            con.execute("SELECT * FROM read_csv('x.csv')")


def test_cursors_do_not_share_temp_tables():
    a, b = parser_con(), parser_con()
    a.execute("CREATE TEMP TABLE __s (x INT)")
    with pytest.raises(duckdb.Error):
        b.execute("SELECT * FROM __s")
    a.close()
    b.close()


def test_bind_is_thread_safe():
    from moyung.nodes.base import Column
    from moyung.nodes.sqlexpr import bind

    errors = []

    def work(i):
        try:
            for _ in range(30):
                out = bind((Column("a", "BIGINT"),), f"a + {i} AS r", "t")
                assert out[0].name == "r"
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    ts = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errors


def test_pool_can_be_switched_off(monkeypatch, connects):
    monkeypatch.setenv("MOYUNG_PARSER_POOL", "0")
    n = len(connects)
    parser_con().close()
    assert len(connects) == n + 1
