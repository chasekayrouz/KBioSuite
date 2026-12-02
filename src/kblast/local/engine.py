"""Database building, Library item creation and the search pipeline.

Ports ``reference Engine.swift:3-273``. The engine runs inside one Local operation
on the session's worker thread; every BLAST+ command goes through the supervised
``CommandRunner`` and every stage change is reported with the exact strings of
``kblast.local.models`` (``STAGE_*``, ``stage_running``).

Interactive pipeline: import or pin both sides, build the subject database when it is new,
run the program to an ``-outfmt 11`` archive (``result.asn``), reformat it with
``blast_formatter`` into tabular rows and ingest them into ``results.sqlite``. CSV-only
pipeline: run the program straight to tabular output and stream it into the destination;
no archive, no index, and the workspace is removed when the operation ends.
"""

import gzip
import stat
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from . import exports
from .library import Library, Pin
from .models import (
    ENGINE_TABULAR_NAME,
    RESULT_ARCHIVE_NAME,
    RESULT_INDEX_NAME,
    STAGE_BUILDING_DATABASE,
    STAGE_FORMATTING_INDEX,
    STAGE_INDEXING_HITS,
    STAGE_REBUILDING_DATABASE,
    STAGE_WRITING_CSV,
    SUBJECT_LINK_NAME,
    Cancellation,
    Dataset,
    InputRequest,
    LocalError,
    Manifest,
    Molecule,
    OutputMode,
    Program,
    Role,
    SavedInput,
    SearchRequest,
    sequence_id,
    stage_importing,
    stage_running,
    stage_saving,
    utc_now,
)
from .process import CommandRunner
from .results import ResultIndex, tabular_format
from .sequences import SequenceReader, blast_input, import_input
from .toolchain import Toolchain
from .workspace import Workspace

DATABASE_TITLE = "Kblast managed database"
# ``makeblastdb`` runs from the supervisor's directory alias, whose ``data`` entry links to
# the dataset directory.
ALIAS_FASTA = "data/sequences.fa"
ALIAS_DATABASE = "data/db"
# ``-db`` value of a search: relative to the job workspace through the ``subject-db`` link,
# because BLAST+ splits ``-db`` at spaces.
SEARCH_DATABASE = "subject-db/db"
READER_MARKER = "FASTA-Reader"  # reader errors and title-only advisories in stderr
# Search and formatter parameters shown after a run omit operation-owned files.
PATH_ARGUMENTS = ("-query", "-db", "-out", "-archive")

Stage = Callable[[str], None]
Saved = Callable[[Manifest], None]


def _parameters(arguments: list[str]) -> list[str]:
    return [
        value for i, value in enumerate(arguments)
        if value not in PATH_ARGUMENTS and (i == 0 or arguments[i - 1] not in PATH_ARGUMENTS)
    ]


@dataclass
class RunDetails:
    """What ran, for the Run details view and exported reports
    (``reference Engine.swift:3-19``). Session metadata, never stored."""

    program: Program
    task: str  # ``Toolchain.resolved_task``
    version: str  # first ``-version`` line of the program
    arguments: list[str]  # executable path followed by every argument
    working_directory: str
    formatter_arguments: list[str]
    query: Manifest
    subject: Manifest
    started: str  # ``models.utc_now()`` when the search began
    preparation_seconds: float
    engine_seconds: float
    formatting_seconds: float  # ``blast_formatter``; for CSV-only the CSV export time
    indexing_seconds: float
    first_table_seconds: float  # start to usable hit table
    backend_warnings: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        """Use manifest summaries and omit file paths from the displayed parameter lists."""
        data = dict(self.__dict__)
        data["program"] = self.program.value
        data["query"], data["subject"] = self.query.summary(), self.subject.summary()
        data["arguments"] = self.report_arguments()
        data["formatter_arguments"] = _parameters(self.formatter_arguments)
        return data

    def report_arguments(self) -> list[str]:
        """Arguments safe for an exported report: the executable path and each
        ``PATH_ARGUMENTS`` flag with its value removed
        (``reference Exports.swift:438-441``)."""
        return _parameters(self.arguments[1:])


