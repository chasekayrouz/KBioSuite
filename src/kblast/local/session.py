"""The Local BLAST session: one operation at a time, one current result, one snapshot.

Replaces the reference's application model (app target ``AppModel.swift:45-432`` and the
result presentation of ``ResultsView.swift:27-175``) with a thread-safe object that the
route layer calls. It owns the ``Library``, the ``CommandRunner``, the probed ``Toolchain``
and ``Engine``, the stored ``Preferences``, the running operation and the current result.

Rules:

- All mutations (search, create, rebuild, delete, rename, export, preview, toolchain probe,
  dismiss, Library refresh) run one at a time on a single worker thread. ``start`` validates
  synchronously, so the caller gets a precise refusal instead of a failed operation, and
  returns as soon as the worker has the job. A Local operation may run while an NCBI run is
  active; the two never share state.
- Read methods never block on the worker: they read published state (the Library on disk,
  the current result's index through a per-call read-only connection).
- A result survives until it is dismissed, replaced by a new search or the window closes.
  While it exists its saved items are pinned and the toolchain cannot change.
- Opening the session takes the Library instance lock and loads
  preferences. It runs no BLAST+ probe; the first probe is a ``toolchain`` operation started
  by the page. The GUI defers recovery to its first Local worker operation.
- Without the supervisor helper every operation that needs BLAST+ is refused with
  ``process.SUPERVISOR_MISSING``; Library browsing, rename, delete and preferences still
  work.

The snapshot shape, the per-kind payloads and every status code are specified in the module
docstring of ``kblast.local.routes``; this class is their implementation.
"""

import os
import queue
import threading
import time
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from . import exports
from . import models as m
from .engine import CsvOutcome, Engine
from .library import Library
from .models import LocalError, OperationKind
from .process import SUPERVISOR_MISSING, CommandRunner
from .sequences import PREVIEW_LIMIT_MESSAGE, SequenceReader, preview_names
from .toolchain import Toolchain, resolve_source, shared_record_exists

# Completion sentences placed in ``outcome.message``.
SEARCH_COMPLETE = "Search complete."
CSV_COMPLETE = (
    "CSV complete · {rows} {unit} · engine {seconds:.3f} s. No interactive result was kept."
)
CSV_EMPTY = "CSV complete · 0 rows (header only). No interactive result was kept."
EXPORT_COMPLETE = "Export complete: {name}"
CREATE_COMPLETE = "Saved {name}"
REBUILD_COMPLETE = "Rebuilt {name}"
RENAME_COMPLETE = "Renamed to {name}"
DELETE_COMPLETE = "Deleted {name}"
PREVIEW_COMPLETE = "Name preview ready."
DISMISS_COMPLETE = "Result dismissed."
REFRESH_COMPLETE = "Library refreshed."
TOOLCHAIN_READY = "BLAST+ {version} is ready."
TOOLCHAIN_REQUIRED = "BLAST+ is not ready. Open Settings to check or choose a BLAST+ folder."
REVEAL_REFUSED = "Kblast can reveal only the Library folder and files exported in this session."
SHUTDOWN_SECONDS = 10.0


def checked_destination(value, root):
    path = m.absolute_path(value, "The destination")
    if path.is_dir() or not path.parent.is_dir():
        raise LocalError("Choose a file in an existing destination folder.")
    # Atomic publication replaces the named directory entry. Keep the instance lock,
    # canonical datasets and leased workspaces intact, also through parent symlinks.
    target = path.parent.resolve() / path.name
    reserved = {
        name.casefold()
        for name in (
            m.SAVED_QUERIES,
            m.SAVED_DATABASES,
            m.JOBS,
            m.STAGING,
            m.INSTANCE_LOCK_NAME,
            m.PREFERENCES_NAME,
        )
    }
    for entry in (target, *target.parents):
        if entry.name.casefold() in reserved and root.exists() and entry.parent.samefile(root):
            raise LocalError("Choose a destination outside the managed Library files.")
    return path


def checked_file(path):
    if not path.is_file() or not os.access(path, os.R_OK):
        raise LocalError(f"Choose a readable input file: {path}")
    return path


def _same_directory(path, before):
    try:
        return os.path.samestat(before, path.lstat())
    except FileNotFoundError:
        return False


