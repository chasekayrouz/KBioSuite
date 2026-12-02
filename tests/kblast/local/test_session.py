"""Local worker lifecycle, publication boundaries, pinning and read concurrency."""

import threading
import time
from contextlib import contextmanager

import pytest

from kblast.local import models as m
from kblast.local.session import LocalSession

from . import synthetic


def session_wait(session, operation_id, status="completed"):
    with session._condition:
        assert session._condition.wait_for(lambda: session._operation is None, timeout=30)
    snapshot = session.snapshot()
    outcome = snapshot["outcome"]
    assert outcome["operation_id"] == operation_id
    assert outcome["status"] == status, outcome
    return snapshot


def session_run(session, kind, body, status="completed"):
    return session_wait(session, session.start(m.OperationKind(kind), body), status)


def session_query(text=">one\nMKWA", name="queries"):
    return dict(
        role="query", molecule="protein", input=dict(kind="paste", text=text), save=dict(name=name)
    )


def session_request(program=m.Program.BLASTP):
    protein, dna = synthetic.fixture_protein(), synthetic.fixture_dna()
    q = protein if program.query is m.Molecule.PROTEIN else dna
    s = protein if program.subject is m.Molecule.PROTEIN else synthetic.reverse(dna)
    absent = ("P" if program.query is m.Molecule.PROTEIN else "A") * 90
    return dict(
        program=program.value,
        query=dict(input=dict(kind="paste", text=f">one\n{q}\n>absent\n{absent}")),
        subject=dict(input=dict(kind="paste", text=f">subject\n{s}")),
        settings={"evalue": "1e-8", "max_targets": 23},
    )


@pytest.fixture
def session_local(local_home):
    session = LocalSession(local_home)
    yield session
    session.shutdown()


@pytest.fixture
def session_real(session_local, blast_bin, supervisor):
    state = session_run(session_local, "toolchain", {"path": str(blast_bin)})
    assert state["can_run"], state["blocked"]
    return session_local


def test_serialization_status_late_callbacks_and_preferences(session_local, monkeypatch):
    session = session_local
    entered, release = threading.Event(), threading.Event()
    seen = []
    original = session._preview

    def pause(req, molecule, op):
        seen.append((threading.get_ident(), op))
        entered.set()
        assert release.wait(5)
        return original(req, molecule, op)

    monkeypatch.setattr(session, "_preview", pause)
    body = {"molecule": "protein", "input": {"kind": "paste", "text": ">one\nMKWA"}}
    first = session.start("preview", body)
    try:
        assert entered.wait(5)
        stage = session.snapshot()["operation"]["stage"]
        assert session.library_listing()["items"] == []
        with pytest.raises(m.Busy) as busy:
            session.start("refresh", {})
        assert busy.value.to_json()["busy"] == dict(operation_id=first, kind="preview", stage=stage)
        assert session.update_preferences({"threads": 3})["threads"] == 3
        assert not session.cancel(m.new_uuid())
        assert session.cancel(first) and session.cancel(first)
        assert session.snapshot()["operation"]["stage"] == m.STAGE_CANCELLING
    finally:
        release.set()
    result = session_wait(session, first, "cancelled")
    assert result["outcome"]["message"] == m.CANCELLED_MESSAGE
    assert not session.cancel(first)
    assert session_run(session, "preview", body)["outcome"]["preview"] == {"names": ["one"]}
    assert seen[0][0] == seen[1][0] != threading.get_ident()
    assert session._operation is None
    session._saved(seen[0][1], None)
    assert session.snapshot()["outcome"]["saved"] == []


def test_create_cancel_after_publication_reports_commit(session_local, monkeypatch):
    original = session_local._saved

    def cancel_after(op, manifest):
        original(op, manifest)
        assert session_local.cancel(op.id)

    monkeypatch.setattr(session_local, "_saved", cancel_after)
    snapshot = session_run(session_local, "create", session_query())
    outcome = snapshot["outcome"]
    assert outcome["saved"] == [outcome["item"]]
    assert outcome["message"] == "Saved queries"
    assert not session_local.library_listing()["items"][0]["in_use"]


