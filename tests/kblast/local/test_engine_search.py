"""Search/run details, direct CLI equivalence and cancellation of supervised operations."""

import csv
import ctypes
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from kblast.local import models as m
from kblast.local.process import CommandRunner
from kblast.local.results import parse_hsp, tabular_format
from kblast.local.session import LocalSession
from kblast.local.workspace import Workspace

from .test_process import alive, wait_for
from .test_session import session_local as session_local
from .test_session import session_real as session_real
from .test_session import session_request, session_run, session_wait


@pytest.mark.parametrize("program", m.Program)
def test_every_session_mode_matches_direct_cli(session_real, program, tmp_path):
    session = session_real
    req = session_request(program)
    req["query"]["save"] = {"name": "query"}
    req["subject"]["save"] = {"name": "subject"}
    req["settings"]["threads"] = 1
    initial = session_run(session, "search", req)
    result = session._result
    args = result.details.arguments
    assert args == [
        str(session.engine.tools.executable(program.value)),
        "-query",
        str(result.query.fasta),
        "-db",
        "subject-db/db",
        "-outfmt",
        "11",
        "-out",
        str(result.archive),
        *m.SearchSettings(evalue="1e-8", max_targets=23).arguments(
            program, session.engine.tools.supported(program)
        ),
    ]
    assert result.details.task == session.engine.tools.resolved_task(program)
    assert result.details.formatter_arguments[4:6] == ["-max_target_seqs", "23"]
    assert result.details.first_table_seconds >= result.details.engine_seconds > 0
    assert not any(str(session.root) in arg for arg in result.details.report_arguments())
    assert result.details.query.sequence_count == 2
    saved_q, saved_s = initial["result"]["pinned"]
    cli = tmp_path / "direct.tsv"
    search_args = [
        "-query",
        str(result.query.fasta),
        "-db",
        "subject-db/db",
        "-outfmt",
        tabular_format(True),
        "-out",
        str(cli),
        "-evalue",
        "1e-8",
        "-max_target_seqs",
        "23",
    ]
    if session.engine.tools.supports("num_threads", program):
        search_args.extend(["-num_threads", "1"])
    if program.has_strand:
        search_args.extend(["-strand", "both"])
    session.runner.run(
        session.engine.tools.executable(program.value),
        search_args,
        workspace=result.workspace,
        cancel=m.Cancellation(),
    )
    expected = [parse_hsp(line, i) for i, line in enumerate(cli.read_text().splitlines(), 1)]
    assert expected
    req.update(
        query={"input": {"kind": "saved", "id": saved_q}},
        subject={"input": {"kind": "saved", "id": saved_s}},
        discard_current=True,
    )
    for mode in (m.OutputMode.ALIGNMENTS, m.OutputMode.TABLE, m.OutputMode.OVERVIEW):
        if mode != m.OutputMode.ALIGNMENTS:
            req["mode"] = mode.value
            session_run(session, "search", req)
        result = session._result
        with result.index() as index:
            assert index.query_page()["rows"][1]["hit_count"] == 0
            actual = sorted(
                (
                    h
                    for hit in index.each_hit(m.ResultScope())
                    for h in index.each_hsp(hit.query_id, hit.subject_id)
                ),
                key=lambda h: h.id,
            )
        for got, direct in zip(actual, expected, strict=True):
            if mode.has_alignments:
                assert got == direct
            else:
                assert got.query_sequence is None
                assert got.to_json() == {
                    k: v
                    for k, v in direct.to_json().items()
                    if k not in ("query_sequence", "subject_sequence")
                }
    fields = [
        "query_id",
        "subject_id",
        "hsp_bit_score",
        "hsp_query_start",
        "hsp_subject_frame",
        "hsp_aligned_query",
        "hsp_aligned_subject",
    ]
    path = tmp_path / "direct.csv"
    req.update(mode="csv", csv_destination=str(path), csv={"semantics": "hsps", "fields": fields})
    completed = session_run(session, "search", req)
    assert completed["result"] is None
    assert completed["outcome"]["csv"]["rows"] == len(expected)
    with path.open(newline="") as handle:
        header, *rows = csv.reader(handle)
    assert header == fields
    assert sorted(rows) == sorted(
        [
            h.query_id,
            h.subject_id,
            str(h.bit_score),
            str(h.query_start),
            str(h.subject_frame),
            h.query_sequence,
            h.subject_sequence,
        ]
        for h in expected
    )
    assert not list((session.root / m.JOBS).iterdir())


