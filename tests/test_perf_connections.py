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
        st.append(
            {
                "id": f"s{i}",
                "node": "filter",
                "inputs": [prev],
                "config": {"where": f"qty > {-10 - i}"},
            }
        )
        prev = f"s{i}"
    return parse_spec(
        json.dumps(
            {
                "sources": {"c": {"kind": "csv", "file_role": "c"}},
                "steps": st,
                "outputs": {"o": {"input": prev, "format": "csv"}},
            }
        )
    )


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
        ext = con.execute("SELECT current_setting('enable_external_access')").fetchone()
        assert ext[0] is False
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


def test_dropped_lines_reads_only_the_head(tmp_path, monkeypatch):
    from moyung.nodes import source

    f = tmp_path / "big.csv"
    f.write_text("note;x\n" + "a,b\n" * 200000, encoding="utf-8")
    seen = []
    real = f.__class__.open

    def spy(self, *a, **k):
        h = real(self, *a, **k)
        orig = h.read
        h.read = lambda n=-1: (seen.append(n), orig(n))[1]
        return h

    monkeypatch.setattr(f.__class__, "open", spy)
    lines, rest = source._head_lines(f, 1)
    assert lines == ["note;x"] and len(rest) >= 2
    assert len(seen) < 5  # not the whole 800 kB file in chunks of 64 kB


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"a\n",
        b"a\r\nb\r\nc\r\nd",
        b"\xff\xfe,x\n1\n2\n",
        b"x\n\n\n\nq\n\nr\n",
        ("é" * 70000 + "\n1\n2\n3\n").encode(),
        b"a\rb\rc\r\n\nd\n",
    ],
)
@pytest.mark.parametrize("skip", [0, 1, 2, 5])
def test_head_lines_equals_full_split(tmp_path, raw, skip):
    from moyung.nodes.source import _head_lines

    f = tmp_path / "x.csv"
    f.write_bytes(raw)
    every = raw.decode("utf-8", errors="replace").splitlines()
    lines, rest = _head_lines(f, skip)
    assert lines == every[:skip]
    assert (sum(bool(x.strip()) for x in rest) <= 1) == (
        sum(bool(x.strip()) for x in every[skip:]) <= 1
    )


def test_run_connection_memory_threads_temp_settings(tmp_path, monkeypatch):
    from moyung.nodes.base import connect

    monkeypatch.setenv("MOYUNG_MEMORY_LIMIT", "512MB")
    monkeypatch.setenv("MOYUNG_THREADS", "2")
    monkeypatch.setenv("MOYUNG_TEMP_DIR", str(tmp_path / "spill"))
    con = connect()
    get = lambda k: con.execute(f"SELECT current_setting('{k}')").fetchone()[0]  # noqa: E731
    assert get("threads") == 2
    assert get("memory_limit").startswith("488")
    assert get("temp_directory").replace("\\", "/").endswith("spill")
    assert get("enable_external_access") is False
    assert (tmp_path / "spill").is_dir()
    con.close()


def test_run_connection_defaults(monkeypatch):
    from moyung.nodes.base import connect

    monkeypatch.delenv("MOYUNG_MEMORY_LIMIT", raising=False)
    con = connect()
    assert con.execute("SELECT current_setting('memory_limit')").fetchone()[0].startswith("3.7")
    monkeypatch.setenv("MOYUNG_MEMORY_LIMIT", "1GB")
    con = connect()
    assert con.execute("SELECT current_setting('memory_limit')").fetchone()[0].startswith("953")
    con.close()


def test_run_connection_spills_instead_of_failing(tmp_path, monkeypatch):
    from moyung.nodes.base import connect

    monkeypatch.setenv("MOYUNG_TEMP_DIR", str(tmp_path / "s"))
    monkeypatch.setenv("MOYUNG_THREADS", "1")
    con = connect(memory_limit="300MB", write_dir=tmp_path)
    (n,) = con.execute(
        "SELECT count(*) FROM (SELECT i, random() r FROM range(3000000) t(i) ORDER BY r)"
    ).fetchone()
    assert n == 3000000
    con.close()