@pytest.fixture
def pause_prepared_query(monkeypatch):
    from kblast.local import engine

    entered, release = threading.Event(), threading.Event()
    original = engine.blast_input

    @contextmanager
    def pause(dataset, directory, cancel):
        with original(dataset, directory, cancel) as fasta:
            if dataset.manifest.role is m.Role.QUERY:
                entered.set()
                assert release.wait(5)
            yield fasta

    def install():
        monkeypatch.setattr(engine, "blast_input", pause)
        return entered, release

    return install


def test_collision_then_replacement_old_reads_and_pins(session_real, monkeypatch):
    session = session_real
    initial = session_run(session, "create", session_query())["outcome"]["item"]
    req = session_request()
    req["subject"]["save"] = {"name": "database"}
    first = session_run(session, "search", req)
    old = first["result"]["id"]
    db = first["outcome"]["saved"][0]["id"]
    assert first["result"]["pinned"] == [db]
    req["query"]["save"] = {"name": "queries"}
    req["subject"] = {"input": {"kind": "saved", "id": db}}
    with pytest.raises(m.NameConflict) as conflict:
        session.start("search", req)
    assert conflict.value.to_json()["conflict"] == {**initial, "in_use": False}
    req["query"]["save"]["replacing"] = initial["id"]
    with pytest.raises(m.HoldsResult) as held:
        session.start("search", req)
    assert held.value.discardable and held.value.result_id == old
    assert session.library_sequence(initial["id"], "kb1", True)["residues"] == "MKWA"
    for kind in ("delete", "rebuild"):
        with pytest.raises(m.ItemInUse):
            session.start(kind, {"id": db})
    with pytest.raises(m.HoldsResult) as held:
        session.start("toolchain", {})
    assert not held.value.discardable
    assert session.result_queries(old, 0, 200, "")["total"] == 2
    req["discard_current"] = True
    retiring = threading.Event()
    retire = session._retire

    def observe(old_result):
        retiring.set()
        retire(old_result)

    monkeypatch.setattr(session, "_retire", observe)
    with session._read_result(old) as lease:
        second = session.start("search", req)
        assert retiring.wait(5)
        with pytest.raises(m.ResultExpired):
            session.result_queries(old, 0, 200, "")
        assert lease.archive.is_file()
        assert session.snapshot()["operation"]["id"] == second
    current = session_wait(session, second)
    assert current["result"]["id"] != old and not lease.archive.exists()
    assert current["outcome"]["saved"][0]["id"] == initial["id"]
    assert all(item["in_use"] for item in session.library_listing()["items"])
    renamed = session_run(session, "rename", {"id": db, "name": "renamed"})
    assert renamed["result"]["subject"]["name"] == "database"
    session_wait(session, session.dismiss())
    assert all(not item["in_use"] for item in session.library_listing()["items"])
    assert not list((session.root / m.JOBS).iterdir())


def test_replacement_preparation_preserves_result_and_pins(session_real, pause_prepared_query):
    session = session_real
    req = session_request()
    req["query"]["save"] = {"name": "queries"}
    old = session_run(session, "search", req)["result"]
    qid, = old["pinned"]
    req.update(discard_current=True, expected_result=old["id"])
    with pytest.raises(m.NameConflict) as collision:
        session.start("search", req)
    assert collision.value.to_json()["conflict"]["in_use"]
    req["query"]["save"]["replacing"] = qid
    with pytest.raises(m.ItemInUse):
        session.start("search", req)
    req["query"] = {"input": {"kind": "saved", "id": qid}}
    subject = req["subject"]
    req["subject"] = {"input": {"kind": "paste", "text": ">empty\n"}}
    assert session_run(session, "search", req, "failed")["result"] == old
    req["subject"] = {**subject, "save": {"name": "prepared database"}}
    entered, release = pause_prepared_query()
    oid = session.start("search", req)
    try:
        assert entered.wait(5)
        assert session.result_hits(old["id"], "kb1", 0, 50, "score", "")["total"] == 1
        assert session.cancel(oid)
    finally:
        release.set()
    state = session_wait(session, oid, "cancelled")
    assert state["result"] == old
    assert state["outcome"]["message"] == m.SEARCH_CANCELLED_MESSAGE
    saved, = state["outcome"]["saved"]
    assert not session.library.in_use(saved["id"]) and session.library.in_use(qid)
    assert [w.name for w in (session.root / m.JOBS).iterdir()] == [old["id"]]
    session_wait(session, session.dismiss())
    assert not session.library.in_use(qid)