@pytest.mark.parametrize(
    "target",
    [
        m.STAGE_IMPORTING_QUERIES,
        m.STAGE_SAVING_QUERIES,
        m.STAGE_IMPORTING_SUBJECTS,
        m.STAGE_BUILDING_DATABASE,
        m.STAGE_SAVING_DATABASE,
        "Running blastp",
        m.STAGE_FORMATTING_INDEX,
        m.STAGE_INDEXING_HITS,
        m.STAGE_WRITING_CSV,
    ],
)
def test_cancel_each_search_stage(session_real, tmp_path, target, monkeypatch):
    req = session_request()
    req["query"]["save"] = {"name": "queries"}
    req["subject"]["save"] = {"name": "subjects"}
    dest = tmp_path / "report.csv"
    dest.write_text("previous")
    if target == m.STAGE_WRITING_CSV:
        req.update(mode="csv", csv={}, csv_destination=str(dest))
    original = session_real._stage

    def stage(op, current):
        original(op, current)
        if current == target:
            assert session_real.cancel(op.id) and session_real.cancel(op.id)

    monkeypatch.setattr(session_real, "_stage", stage)
    snapshot = session_run(session_real, "search", req, "cancelled")
    saved = snapshot["outcome"]["saved"]
    listing = session_real.library_listing()["items"]
    assert {s["id"] for s in saved} == {s["id"] for s in listing}
    assert all(not item["in_use"] for item in listing)
    assert dest.read_text() == "previous"
    assert not list((session_real.root / m.JOBS).iterdir())


def test_hot_database_no_original_then_rebuild_and_late_failure(session_real, tmp_path):
    req = session_request()
    original = tmp_path / "source.fa"
    original.write_text(req["subject"]["input"]["text"])
    req["subject"] = {"input": {"kind": "files", "paths": [str(original)]}, "save": {"name": "db"}}
    first = session_run(session_real, "search", req)
    db = first["outcome"]["saved"][0]["id"]
    d = session_real.library.dataset(db)
    index = d.directory / "db.pin"
    receipt = (index.stat().st_mtime_ns, d.manifest_path.read_bytes())
    original.unlink()
    req.update(discard_current=True, subject={"input": {"kind": "saved", "id": db}})
    state = session_run(session_real, "search", req)
    assert state["result"]["hit_count"] == 1
    assert receipt == (index.stat().st_mtime_ns, d.manifest_path.read_bytes())
    assert not (session_real._result.workspace.path / "database").exists()
    session_wait(session_real, session_real.dismiss())
    index.unlink()
    assert "indices" in session_run(session_real, "search", req, "failed")["outcome"]["message"]
    session_run(session_real, "rebuild", {"id": db})
    assert session_run(session_real, "search", req)["result"]["hit_count"] == 1
    req["query"]["save"] = {"name": "retained"}
    req["settings"].update(matrix="PAM30", gap_open="999")
    failed = session_run(session_real, "search", req, "failed")
    assert failed["result"] is None and "blastp failed" in failed["outcome"]["message"]
    assert failed["outcome"]["saved"][0]["name"] == "retained"
    assert not list((session_real.root / m.JOBS).iterdir())


