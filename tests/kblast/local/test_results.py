"""Result indexing, query navigation, and viewer payloads over generated fixtures."""

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from kblast.local.exports import csv_stream
from kblast.local.models import (
    Cancellation,
    Cancelled,
    DelimitedOptions,
    HitSort,
    LocalError,
    Molecule,
    NameTemplate,
    NotFound,
    PasteInput,
    Program,
    ResultScope,
    Role,
)
from kblast.local.results import ResultIndex, parse_hsp
from kblast.local.sequences import import_input
from kblast.local.workspace import Workspace

RESULT_ROWS = (
    "kb1\tkb1\t100\t100\t50\t110\t1e-10\t80\t40\t2\t1\t40\t5\t44\t0\t0\t32\t35",
    "kb1\tkb1\t100\t100\t50\t111\t1e-12\t90\t31\t1\t30\t60\t30\t60\t0\t0\t28\t29",
    "kb1\tkb1\t100\t100\t40\t95\t1e-20\t70\t21\t0\t90\t70\t1\t21\t-1\t1\t15\t18",
    "kb1\tkb1\t100\t100\t50\t112\t1e-12\t95\t31\t3\t30\t60\t30\t60\t0\t0\t29\t30",
)


def results_dataset(root, role, records=None, molecule=Molecule.PROTEIN):
    if records is None:
        records = [("q1" if role is Role.QUERY else "s1", "A" * 100)]
    paste = "\n".join(f">{name}\n{seq}" for name, seq in records)
    return import_input(
        PasteInput(paste),
        molecule,
        role,
        NameTemplate.default(molecule),
        root / role.value,
        Cancellation(),
    )


def results_table(root, rows):
    path = root / "engine.tsv"
    with path.open("w", encoding="utf-8") as file:
        for row in rows:
            file.write(row + "\n")
    return path


def results_build(root, query, subject, tabular, alignments=False):
    path = root / "results.sqlite"
    with ResultIndex(path, query, subject, create=True) as index:
        index.ingest(tabular, alignments, Cancellation())
    return path


def results_wire(name):
    examples = Path(__file__).with_name("wire_examples.json")
    return json.loads(examples.read_text())["responses"][f"result_{name}"]["body"]


def test_aggregation_overlap_ties_and_stream_equivalence(tmp_path):
    q = results_dataset(tmp_path, Role.QUERY)
    s = results_dataset(tmp_path, Role.DATABASE)
    tsv = results_table(tmp_path, (row.replace("kb1", "lcl|kb1") for row in RESULT_ROWS))
    path = results_build(tmp_path, q, s, tsv)
    with ResultIndex(path, q, s) as index:
        (hit,) = index.page(ResultScope())
        assert (
            hit.coverage,
            hit.hsp_count,
            hit.max_bit_score,
            hit.min_evalue,
            hit.total_bit_score,
        ) == (81.0, 4, 50.0, 1e-20, 190.0)
        assert (hit.best.id, hit.best.identity, hit.best.length, hit.best.gaps) == (2, 90, 31, 1)
        assert [h.id for h in index.each_hsp("kb1", "kb1")] == [2, 4, 1, 3]
        assert index.count(ResultScope(filter="S1")) == 1
        assert index.count(ResultScope(selected=frozenset())) == 0
        assert not index.sequence_fields_present()
        with pytest.raises(LocalError, match="alignments"):
            index.alignment(1, Program.BLASTP)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            index._sql.execute("DELETE FROM hit")
    options = DelimitedOptions()
    out = tmp_path / "stream.csv"
    with Workspace(tmp_path / "jobs") as ws:
        assert csv_stream(tsv, q, s, options, out, ws, Cancellation()) == 1
    assert out.read_bytes() == (options.header + "q1,kb1,s1,kb1,50.0,1e-20,81.0,90.0,31,1,4\r\n").encode()


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        (0, "unknown", "round-trip"),
        (1, "lcl|missing", "round-trip"),
        (6, "1e9999", "invalid numeric"),
        (7, "nan", "invalid numeric"),
        (8, "2_0", "invalid numeric"),
        (18, "extra", "column count"),
    ],
)
def test_failed_ingest_rolls_back_and_can_retry(tmp_path, field, value, message):
    q = results_dataset(tmp_path, Role.QUERY)
    s = results_dataset(tmp_path, Role.DATABASE)
    invalid = RESULT_ROWS[0].split("\t")
    invalid[field : field + 1] = [value]
    tsv = results_table(tmp_path, [RESULT_ROWS[0], "\t".join(invalid)])
    with ResultIndex(tmp_path / "results.sqlite", q, s, create=True) as index:
        with pytest.raises(LocalError, match=message):
            index.ingest(tsv, False, Cancellation())
        assert (index.hit_count, index.hsp_count) == (0, 0)
        index.ingest(results_table(tmp_path, RESULT_ROWS), False, Cancellation())
        assert (index.hit_count, index.hsp_count) == (1, 4)