def test_replacement_cleanup_failure_releases_pins_and_refresh_retries(session_real, monkeypatch):
    import errno

    from kblast.local import workspace

    req = session_request()
    for side in ("query", "subject"):
        req[side]["save"] = {"name": side}
    state = session_run(session_real, "search", req)
    old = session_real._result
    pins = list(old._pins)  # Keep references so finalizers cannot release them for dismiss().
    assert len(pins) == 2
    retire = workspace._retire_workspace

    def refuse_old(parent, name, *args):
        if name == old.id:
            raise PermissionError(errno.EACCES, "Permission denied", "payload")
        return retire(parent, name, *args)

    with monkeypatch.context() as patch:
        patch.setattr(workspace, "_retire_workspace", refuse_old)
        state = session_run(session_real, "search", dict(
            session_request(), expected_result=state["result"]["id"], discard_current=True
        ), "failed")
    assert state["result"] is None and old.workspace.path.is_dir()
    assert all(not session_real.library.in_use(pin.id) for pin in pins)
    assert state["library"]["busy_workspaces"] == [old.id]
    message = state["outcome"]["message"]
    assert str(old.workspace.path) in message and "Permission denied. Choose Refresh" in message
    assert state["library"]["recovery_diagnostics"] == [message]
    state = session_run(session_real, "refresh", {})
    assert not old.workspace.path.exists()
    assert state["library"]["busy_workspaces"] == state["library"]["recovery_diagnostics"] == []


def test_create_and_rebuild_record_database_title_advisories(session_real):
    tag = "M" * 52
    req = dict(session_query(f">one {tag}\nMKWA\n>two {tag}\nMHKA"), role="database")
    created = session_run(session_real, "create", req)["outcome"]
    warning, = created["item"]["backend_warnings"]
    assert warning.startswith("makeblastdb: FASTA-Reader: Title ends with")
    assert warning.endswith("(2 occurrences)")
    rebuilt = session_run(session_real, "rebuild", {"id": created["item"]["id"]})["outcome"]
    assert rebuilt["item"] == created["item"]
    assert "backend_warnings" not in created["saved"][0]


def test_shutdown_joins_worker_and_releases_root(session_local, monkeypatch):
    session = session_local
    entered = threading.Event()

    def wait_cancel(req, molecule, op):
        entered.set()
        while not op.token.cancelled:
            time.sleep(0.005)
        op.token.check()

    monkeypatch.setattr(session, "_preview", wait_cancel)
    op = session.start("preview", {"molecule": "protein", "input": {"kind": "paste", "text": "A"}})
    assert entered.wait(2)
    session.shutdown()
    assert session_wait(session, op, "cancelled")["result"] is None
    assert not session._worker.is_alive()
    session.shutdown()
    reopened = LocalSession(session.root)
    reopened.shutdown()


def test_cancelled_folder_probe_keeps_prior_source_and_concurrent_edits(
    session_local, tmp_path, monkeypatch, supervisor
):
    from kblast.local.toolchain import Toolchain

    entered, release = threading.Event(), threading.Event()
    before = session_local.snapshot()["toolchain"]

    def detect(source, runner, workspace, cancel):
        entered.set()
        assert release.wait(5)
        cancel.check()

    monkeypatch.setattr(Toolchain, "detect", detect)
    op = session_local.start("toolchain", {"path": str(tmp_path)})
    try:
        assert entered.wait(3)
        assert session_local.snapshot()["toolchain"]["state"] == "checking"
        session_local.update_preferences({"threads": 2})
        assert session_local.cancel(op)
    finally:
        release.set()
    assert session_wait(session_local, op, "cancelled")["toolchain"] == before
    prefs = session_local.library.load_preferences()
    assert prefs.threads == 2 and prefs.blast_folder is None