def test_supervisor_concurrent_group_creation(supervisor, tmp_path):
    def run(i):
        with Workspace(tmp_path / "jobs") as ws:
            # A child must see itself as its group leader before it gets to run any tool code.
            result = CommandRunner(supervisor).run(
                Path(sys.executable),
                ["-S", "-c", "import os; assert os.getpgrp() == os.getpid()"],
                workspace=ws,
                cancel=m.Cancellation(),
            )
            assert result.stderr.read_text() == ""

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(run, range(96)))


def session_owned_command(host_pid, tool):
    # Inspect only children of this host, fast enough to catch short real formatter runs.
    proc = ctypes.CDLL("/usr/lib/libproc.dylib")

    def children(pid):
        buffer = (ctypes.c_int * 64)()
        count = proc.proc_listchildpids(pid, buffer, ctypes.sizeof(buffer))
        return buffer[: max(0, count)]

    def executable(pid):
        path = ctypes.create_string_buffer(4096)
        if proc.proc_pidpath(pid, path, len(path)) > 0:
            return os.path.basename(path.value).decode()
        return None

    for helper in children(host_pid):
        if executable(helper) == "kblast-supervisor":
            for child in children(helper):
                if executable(child) == tool:
                    return helper, child
    return ()


def session_heavy(target):
    req = session_request()
    req["query"]["save"] = {"name": "kept"}
    req["query"]["input"]["text"] = (req["query"]["input"]["text"] + "\n") * (
        60 if target == "blastp" else 4
    )
    req["subject"]["input"]["text"] = (req["subject"]["input"]["text"] + "\n") * (
        15000 if target == "makeblastdb" else 1000
    )
    req["settings"]["max_targets"] = 1000
    return req


@pytest.mark.parametrize("target", ["makeblastdb", "blastp", "blast_formatter"])
def test_cancel_while_real_command_is_running(session_real, target):
    req = session_heavy(target)
    operation = session_real.start("search", req)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if pids := session_owned_command(os.getpid(), target):
            break
        time.sleep(0.002)
        assert session_real.snapshot()["operation"], session_real.snapshot()["outcome"]
    else:
        pytest.fail(f"Never saw {target} below the owned helper.")
    assert session_real.cancel(operation)
    assert (
        session_wait(session_real, operation, "cancelled")["outcome"]["saved"][0]["name"] == "kept"
    )
    assert not any(alive(pid) for pid in pids)
    assert not list((session_real.root / m.JOBS).iterdir())


def test_cancel_while_indexing_real_rows(session_real, monkeypatch):
    from kblast.local.results import ResultIndex

    ingest = ResultIndex.ingest
    observed = threading.Event()

    def observed_ingest(index, tabular, aligned, cancel):
        def inserted(sql):
            if sql.startswith("INSERT INTO hsp"):
                observed.set()
                session_real.cancel(session_real.snapshot()["operation"]["id"])

        index._sql.set_trace_callback(inserted)
        ingest(index, tabular, aligned, cancel)

    monkeypatch.setattr(ResultIndex, "ingest", observed_ingest)
    state = session_run(session_real, "search", session_request(), "cancelled")
    assert observed.is_set() and state["result"] is None
    assert not list((session_real.root / m.JOBS).iterdir())


