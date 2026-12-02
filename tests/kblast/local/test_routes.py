"""Loopback API contract through Flask including interactive and CSV-only operations."""

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from kblast.app import create_app
from kblast.config import Config
from kblast.local import models as m
from kblast.local.routes import NO_DIALOG
from kblast.service import RunManager

from .test_session import pause_prepared_query as pause_prepared_query
from .test_session import session_local as session_local
from .test_session import session_query, session_request, session_wait

EXAMPLES = json.loads(Path(__file__).with_name("wire_examples.json").read_text())


class SessionApi:
    def __init__(self, session, root, desktop=None):
        self.session = session
        app = create_app(RunManager(Config(data_dir=root / "runs")), desktop, local_session=session)
        self.client = app.test_client()
        self.headers = {"X-Kblast-Token": app.config["KBLAST_TOKEN"]}

    def get(self, path, status=200, **query):
        response = self.client.get("/api/local/" + path, query_string=query, headers=self.headers)
        assert response.status_code == status, response.json
        return response.json

    def post(self, path, data=None, status=200):
        response = self.client.post("/api/local/" + path, json=data, headers=self.headers)
        assert response.status_code == status, response.json
        return response.json

    def run(self, path, data=None):
        started = self.post(path, data, 202)
        assert started.keys() == EXAMPLES["responses"]["started"]["body"].keys()
        return session_wait(self.session, started["operation_id"])


@pytest.fixture
def session_api(session_local, tmp_path):
    return SessionApi(session_local, tmp_path)


def session_shape(value, example):
    if isinstance(example, dict):
        assert set(value) == set(example)
        for key in value:
            session_shape(value[key], example[key])
    elif isinstance(example, list) and value and example:
        session_shape(value[0], example[0])


def test_library_preview_preferences_and_failures(session_api):
    api = session_api
    session_shape(api.get("status"), EXAMPLES["status"]["unchecked"])
    assert api.get("definitions") == EXAMPLES["definitions"]
    assert api.get("preferences")["threads"] == 1
    assert api.post("preferences", {"threads": 4})["threads"] == 4
    assert "error" in api.post("preferences", {"threads": True}, 400)
    req = session_query(">one\n" + "P" * 10004 + "\n>two\nMHKA")
    item = api.run("library", req)["outcome"]["item"]
    id = item["id"]
    listing = api.get("library")
    session_shape(listing, EXAMPLES["responses"]["library"]["body"])
    assert listing["items"][0]["bytes"] > 0
    assert api.run("library/refresh")["outcome"]["message"] == "Library refreshed."
    assert api.post("library", req, 409)["conflict"] == {**item, "in_use": False}
    assert api.post(f"library/{id}/rebuild", status=400)["error"]
    collision = api.run("library", session_query(name="second"))["outcome"]["item"]["id"]
    assert api.post(f"library/{collision}/rename", {"name": "queries"}, 409)["conflict"]["id"] == id
    data = api.get(f"library/{id}/sequences", filter="NE", limit=1)
    session_shape(data, EXAMPLES["responses"]["library_sequences"]["body"])
    assert data["total"] == 1 and data["rows"][0]["id"] == "kb1"
    info = api.get(f"library/{id}/sequences/kb1")
    assert len(info["residues"]) == m.PREVIEW_RESIDUES and info["truncated"]
    assert api.get(f"library/{id}/sequences/kb1", full=1)["residues"] == "P" * 10004
    assert api.get(f"library/{id}/sequences/kb9", 404)["error"]
    for query in [{"offset": "-1"}, {"limit": "101"}, {"limit": "1.0"}, {"offset": "١"}]:
        assert api.get(f"library/{id}/sequences", 400, **query)["error"]
    assert api.get(f"library/{id}/sequences/kb1", 400, full="yes")["error"]
    preview = {k: req[k] for k in ("molecule", "input")}
    assert api.run("preview-names", preview)["outcome"]["preview"] == {"names": ["one", "two"]}
    assert (
        api.run(f"library/{id}/rename", {"name": "Renamed"})["outcome"]["item"]["name"] == "Renamed"
    )
    assert api.run(f"library/{id}/delete")["outcome"]["item"]["id"] == id
    assert api.get(f"library/{id}/sequences", 404)["error"]
    assert api.post(f"library/{id}/delete", status=404)["error"]
    assert api.post("cancel", {"operation_id": m.new_uuid()}) == {"cancelling": False}
    assert api.post("cancel", {"operation_id": None}, 400)["error"]
    assert api.post("search", session_request(), 400)["error"]
    assert api.post("close", {"confirm": False}) == {"closing": False}
    assert api.post("close", {"confirm": True}) == {"closing": False}


