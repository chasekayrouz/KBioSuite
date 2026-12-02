"""Scoped exports, direct-formatter parity, and bounded memory on a single large hit."""

import csv
import hashlib
import json
import resource
import subprocess
import sys
import xml.etree.ElementTree as ET
from functools import partial
from itertools import repeat
from pathlib import Path
from types import SimpleNamespace

import pytest

from kblast.local.exports import csv_stream, export, field_value, format_number, score_color
from kblast.local.models import (
    Cancellation,
    Cancelled,
    DelimitedOptions,
    ExportField,
    ExportFormat,
    LocalError,
    OutputMode,
    Program,
    ResultScope,
    Role,
    RowSemantics,
)
from kblast.local.process import CommandRunner
from kblast.local.results import ResultIndex, tabular_format
from kblast.local.sequences import TextWriter
from kblast.local.workspace import Workspace

from . import synthetic
from .test_results import RESULT_ROWS, results_build, results_dataset, results_table

HOSTILE = """duplicate full subject, "name" <script>untrusted</script> & 'end'"""


def results_current(ws, q, s, mode, path, program=Program.BLASTP):
    # The search package owns the result lifetime and the path-free argument list.
    details = SimpleNamespace(
        program=program,
        version=f"{program} 2.17.0+",
        task=program.value,
        started="2026-11-25T12:00:00Z",
        report_arguments=lambda: ["-evalue", "1e-8", "-max_target_seqs", "500"],
    )
    return SimpleNamespace(
        workspace=ws,
        query=q,
        subject=s,
        mode=mode,
        details=details,
        archive=ws.path / "result.asn",
        index=partial(ResultIndex, path, q, s),
    )


def results_export(result, engine, format, path, scope=None, options=None):
    export(
        result,
        engine,
        format,
        path,
        scope or ResultScope(),
        options or DelimitedOptions(),
        Cancellation(),
    )


def test_csv_quoting_numeric_order_and_field_validation(tmp_path):
    opts = DelimitedOptions(fields=(ExportField.SUBJECT_NAME, ExportField.QUERY_NAME))
    assert opts.row(['a,"b"', "line\nnext"]) == '"a,""b""","line\nnext"\r\n'
    assert opts.row(["\r\n", 'x"y']) == '"\r\n","x""y"\r\n'
    for value, expected in [
        (50, "50.0"),
        (98.5, "98.5"),
        (1e-10, "1e-10"),
        (1e-5, "1e-05"),
        (1e16, "1e+16"),
        (0.0001, "0.0001"),
        (-0.0, "-0.0"),
    ]:
        assert format_number(value) == expected
    q = results_dataset(tmp_path, Role.QUERY, [('query, "quoted"', "A" * 100)])
    s = results_dataset(tmp_path, Role.DATABASE, [(HOSTILE, "A" * 100)])
    tsv = results_table(tmp_path, RESULT_ROWS)
    path = results_build(tmp_path, q, s, tsv)
    with Workspace(tmp_path / "jobs") as ws:
        result = results_current(ws, q, s, OutputMode.TABLE, path)
        out = tmp_path / "out.csv"
        results_export(result, None, ExportFormat.CSV, out, options=opts)
        records = out.read_bytes().decode().splitlines(keepends=True)
        assert records == [opts.header, opts.row([HOSTILE, 'query, "quoted"'])]
        for fields in [(ExportField.QUERY_START,), (ExportField.QUERY_NAME,) * 2, ()]:
            bad = DelimitedOptions(fields=fields)
            with pytest.raises(LocalError, match="distinct export fields"):
                csv_stream(tsv, q, s, bad, out, ws, Cancellation())
            with pytest.raises(LocalError, match="distinct export fields"):
                results_export(result, None, ExportFormat.CSV, out, options=bad)
        seqs = DelimitedOptions(RowSemantics.HSPS, (ExportField.QUERY_SEQUENCE,))
        assert seqs.needs_sequences
        assert csv_stream(tsv, q, s, seqs, out, ws, Cancellation()) == 4
        assert out.read_bytes() == (seqs.header + "\r\n" * 4).encode()
        with result.index() as index:
            (hit,) = index.page(ResultScope())
            assert field_value(ExportField.QUERY_SEQUENCE, hit) == ""
        for fmt in (ExportFormat.TEXT, ExportFormat.XML):
            for scope in (
                ResultScope("kb1"),
                ResultScope(filter="k"),
                ResultScope(selected=frozenset()),
            ):
                with pytest.raises(LocalError, match="all recorded queries"):
                    results_export(result, None, fmt, out, scope)
        with pytest.raises(LocalError, match="graphical overview"):
            results_export(result, None, ExportFormat.SVG, out)
        assert out.read_bytes() == (seqs.header + "\r\n" * 4).encode()