def _notice(manifest):
    return {"id": manifest.id, "name": manifest.name, "role": manifest.role.value}


def _item_outcome(message, item, warnings):
    if warnings:
        item = {**item, "backend_warnings": warnings}
    return dict(message=message.format(name=item["name"]), item=item)


def _result_summary(result):
    program = result.details.program
    query, subject = result.query.manifest, result.subject.manifest
    with result.index() as index:
        return {
            "id": result.id,
            "program": program.value,
            "mode": result.mode.value,
            "has_alignments": result.mode.has_alignments,
            "has_overview": result.mode is m.OutputMode.OVERVIEW,
            "query": query.summary(),
            "subject": subject.summary(),
            "query_count": query.sequence_count,
            "subject_count": subject.sequence_count,
            "hit_count": index.hit_count,
            "hsp_count": index.hsp_count,
            "first_query": m.sequence_id(1),
            "pinned": result.pinned,
            "query_unit": program.query.unit,
            "subject_unit": program.subject.unit,
            "query_step": program.query_step,
            "subject_step": program.subject_step,
            "details": result.details.to_json(),
        }


@dataclass
class _Operation:
    kind: OperationKind
    stage: str
    id: str = field(default_factory=m.new_uuid)
    started: str = field(default_factory=m.utc_now)
    begin: float = field(default_factory=time.monotonic)
    token: m.Cancellation = field(default_factory=m.Cancellation)
    saved: list = field(default_factory=list)
    pins: set = field(default_factory=set)

    def wire(self):
        return {
            "id": self.id,
            "kind": self.kind.value,
            "stage": self.stage,
            "started": self.started,
            "elapsed": time.monotonic() - self.begin,
            "cancelling": self.token.cancelled,
            "saved": list(self.saved),
        }