def test_read_results_during_export_and_late_cancel_after_export_commit(
    session_real, tmp_path, monkeypatch
):
    from kblast.local import exports

    session = session_real
    rid = session_run(session, "search", session_request())["result"]["id"]
    published, release = threading.Event(), threading.Event()
    export = exports.export

    def pause_after_commit(*args):
        export(*args)
        published.set()
        assert release.wait(5)

    monkeypatch.setattr(exports, "export", pause_after_commit)
    path = tmp_path / "result.csv"
    oid = session.start("export", {"result": rid, "format": "csv", "destination": str(path)})
    try:
        assert published.wait(5)
        assert session.result_hits(rid, "kb1", 0, 50, "score", "")["total"] == 1
        assert session.result_alignment(rid, 1, 0, 0)["total_columns"] > 0
        assert path.is_file() and session.cancel(oid)
    finally:
        release.set()
    assert session_wait(session, oid)["outcome"]["export"]["path"] == str(path)
    assert session.revealable(path)


def test_preview_stops_after_first_names(session_local, tmp_path):
    path = tmp_path / "first.fa"
    path.write_text(">one\nMA\n>two\nGC\n>three\nMW\n>broken\n_")
    req = {"molecule": "protein", "input": {"kind": "files", "paths": [str(path)]}}
    assert session_run(session_local, "preview", req)["outcome"]["preview"] == {
        "names": ["one", "two", "three"]
    }


def test_post_rename_sync_failure_reports_visible_save(session_local, monkeypatch):
    from kblast.local import workspace

    sync = workspace.sync
    def fail_folder(path):
        if path == session_local.root / m.Role.QUERY.folder:
            raise m.LocalError("Injected folder sync failure")
        sync(path)

    monkeypatch.setattr(workspace, "sync", fail_folder)
    outcome = session_run(session_local, "create", session_query(), "failed")["outcome"]
    (item,) = session_local.library_listing()["items"]
    assert outcome["saved"] == [{"id": item["id"], "name": "queries", "role": "query"}]
    assert "visible" in outcome["message"] and not item["in_use"]


def test_recovery_reports_partial_and_retries(local_home, tmp_path, blast_bin, supervisor):
    from kblast.local.library import Library

    library = Library(local_home)
    directory = tmp_path / "export folder"
    directory.mkdir()
    partial = directory / f".Kblast-{m.new_uuid()}.partial"
    partial.touch()
    held = library.workspace()
    held.record_partial(partial)
    held.close()
    other = library.workspace()
    other.close()
    library.close()
    directory.chmod(0o555)
    try:
        session = LocalSession(local_home, allow_unavailable=True)
        try:
            state = session_run(session, "toolchain", {"path": str(blast_bin)})
            assert state["can_run"] and state["library"]["busy_workspaces"] == [held.path.name]
            assert str(partial) in " ".join(state["library"]["recovery_diagnostics"])
            assert not other.path.exists() and partial.exists()
            assert session.update_preferences({"threads": 2})["threads"] == 2
            assert session_run(session, "search", session_request())["result"]["hit_count"]
            directory.chmod(0o755)
            state = session_run(session, "refresh", {})
            assert state["library"]["recovery_diagnostics"] == []
            assert not held.path.exists() and not partial.exists()
        finally:
            session.shutdown()
    finally:
        directory.chmod(0o755)


def test_refresh_retries_workspaces_abandoned_after_startup(session_local):
    ws = session_local.library.workspace(staging=True)
    ws.close()
    state = session_run(session_local, "refresh", {})
    assert not ws.path.exists()
    assert state["library"]["busy_workspaces"] == state["library"]["recovery_diagnostics"] == []


@pytest.mark.parametrize("kind", ["paste", "files"])
def test_preview_limit_leaves_import_available(session_local, tmp_path, monkeypatch, kind):
    from kblast.local import sequences

    monkeypatch.setattr(sequences, "PREVIEW_BYTES", 64)
    text = ">first\nMK\n>long\n" + "A" * 80
    payload = {"kind": "paste", "text": text}
    if kind == "files":
        path = tmp_path / "preview.fa"
        path.write_text(text)
        payload = {"kind": "files", "paths": [str(path)]}
    req = {"molecule": "protein", "input": payload}
    outcome = session_run(session_local, "preview", req)["outcome"]
    assert outcome["preview"]["names"] == ["first"]
    assert outcome["message"] == sequences.PREVIEW_LIMIT_MESSAGE
    assert not list((session_local.root / m.STAGING).iterdir())
    item = session_run(session_local, "create", dict(req, role="query", save={"name": "all"}))
    assert session_local.library.dataset(item["outcome"]["item"]["id"]).manifest.sequence_count == 2