@pytest.mark.parametrize("semantics", RowSemantics)
def test_zero_hits_and_all_delimited_fields(tmp_path, semantics):
    q = results_dataset(tmp_path, Role.QUERY)
    s = results_dataset(tmp_path, Role.DATABASE)
    opts = DelimitedOptions(semantics, tuple(reversed(DelimitedOptions.available(semantics))))
    out = tmp_path / "out.csv"
    with Workspace(tmp_path / "jobs") as ws:
        tsv = results_table(tmp_path, ["# comment", ""])
        assert csv_stream(tsv, q, s, opts, out, ws, Cancellation()) == 0
        assert out.read_bytes() == opts.header.encode()
        zero = results_build(ws.path, q, s, tsv)
        with ResultIndex(zero, q, s) as index:
            assert index.hit_count == index.hsp_count == 0
            assert index.query_page()["rows"][0]["hit_count"] == 0
        rows = [row + "\tAC-G\tA-TG" for row in RESULT_ROWS]
        tsv = results_table(tmp_path, rows)
        path = results_build(tmp_path, q, s, tsv, True)
        result = results_current(ws, q, s, OutputMode.ALIGNMENTS, path)
        assert csv_stream(tsv, q, s, opts, out, ws, Cancellation()) == (
            1 if semantics is RowSemantics.HITS else 4
        )
        direct = list(csv.reader(out.read_text().splitlines()))
        results_export(result, None, ExportFormat.TSV, out, options=opts)
        with out.open(newline="") as handle:
            indexed = list(csv.reader(handle, delimiter="\t"))
        assert indexed[0] == direct[0] == [f.value for f in opts.fields]
        assert sorted(indexed[1:]) == sorted(direct[1:])
        for fmt in (ExportFormat.CSV, ExportFormat.TSV):
            results_export(result, None, fmt, out, ResultScope(selected=frozenset()), opts)
            assert out.read_bytes() == opts.with_delimiter(fmt.delimiter).header.encode()