def test_picker_validation_and_dialog_responses(session_api, tmp_path):
    api = session_api
    source = tmp_path / "source.txt"
    source.write_text("AA")
    other = tmp_path / "second" / source.name
    other.parent.mkdir()
    other.write_text("BB")
    paths = [str(other), str(source)]
    for path, body in [
        ("pick-files", {"role": "database"}),
        ("pick-folder", {}),
        ("pick-destination", {"format": "csv", "program": "blastp"}),
    ]:
        assert api.post(path, body, 400)["error"] == NO_DIALOG
    picked = api.post("pick-files", {"role": "query", "paths": paths})
    assert picked["files"] == [{"name": source.name, "path": p, "bytes": 2} for p in paths]
    assert api.post("pick-folder", {"path": str(tmp_path)}) == {"path": str(tmp_path)}
    assert api.post("pick-destination", {"path": str(source), "format": "tsv"})["exists"]
    alias = tmp_path / "linked-library"
    alias.symlink_to(api.session.root, target_is_directory=True)
    for reserved in (alias / m.INSTANCE_LOCK_NAME, alias / m.STAGING / "export.csv"):
        assert api.post("pick-destination", {"path": str(reserved), "format": "csv"}, 400)["error"]

    for path, data in [
        ("pick-files", {"role": "subject", "paths": paths}),
        ("pick-files", {"role": "query", "paths": []}),
        ("pick-files", {"role": "query", "paths": [str(tmp_path)]}),
        ("pick-folder", {"path": "relative"}),
        ("pick-folder", {"path": str(source)}),
        ("pick-destination", {"format": "csv", "path": str(tmp_path)}),
        ("pick-destination", {"format": "csv", "path": str(tmp_path / "absent" / "file")}),
        ("pick-destination", {"format": "bad", "path": str(source)}),
        ("reveal", {"path": str(source)}),
        ("close", {"confirm": 1}),
        ("toolchain/folder", {"path": str(source)}),
        ("toolchain/source", {"source": "shared"}),
        (
            "preview-names",
            {"molecule": "protein", "input": {"kind": "files", "paths": [str(tmp_path)]}},
        ),
        ("library", {**session_query(), "input": {"kind": "saved", "id": m.new_uuid()}}),
    ]:
        assert api.post(path, data, 400)["error"]

    shown, names = [], []
    pick_files = iter([paths, ["relative"], None])
    folders = iter([str(tmp_path), str(source), None])
    targets = iter([str(source), str(tmp_path), None])

    def pick_destination(name):
        names.append(name)
        return next(targets)

    desk = SimpleNamespace(
        pick_files=lambda: next(pick_files),
        pick_folder=lambda: next(folders),
        pick_destination=pick_destination,
        reveal=shown.append,
        close_window=lambda: None,
    )
    api = SessionApi(api.session, tmp_path, desk)
    for path, body, output in [
        ("pick-files", {"role": "database"}, picked),
        ("pick-folder", {}, {"path": str(tmp_path)}),
        (
            "pick-destination",
            {"program": "blastp", "format": "csv"},
            {"path": str(source), "name": source.name, "exists": True},
        ),
    ]:
        assert api.post(path, body) == output
        assert api.post(path, body, 400)["error"]
        assert api.post(path, body) == {"cancelled": True}
    assert names[0].startswith("Kblast-local-blastp-") and names[0].endswith(".csv")
    assert api.post("reveal", {"path": str(api.session.root)}) == {"ok": True}
    assert shown == [str(api.session.root)]


def test_busy_shape_precedence_and_idempotent_cancel(session_api, monkeypatch):
    api = session_api
    entered, release = threading.Event(), threading.Event()
    original = api.session._preview

    def pause(*args):
        entered.set()
        assert release.wait(5)
        return original(*args)

    monkeypatch.setattr(api.session, "_preview", pause)
    oid = api.post(
        "preview-names", {"molecule": "protein", "input": {"kind": "paste", "text": "MKWA"}}, 202
    )["operation_id"]
    try:
        assert entered.wait(5)
        assert api.get("status")["operation"]["id"] == oid
        assert api.get("library")["items"] == []
        assert api.post("toolchain/check", {"extra": 2}, 400)["error"]
        assert api.post("toolchain/folder", {"path": "absent"}, 409)["busy"]["operation_id"] == oid
        assert api.post("library/refresh", status=409)["busy"]["kind"] == "preview"
        for _ in range(2):
            assert api.post("cancel", {"operation_id": oid}) == {"cancelling": True}
    finally:
        release.set()
    session_wait(api.session, oid, "cancelled")