class CurrentResult:
    """The one interactive result (``reference Engine.swift:20-47``): its job
    workspace (kept until dismissal), both datasets, the mode, the run details and the pins
    on any saved items it uses. ``id`` is the workspace directory name."""

    workspace: Workspace
    query: Dataset
    subject: Dataset
    mode: OutputMode
    details: RunDetails

    def __init__(
        self,
        workspace: Workspace,
        query: Dataset,
        subject: Dataset,
        mode: OutputMode,
        details: RunDetails,
        pins: list[Pin],
    ):
        self.workspace, self.query, self.subject = workspace, query, subject
        self.mode, self.details, self._pins = mode, details, pins

    @property
    def id(self) -> str:
        return self.workspace.path.name

    @property
    def archive(self) -> Path:
        """``workspace.path / "result.asn"``."""
        return self.workspace.path / RESULT_ARCHIVE_NAME

    @property
    def index_path(self) -> Path:
        """``workspace.path / "results.sqlite"``."""
        return self.workspace.path / RESULT_INDEX_NAME

    @property
    def pinned(self) -> list[str]:
        """Ids of the saved items this result holds."""
        return [pin.id for pin in self._pins]

    def index(self) -> ResultIndex:
        """A new read-only ``ResultIndex`` for the calling thread; the caller closes it."""
        return ResultIndex(self.index_path, self.query, self.subject)

    def dismiss(self) -> None:
        """Discard the workspace, then release the pins. Idempotent."""
        try:
            self.workspace.discard()
        finally:
            self.workspace.close()
            for pin in self._pins:
                pin.release()
            self._pins.clear()


@dataclass(frozen=True)
class CsvOutcome:
    """Result of a CSV-only search: the published file, its data row count and the run
    details. Nothing else is kept."""

    destination: Path
    rows: int
    details: RunDetails


def compress_genbank(source: Path, destination: Path, cancel: Cancellation) -> None:
    """Write a gzip copy of an annotated source for a saved database, with ``mtime=0`` and
    no stored file name so equal inputs give equal bytes. Replaces the reference's
    supervised ``/usr/bin/gzip -n -c`` (``reference Engine.swift:143-148``).
    ``cancel`` is checked per chunk."""
    cancel.check()
    with (
        source.open("rb") as reader,
        destination.open("xb") as output,
        gzip.GzipFile(filename="", fileobj=output, mode="wb", mtime=0) as writer,
    ):
        while chunk := reader.read(1 << 20):
            cancel.check()
            writer.write(chunk)
    cancel.check()


_TITLE_WARNINGS = {
    b"FASTA-Reader: Title ends with at least " + suffix
    + b" characters." + gap + b"Was the sequence accidentally put in the title line?"
    for suffix in (b"50 valid amino acid", b"20 valid nucleotide")
    for gap in (b" ", b"  ")
}


def check_reader_warnings(
    stderr: Path, tool: str, cancel: Cancellation, *, include_other: bool = True,
    reported_titles: set[bytes] | None = None,
) -> list[str]:
    """Count exact title advisories and keep whole messages within the display budget.

    The formatter can repeat the search tool's title advisories with different spacing.
    Every byte is still checked for other FASTA reader diagnostics.
    """
    marker = READER_MARKER.lower().encode("ascii")
    counts: Counter[bytes] = Counter()
    limit = remaining = 16_384
    warnings = []
    omitted = False
    tail = b""
    with stderr.open("rb") as messages:
        while chunk := messages.readline(limit + 1):
            cancel.check()
            line = chunk.removesuffix(b"\n").removesuffix(b"\r")
            if not tail and line in _TITLE_WARNINGS:
                counts[line.replace(b"  ", b" ")] += 1
            elif marker in (tail + chunk).lower():
                message = ""
                if not tail and len(chunk) <= limit:
                    message = "\n" + line.decode("utf-8", "replace")
                raise LocalError(
                    f"{tool} reported an input-reading problem. Kblast will not publish a "
                    "potentially altered or incomplete result. Check the supplied source "
                    "sequence." + message
                )
            elif include_other and line.strip():
                if tail or len(chunk) > remaining:
                    omitted = True
                else:
                    warnings.append(line.decode("utf-8", errors="replace"))
                    remaining -= len(chunk)
            tail = b"" if chunk.endswith(b"\n") else chunk[-(len(marker) - 1):]
    if omitted:
        warnings.append("Additional BLAST+ output omitted.")
    for title, count in counts.items():
        if reported_titles is None or title not in reported_titles:
            suffix = f" ({count} occurrences)" if count > 1 else ""
            warnings.append(f"{tool}: {title.decode('ascii')}{suffix}")
    if reported_titles is not None:
        reported_titles.update(counts)
    return warnings