def test_cancel_during_ingest_and_interrupt_long_sql(tmp_path):
    q = results_dataset(tmp_path, Role.QUERY)
    s = results_dataset(tmp_path, Role.DATABASE)
    tsv = results_table(tmp_path, RESULT_ROWS * 100)
    cancel = Cancellation()
    with ResultIndex(tmp_path / "results.sqlite", q, s, create=True) as index:

        def results_cancel_insert(statement):
            if statement.startswith("INSERT INTO hsp"):
                cancel.cancel()

        index._sql.set_trace_callback(results_cancel_insert)
        with pytest.raises(Cancelled):
            index.ingest(tsv, False, cancel)
        assert index.hit_count == index.hsp_count == 0
        index._sql.set_trace_callback(None)
        cancel = Cancellation()
        timer = threading.Timer(0.02, cancel.cancel)
        timer.start()
        try:
            with pytest.raises(Cancelled), index.cancellable(cancel):
                index._sql.execute(
                    "WITH RECURSIVE counter(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM counter"
                    " WHERE n<100000000) SELECT sum(n) FROM counter"
                ).fetchone()
        finally:
            timer.cancel()
            timer.join()
        assert index.hit_count == 0


def test_query_hit_pages_selection_filter_and_subject_inspection(tmp_path):
    seq = "A" * 100
    q = results_dataset(tmp_path, Role.QUERY, [(f"query {n}", seq) for n in range(205)])
    s = results_dataset(
        tmp_path, Role.DATABASE, [(f"Group {n % 2} Subject {n:03}", seq) for n in range(125)]
    )
    rows = []
    for i in range(1, 126):
        fields = RESULT_ROWS[0].split("\t")
        fields[1], fields[4], fields[6], fields[7], fields[11] = (
            f"kb{i}",
            str(i + 20),
            str(i * 0.01),
            str((i * 3) % 100),
            str(i % 100 + 1),
        )
        rows.append("\t".join(fields))
    rows += [rows[0].replace("kb1\t", "kb2\t", 1)]
    tsv = results_table(tmp_path, reversed(rows))
    path = results_build(tmp_path, q, s, tsv)
    with ResultIndex(path, q, s) as index:
        queries = index.query_page()
        assert queries.keys() == results_wire("queries").keys()
        assert queries["total"] == 205
        assert len(queries["rows"]) == 200
        assert [r["hit_count"] for r in queries["rows"][:3]] == [125, 1, 0]
        assert len(index.query_page(offset=200)["rows"]) == 5
        assert index.query_page(filter="QUERY 204")["rows"][0]["hit_count"] == 0
        assert index.hit_page("kb205")["total"] == 0
        with pytest.raises(NotFound):
            index.hit_page("kb999")
        pages = [index.hit_page("kb1", offset=offset) for offset in (0, 50, 100)]
        assert [len(p["rows"]) for p in pages] == [50, 50, 25]
        assert pages[0].keys() == results_wire("hits").keys()
        first = pages[0]["rows"][0]
        assert first.keys() == results_wire("hits")["rows"][0].keys()
        assert first["best"].keys() == results_wire("hits")["rows"][0]["best"].keys()
        assert (first["subject_id"], pages[-1]["rows"][-1]["subject_id"]) == ("kb125", "kb1")
        chosen = [pages[i]["rows"][j] for i, j in ((0, 1), (1, 0), (2, -1))]
        scope = ResultScope("kb1", "gRoUp 0", frozenset(hit["id"] for hit in chosen))
        assert [hit.subject_id for hit in index.each_hit(scope)] == ["kb75", "kb1"]
        assert index.count(scope) == 2
        assert index.count(ResultScope(filter="%")) == 0
        assert index.count(ResultScope(filter="' OR 1=1 --")) == 0
        assert index.count(ResultScope(filter="kb125")) == 1
        assert len(list(index.selected_subjects(ResultScope()))) == 125
        assert index.count(ResultScope(selected=frozenset(range(1, 41001)))) == 126
        assert [hit.id for hit in index.each_hit(ResultScope(), HitSort.NAME)][:2] == [1, 126]
        for sort, key in [
            (HitSort.SCORE, lambda h: -h.max_bit_score),
            (HitSort.EVALUE, lambda h: h.min_evalue),
            (HitSort.IDENTITY, lambda h: -h.best.identity),
            (HitSort.COVERAGE, lambda h: -h.coverage),
            (HitSort.NAME, lambda h: h.subject_name.lower()),
        ]:
            hits = list(index.each_hit(ResultScope(), sort))
            assert hits == sorted(hits, key=lambda h: (key(h), h.id))
        inspected = index.inspect_subject(first["id"])
        assert inspected.keys() == results_wire("subject").keys()
        assert inspected["subject"]["provenance"]["originalHeader"] == "Group 0 Subject 124"
        with pytest.raises(NotFound):
            index.inspect_subject(10000)
        with pytest.raises(LocalError):
            index.hit_page("kb1", limit=51)
        with pytest.raises(LocalError):
            index.query_page(offset=-1)

    def results_thread_page():
        with ResultIndex(path, q, s) as index:
            return index.hit_page("kb1", offset=100)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(results_thread_page) for _ in range(2)]
        assert all(f.result() == pages[2] for f in futures)


