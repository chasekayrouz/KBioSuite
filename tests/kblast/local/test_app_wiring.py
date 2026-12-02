"""The Local blueprint, independent cold start, native dialogs and single close veto."""

import sys
import threading
from io import BytesIO
from types import SimpleNamespace

import pytest

from kblast import app
from kblast.config import Config
from kblast.local import models as m
from kblast.local.session import LocalSession
from kblast.local.toolchain import Toolchain
from kblast.service import RunManager

from .test_session import session_local as session_local
from .test_session import session_real as session_real
from .test_session import session_request, session_run, session_wait


def test_auth_and_body_limits_after_guard(session_local, tmp_path):
    application = app.create_app(
        RunManager(Config(data_dir=tmp_path / "runs")), local_session=session_local
    )
    client = application.test_client()
    headers = {"X-Kblast-Token": application.config["KBLAST_TOKEN"]}
    assert client.get("/api/local/status").status_code == 403
    assert (
        client.get(
            "/api/local/definitions", headers=headers, base_url="http://other.test"
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/local/library/refresh", headers={**headers, "Origin": "http://elsewhere"}
        ).status_code
        == 403
    )
    res = client.get("/api/local/status", headers={**headers, "Origin": "http://localhost"})
    assert res.status_code == 200 and "'unsafe-eval'" not in res.headers["Content-Security-Policy"]
    for path in ("search", "library", "preview-names"):
        # Well-formed JSON with padding proves the parser consumed >2 MiB, then validated shape.
        post = client.post(
            "/api/local/" + path,
            data=b" " * ((2 << 20) + 1) + b"{}",
            content_type="application/json",
            headers=headers,
        )
        assert post.status_code == 400 and "missing" in post.json["error"]
        over = {"wsgi.input": BytesIO(), "CONTENT_LENGTH": str(m.PASTE_REQUEST_BYTES + 1)}
        req = client.post("/api/local/" + path, environ_overrides=over, headers=headers)
        assert req.status_code == 413 and "64 MiB" in req.json["error"]
        assert client.post("/api/local/" + path, environ_overrides=over).status_code == 403
    for path in ("/api/runs", "/api/local/preferences", "/api/local/toolchain/check"):
        res = client.post(
            path, headers=headers, environ_overrides={"CONTENT_LENGTH": str(2 * 1024 * 1024 + 1)}
        )
        assert res.status_code == 413 and "error" in res.json
    for value in ("null", "true", "[]", "{"):
        assert (
            client.post(
                "/api/local/search", data=value, content_type="application/json", headers=headers
            ).status_code
            == 400
        )


def test_unusable_root_and_pin_leave_ncbi_available(tmp_path, resources_root, monkeypatch):
    def refuse(*args):
        pytest.fail("Opening Kblast or reading status must not start a probe")

    monkeypatch.setattr(Toolchain, "detect", refuse)
    root = tmp_path / "blocked"
    root.touch()
    manager = RunManager(Config(data_dir=tmp_path / "runs"))
    for local_dir in (root, tmp_path / "working"):
        record = resources_root / "consumers" / "kblast.json"
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text('{"bindings":{}}')
        application = app.create_app(manager, local_dir=local_dir)
        session = application.extensions["kblast_local"]
        try:
            client = application.test_client()
            headers = {"X-Kblast-Token": application.config["KBLAST_TOKEN"]}
            state = client.get("/api/local/status", headers=headers).json
            assert (
                state["blocked"]
                and not state["can_run"]
                and state["library"]["root"] == str(local_dir)
            )
            assert client.get("/api/config", headers=headers).status_code == 200
            assert client.get("/api/runs", headers=headers).json == {"runs": [], "active_id": None}
            assert b"workspace-tab-local" in client.get("/").data
            if local_dir == root:
                assert (
                    client.post("/api/local/library/refresh", headers=headers, json={}).status_code
                    == 400
                )
            else:
                assert state["toolchain"]["source"] == "shared" and "record" in state["blocked"]
                assert not list((local_dir / m.JOBS).iterdir())
        finally:
            session.shutdown()