def test_svg_html_escape_names_and_show_all_scoped_hsps(tmp_path):
    q = results_dataset(
        tmp_path, Role.QUERY, [(HOSTILE + "\x01", "A" * 100), ("no hits", "G" * 80)]
    )
    s = results_dataset(tmp_path, Role.DATABASE, [(HOSTILE, "A" * 100), ("omit", "C" * 80)])
    rows = []
    for bits in [39.9, 40, 49.5, 50, 80, 200]:
        fields = RESULT_ROWS[0].split("\t")
        fields[4] = str(bits)
        rows.append("\t".join(fields) + "\tACTG\tAC-G")
    rows.append(rows[0].replace("kb1\tkb1", "kb1\tkb2"))
    tsv = results_table(tmp_path, rows)
    path = results_build(tmp_path, q, s, tsv, True)
    legend = "gray <40, blue 40–<50, green 50–<80, purple 80–<200, red ≥200"
    with Workspace(tmp_path / "jobs") as ws:
        for mode in (OutputMode.TABLE, OutputMode.ALIGNMENTS, OutputMode.OVERVIEW):
            result = results_current(ws, q, s, mode, path)
            out = tmp_path / "report.html"
            scope = ResultScope(filter="DUPLICATE", selected=frozenset({1, 2}))
            results_export(result, None, ExportFormat.HTML, out, scope)
            html = out.read_text()
            assert html.count("<section>") == 2 and "no hits" in html
            assert html.count("HSP: ") == (6 if mode.has_alignments else 0)
            assert html.count("<svg ") == (2 if mode is OutputMode.OVERVIEW else 0)
            assert html.count(legend.replace("<", "&lt;")) == html.count("<svg ")
            assert "<title>Kblast Local BLAST report</title>" in html
            assert "&lt;script&gt;untrusted&lt;/script&gt;" in html
            assert "default-src 'none'" in html
            assert all(
                text not in html for text in ("<script", "src=", "href=", "omit", str(tmp_path))
            )
        out = tmp_path / "report.svg"
        results_export(result, None, ExportFormat.SVG, out, scope)
        root = ET.parse(out).getroot()
        svg = "{http://www.w3.org/2000/svg}"
        assert len(list(root.iter(svg + "svg"))) == 3
        assert HOSTILE + "␁" in "".join(root.itertext())
        assert "".join(root.itertext()).count(legend) == 2
        bars = [r for r in root.iter(svg + "rect") if r.attrib.get("height") == "10"]
        assert [r.attrib["fill"] for r in bars] == [
            "#c83942",
            "#a446b0",
            "#269c66",
            "#347bc4",
            "#347bc4",
            "#747b88",
        ]
        assert all(HOSTILE in r.findtext(svg + "title") for r in bars)
        assert score_color(199.99) == "#a446b0"
        assert score_color(79.99) == "#269c66" and score_color(49.99) == "#347bc4"


@pytest.mark.parametrize("stream", [False, True])
def test_mid_export_cancel_preserves_destination(tmp_path, monkeypatch, stream):
    q = results_dataset(tmp_path, Role.QUERY)
    s = results_dataset(tmp_path, Role.DATABASE)
    tsv = results_table(tmp_path, RESULT_ROWS * 8)
    path = results_build(tmp_path, q, s, tsv)
    out = tmp_path / "results.csv"
    out.write_bytes(b"prior published export")
    cancel = Cancellation()
    calls = 0
    write = TextWriter.write

    def results_cancel_after_write(writer, text):
        nonlocal calls
        write(writer, text)
        calls += 1
        if calls == 5:
            cancel.cancel()

    monkeypatch.setattr(TextWriter, "write", results_cancel_after_write)
    with Workspace(tmp_path / "jobs") as ws:
        result = results_current(ws, q, s, OutputMode.TABLE, path)
        opts = DelimitedOptions(RowSemantics.HSPS)
        with pytest.raises(Cancelled):
            if stream:
                csv_stream(tsv, q, s, opts, out, ws, cancel)
            else:
                export(result, None, ExportFormat.CSV, out, ResultScope(), opts, cancel)
        assert calls == 5
        assert out.read_bytes() == b"prior published export"
        assert not list(tmp_path.glob("*.partial"))


def results_rss(root):
    q = results_dataset(root, Role.QUERY)
    s = results_dataset(root, Role.DATABASE)
    tsv = results_table(root, repeat(RESULT_ROWS[0], 200_000))
    opts = DelimitedOptions(fields=(ExportField.HSP_COUNT, ExportField.COVERAGE))
    out = root / "many.csv"
    with Workspace(root / "jobs") as ws:

        def results_peak():
            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            return rss if sys.platform == "darwin" else rss * 1024

        before = results_peak()
        assert csv_stream(tsv, q, s, opts, out, ws, Cancellation()) == 1
        after = results_peak()
        assert not list(ws.path.rglob("*.sqlite"))
        assert out.read_bytes() == (opts.header + "200000,40.0\r\n").encode()
        print(json.dumps({"before": before, "after": after, "growth": after - before}))


def test_one_pair_200000_hsps_bounded_rss(tmp_path, record_property):
    script = (
        "from pathlib import Path; import sys; from local.test_exports import results_rss; "
        "results_rss(Path(sys.argv[1]))"
    )
    run = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        check=True,
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
    )
    peak = json.loads(run.stdout)
    print(f"200,000 HSPs, peak RSS bytes {peak}")
    record_property("peak_rss_bytes", peak["after"])
    record_property("rss_growth_bytes", peak["growth"])
    record_property("hsp_rows", 200_000)
    assert peak["growth"] < 32 * 1024**2