class LocalSession:
    """One worker owns mutations. Readers lease the published result through retirement."""

    def __init__(
        self,
        root: Path,
        *,
        supervisor=None,
        resources_root=None,
        desktop=False,
        allow_unavailable=False,
        defer_recovery=False,
    ):
        self.root = Path(root).absolute()
        self.desktop = desktop
        self.resources_root = resources_root
        self.runner = CommandRunner(supervisor)
        self.library = None
        self._prefs = m.Preferences()
        self._problem = None
        try:
            self.library = Library(self.root, defer_recovery=defer_recovery)
            self.root = self.library.root
            self._prefs = self.library.load_preferences()
        except (OSError, LocalError) as exc:
            if not allow_unavailable:
                raise
            self._problem = str(exc)
        source = resolve_source(self._prefs, resources_root)
        self.engine = Engine(self.library, Toolchain(source, source.folder), self.runner)
        shared = shared_record_exists(resources_root)
        self._state = m.ToolchainState.UNCHECKED
        self._tools = self.engine.tools.to_json(shared, self._state)
        self._condition = threading.Condition(threading.RLock())
        self._preferences_lock = threading.Lock()
        self._queue = queue.SimpleQueue()
        self._worker = None
        self._needs_recovery = defer_recovery
        self._operation = self._outcome = self._result = self._summary = None
        self._catalog = None
        self._revision = 0
        self._readers = 0
        self._exports = set()
        self._close_request = None
        self._closing = False
        self._close_accepted = False

    def snapshot(self) -> dict[str, Any]:
        with self._condition:
            tool = self._tools
            pending = self._operation and self._operation.kind is OperationKind.TOOLCHAIN
            if pending:
                tool = {**tool, "state": "checking", "message": None}
            available = self.runner.available
            blocked = self._problem or (
                "The Local BLAST session is closing." if self._closing else None
            )
            blocked = blocked or (None if available else SUPERVISOR_MISSING)
            if blocked is None and tool["state"] != "ready":
                blocked = (
                    tool["message"]
                    or self.engine.tools.source.problem
                    or (
                        "Checking BLAST+ executables."
                        if pending
                        else "BLAST+ has not been checked yet."
                    )
                )
            return deepcopy(
                {
                    "desktop": self.desktop,
                    "cores": os.cpu_count() or 1,
                    "can_run": blocked is None,
                    "blocked": blocked,
                    "library": {
                        "root": str(self.root),
                        "revision": self._revision,
                        "busy_workspaces": self.library.busy_workspaces if self.library else [],
                        "recovery_diagnostics": (
                            self.library.recovery_diagnostics if self.library else []
                        ),
                    },
                    "supervisor": {
                        "available": available,
                        "message": None if available else SUPERVISOR_MISSING,
                    },
                    "toolchain": tool,
                    "operation": self._operation.wire() if self._operation else None,
                    "outcome": self._outcome,
                    "result": self._summary,
                    "close_request": self._close_request,
                }
            )

    def _usable(self):
        if self._closing or self._close_accepted or self._problem:
            raise LocalError(self._problem or "The Local BLAST session is closing.")

    def _ready(self):
        if not self.runner.available:
            raise LocalError(SUPERVISOR_MISSING)
        if self._state is not m.ToolchainState.READY:
            raise LocalError(TOOLCHAIN_REQUIRED)

    def _current(self, result_id):
        if not m.is_uuid(result_id):
            raise LocalError("Choose a valid result identifier.")
        if self._result is None or self._result.id != result_id:
            raise m.ResultExpired(result_id)
        return self._result

    def _validate_side(self, side, molecule, role):
        side.template.validate(molecule)
        if isinstance(side.input, m.FilesInput):
            for path in side.input.paths:
                checked_file(path)
        if isinstance(side.input, m.SavedInput):
            data = self.library.dataset(side.input.id)
            if data.manifest.role != role or data.manifest.molecule != molecule:
                raise LocalError(
                    "The saved item has the wrong role or molecule type for this program."
                )
        if side.save and side.save.replacing:
            data = self.library.dataset(side.save.replacing)
            if data.manifest.role != role:
                raise LocalError("The item to replace has the wrong Library role.")

    def _check_saves(self, sides):
        for side, role in sides:
            if side.save:
                self.library._check_name(side.save.name, role, side.save.replacing)
        for side, _ in sides:
            if side.save and side.save.replacing:
                self.library._unused(side.save.replacing)

    def _prepare(self, kind, data, op):
        """Validate before accepting the operation. The closure captures immutable inputs."""
        if kind is OperationKind.SEARCH:
            discard = data.get("discard_current", False)
            if type(discard) is not bool:
                raise LocalError("discard_current must be a boolean.")
            req = m.SearchRequest.from_json(data, self._prefs)
            self._ready()
            if req.mode != m.OutputMode.CSV and ("csv" in data or "csv_destination" in data):
                raise LocalError("CSV options belong to CSV-only mode.")
            req.settings.arguments(req.program, self.engine.tools.supported(req.program))
            req.validate()
            if req.csv_destination:
                checked_destination(str(req.csv_destination), self.root)
            sides = [(req.query, m.Role.QUERY), (req.subject, m.Role.DATABASE)]
            for side, role in sides:
                molecule = req.program.query if role is m.Role.QUERY else req.program.subject
                self._validate_side(side, molecule, role)
                if isinstance(side.input, m.SavedInput):
                    op.pins.add(side.input.id)
            self._check_saves(sides)
            if "expected_result" in data:
                if not discard:
                    raise LocalError("Confirm replacement before naming the result to discard.")
                self._current(data["expected_result"])
            if self._result and not discard:
                raise m.HoldsResult(self._result.id, True)
            return lambda: self._search(req, op)
        if kind in (OperationKind.CREATE, OperationKind.PREVIEW):
            create = kind is OperationKind.CREATE
            allowed = (
                ("role", "molecule", "input", "template", "save")
                if create
                else ("molecule", "input", "template")
            )
            m._object(data, "The Library request", allowed)
            molecule = m._choice(m.Molecule, data.get("molecule"), "The molecule")
            role = m._choice(m.Role, data.get("role"), "The role") if create else m.Role.QUERY
            req = m.InputRequest.from_json(
                {k: v for k, v in data.items() if k in ("input", "template", "save")},
                self._prefs.template(molecule),
            )
            if isinstance(req.input, m.SavedInput):
                raise LocalError("Choose files or paste sequences.")
            self._validate_side(req, molecule, role)
            if not create:
                return lambda: self._preview(req, molecule, op)
            if req.save is None:
                raise LocalError("Enter a Library name to save this item.")
            if role is m.Role.DATABASE:
                self._ready()
            self._check_saves([(req, role)])
            return lambda: self._create(req, role, molecule, op)
        if kind in (OperationKind.DELETE, OperationKind.REBUILD, OperationKind.RENAME):
            keys = ("id", "name") if kind is OperationKind.RENAME else ("id",)
            m._object(data, "The Library action", keys)
            item = self.library.dataset(data.get("id")).manifest
            if kind is OperationKind.RENAME:
                name = m._string(data.get("name"), "The Library name")
                self.library._check_name(
                    name,
                    item.role,
                    item.id,
                    "That Library name is already used. Choose another name.",
                )
            else:
                name = None
                if kind is OperationKind.REBUILD:
                    if item.role is not m.Role.DATABASE:
                        raise LocalError("Only databases can be rebuilt.")
                    self._ready()
                    op.pins.add(item.id)
                self.library._unused(item.id)
            return lambda: self._change_item(item, name, op)
        if kind is OperationKind.TOOLCHAIN:
            m._object(data, "The toolchain request", ("path", "source"))
            if not self.runner.available:
                raise LocalError(SUPERVISOR_MISSING)
            changes = {}
            if "path" in data:
                path = m.absolute_path(data["path"], "The BLAST+ folder")
                if "source" in data or not path.is_dir():
                    raise LocalError("Choose an existing BLAST+ folder.")
                changes["blast_folder"] = str(path)
            elif "source" in data:
                if data["source"] not in ("shared", "discover"):
                    raise LocalError("Choose shared Resources or automatic discovery.")
                shared = data["source"] == "shared"
                if shared and not shared_record_exists(self.resources_root):
                    raise LocalError("No Kblast shared Resources record exists.")
                changes.update(blast_folder=None, use_shared_resources=shared)
            if self._result:
                raise m.HoldsResult(self._result.id, False)
            prefs = replace(self._prefs, **changes)
            return lambda: self._probe(prefs, changes, op)
        if kind is OperationKind.EXPORT:
            m._object(data, "An export", ("result", "format", "destination", "scope", "options"))
            result = self._current(data.get("result"))
            fmt = m._choice(m.ExportFormat, data.get("format"), "The export format")
            scope = m.ResultScope.from_json(data.get("scope", {}))
            path = checked_destination(data.get("destination"), self.root)
            if fmt.whole_run and scope.restricted:
                raise LocalError(exports.WHOLE_RUN_SCOPE)
            if fmt is m.ExportFormat.SVG and result.mode is not m.OutputMode.OVERVIEW:
                raise LocalError(exports.NO_OVERVIEW)
            if not fmt.delimited and "options" in data:
                raise LocalError("Delimited field options apply only to CSV and TSV.")
            options = m.DelimitedOptions.from_json(data.get("options", {}), fmt.delimiter or ",")
            options.validate()
            op.stage = m.stage_exporting(fmt)
            return lambda: self._export(result, fmt, path, scope, options, op)
        if kind is OperationKind.DISMISS:
            m._object(data, "Dismiss result", ("result",))
            self._current(data.get("result"))
            old = self._detach()
            return lambda: self._dismiss(old)
        m._object(data, "Refresh Library", ())
        return lambda: self._refresh(op)

    def start(self, kind: OperationKind, payload: dict[str, Any]) -> str:
        with self._condition:
            self._usable()
            if self._operation:
                op = self._operation
                raise m.Busy(op.id, op.kind, op.stage)
            kind = m._choice(OperationKind, kind, "The operation")
            if not isinstance(payload, dict):
                raise LocalError("The request must be a JSON object.")
            op = _Operation(kind, m.INITIAL_STAGES.get(kind, ""))
            # Populate the cheap manifest listing before the first worker takes Library locks.
            if self._catalog is None:
                self._catalog = self.library.items(account_disk=False)
            work = self._prepare(kind, payload, op)
            if self._worker is None:
                self._worker = threading.Thread(target=self._run, name="kblast-local", daemon=True)
                self._worker.start()
            self._operation, self._outcome = op, None
            self._queue.put((op, work))
            return op.id

    def _run(self):
        try:
            while job := self._queue.get():
                op, work = job
                outcome = dict(
                    operation_id=op.id,
                    kind=op.kind.value,
                    status="completed",
                    details=None,
                    item=None,
                    export=None,
                    csv=None,
                    preview=None,
                )
                try:
                    if self._needs_recovery and op.kind is not OperationKind.REFRESH:
                        self.library.recover()
                        self._needs_recovery = False
                    outcome.update(work())
                except m.Cancelled:
                    message = (
                        m.SEARCH_CANCELLED_MESSAGE if op.kind is OperationKind.SEARCH
                        else m.CANCELLED_MESSAGE
                    )
                    outcome.update(status="cancelled", message=message)
                except Exception as exc:
                    outcome.update(
                        status="failed",
                        message=str(exc),
                        details=getattr(exc, "details", None) or str(exc),
                    )
                with self._condition:
                    outcome.update(
                        saved=list(op.saved),
                        finished=m.utc_now(),
                        elapsed=time.monotonic() - op.begin,
                    )
                    self._operation, self._outcome = None, outcome
                    self._condition.notify_all()
                del work, job  # a completed search draft may contain a large pasted input
        finally:
            self._finish_shutdown()

    def _stage(self, op, stage):
        with self._condition:
            if self._operation is op and not op.token.cancelled:
                op.stage = stage
        op.token.check()

    def _saved(self, op, manifest):
        with self._condition:
            if self._operation is not op:
                return
            op.saved.append(_notice(manifest))
            op.pins.add(manifest.id)
        self._catalog_changed(self.library.items(account_disk=False))

    def _detach(self):
        old = self._result
        self._result = self._summary = None
        return old

    def _retire(self, old):
        if old is not None:
            with self._condition:
                self._condition.wait_for(lambda: not self._readers)
            try:
                old.dismiss()
            except LocalError as exc:
                with self._condition:
                    self.library.recovery_diagnostics.append(str(exc))
                    if old.id not in self.library.busy_workspaces:
                        self.library.busy_workspaces.append(old.id)
                raise

    def _search(self, req, op):
        def before_run():
            # Reused Library items now have their own pins. Serialize discard with cancel,
            # and keep the old workspace alive for readers that already hold it.
            with self._condition:
                op.token.check()
                old = self._detach()
            self._retire(old)

        result = self.engine.search(
            req, op.token, lambda s: self._stage(op, s), lambda m: self._saved(op, m),
            before_run=before_run,
        )
        if isinstance(result, CsvOutcome):
            path = result.destination
            with self._condition:
                self._exports.add(path)
            rows, seconds = result.rows, result.details.engine_seconds
            message = CSV_EMPTY
            if rows:
                message = CSV_COMPLETE.format(
                    rows=rows, unit="row" if rows == 1 else "rows", seconds=seconds
                )
            return dict(
                message=message,
                csv=dict(path=str(path), name=path.name, rows=rows, engine_seconds=seconds,
                         backend_warnings=result.details.backend_warnings),
            )
        try:
            summary = _result_summary(result)
            with self._condition:
                op.token.check()
                self._result, self._summary = result, summary
        except BaseException:
            result.dismiss()
            raise
        return dict(message=SEARCH_COMPLETE)

    def _create(self, req, role, molecule, op):
        warnings = []
        try:
            item = self.engine.create(
                req,
                role,
                molecule,
                op.token,
                lambda s: self._stage(op, s),
                lambda m: self._saved(op, m),
                warnings=warnings,
            ).manifest
            notice = _notice(item)
        except m.Cancelled:
            if not op.saved:
                raise
            notice = op.saved[-1]  # Create already committed before the cancel arrived.
        return _item_outcome(CREATE_COMPLETE, notice, warnings)

    def _preview(self, req, molecule, op):
        names, limited = preview_names(req.input, molecule, req.template, op.token)
        op.token.check()
        return dict(message=PREVIEW_LIMIT_MESSAGE if limited else PREVIEW_COMPLETE,
                    preview={"names": names})

    def _catalog_changed(self, items):
        with self._condition:
            self._catalog = items
            self._revision += 1

    def _change_item(self, item, name, op):
        op.token.check()
        warnings = []
        if op.kind is OperationKind.RENAME:
            self.library.rename(item.id, name)
            item = self.library.dataset(item.id).manifest
            message = RENAME_COMPLETE
        elif op.kind is OperationKind.REBUILD:
            item = self.engine.rebuild(item.id, op.token, warnings=warnings).manifest
            message = REBUILD_COMPLETE
        else:
            self.library.delete(item.id)
            message = DELETE_COMPLETE
        self._catalog_changed(self.library.items(account_disk=False))
        return _item_outcome(message, _notice(item), warnings)

    def _probe(self, prefs, changes, op):
        source = resolve_source(prefs, self.resources_root)
        with self.library.workspace() as workspace:
            tools = Toolchain.detect(source, self.runner, workspace, op.token)
        shared = shared_record_exists(self.resources_root)
        wire = tools.to_json(shared)
        with self._preferences_lock:
            op.token.check()
            if changes:
                self._store_preferences(replace(self._prefs, **changes))
            with self._condition:
                self.engine.tools, self._tools, self._state = tools, wire, tools.state
        return dict(message=tools.message or TOOLCHAIN_READY.format(version=tools.version))

    def _export(self, result, fmt, path, scope, options, op):
        exports.export(result, self.engine, fmt, path, scope, options, op.token)
        with self._condition:
            self._exports.add(path)
        return dict(
            message=EXPORT_COMPLETE.format(name=path.name),
            export={"path": str(path), "name": path.name, "format": fmt.value},
        )

    def _dismiss(self, old):
        self._retire(old)
        return dict(message=DISMISS_COMPLETE)

    def _refresh(self, op):
        op.token.check()
        busy = self.library.recover()
        self._needs_recovery = False
        if self._result and self._result.id in busy:
            busy.remove(self._result.id)
        items = self.library.items(account_disk=True, cancel=op.token)
        op.token.check()
        with self._condition:
            self.library.busy_workspaces = busy
            self._catalog_changed(items)
        return dict(message=REFRESH_COMPLETE)

    def cancel(self, operation_id: str) -> bool:
        with self._condition:
            op = self._operation
            if op is None or op.id != operation_id:
                return False
            op.token.cancel()
            op.stage = m.STAGE_CANCELLING
            return True

    def dismiss(self) -> str:
        with self._condition:
            if not self._result:
                raise LocalError("There is no current result.")
            return self.start(OperationKind.DISMISS, {"result": self._result.id})

    def library_listing(self) -> dict[str, Any]:
        with self._condition:
            self._usable()
            if self._catalog is None:
                self._catalog = self.library.items(account_disk=False)
            pins = set(self._result.pinned if self._result else ())
            if self._operation:
                pins.update(self._operation.pins)
            items, revision = self._catalog, self._revision
        rows = []
        for item in items:
            manifest = item.manifest
            programs = [
                p.value
                for p in m.Program
                if (p.query if manifest.role is m.Role.QUERY else p.subject) == manifest.molecule
            ]
            rows.append(
                manifest.summary()
                | {"bytes": item.bytes, "in_use": item.id in pins, "programs": programs}
            )
        return {"revision": revision, "items": rows, "totals": Library.totals(items)}

    @contextmanager
    def _library_reader(self, item_id):
        # Open both files from the same publication. A replacement swaps the entire
        # directory atomically; retry an open that overlaps the swap. Once open, file
        # descriptors remain valid across retirement and pin no Library mutation.
        with self._condition:
            self._usable()
        if not m.is_uuid(item_id):
            raise m.NotFound("Unknown Library item.")
        for role in m.Role:
            path = self.library._folder(role) / item_id
            for _ in range(2):
                try:
                    before = path.lstat()
                except FileNotFoundError:
                    break
                try:
                    dataset = self.library._read_item(path, role)
                    reader = SequenceReader(dataset)
                except OSError, LocalError:
                    if _same_directory(path, before):
                        raise
                    continue
                with reader:
                    if _same_directory(path, before):
                        yield dataset, reader
                        return
        raise m.NotFound("Saved item no longer exists. Choose another item.")

    def library_sequences(self, item_id: str, offset: int, limit: int, filter: str) -> dict:
        if offset < 0 or not 1 <= limit <= m.SEQUENCE_PAGE_SIZE:
            raise LocalError("Choose a valid sequence page.")
        with self._library_reader(item_id) as (_, reader):
            return dict(
                item=item_id,
                rows=[r.to_json() for r in reader.page(offset, limit, filter)],
                total=reader.count(filter),
                offset=offset,
                limit=limit,
                filter=filter,
            )

    @staticmethod
    def _sequence(dataset, reader, sequence_id, full):
        if not m.is_sequence_id(sequence_id):
            raise m.NotFound("Unknown sequence.")
        info = reader.info(sequence_id, metadata=True)
        sequence = reader.sequence(info, limit=None if full else m.PREVIEW_RESIDUES + 1)
        return info.to_json() | dict(
            unit=dataset.manifest.molecule.unit,
            residues=sequence if full else sequence[: m.PREVIEW_RESIDUES],
            truncated=not full and len(sequence) > m.PREVIEW_RESIDUES,
        )

    def library_sequence(self, item_id: str, sequence_id: str, full: bool) -> dict:
        with self._library_reader(item_id) as (dataset, reader):
            return self._sequence(dataset, reader, sequence_id, full) | {"item": item_id}

    @contextmanager
    def _read_result(self, result_id):
        with self._condition:
            result = self._current(result_id)
            self._readers += 1
        try:
            yield result
        finally:
            with self._condition:
                self._readers -= 1
                self._condition.notify_all()

    def result_queries(self, result_id: str, offset: int, limit: int, filter: str) -> dict:
        with self._read_result(result_id) as result, result.index() as index:
            return index.query_page(offset, limit, filter)

    def result_hits(
        self, result_id: str, query_id: str, offset: int, limit: int, sort: str, filter: str
    ) -> dict:
        with self._read_result(result_id) as result, result.index() as index:
            if not m.is_sequence_id(query_id):
                raise m.NotFound("Unknown result query.")
            return index.hit_page(
                query_id, offset, limit, m._choice(m.HitSort, sort, "Sort"), filter
            )

    def result_alignment(self, result_id: str, hit_id: int, hsp_index: int, column: int) -> dict:
        with self._read_result(result_id) as result, result.index() as index:
            if not result.mode.has_alignments:
                raise LocalError("This run did not request alignments.")
            return index.alignment(hit_id, result.details.program, hsp_index, column)

    def result_subject(self, result_id: str, hit_id: int) -> dict:
        with self._read_result(result_id) as result, result.index() as index:
            return index.inspect_subject(hit_id)

    def result_sequence(self, result_id: str, role: str, sequence_id: str, full: bool) -> dict:
        with self._read_result(result_id) as result:
            if role not in ("query", "subject"):
                raise LocalError("Choose the query or subject role.")
            dataset = result.query if role == "query" else result.subject
            with SequenceReader(dataset) as reader:
                return self._sequence(dataset, reader, sequence_id, full) | {"role": role}

    def preferences(self) -> dict:
        with self._condition:
            return self._prefs.wire()

    def _store_preferences(self, prefs):
        self.library.save_preferences(prefs)
        with self._condition:
            self._prefs = prefs

    def update_preferences(self, data: dict) -> dict:
        with self._preferences_lock:
            self._usable()
            prefs = self._prefs.updated(data)
            self._store_preferences(prefs)
            return prefs.wire()

    def revealable(self, path: Path) -> bool:
        with self._condition:
            return path == self.root or path in self._exports

    def needs_close_confirmation(self) -> str | None:
        with self._condition:
            if self._closing:
                return None
            return "busy" if self._operation else "result" if self._result else None

    def request_close(self, ncbi_active: bool = False) -> str | None:
        with self._condition:
            reason = self.needs_close_confirmation()
            if reason:
                self._close_request = {"reason": reason, "ncbi_active": ncbi_active}
            else:
                self._close_accepted = True
            return reason

    def decline_close(self) -> None:
        with self._condition:
            self._close_request = None

    def _finish_shutdown(self):
        with self._condition:
            old = self._detach()
        try:
            self._retire(old)
        finally:
            if self.library:
                self.library.close()

    def shutdown(self, timeout: float = SHUTDOWN_SECONDS) -> None:
        with self._condition:
            worker = self._worker
            if not self._closing:
                self._closing = True
                self._close_request = None
                if self._operation:
                    self.cancel(self._operation.id)
                if worker:
                    self._queue.put(None)
                else:
                    self._finish_shutdown()
        if worker:
            worker.join(timeout)