def test_killed_browser_host_leaves_no_real_blast_child(
    blast_bin, supervisor, local_home, tmp_path
):
    import json
    import re
    from urllib.request import Request, urlopen

    command = [
        sys.executable,
        "-m",
        "kblast.app",
        "--browser",
        "--no-open",
        "--port",
        "0",
        "--local-dir",
        str(local_home),
        "--data-dir",
        str(tmp_path / "runs"),
    ]
    owner = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    try:
        url = owner.stdout.readline().strip().split()[-1]
        with urlopen(url, timeout=5) as response:
            token = re.search(r'name="kblast-token" content="([^"]+)"', response.read().decode())[1]

        def api(path, data=None):
            req = Request(
                url + "/api/local/" + path,
                headers={"X-Kblast-Token": token, "Content-Type": "application/json"},
                data=json.dumps(data).encode() if data is not None else None,
            )
            with urlopen(req, timeout=5) as response:
                return json.load(response)

        api("toolchain/folder", {"path": str(blast_bin)})
        wait_for(lambda: api("status")["can_run"], timeout=20)
        api("search", session_heavy("blastp"))
        pids = []

        def launched():
            pids[:] = session_owned_command(owner.pid, "blastp")
            return pids

        wait_for(launched, timeout=30)
        owner.kill()
        owner.wait(timeout=5)
        wait_for(lambda: not any(alive(pid) for pid in pids), timeout=6)
        recovered = LocalSession(local_home)
        try:
            assert not list((local_home / m.JOBS).iterdir())
            assert not list((local_home / m.STAGING).iterdir())
            assert [item["name"] for item in recovered.library_listing()["items"]] == ["kept"]
        finally:
            recovered.shutdown()
    finally:
        owner.kill()
        owner.wait(timeout=5)
        owner.stdout.close()


def test_direct_csv_zero_hits_never_builds_an_archive_or_result_index(
    session_real, tmp_path, monkeypatch
):
    from kblast.local import engine as engine_module

    req = session_request()
    req["query"]["input"]["text"] = ">absent\n" + "P" * 90
    path = tmp_path / "header.csv"
    req.update(mode="csv", csv={}, csv_destination=str(path))
    seen = []
    original = session_real.runner.run

    def run(tool, args, **kwargs):
        assert tool.name != "blast_formatter"
        if tool.name == "blastp":
            seen.append(args[args.index("-outfmt") + 1])
        return original(tool, args, **kwargs)

    monkeypatch.setattr(session_real.runner, "run", run)
    monkeypatch.setattr(
        engine_module, "ResultIndex", lambda *a, **kw: pytest.fail("CSV built an index")
    )
    state = session_run(session_real, "search", req)
    assert seen == [tabular_format(False)]
    assert state["result"] is None and state["outcome"]["csv"]["rows"] == 0
    assert (
        state["outcome"]["message"]
        == "CSV complete · 0 rows (header only). No interactive result was kept."
    )
    assert len(path.read_text().splitlines()) == 1
    assert not list((session_real.root / m.JOBS).iterdir())


def test_successful_search_command_with_reader_repair_is_rejected(session_real, monkeypatch):
    req = session_request()
    req["query"]["save"] = {"name": "kept"}
    run = session_real.runner.run

    def inject_warning(tool, args, **kwargs):
        result = run(tool, args, **kwargs)
        if tool.name == "blastp":
            result.stderr.write_bytes(b"warning\n" * 4000 + b"FASTA-Reader: replaced a residue")
        return result

    monkeypatch.setattr(session_real.runner, "run", inject_warning)
    state = session_run(session_real, "search", req, "failed")
    assert "FASTA-Reader" in state["outcome"]["message"] and state["result"] is None
    assert state["outcome"]["saved"][0]["name"] == "kept"
    assert not list((session_real.root / m.JOBS).iterdir())


@pytest.mark.parametrize("program", [m.Program.BLASTP, m.Program.BLASTN])
def test_canonical_alphabets_and_internal_stops_through_real_blast(session_real, program):
    from . import synthetic

    flank = synthetic.fixture_protein()
    middle = "BJOUXZ*"
    if program is m.Program.BLASTN:
        flank = synthetic.coding(flank)
        middle = "URYSWKMBDHVN"
    sequence = flank + middle + flank
    formatted = f">alphabet\n1 {flank.lower()}- .\n{middle.lower()}\t{flank} 999\n"
    side = {"input": {"kind": "paste", "text": formatted}}
    state = session_run(
        session_real, "search", {"program": program.value, "query": side, "subject": side}
    )
    rid = state["result"]["id"]
    for role in ("query", "subject"):
        assert session_real.result_sequence(rid, role, "kb1", True)["residues"] == sequence
    with session_real._result.index() as index:
        hsps = list(index.each_hsp("kb1", "kb1"))
    aligned_middle = middle if program is m.Program.BLASTP else middle.replace("U", "T")
    assert any(aligned_middle in h.query_sequence for h in hsps)
    assert any(h.query_start == 1 and h.query_end == len(sequence) for h in hsps)