@pytest.mark.parametrize(
    ("program", "qsign", "ssign"),
    [
        (Program.BLASTP, 1, 1),
        (Program.BLASTN, 1, -1),
        (Program.BLASTX, -1, 1),
        (Program.TBLASTN, 1, -1),
        (Program.TBLASTX, -1, 1),
    ],
)
def test_alignment_slice_boundaries(tmp_path, program, qsign, ssign):
    qalign, salign = "A" * 598 + "--GT", "-" + "A" * 598 + "-GT"
    qstep, sstep = qsign * program.query_step, ssign * program.subject_step
    qlen, slen = 600 * abs(qstep), 600 * abs(sstep)
    q = results_dataset(tmp_path, Role.QUERY, [("q", "A" * qlen)], program.query)
    s = results_dataset(tmp_path, Role.DATABASE, [("s", "A" * slen)], program.subject)
    qs, qe = (1, qlen) if qsign == 1 else (qlen, 1)
    ss, se = (1, slen) if ssign == 1 else (slen, 1)
    cols = [
        "kb1",
        "kb1",
        qlen,
        slen,
        100,
        200,
        0,
        90,
        602,
        2,
        qs,
        qe,
        ss,
        se,
        qsign,
        ssign,
        580,
        590,
        qalign,
        salign,
    ]
    row = "\t".join(map(str, cols))
    tsv = results_table(tmp_path, [row, row.replace("\t100\t200\t", "\t80\t100\t")])
    path = results_build(tmp_path, q, s, tsv, True)
    with ResultIndex(path, q, s) as index:
        assert index.sequence_fields_present()
        for requested, offset in [(0, 0), (599, 599), (600, 600), (9999, 601)]:
            packet = index.alignment(1, program, hsp_index=1, column=requested)
            assert packet.keys() == results_wire("alignment").keys()
            assert (packet["offset"], packet["total_columns"]) == (offset, 602)
            assert (packet["hsp_index"], packet["hsp_count"], packet["hsp"]["id"]) == (1, 2, 2)
            assert packet["hsp"]["query_sequence"] == qalign[offset : offset + 600]
            assert packet["hsp"]["subject_sequence"] == salign[offset : offset + 600]
            assert packet["query_step"] == qstep and packet["subject_step"] == sstep
            assert packet["query_cursor"] == qs + len(qalign[:offset].replace("-", "")) * qstep
            assert packet["subject_cursor"] == ss + len(salign[:offset].replace("-", "")) * sstep
        for rank, col in [(-1, 0), (2, 0), (0, -1)]:
            with pytest.raises(LocalError):
                index.alignment(1, program, rank, col)
        with pytest.raises(NotFound):
            index.alignment(12, program)


def test_stream_parser_integer_and_float_grammar():
    fields = RESULT_ROWS[0].split("\t")
    fields[2], fields[4] = "+00100", "0x1.9p5"
    hsp = parse_hsp("\t".join(fields), 29)
    assert (hsp.id, hsp.query_length, hsp.bit_score, hsp.query_sequence) == (29, 100, 50.0, None)
    fields[2] = "100.0"
    with pytest.raises(LocalError, match="Expected integer"):
        parse_hsp("\t".join(fields), 1)
    fields[17] = "1e9999"
    with pytest.raises(LocalError, match="Unexpected BLAST"):
        parse_hsp("\t".join(fields), 1)
    with pytest.raises(LocalError, match="Unexpected BLAST"):
        parse_hsp("bad", 1)


def test_index_binds_numeric_text_and_returns_sqlite_typed_values(tmp_path):
    q = results_dataset(tmp_path, Role.QUERY)
    s = results_dataset(tmp_path, Role.DATABASE)
    fields = RESULT_ROWS[0].split("\t")
    fields[4], fields[8], fields[9] = "0x1.9p5", "4.99", "+003"
    path = results_build(tmp_path, q, s, results_table(tmp_path, ["\t".join(fields)]))
    with ResultIndex(path, q, s) as index:
        assert index._sql.execute("SELECT bits,length,gaps FROM hsp").fetchone() == (
            "0x1.9p5",
            4.99,
            3,
        )
        (hit,) = index.page(ResultScope())
        assert (hit.max_bit_score, hit.best.length, hit.best.gaps) == (0.0, 4, 3)
        assert index.hsps("kb1", "kb1") == [hit.best]


def test_single_coordinate_reverse_strand_keeps_negative_step(tmp_path):
    q = results_dataset(tmp_path, Role.QUERY, molecule=Molecule.NUCLEOTIDE)
    s = results_dataset(tmp_path, Role.DATABASE, molecule=Molecule.NUCLEOTIDE)
    fields = RESULT_ROWS[0].split("\t")
    fields[8:18] = "1 0 1 1 5 5 1 -1 1 1".split()
    tsv = results_table(tmp_path, ["\t".join([*fields, "A", "A"])])
    path = results_build(tmp_path, q, s, tsv, alignments=True)
    with ResultIndex(path, q, s) as index:
        payload = index.alignment(1, Program.BLASTN)
        assert (payload["query_step"], payload["subject_step"]) == (1, -1)