def results_search(ws, program, subjects, blast_bin, supervisor):
    protein, dna = synthetic.fixture_protein(), synthetic.fixture_dna()
    assert hashlib.sha256(protein.encode()).hexdigest() == (
        "0f89c2978d0e01ece198749e292382c1a06a59b6ca69c24dfc87aecd6e53ca6f"
    )
    assert hashlib.sha256(dna.encode()).hexdigest() == (
        "bb69577c4df2494821eb5e4fa53b3a0cdb8b53b7d71e85744c9a1b9f37af1f80"
    )
    queries = (
        [('query, "full name"', protein), ("no hits", "P" * 90)]
        if program.query.db_type == "prot"
        else [
            ("query frame 2", dna),
            ("reverse query", synthetic.reverse(dna)),
            ("no hits", "A" * 200),
        ]
    )
    records = [
        (
            HOSTILE,
            protein
            if program.subject.db_type == "prot"
            else (dna if i % 2 == 0 else synthetic.reverse(dna)),
        )
        for i in range(subjects)
    ]
    q = results_dataset(ws.path, Role.QUERY, queries, program.query)
    s = results_dataset(ws.path, Role.DATABASE, records, program.subject)
    runner = CommandRunner(supervisor)
    cancel = Cancellation()
    runner.run(
        blast_bin / "makeblastdb",
        [
            "-in",
            "data/sequences.fa",
            "-parse_seqids",
            "-dbtype",
            program.subject.db_type,
            "-out",
            "data/db",
            "-title",
            "Generated test data",
        ],
        workspace=ws,
        cancel=cancel,
        directory_alias=s.directory,
    )
    (ws.path / "subject-db").symlink_to(s.directory, target_is_directory=True)
    args = [
        "-query",
        str(q.fasta),
        "-db",
        "subject-db/db",
        "-evalue",
        "1e-8",
        "-max_target_seqs",
        "500",
    ]

    def results_run(tool, args):
        return runner.run(blast_bin / tool, args, workspace=ws, cancel=cancel)

    def results_validate(dataset):
        assert dataset == s
        suffix = ".pin" if program.subject.db_type == "prot" else ".nin"
        assert s.database.with_suffix(suffix).stat().st_size > 0

    results_run(program.value, [*args, "-outfmt", "11", "-out", "result.asn"])
    engine = SimpleNamespace(
        runner=runner,
        tools=SimpleNamespace(executable=blast_bin.joinpath),
        validate_database=results_validate,
    )
    return q, s, engine, args, results_run


def results_index_archive(ws, q, s, mode, run):
    out = ws.path / f"{mode}.tsv"
    run(
        "blast_formatter",
        [
            "-archive",
            "result.asn",
            "-outfmt",
            tabular_format(mode.has_alignments),
            "-max_target_seqs",
            "500",
            "-out",
            str(out),
        ],
    )
    index_path = ws.path / f"{mode}.sqlite"
    with ResultIndex(index_path, q, s, create=True) as index:
        index.ingest(out, mode.has_alignments, Cancellation())
    return index_path