def test_cancel_during_csv_writing_preserves_previous_file(session_real, tmp_path, monkeypatch):
    from kblast.local.sequences import TextWriter

    path = tmp_path / "completed.csv"
    path.write_text("previous CSV")
    req = session_request()
    req.update(mode="csv", csv={}, csv_destination=str(path))
    written = threading.Event()
    write = TextWriter.write

    def cancel_csv(writer, text):
        write(writer, text)
        op = session_real.snapshot()["operation"]
        if op and op["stage"] == m.STAGE_WRITING_CSV:
            written.set()
            assert session_real.cancel(op["id"])

    monkeypatch.setattr(TextWriter, "write", cancel_csv)
    session_run(session_real, "search", req, "cancelled")
    assert written.is_set() and path.read_text() == "previous CSV"
    assert not list(tmp_path.glob("*.partial"))
    assert not list((session_real.root / m.JOBS).iterdir())


def test_large_database_and_accession_boundary_search(session_real, tmp_path):
    from . import synthetic

    target = synthetic.fixture_protein()
    fasta = tmp_path / "many.fa"
    with fasta.open("w") as output:
        for ordinal in range(1, 100_002):
            sequence = target if ordinal == 100_000 else "MA"
            output.write(f">record {ordinal}\n{sequence}\n")
    req = session_request()
    req["subject"] = {"input": {"kind": "files", "paths": [str(fasta)]}}
    state = session_run(session_real, "search", req)
    result = session_real._result
    assert state["result"]["subject_count"] == 100_001
    with result.index() as index:
        assert [hit.subject_id for hit in index.each_hit(m.ResultScope())] == ["kb100000"]