def test_probes_and_the_full_result_contract(session_api, tmp_path, blast_bin, supervisor):
    api = session_api
    assert api.run("toolchain/source", {"source": "discover"})["outcome"]["kind"] == "toolchain"
    assert api.run("toolchain/folder", {"path": str(blast_bin)})["can_run"]
    assert api.run("toolchain/check")["can_run"]
    req = session_request()
    for data in [
        {**req, "discard_current": 1},
        {**req, "query": {"input": {"kind": "saved", "id": m.new_uuid()}}},
        {**req, "settings": {"max_targets": True}},
        {**req, "settings": {"coverage": "101"}},
        {**req, "mode": "csv"},
        {**req, "subject": {**req["subject"], "save": {"name": " "}}},
    ]:
        status = 404 if data["query"].get("input", {}).get("kind") == "saved" else 400
        assert api.post("search", data, status)["error"]
    req["subject"]["save"] = {"name": "db"}
    result = api.run("search", req)["result"]
    session_shape(result, EXAMPLES["status"]["result"]["result"])
    rid, db = result["id"], result["pinned"][0]
    assert api.post("toolchain/check", status=409)["holds_result"]["discardable"] is False
    assert api.post("search", req, 409)["conflict"]["in_use"]
    req["subject"]["save"]["replacing"] = db
    assert api.post("search", req, 409)["pinned"]["id"] == db
    req["subject"] = {"input": {"kind": "saved", "id": db}}
    assert api.post("search", req, 409)["holds_result"] == {"id": rid, "discardable": True}
    assert api.post("search", {**req, "query": req["subject"]}, 400)["error"]
    queries = api.get("result/queries", result=rid)
    hits = api.get("result/hits", result=rid, query="kb1")
    assert [row["hit_count"] for row in queries["rows"]] == [1, 0]
    hit = hits["rows"][0]["id"]
    reader_routes = {
        "queries": {},
        "hits": {"query": "kb1"},
        "alignment": {"hit": hit},
        "subject": {"hit": hit},
        "sequence": {"role": "subject", "id": "kb1"},
    }
    for route, params in reader_routes.items():
        actual = api.get("result/" + route, result=rid, **params)
        example = EXAMPLES["responses"]["result_" + route]["body"]
        assert set(actual) == set(example)
        if route in ("queries", "hits", "alignment"):
            session_shape(actual, example)
    for suffix, data, code in [
        ("queries", {"limit": 201}, 400),
        ("hits", {"query": "kb3"}, 404),
        ("hits", {"sort": "bad", "query": "kb1"}, 400),
        ("alignment", {"hit": hit, "column": -1}, 400),
        ("alignment", {"hit": hit, "hsp": 10}, 400),
        ("alignment", {"hit": 100}, 404),
        ("subject", {"hit": 100}, 404),
        ("sequence", {"role": "other", "id": "kb1"}, 400),
    ]:
        assert api.get("result/" + suffix, code, result=rid, **data)["error"]
    dest = tmp_path / "export.csv"
    export = dict(result=rid, format="csv", destination=str(dest))
    for changes in [
        {"format": "xml", "scope": {"query_id": "kb1"}},
        {"format": "svg"},
        {"options": {"semantics": "hits", "fields": ["hsp_query_start"]}},
    ]:
        assert api.post("result/export", {**export, **changes}, 400)["error"]
    out = api.run("result/export", export)["outcome"]["export"]
    assert out == {"name": dest.name, "path": str(dest), "format": "csv"} and dest.is_file()
    req.update(mode="table", discard_current=True)
    new = api.run("search", req)["result"]["id"]
    assert api.post("search", {**req, "expected_result": rid}, 410)["expired"]["result"] == rid
    assert api.get("status")["result"]["id"] == new
    for route, params in reader_routes.items():
        assert api.get("result/" + route, 410, result=rid, **params)["expired"] == {"result": rid}
    assert api.post("result/export", export, 410)["expired"]["result"] == rid
    assert api.post("result/dismiss", {"result": rid}, 410)["expired"]["result"] == rid
    assert api.get("result/alignment", 400, result=new, hit=hit)["error"]
    api.run("result/dismiss", {"result": new})
    assert api.run(f"library/{db}/rebuild")["outcome"]["item"]["id"] == db
    req.update(mode="csv", csv={}, csv_destination=str(tmp_path / "stream.csv"))
    state = api.run("search", req)
    assert state["result"] is None and state["outcome"]["csv"]["rows"] == 1
    assert "1 row ·" in state["outcome"]["message"]


def test_replacement_keeps_old_routes_until_ready(session_api, blast_bin, supervisor,
                                                  pause_prepared_query):
    api = session_api
    api.run("toolchain/folder", {"path": str(blast_bin)})
    req = session_request()
    req["subject"]["save"] = {"name": "database"}
    old = api.run("search", req)["result"]
    db, = old["pinned"]
    rid = old["id"]
    req.update(discard_current=True, expected_result=rid)
    assert api.post("search", req, 409)["conflict"]["in_use"]
    req["subject"]["save"]["replacing"] = db
    assert api.post("search", req, 409)["pinned"]["id"] == db
    req["subject"] = {"input": {"kind": "saved", "id": db}}
    bad = {**req, "query": {"input": {"kind": "paste", "text": ">empty\n"}}}
    oid = api.post("search", bad, 202)["operation_id"]
    assert session_wait(api.session, oid, "failed")["result"] == old
    entered, release = pause_prepared_query()
    oid = api.post("search", req, 202)["operation_id"]
    try:
        assert entered.wait(5)
        assert api.get("result/hits", result=rid, query="kb1")["total"] == 1
        assert api.post("cancel", {"operation_id": oid})["cancelling"]
    finally:
        release.set()
    assert session_wait(api.session, oid, "cancelled")["result"] == old
    assert api.get("library")["items"][0]["in_use"]
    new = api.run("search", req)["result"]
    assert new["id"] != rid and new["pinned"] == [db]
    assert api.get("result/queries", 410, result=rid)["expired"]["result"] == rid
