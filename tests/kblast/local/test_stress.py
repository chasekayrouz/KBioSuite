"""Real Local workflows repeated by scripts/stress-offline.py."""

import csv
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from kblast.local import models as m
from kblast.local.sequences import SequenceReader

from . import synthetic
from .test_session import session_local as session_local
from .test_session import session_real as session_real
from .test_session import session_request, session_run, session_wait


@pytest.mark.parametrize("program", m.Program)
@pytest.mark.parametrize("mode", m.OutputMode)
def test_saved_search_export_dismiss(session_real, tmp_path, program, mode):
    session = session_real
    request = session_request(program)
    saved = {}
    for side, role, molecule in (
        ("query", m.Role.QUERY, program.query), ("subject", m.Role.DATABASE, program.subject),
    ):
        body = {
            **request[side], "role": role.value, "molecule": molecule.value, "save": {"name": side}
        }
        item = session_run(session, "create", body)["outcome"]["item"]["id"]
        saved[item] = request[side]["input"]["text"].splitlines()[1::2]
        request[side] = {"input": {"kind": "saved", "id": item}}
    csv_file = tmp_path / "previous.csv"
    csv_file.write_text("previously published file")
    request["mode"] = mode.value
    if mode is m.OutputMode.CSV:
        request.update(csv={}, csv_destination=str(csv_file))
    result = session_run(session, "search", request)["result"]
    if mode is m.OutputMode.CSV:
        assert result is None
    else:
        assert result["hit_count"] == 1 and result["query_count"] == 2
        options = {"result": result["id"], "format": "csv", "destination": str(csv_file)}
        session_run(session, "export", options)
        session_wait(session, session.dismiss())
    with csv_file.open(newline="") as file:
        header, hit = csv.reader(file, strict=True)
    assert len(header) == len(hit) and {"one", "subject"} <= set(hit)
    assert not list((session.root / m.JOBS).iterdir())
    assert not list((session.root / m.STAGING).iterdir())
    listing = session.library_listing()["items"]
    assert {item["id"] for item in listing} == set(saved)
    for item in listing:
        assert not item["in_use"]
        with SequenceReader(session.library.dataset(item["id"])) as reader:
            assert [reader.sequence(entry) for entry in reader.each()] == saved[item["id"]]


def test_million_pairs_and_paged_no_hits(session_real, record_property):
    req = session_request()
    matching = synthetic.fixture_protein()
    count = 1000
    req["query"]["input"]["text"] = f">one\n{matching}\n" + "".join(
        f">absent{i}\n{'P' * 90}\n" for i in range(count)
    )
    unrelated = synthetic.random_protein(130, 212)
    req["subject"]["input"]["text"] = f">matching\n{matching}\n" + "".join(
        f">subject{i}\n{unrelated}\n" for i in range(count - 1)
    )
    result = session_run(session_real, "search", req)["result"]
    assert result["query_count"] == count + 1 and result["subject"]["sequence_count"] == count
    assert result["hit_count"] == 1
    rows = []
    for offset in range(0, count + 1, m.QUERY_PAGE_SIZE):
        page = session_real.result_queries(result["id"], offset, m.QUERY_PAGE_SIZE, "")
        assert page["total"] == count + 1
        rows.extend((q["id"], q["hit_count"]) for q in page["rows"])
    assert rows == [(m.sequence_id(i), int(i == 1)) for i in range(1, count + 2)]
    session_wait(session_real, session_real.dismiss())
    record_property("query_subject_pairs", count * (count + 1))
    record_property("no_hit_queries", count)


def test_cancel_at_csv_publication(session_real, tmp_path, monkeypatch):
    from kblast.local import exports

    final = tmp_path / "result.csv"
    final.write_text("previous")
    original = exports.atomic_export
    reached = []

    def before_commit(destination, workspace, cancel, write):
        def finished(partial: Path):
            write(partial)
            with partial.open(newline="") as file:
                assert len(list(csv.reader(file))) == 2
            op = session_real.snapshot()["operation"]["id"]
            reached.append(op)
            assert session_real.cancel(op) and session_real.cancel(op)

        return original(destination, workspace, cancel, finished)

    monkeypatch.setattr(exports, "atomic_export", before_commit)
    request = session_request()
    request.update(mode="csv", csv={}, csv_destination=str(final))
    outcome = session_run(session_real, "search", request, "cancelled")["outcome"]
    assert reached == [outcome["operation_id"]] and final.read_text() == "previous"
    assert not list(tmp_path.glob("*.partial"))


def test_held_database_races_and_second_process(session_real, tmp_path):
    from kblast.local.library import ALREADY_OPEN

    request = session_request()
    request["subject"]["save"] = {"name": "pinned"}
    result = session_run(session_real, "search", request)["result"]
    [saved] = result["pinned"]
    competing_host = """
import sys
from pathlib import Path
from kblast.local.session import LocalSession
session = LocalSession(Path(sys.argv[1]), allow_unavailable=True)
print(session.snapshot()["blocked"])
session.shutdown()
"""
    other = subprocess.run(
        [sys.executable, "-c", competing_host, str(session_real.root)],
        capture_output=True, text=True, check=True, timeout=15,
    )
    assert other.stdout.strip() == ALREADY_OPEN
    barrier = threading.Barrier(2, timeout=10)

    def attempt(kind, body):
        barrier.wait()
        with pytest.raises(m.ItemInUse):
            session_real.start(kind, body)

    replacement = {
        "role": "database", "molecule": "protein", "input": request["subject"]["input"],
        "save": {"name": "pinned", "replacing": saved},
    }
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [
            pool.submit(attempt, "rebuild", {"id": saved}),
            pool.submit(attempt, "create", replacement),
        ]
        for task in tasks:
            task.result()
    denied = tmp_path / "unwritable"
    denied.mkdir(mode=0o500)
    try:
        failure = session_run(session_real, "export", {
            "result": result["id"], "format": "csv", "destination": str(denied / "hits.csv"),
        }, "failed")
        assert "Cannot write to the export folder" in failure["outcome"]["message"]
        assert not list(denied.iterdir())
    finally:
        denied.chmod(0o700)
    assert session_real.result_hits(result["id"], "kb1", 0, 50, "score", "")["total"] == 1
    session_wait(session_real, session_real.dismiss())
    session_run(session_real, "rebuild", {"id": saved})
    assert session_run(session_real, "create", replacement)["outcome"]["item"]["id"] == saved