class Engine:
    """Search and Library operations over one Library with one probed Toolchain."""

    library: Library
    tools: Toolchain
    runner: CommandRunner

    def __init__(self, library: Library, tools: Toolchain, runner: CommandRunner):
        self.library = library
        self.tools = tools
        self.runner = runner

    def build_database(
        self, dataset: Dataset, workspace: Workspace, cancel: Cancellation,
        warnings: list[str] | None = None,
    ) -> Dataset:
        cancel.check()
        if dataset.directory.parent != workspace.path or not dataset.directory.is_dir(
            follow_symlinks=False
        ):
            raise LocalError("Build the database in its operation’s staging directory.")
        args = [
            "-in",
            ALIAS_FASTA,
            "-dbtype",
            dataset.manifest.molecule.db_type,
            "-parse_seqids",
            "-out",
            ALIAS_DATABASE,
            "-title",
            DATABASE_TITLE,
        ]
        with blast_input(dataset, dataset.directory, cancel) as fasta:
            args[1] = f"data/{fasta.name}"
            built = self.runner.run(
                self.tools.executable("makeblastdb"), args, workspace=workspace, cancel=cancel,
                directory_alias=dataset.directory,
            )
        notices = check_reader_warnings(built.stderr, "makeblastdb", cancel, include_other=False)
        if warnings is not None:
            warnings.extend(notices)
        self.validate_database(dataset)
        self._verify_build(dataset, workspace, cancel)
        cancel.check()
        manifest = replace(dataset.manifest, database_version=self.tools.versions["makeblastdb"])
        manifest.write(dataset.directory)
        return dataset.with_manifest(manifest)

    def _verify_build(self, dataset: Dataset, workspace: Workspace, cancel: Cancellation) -> None:
        """Open the finished database and look up every canonical ID in a single batch.
        Only identifiers round-trip: BLAST+ can render stored residues differently."""
        cmd = self.tools.executable("blastdbcmd")
        args = ["-db", ALIAS_DATABASE, "-dbtype", dataset.manifest.molecule.db_type]
        options = dict(workspace=workspace, cancel=cancel, directory_alias=dataset.directory)
        self.runner.run(cmd, [*args, "-info"], **options)
        count = 0
        mismatch = "The built database does not match the canonical sequence identifiers."
        with (
            tempfile.NamedTemporaryFile(dir=workspace.path) as batch,
            SequenceReader(dataset) as reader,
        ):
            for count, row in enumerate(reader.each(), 1):
                cancel.check()
                if row.id != sequence_id(count):
                    raise LocalError(mismatch)
                batch.write(f"lcl|{row.id}\n".encode("ascii"))
            if count == 0 or count != dataset.manifest.sequence_count:
                raise LocalError(mismatch)
            batch.flush()
            lookup = self.runner.run(
                cmd, [*args, "-entry_batch", batch.name, "-outfmt", "%i"], **options
            )
        try:
            with lookup.stdout.open("rb") as result:
                for ordinal in range(1, count + 1):
                    cancel.check()
                    actual = result.readline(128).rstrip(b"\r\n").removeprefix(b"lcl|")
                    if actual != sequence_id(ordinal).encode("ascii"):
                        raise LocalError(mismatch)
                if result.read(1):
                    raise LocalError(mismatch)
        finally:
            lookup.stdout.unlink(missing_ok=True)

    def validate_database(self, dataset: Dataset) -> None:
        """Warm reuse checks file metadata only, including split-volume indices."""
        suffix = ".pin" if dataset.manifest.molecule is Molecule.PROTEIN else ".nin"
        try:
            indices = [
                file
                for file in dataset.directory.iterdir()
                if file.name.startswith("db.") and file.name.endswith(suffix)
            ]
            if not indices:
                raise LocalError(
                    "Saved database indices are missing. Dismiss the result, select "
                    "the item in Library, and choose Rebuild database."
                )
            for index in indices:
                status = index.lstat()
                if not stat.S_ISREG(status.st_mode) or status.st_size == 0:
                    raise LocalError(
                        "Saved database indices are unusable. Rebuild this item in Library."
                    )
        except OSError as exc:
            raise LocalError("Cannot inspect the saved database.", details=str(exc)) from exc

    def prepare(
        self,
        request: InputRequest,
        molecule: Molecule,
        role: Role,
        workspace: Workspace,
        cancel: Cancellation,
        pins: list[Pin],
        stage: Stage | None = None,
        saved: Saved | None = None,
        warnings: list[str] | None = None,
    ) -> Dataset:
        """Prepare either side of a search. The caller owns the workspace and the pins
        appended here, including on an exception."""
        cancel.check()
        if isinstance(request.input, SavedInput):
            dataset, pin = self.library.pin_dataset(request.input.id)
            pins.append(pin)
            if dataset.manifest.role != role or dataset.manifest.molecule != molecule:
                raise LocalError(
                    "The saved item has the wrong role or molecule type for this program."
                )
            if role is Role.DATABASE:
                self.validate_database(dataset)
            cancel.check()
            return dataset

        if stage:
            stage(stage_importing(role))
        dataset = import_input(
            request.input,
            molecule,
            role,
            request.template,
            workspace.path / role.value,
            cancel,
            retain_genbank=(lambda src, dst: compress_genbank(src, dst, cancel))
            if role is Role.DATABASE and request.save
            else None,
        )
        if role is Role.DATABASE:
            if stage:
                stage(STAGE_BUILDING_DATABASE)
            dataset = self.build_database(dataset, workspace, cancel, warnings)
        if request.save:
            if stage:
                stage(stage_saving(role))
            dataset = self.library.publish_and_pin(dataset, request.save, cancel, pins, saved)
        cancel.check()
        return dataset

    def create(
        self,
        request: InputRequest,
        role: Role,
        molecule: Molecule,
        cancel: Cancellation,
        stage: Stage | None = None,
        saved: Saved | None = None,
        warnings: list[str] | None = None,
    ) -> Dataset:
        if not request.save:
            raise LocalError("Enter a Library name to save this item.")
        if isinstance(request.input, SavedInput):
            raise LocalError("Choose files or paste sequences to create a Library item.")
        cancel.check()
        pins = []
        with self.library.workspace(staging=True) as workspace:
            try:
                return self.prepare(
                    request, molecule, role, workspace, cancel, pins, stage, saved, warnings
                )
            finally:
                for pin in pins:
                    pin.release()

    def rebuild(
        self, id: str, cancel: Cancellation, stage: Stage | None = None,
        warnings: list[str] | None = None,
    ) -> Dataset:
        cancel.check()
        with self.library.workspace(staging=True) as workspace:
            staged, pin = self.library.stage_and_pin_rebuild(id, workspace)
            with pin:
                if stage:
                    stage(STAGE_REBUILDING_DATABASE)
                built = self.build_database(staged, workspace, cancel, warnings)
                return self.library.finish_rebuild(built, pin, cancel)

    def search(
        self,
        request: SearchRequest,
        cancel: Cancellation,
        stage: Stage | None = None,
        saved: Saved | None = None,
        *,
        before_run: Callable[[], None] | None = None,
    ) -> CurrentResult | CsvOutcome:
        """Run one search (``reference Engine.swift:124-160,184-272``).

        Before any workspace exists: ``request.settings.arguments(program,
        tools.supported(program))``, the program executable, ``request.validate()`` and,
        for interactive modes, ``blast_formatter``.

        Preparation of each side, query first: a saved input is pinned, checked for role and
        molecule ("The saved item has the wrong role or molecule type for this program.")
        and, for a database, validated; nothing is copied or rebuilt. A new input reports
        ``Importing queries``/``Importing subjects`` and is imported into
        ``<workspace>/query`` or ``<workspace>/database`` (annotated sources retained through
        ``compress_genbank``); a new subject then reports ``Building subject database``; a
        requested save reports ``Saving queries``/``Saving database``, publishes, pins the
        published item and calls ``saved``. Completed saves stay when a later step fails or
        is cancelled.

        Then ``subject-db`` is linked to the subject directory and the program runs from the
        workspace as ``-query <absolute fasta> -db subject-db/db -outfmt <format> -out
        <result>`` followed by the settings arguments, reported as ``Running <program>``.
        The format is ``11`` to ``result.asn``, or for CSV-only ``results.tabular_format`` to
        ``engine.tsv`` (aligned columns only when the chosen fields need them). The optional
        ``before_run`` callback runs after both inputs and command arguments are ready. Standard
        error mentioning ``READER_MARKER`` fails the search except for the exact title-only
        advisories. Other standard error text is kept, trimmed, as a backend warning.

        CSV-only: ``Writing CSV``, ``exports.csv_stream`` into ``request.csv_destination``,
        return ``CsvOutcome``; the workspace is discarded.

        Interactive: ``Formatting result index`` runs ``blast_formatter -archive result.asn
        -outfmt <tabular_format(mode.has_alignments)> -max_target_seqs <max_targets> -out
        engine.tsv``; ``Indexing hits`` ingests it into a new ``ResultIndex`` and removes the
        tabular file; return a ``CurrentResult`` that keeps the workspace and the pins. On
        any failure or cancellation the workspace is discarded and the pins released.
        """
        program = request.program
        settings = request.settings.arguments(program, self.tools.supported(program))
        executable = self.tools.executable(program.value)
        request.validate()
        csv = request.mode is OutputMode.CSV
        formatter = None if csv else self.tools.executable("blast_formatter")
        cancel.check()
        workspace = self.library.workspace()
        start, started = time.monotonic(), utc_now()
        report = stage or (lambda _: None)
        pins: list[Pin] = []
        warnings = []
        retained = False
        try:
            query = self.prepare(
                request.query, program.query, Role.QUERY, workspace, cancel, pins, stage, saved
            )
            subject = self.prepare(
                request.subject,
                program.subject,
                Role.DATABASE,
                workspace,
                cancel,
                pins,
                stage,
                saved,
                warnings,
            )
            (workspace.path / SUBJECT_LINK_NAME).symlink_to(subject.directory)
            preparation = time.monotonic() - start
            tabular = workspace.path / ENGINE_TABULAR_NAME
            archive = workspace.path / RESULT_ARCHIVE_NAME
            aligned = request.csv.needs_sequences if csv else request.mode.has_alignments
            args = [
                "-query",
                str(query.fasta),
                "-db",
                SEARCH_DATABASE,
                "-outfmt",
                tabular_format(aligned) if csv else "11",
                "-out",
                str(tabular if csv else archive),
                *settings,
            ]
            with blast_input(query, workspace.path, cancel) as fasta:
                args[1] = str(fasta)
                if before_run:
                    before_run()
                report(stage_running(program))
                command = self.runner.run(executable, args, workspace=workspace, cancel=cancel)
            query_titles = set()
            warnings.extend(check_reader_warnings(
                command.stderr, program.value, cancel, reported_titles=query_titles
            ))
            details = RunDetails(
                program,
                self.tools.resolved_task(program),
                self.tools.versions[program.value],
                [str(executable), *args],
                str(workspace.path),
                [],
                query.manifest,
                subject.manifest,
                started,
                preparation,
                command.seconds,
                0,
                0,
                0,
                warnings,
            )
            if csv:
                report(STAGE_WRITING_CSV)
                before = time.monotonic()
                rows = exports.csv_stream(
                    tabular, query, subject, request.csv, request.csv_destination, workspace, cancel
                )
                details.formatting_seconds = time.monotonic() - before
                return CsvOutcome(request.csv_destination, rows, details)

            report(STAGE_FORMATTING_INDEX)
            details.formatter_arguments = [
                "-archive",
                str(archive),
                "-outfmt",
                tabular_format(aligned),
                "-max_target_seqs",
                str(request.settings.max_targets),
                "-out",
                str(tabular),
            ]
            formatted = self.runner.run(
                formatter, details.formatter_arguments, workspace=workspace, cancel=cancel
            )
            warnings.extend(check_reader_warnings(
                formatted.stderr, "blast_formatter", cancel, reported_titles=query_titles
            ))
            details.formatting_seconds = formatted.seconds
            report(STAGE_INDEXING_HITS)
            before = time.monotonic()
            with ResultIndex(
                workspace.path / RESULT_INDEX_NAME, query, subject, create=True
            ) as index:
                index.ingest(tabular, aligned, cancel)
            details.indexing_seconds = time.monotonic() - before
            tabular.unlink()
            cancel.check()
            details.first_table_seconds = time.monotonic() - start
            result = CurrentResult(workspace, query, subject, request.mode, details, pins)
            retained = True
            return result
        finally:
            if not retained:
                try:
                    workspace.discard()
                finally:
                    for pin in pins:
                        pin.release()