@pytest.mark.parametrize("program", m.Program)
def test_redundant_headers_and_boundary_ids(session_real, tmp_path, program, monkeypatch):
    import xml.etree.ElementTree as ET

    from kblast.local import engine, sequences

    from . import synthetic

    ordinals = (9_999, 10_000, 99_999, 100_000, 999_999, 1_000_000, 9_999_999, 10_000_000)
    ids = [f"kb{i}" for i in ordinals]
    monkeypatch.setattr(sequences, "sequence_id", lambda n: ids[n - 1])
    monkeypatch.setattr(engine, "sequence_id", lambda n: ids[n - 1])
    titles = [f"record {i}\x01lcl|{ids[-1]} alternate {i}" for i in ordinals]
    proteins = [synthetic.random_protein(90, seed) for seed in ordinals]

    def side(molecule):
        strings = proteins if molecule is m.Molecule.PROTEIN else map(synthetic.coding, proteins)
        text = "".join(f">{name}\n{seq}\n" for name, seq in zip(titles, strings, strict=True))
        return {"input": {"kind": "paste", "text": text}}

    req = dict(program=program.value, query=side(program.query), subject=side(program.subject),
               settings={"evalue": "1e-12"}, mode="overview")
    summary = session_run(session_real, "search", req)["result"]
    rid = summary["id"]
    result = session_real._result
    details = summary["details"]
    temporary_query = result.details.arguments[result.details.arguments.index("-query") + 1]
    assert not Path(temporary_query).exists() and result.query.fasta.is_file()
    assert details["arguments"] == result.details.report_arguments()
    assert details["arguments"][details["arguments"].index("-evalue") + 1] == "1e-12"
    assert not {"-query", "-db", "-out", temporary_query}.intersection(details["arguments"])
    assert details["formatter_arguments"] == [
        "-outfmt", tabular_format(True), "-max_target_seqs", "500"
    ]
    with result.index() as index:
        hits = list(index.each_hit(m.ResultScope()))
        assert {(h.query_id, h.subject_id) for h in hits} == {(i, i) for i in ids}
        assert {h.subject_name for h in hits} == set(titles)
    for dataset in (result.query, result.subject):
        with sequences.SequenceReader(dataset) as reader:
            for identifier, title in zip(ids, titles, strict=True):
                record = reader.info(identifier, metadata=True)
                assert record.name == record.provenance.original_header == title
    blast_titles = [t.replace("\x01", " | ") for t in titles]
    query_defs = [f"lcl|{i} {title}" for i, title in zip(ids, blast_titles, strict=True)]
    for fmt in ("csv", "tsv", "html", "svg", "fasta", "xml", "text"):
        path = tmp_path / fmt
        session_run(session_real, "export", dict(result=rid, format=fmt, destination=str(path)))
        text = path.read_text()
        if fmt == "fasta":
            assert [line[1:] for line in text.splitlines() if line.startswith(">")] == titles
            imported = sequences.import_input(
                m.FilesInput((path,)), program.subject, m.Role.DATABASE,
                m.NameTemplate.default(program.subject), tmp_path / "roundtrip", m.Cancellation()
            )
            with sequences.SequenceReader(imported) as reader:
                assert [r.name for r in reader.each()] == titles
        elif fmt == "xml":
            tree = ET.fromstring(text)
            assert len(tree.findall(".//Hit")) == len(ids)
            assert {el.text.removeprefix("lcl|") for el in tree.findall(".//Hit_id")} == set(ids)
            assert [e.text for e in tree.findall(".//Hit_def")] == blast_titles
            assert [e.text for e in tree.findall(".//Iteration_query-def")] == query_defs
        elif fmt == "text":
            lines = text.splitlines()
            assert [line[1:].split()[0] for line in lines if line.startswith(">")] == ids
            assert [line[7:].split()[0] for line in lines if line.startswith("Query= ")] == [
                "lcl|" + i for i in ids
            ]
            assert "\x01" not in text
        else:
            assert "␁" in text and "\x01" not in text
    path = tmp_path / "stream"
    session_run(session_real, "search", dict(req, mode="csv", csv={}, csv_destination=str(path),
                                             discard_current=True))
    assert path.read_bytes() == (tmp_path / "csv").read_bytes()


@pytest.mark.parametrize("side", ["query", "subject"])
@pytest.mark.parametrize("program,tag", [(m.Program.BLASTP, "M" * 52), (m.Program.BLASTN, "ACGT" * 6)])
def test_title_only_warning_is_recorded(session_real, side, program, tag):
    req = session_request(program)
    side_input = req[side]["input"]
    header, rest = side_input["text"].split("\n", 1)
    side_input["text"] = header + " tag=" + tag + "\n" + rest
    state = session_run(session_real, "search", req)
    assert any("Title ends with" in w for w in state["result"]["details"]["backend_warnings"])


def test_repeated_advisories_counted_by_source_in_both_search_modes(session_real, tmp_path):
    req = session_request()
    tag = "M" * 52
    for side, count in (("query", 160), ("subject", 2)):
        req[side]["input"]["text"] = "".join(f">r{i} {tag}\nMKWA\n" for i in range(count))
    state = session_run(session_real, "search", req)
    notices = state["result"]["details"]["backend_warnings"]
    title = ("FASTA-Reader: Title ends with at least 50 valid amino acid characters. "
             "Was the sequence accidentally put in the title line?")
    expected = [f"makeblastdb: {title} (2 occurrences)", f"blastp: {title} (160 occurrences)"]
    assert [w for w in notices if "FASTA-Reader" in w] == expected
    state = session_run(session_real, "search", dict(
        req, discard_current=True, mode="csv", csv={}, csv_destination=str(tmp_path / "out.csv")
    ))
    assert [w for w in state["outcome"]["csv"]["backend_warnings"] if "FASTA-Reader" in w] == expected