@pytest.mark.parametrize("fmt", ["csv", "parquet", "json", "jsonl"])
def test_rebind_describe_equals_full_load(tmp_path, monkeypatch, fmt):
    from moyung.rebind import rebind

    rows = [{"a": i, "b": i / 3, "c": f"x{i}", "d": None if i % 2 else True} for i in range(50)]
    f = tmp_path / f"t.{fmt}"
    if fmt == "csv":
        f.write_text(
            "a,b,c,d\n" + "".join(f"{r['a']},{r['b']},{r['c']},{r['d'] or ''}\n" for r in rows)
        )
    elif fmt == "parquet":
        con = duckdb.connect()
        con.execute("CREATE TABLE t(a INTEGER, b FLOAT, c VARCHAR, d BOOLEAN)")
        con.executemany("INSERT INTO t VALUES (?,?,?,?)", [tuple(r.values()) for r in rows])
        con.execute(f"COPY t TO '{f.as_posix()}' (FORMAT parquet)")
    elif fmt == "json":
        f.write_text(json.dumps(rows))
    else:
        f.write_text("\n".join(json.dumps(r) for r in rows))
    spec = parse_spec(
        json.dumps(
            {
                "sources": {"c": {"kind": fmt, "file_role": "c"}},
                "outputs": {"o": {"input": "c", "format": "csv"}},
            }
        )
    )
    monkeypatch.setenv("MOYUNG_REBIND_DESCRIBE", "0")
    old = rebind(spec, {"c": str(f)})
    monkeypatch.setenv("MOYUNG_REBIND_DESCRIBE", "1")
    new = rebind(spec, {"c": str(f)})
    assert old.records() == new.records() and old.records()


def test_rebind_describe_skips_the_table_load(tmp_path, monkeypatch):
    from moyung import rebind as rb

    f = tmp_path / "t.csv"
    f.write_text("a\n1\n")
    spec = parse_spec(
        json.dumps(
            {
                "sources": {"c": {"kind": "csv", "file_role": "c"}},
                "outputs": {"o": {"input": "c", "format": "csv"}},
            }
        )
    )
    loads = []
    real = rb.read_table_file
    monkeypatch.setattr(rb, "read_table_file", lambda *a, **k: (loads.append(1), real(*a, **k))[1])
    monkeypatch.setenv("MOYUNG_REBIND_DESCRIBE", "1")
    assert rb.rebind(spec, {"c": str(f)}).ok
    assert loads == []


def test_rebind_describe_same_errors(tmp_path, monkeypatch):
    from moyung.rebind import rebind

    f = tmp_path / "t.csv"
    f.write_text("note;x\n" + "a,b,c\n1,2,3\n")
    spec = parse_spec(
        json.dumps(
            {
                "sources": {"c": {"kind": "csv", "file_role": "c"}},
                "outputs": {"o": {"input": "c", "format": "csv"}},
            }
        )
    )
    msgs = []
    for v in ("0", "1"):
        monkeypatch.setenv("MOYUNG_REBIND_DESCRIBE", v)
        msgs.append(rebind(spec, {"c": str(f)}).text())
    assert msgs[0] == msgs[1]


def test_run_skip_infer_flag_same_output_and_fewer_binds(tmp_path, monkeypatch):
    from moyung import engine
    from moyung.engine import run

    f = tmp_path / "c.csv"
    f.write_text("qty\n-20\n1\n2\n")
    spec = _spec(5)
    outs, calls = {}, {}
    for flag in ("0", "1"):
        monkeypatch.setenv("MOYUNG_RUN_SKIP_INFER", flag)
        n = []
        real = engine.infer
        monkeypatch.setattr(engine, "infer", lambda *a, _r=real, _n=n: (_n.append(1), _r(*a))[1])
        d = tmp_path / f"o{flag}"
        rep = run(spec, {"c": str(f)}, d)
        assert rep.status == "ok", rep.issues
        outs[flag], calls[flag] = (d / "o.csv").read_bytes(), len(n)
        monkeypatch.setattr(engine, "infer", real)
    assert outs["0"] == outs["1"]
    assert calls["0"] == 5 and calls["1"] == 0


def test_default_run_still_guards_schema_drift(tmp_path, monkeypatch):
    from moyung import engine
    from moyung.nodes.base import Column

    monkeypatch.delenv("MOYUNG_RUN_SKIP_INFER", raising=False)
    f = tmp_path / "c.csv"
    f.write_text("qty\n1\n")
    monkeypatch.setattr(engine, "infer", lambda n, ins: (Column("qty", "VARCHAR"),))
    rep = engine.run(_spec(1), {"c": str(f)}, tmp_path / "o")
    assert rep.status == "failed" and "this is a bug in the node" in rep.issues[0].message