@pytest.mark.parametrize("program", Program)
def test_all_five_programs_match_every_direct_cli_field(tmp_path, blast_bin, supervisor, program):
    with Workspace(tmp_path / 'Jobs with "spaces"') as ws:
        q, s, engine, args, run = results_search(ws, program, 2, blast_bin, supervisor)
        mode = OutputMode.ALIGNMENTS
        path = results_index_archive(ws, q, s, mode, run)
        cli = ws.path / "direct.tsv"
        run(program.value, [*args, "-outfmt", tabular_format(True), "-out", str(cli)])
        with ResultIndex(path, q, s) as index:
            hits = list(index.each_hit(ResultScope()))
            hsps = sorted(
                (h for hit in hits for h in index.each_hsp(hit.query_id, hit.subject_id)),
                key=lambda h: h.id,
            )
            direct = [line.split("\t") for line in cli.read_text().splitlines()]
            assert len(hsps) == index.hsp_count == len(direct) > 0
            for i, (h, fields) in enumerate(zip(hsps, direct, strict=True), 1):
                assert [h.id, h.query_id, h.subject_id] == [
                    i,
                    *(s.removeprefix("lcl|") for s in fields[:2]),
                ]
                assert [h.query_length, h.subject_length] == list(map(int, fields[2:4]))
                assert [h.bit_score, h.raw_score, h.evalue, h.identity] == list(
                    map(float, fields[4:8])
                )
                assert [
                    h.length,
                    h.gaps,
                    h.query_start,
                    h.query_end,
                    h.subject_start,
                    h.subject_end,
                    h.query_frame,
                    h.subject_frame,
                    h.identities,
                    h.positives,
                ] == list(map(int, fields[8:18]))
                assert [h.query_sequence, h.subject_sequence] == fields[18:20]
            assert index.hit_page("kb1")["total"] == 2
            assert index.query_page()["rows"][-1]["hit_count"] == 0
            if program.query_step == 3:
                assert abs(index.hit_page("kb1")["rows"][0]["best"]["query_frame"]) == 2
            if program.subject.db_type == "nucl":
                assert any(h.subject_end < h.subject_start for h in hsps)
        result = results_current(ws, q, s, mode, path, program)
        pairwise, oracle = tmp_path / "pairwise.txt", ws.path / "pairwise-direct.txt"
        results_export(result, engine, ExportFormat.TEXT, pairwise)
        run(
            "blast_formatter",
            [
                "-archive",
                "result.asn",
                "-outfmt",
                "0",
                "-out",
                str(oracle),
                "-num_descriptions",
                "2",
                "-num_alignments",
                "2",
            ],
        )
        assert pairwise.read_bytes() == oracle.read_bytes()
        xml = tmp_path / "standard.xml"
        results_export(result, engine, ExportFormat.XML, xml)
        assert ET.parse(xml).getroot().tag == "Blast" + "Output"
        assert len(ET.parse(xml).findall(".//Hit")) == len(hits)
        if program.subject.db_type == "nucl":
            scope = ResultScope("kb1", selected=frozenset({1}))
            out = tmp_path / "full.fa"
            results_export(result, engine, ExportFormat.FASTA, out, scope)
            lines = out.read_text().splitlines()
            assert lines[0] == ">" + HOSTILE
            assert "".join(lines[1:]) == synthetic.fixture_dna()
            assert all(len(line) <= 80 for line in lines[1:])