def test_cli_selects_local_root_title_and_single_handler(tmp_path, monkeypatch):
    local_dir = tmp_path / "explicit local"
    seen = []

    class Closing:
        def __iadd__(self, callback):
            seen.append(callback)
            return self

    def window(title, url, **options):
        assert title == f"Kblast {app.__version__}"
        return SimpleNamespace(events=SimpleNamespace(closing=Closing()))

    monkeypatch.setitem(
        sys.modules, "webview", SimpleNamespace(create_window=window, start=lambda **kw: None)
    )
    monkeypatch.setattr(app.Config, "discover", lambda _: Config(data_dir=tmp_path / "runs"))
    monkeypatch.setattr(sys, "argv", ["kblast", "--local-dir", str(local_dir)])
    app.main()
    assert len(seen) == 1 and (local_dir / m.INSTANCE_LOCK_NAME).is_file()
    other = LocalSession(local_dir)
    other.shutdown()
    monkeypatch.setattr(sys, "argv", ["kblast", "--local-smoke"])
    with pytest.raises(SystemExit, match="2"):
        app.main()


def test_native_dialog_modes_and_save_result_types(monkeypatch):
    api = app.DesktopApi(None)
    calls = []
    answers = iter([("a", "b"), ("folder",), "chosen.csv", ("another.csv",), None, None, None])

    def dialog(mode, **kwargs):
        calls.append((mode, kwargs))
        return next(answers)

    api._window = SimpleNamespace(create_file_dialog=dialog)
    monkeypatch.setitem(
        sys.modules,
        "webview",
        SimpleNamespace(FileDialog=SimpleNamespace(OPEN=1, FOLDER=2, SAVE=3)),
    )
    assert api.pick_files() == ["a", "b"]
    assert api.pick_folder() == "folder"
    assert api.pick_destination("first.csv") == "chosen.csv"
    assert api.pick_destination("second.csv") == "another.csv"
    assert api.pick_files() is api.pick_folder() is api.pick_destination("x") is None
    assert calls[:3] == [
        (1, {"allow_multiple": True}),
        (2, {}),
        (3, {"save_filename": "first.csv"}),
    ]


def test_idle_and_busy_close_veto_and_confirm(session_local, tmp_path, monkeypatch):
    called = []
    manager = RunManager(Config(data_dir=tmp_path / "runs"))
    monkeypatch.setattr(manager, "is_active", lambda: True)
    monkeypatch.setattr(manager, "shutdown", lambda: called.append("ncbi"))
    close = app.closing_handler(session_local, manager)
    entered = threading.Event()

    def wait_cancel(req, molecule, op):
        entered.set()
        op.token._event.wait(5)
        op.token.check()

    monkeypatch.setattr(session_local, "_preview", wait_cancel)
    oid = session_local.start(
        "preview", {"molecule": "protein", "input": {"kind": "paste", "text": "M"}}
    )
    assert entered.wait(2) and close() is False
    state = session_local.snapshot()
    assert state["close_request"] == {"reason": "busy", "ncbi_active": True}
    assert not state["operation"]["cancelling"] and called == []

    class Desktop:
        def close_window(self):
            assert not session_local._worker.is_alive()
            assert close()

    application = app.create_app(manager, Desktop(), local_session=session_local)
    client = application.test_client()
    headers = {"X-Kblast-Token": application.config["KBLAST_TOKEN"]}
    assert client.post("/api/local/close", headers=headers, json={"confirm": False}).json == {
        "closing": False
    }
    assert session_local.snapshot()["close_request"] is None and called == []
    assert close() is False
    assert client.post("/api/local/close", headers=headers, json={"confirm": True}).json == {
        "closing": True
    }
    assert called == ["ncbi"] and session_wait(session_local, oid, "cancelled")["result"] is None
    reopened = LocalSession(session_local.root)
    assert app.closing_handler(reopened, manager)()
    assert called == ["ncbi", "ncbi"]


def test_close_held_result_without_cancelling_ncbi(session_real):
    session_run(session_real, "search", session_request())
    called = []
    close = app.closing_handler(
        session_real, SimpleNamespace(is_active=lambda: True, shutdown=lambda: called.append(True))
    )
    assert close() is False and not called
    state = session_real.snapshot()
    assert state["result"] and state["close_request"] == {"reason": "result", "ncbi_active": True}
    session_real.decline_close()
    assert session_real.snapshot()["result"]["id"] == state["result"]["id"]


def test_launch_defers_abandoned_workspace_cleanup(tmp_path, local_home):
    from kblast.local.workspace import Workspace

    abandoned = Workspace(local_home / m.JOBS)
    abandoned.close()
    manager = RunManager(Config(data_dir=tmp_path / "runs"))
    application = app.create_app(manager, local_dir=local_home)
    session = application.extensions["kblast_local"]
    try:
        assert application.test_client().get("/").status_code == 200
        assert abandoned.path.exists()
        session_run(session, "refresh", {})
        assert not abandoned.path.exists()
    finally:
        session.shutdown()