def test_modes_complete_exports_and_real_stream_parity(tmp_path, blast_bin, supervisor):
    with Workspace(tmp_path / "jobs") as ws:
        q, s, engine, args, run = results_search(ws, Program.BLASTP, 125, blast_bin, supervisor)
        opts = DelimitedOptions(
            fields=(
                ExportField.SUBJECT_NAME,
                ExportField.QUERY_NAME,
                ExportField.HSP_COUNT,
                ExportField.COVERAGE,
            )
        )
        for mode in (OutputMode.TABLE, OutputMode.ALIGNMENTS, OutputMode.OVERVIEW):
            path = results_index_archive(ws, q, s, mode, run)
            result = results_current(ws, q, s, mode, path)
            with result.index() as index:
                assert index.hit_count == 125
                assert len(index.hit_page("kb1")["rows"]) == 50
                assert index.sequence_fields_present() == mode.has_alignments
            for fmt in ExportFormat:
                if fmt is ExportFormat.SVG and mode is not OutputMode.OVERVIEW:
                    continue
                destination = tmp_path / f"{mode}.{fmt.extension}"
                results_export(result, engine, fmt, destination, options=opts)
                text = destination.read_text()
                if fmt.delimited:
                    with destination.open(newline="") as handle:
                        fields, *records = csv.reader(handle, delimiter=fmt.delimiter)
                    assert fields == [f.value for f in opts.fields]
                    assert records == [[HOSTILE, 'query, "full name"', "1", "100.0"]] * 125
                    assert destination.read_bytes().count(b"\r\n") == 126
                elif fmt is ExportFormat.XML:
                    assert len(ET.parse(destination).findall(".//Hit")) == 125
                elif fmt is ExportFormat.TEXT:
                    assert all(t in text for t in ("BLASTP", "Query=", "full name"))
                elif fmt is ExportFormat.FASTA:
                    assert text.count(">" + HOSTILE + "\n") == 125
                    assert text.count(synthetic.fixture_protein()[:80]) == 125
                elif fmt is ExportFormat.HTML:
                    assert "no hits" in text and str(ws.path) not in text
                    assert text.count("<tr><td>") == 125
                    assert ("HSP: " in text) == mode.has_alignments
                    assert ("<svg " in text) == (mode is OutputMode.OVERVIEW)
                elif fmt is ExportFormat.SVG:
                    assert text.count("all reported HSP spans") == 2

            seqs = DelimitedOptions(
                RowSemantics.HSPS,
                (
                    ExportField.QUERY_SEQUENCE,
                    ExportField.SUBJECT_SEQUENCE,
                    ExportField.QUERY_FRAME,
                    ExportField.QUERY_START,
                ),
            )
            detail = tmp_path / "details.csv"
            before = set(ws.path.glob("*/export-alignments.*"))
            results_export(
                result,
                engine,
                ExportFormat.CSV,
                detail,
                ResultScope("kb1", selected=frozenset({1})),
                seqs,
            )
            assert before == set(ws.path.glob("*/export-alignments.*"))
            with detail.open(newline="") as handle:
                header, entry = csv.reader(handle)
            assert header == [f.value for f in seqs.fields]
            assert entry == [synthetic.fixture_protein(), synthetic.fixture_protein(), "1", "1"]

        direct, out = ws.path / "direct.tsv", tmp_path / "stream.csv"
        run("blastp", [*args, "-outfmt", tabular_format(False), "-out", str(direct)])
        assert csv_stream(direct, q, s, opts, out, ws, Cancellation()) == 125
        assert sorted(out.read_bytes().splitlines()) == sorted(
            (tmp_path / "table.csv").read_bytes().splitlines()
        )
        zero = results_dataset(tmp_path, Role.QUERY, [("no hit", "P" * 80)])
        args[1] = str(zero.fasta)
        run("blastp", [*args, "-outfmt", tabular_format(False), "-out", str(direct)])
        assert csv_stream(direct, zero, s, opts, out, ws, Cancellation()) == 0
        assert out.read_bytes() == opts.header.encode()


def test_selected_exports_across_pages_filter_and_unique_full_subjects(tmp_path):
    seq = "ACDE" * 25
    q = results_dataset(tmp_path, Role.QUERY, [("q1", seq), ("q2", seq)])
    s = results_dataset(
        tmp_path, Role.DATABASE, [(f"Group{i % 2} subj {i:03}", seq) for i in range(125)]
    )
    rows = [
        RESULT_ROWS[0].replace("kb1\tkb1", f"{qid}\tkb{i + 1}")
        for qid in ("kb1", "kb2")
        for i in range(125)
    ]
    path = results_build(tmp_path, q, s, results_table(tmp_path, rows))
    with Workspace(tmp_path / "jobs") as ws:
        result = results_current(ws, q, s, OutputMode.TABLE, path)
        with result.index() as index:
            picks = [
                index.hit_page("kb1", offset=x)["rows"][i] for x, i in ((0, 0), (50, 1), (100, 0))
            ]
            duplicate = index.hit_page("kb2", offset=0)["rows"][0]
        scope = ResultScope(
            filter="gRoUp0", selected=frozenset(h["id"] for h in [*picks, duplicate])
        )
        opts = DelimitedOptions(fields=(ExportField.QUERY_ID, ExportField.SUBJECT_NAME))
        csv_path, fasta = tmp_path / "selected.csv", tmp_path / "selected.fa"
        results_export(result, None, ExportFormat.CSV, csv_path, scope, opts)
        expected = [
            (h["query_id"], h["subject_name"])
            for h in [*picks, duplicate]
            if h["subject_name"].startswith("Group0")
        ]
        assert 1 < len(expected) < 4
        with csv_path.open(newline="") as handle:
            assert list(csv.reader(handle))[1:] == [list(row) for row in expected]
        results_export(result, None, ExportFormat.FASTA, fasta, scope)
        assert fasta.read_text().splitlines() == [
            line
            for name in sorted({name for _, name in expected})
            for line in [">" + name, seq[:80], seq[80:]]
        ]


def test_formatter_failure_preserves_existing_destination_and_removes_detail_files(tmp_path):
    q = results_dataset(tmp_path, Role.QUERY)
    s = results_dataset(tmp_path, Role.DATABASE)
    path = results_build(tmp_path, q, s, results_table(tmp_path, RESULT_ROWS))
    with Workspace(tmp_path / "jobs") as ws:
        result = results_current(ws, q, s, OutputMode.TABLE, path)

        def results_fail(executable, args, *, workspace, cancel):
            assert executable.name == "blast_formatter" and workspace is ws
            Path(args[args.index("-out") + 1]).write_text("incomplete formatter output")
            raise LocalError("formatter failed")

        engine = SimpleNamespace(
            runner=SimpleNamespace(run=results_fail),
            tools=SimpleNamespace(executable=ws.path.joinpath),
            validate_database=lambda dataset: None,
        )
        opts = DelimitedOptions(RowSemantics.HSPS, (ExportField.QUERY_SEQUENCE,))
        out = tmp_path / "existing"
        out.write_bytes(b"prior")
        for fmt in (ExportFormat.CSV, ExportFormat.XML, ExportFormat.TEXT):
            with pytest.raises(LocalError, match="formatter failed"):
                results_export(result, engine, fmt, out, options=opts)
            assert out.read_bytes() == b"prior"
            assert not list(ws.path.rglob("export-alignments.*"))
            assert not list(tmp_path.glob("*.partial"))


@pytest.mark.parametrize("level", RowSemantics)
def test_export_input_query_order_table_ties_and_totals(tmp_path, level):
    q = results_dataset(tmp_path, Role.QUERY, [("same", "MK")] * 12)
    s = results_dataset(tmp_path, Role.DATABASE, [("same", "MK")] * 12)
    opts = DelimitedOptions(level)
    assert opts.fields[:4] == (
        ExportField.QUERY_NAME, ExportField.QUERY_ID, ExportField.SUBJECT_NAME, ExportField.SUBJECT_ID,
    )
    fields = list(opts.fields)
    if level is RowSemantics.HITS:
        fields.append(ExportField.TOTAL_BIT_SCORE)
    opts = DelimitedOptions(level, tuple(fields))
    rows = []
    for qid, sid, scores in [(2, 2, [0.1, 0.2]), (2, 10, [0.2]), (12, 1, [50])]:
        for bits in scores:
            cells = RESULT_ROWS[0].split("\t")
            cells[:2] = [f"kb{qid}", f"kb{sid}"]
            cells[4] = str(bits)
            rows.append("\t".join(cells))
    tabular = results_table(tmp_path, rows)
    with Workspace(tmp_path / "jobs") as ws:
        path = results_build(ws.path, q, s, tabular)
        result = results_current(ws, q, s, OutputMode.TABLE, path)
        direct, exported = tmp_path / "stream", tmp_path / "indexed"
        csv_stream(tabular, q, s, opts, direct, ws, Cancellation())
        results_export(result, None, ExportFormat.CSV, exported, options=opts)
        assert direct.read_bytes() == exported.read_bytes()
        with direct.open(newline="") as handle:
            data = list(csv.DictReader(handle))
        assert [(row["query_id"], row["subject_id"]) for row in data] == (
            [("kb2", "kb10"), ("kb2", "kb2")] +
            ([("kb2", "kb2")] if level is RowSemantics.HSPS else []) + [("kb12", "kb1")]
        )
        if level is RowSemantics.HITS:
            assert data[1]["total_hsp_bit_score"] == "0.3"
        else:
            assert [row["hsp_bit_score"] for row in data] == ["0.2", "0.2", "0.1", "50.0"]
