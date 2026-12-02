"""Canonical sequence storage: ``sequences.fa`` plus its SQLite index, and the importer.

Ports ``reference Sequences.swift:53-244`` (writer, reader, importer),
``reference Support.swift:110-174`` (incremental line reader and in-place text
writer) and ``reference SQLite.swift:4-89`` (connection settings and cancellable
statements). ``results`` and ``exports`` import ``Lines``, ``TextWriter``, ``connect`` and
``cancellable`` from here.

Canonical format, shared with the result index and BLAST+:

- ``sequences.fa``: for each sequence the line ``>kb<N> <display name>`` then one line with
  the complete sequence. ``N`` counts from 1 in import order.
- ``sequences.sqlite``: table ``seq`` (``SEQ_SCHEMA``). ``length`` is the sequence's UTF-8
  byte count and ``offset`` the byte position of its first residue in ``sequences.fa``.
  ``provenance`` is ``Provenance.encode()`` text.
"""

import codecs
import errno
import io
import os
import sqlite3
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from .fasta import first_incompatible, parse_fasta
from .genbank import parse_genbank
from .models import (
    ANNOTATIONS_NAME,
    FASTA_NAME,
    INDEX_NAME,
    MANIFEST_NAME,
    PREVIEW_NAMES,
    Cancellation,
    Dataset,
    FilesInput,
    LocalError,
    Manifest,
    Molecule,
    NameTemplate,
    NotFound,
    PasteInput,
    Provenance,
    Role,
    SequenceInfo,
    is_single_line,
    new_uuid,
    sequence_id,
    strip_local_prefix,
    utc_now,
)
from .textrules import debug_description, drop_leading_whitespace, find_character, has_prefix
from .workspace import ensure_directory

SEQ_SCHEMA = (
    "CREATE TABLE seq (id TEXT PRIMARY KEY, ordinal INTEGER UNIQUE, name TEXT NOT NULL, "
    "length INTEGER NOT NULL, offset INTEGER NOT NULL, provenance TEXT NOT NULL)"
)
# Applied to every writable connection, in this order.
WRITER_PRAGMAS = (
    "PRAGMA journal_mode=DELETE",
    "PRAGMA synchronous=FULL",
    "PRAGMA cache_size=-2048",
    "PRAGMA cache_spill=512",
    # SQLite 3.53 can store the threshold while leaving spilling disabled.
    "PRAGMA cache_spill=ON",
    "PRAGMA temp_store=FILE",
)
BUSY_TIMEOUT_MS = 5000
PROGRESS_INTERVAL = 1000  # SQLite virtual-machine steps between cancellation checks
READ_CHUNK = 65_536
PASTE_NAME = "paste.input"  # temporary file a pasted input is parsed from
PASTE_SOURCE = "Pasted input"  # its ``source`` in provenance and manifests
WRITE_BUFFER = 1 << 20  # bytes a ``TextWriter`` holds before writing them out
BYTE_ORDER_MARK = "\ufeff"

_SOURCE_CHANGED = (
    "The source file changed while it was being imported. Finish editing it and import again."
)
_ROW = "id,ordinal,name,length,offset"
_NAME_FILTER = "instr(lower(name),lower(?))>0"


def connect(path: Path, *, read_only: bool = False) -> sqlite3.Connection:
    """Open a SQLite database the way the reference does
    (``reference SQLite.swift:6-21``).

    The connection is in autocommit mode (``isolation_level=None``) so the explicit
    ``BEGIN IMMEDIATE``/``COMMIT`` statements of the ports mean what they say, has URI
    filenames enabled, a 5,000 ms busy timeout and ``check_same_thread=False`` (callers keep
    one connection per thread). ``read_only`` opens ``Path.resolve().as_uri() + "?mode=ro"``
    and must fail when the file is missing; otherwise the file is created when absent
    (``?mode=rwc``) and ``WRITER_PRAGMAS`` are applied. Failure raises ``LocalError("Cannot
    open local sequence index.")``.
    """
    connection = None
    try:
        uri = Path(path).resolve().as_uri() + ("?mode=ro" if read_only else "?mode=rwc")
        connection = sqlite3.connect(
            uri,
            uri=True,
            isolation_level=None,
            check_same_thread=False,
            timeout=BUSY_TIMEOUT_MS / 1000,
        )
        if not read_only:
            for pragma in WRITER_PRAGMAS:
                connection.execute(pragma).fetchall()
    except (sqlite3.Error, OSError, ValueError) as exc:
        if connection is not None:
            connection.close()
        raise LocalError("Cannot open local sequence index.", details=str(exc)) from exc
    return connection


@contextmanager
def cancellable(connection: sqlite3.Connection, cancel: Cancellation) -> Iterator[None]:
    """Interrupt long SQLite statements on cancellation and restore the connection on exit."""
    connection.set_progress_handler(lambda: int(cancel.cancelled), PROGRESS_INTERVAL)
    try:
        yield
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
            cancel.check()
        raise
    finally:
        connection.set_progress_handler(None, 0)


def _index_error(exc: sqlite3.Error) -> LocalError:
    return LocalError(f"Local index: {exc}")


def _open_input(path: Path):
    # Opening a named pipe as a regular input file must not block the worker.
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        status = os.fstat(descriptor)
        if stat.S_ISDIR(status.st_mode):
            raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), path)
        if not stat.S_ISREG(status.st_mode):
            raise OSError(errno.EINVAL, "Choose a regular text file", path)
        return os.fdopen(descriptor, "rb", buffering=READ_CHUNK)
    except BaseException:
        os.close(descriptor)
        raise


class Lines:
    """Iterator over the lines of a UTF-8 file with memory bounded by the longest line
    (``reference Support.swift:110-156``).

    Lines end at LF only; one trailing CR is removed from each line; a final line without LF
    is returned; an empty file yields nothing. The shared line reader preserves BOMs.
    Invalid UTF-8 on a final unterminated line has its own import diagnostic.
    """

    def __init__(self, path: Path, cancel: Cancellation | None = None):
        self._cancel = cancel
        self._handle = None
        self._handle = _open_input(path)
        self.identity = _file_identity(os.fstat(self._handle.fileno()))

    def __iter__(self) -> Iterator[str]:
        return self

    def __next__(self) -> str:
        if self._handle is None:
            raise StopIteration
        try:
            if self._cancel is not None:
                self._cancel.check()
            line = self._handle.readline(READ_CHUNK)
            if not line:
                raise StopIteration
            if len(line) == READ_CHUNK and not line.endswith(b"\n"):
                pieces = [line]
                while len(line) == READ_CHUNK and not line.endswith(b"\n"):
                    if self._cancel is not None:
                        self._cancel.check()
                    line = self._handle.readline(READ_CHUNK)
                    pieces.append(line)
                line = b"".join(pieces)
            try:
                return line.removesuffix(b"\n").removesuffix(b"\r").decode("utf-8")
            except UnicodeDecodeError as exc:
                message = (
                    "Input is not valid UTF-8 text. Export it as UTF-8 FASTA or GenBank."
                    if line.endswith(b"\n") else "Input is not UTF-8 text."
                )
                raise LocalError(message) from exc
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            handle.close()

    def __del__(self) -> None:
        self.close()


class TextWriter:
    """Write UTF-8 text to a file opened in place
    (``reference Support.swift:158-174``).

    Opens with ``O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW | O_CLOEXEC`` and mode 0600.
    A new import uses ``exclusive=True`` to require a fresh file with ``O_EXCL``. The
    inode of an existing file is kept (a recorded partial export stays the recorded file); a
    symbolic link is refused. Failure raises ``LocalError("Cannot create <name>. Check free
    space and permissions.")``. Output is held in memory up to ``WRITE_BUFFER`` bytes; a write
    that the file system refuses raises ``LocalError("Cannot write <name>: <reason>. Check
    free space and permissions.")`` with the ``OSError`` as its cause.
    """

    def __init__(self, path: Path, *, exclusive: bool = False):
        self._name = Path(path).name
        self._buffer = bytearray()
        self._written = 0
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
        flags |= os.O_EXCL if exclusive else os.O_TRUNC
        try:
            self._descriptor: int | None = os.open(path, flags, 0o600)
        except (OSError, ValueError) as exc:
            self._descriptor = None
            raise LocalError(
                f"Cannot create {self._name}. Check free space and permissions.", details=str(exc)
            ) from exc

    def write(self, text: str) -> None:
        """Append ``text`` encoded as UTF-8. Writes are unbuffered or flushed before
        ``offset`` is read."""
        self.write_bytes(text.encode("utf-8"))

    def write_bytes(self, data: bytes) -> None:
        if self._descriptor is None:
            raise LocalError(f"Cannot write {self._name}: the file is closed.")
        self._buffer += data
        if len(self._buffer) >= WRITE_BUFFER:
            self.flush()

    def flush(self) -> None:
        """Hand every buffered byte to the operating system (no ``fsync``)."""
        if self._descriptor is None or not self._buffer:
            return
        buffer, self._buffer = self._buffer, bytearray()
        view = memoryview(buffer)
        done = 0
        try:
            while done < len(view):
                written = os.write(self._descriptor, view[done:])
                if not written:
                    raise OSError(errno.EIO, "zero-byte write")
                done += written
        except OSError as exc:
            self.close()
            reason = exc.strerror or str(exc)
            raise LocalError(
                f"Cannot write {self._name}: {reason}. Check free space and permissions.",
                details=str(exc),
            ) from exc
        finally:
            self._written += done
            view.release()

    @property
    def offset(self) -> int:
        """Bytes written so far (the file position)."""
        self.flush()
        return self._written

    def finish(self) -> None:
        """Flush, ``fsync`` and close. Idempotent ``close`` without sync is ``close()``."""
        if self._descriptor is None:
            return
        try:
            self.flush()
            try:
                os.fsync(self._descriptor)
            except OSError as exc:
                raise LocalError(
                    f"Cannot write {self._name}: {exc.strerror or exc}. Check free space and "
                    "permissions.",
                    details=str(exc),
                ) from exc
        finally:
            self.close()

    def close(self) -> None:
        descriptor, self._descriptor = self._descriptor, None
        self._buffer.clear()
        if descriptor is not None:
            os.close(descriptor)

    def __del__(self) -> None:
        self.close()


class SequenceWriter:
    """Create the canonical files of one collection
    (``reference Sequences.swift:53-104``).

    The constructor creates ``directory`` (``workspace.ensure_directory``), opens
    ``sequences.fa`` with ``TextWriter`` and ``sequences.sqlite`` with ``connect``, creates
    ``seq`` and begins one immediate transaction that ``finish`` commits.
    """

    molecule: Molecule
    count: int  # sequences appended so far
    total: int  # sum of their byte lengths

    def __init__(self, directory: Path, molecule: Molecule):
        self.molecule = molecule
        self.count = 0
        self.total = 0
        self._position = 0  # bytes handed to the FASTA file so far
        self._file: TextWriter | None = None
        self._index: sqlite3.Connection | None = None
        directory = Path(directory)
        ensure_directory(directory)
        if os.path.lexists(directory / MANIFEST_NAME):
            raise LocalError("The import destination already contains a saved item.")
        try:
            self._file = TextWriter(directory / FASTA_NAME, exclusive=True)
            # Never open an old index (including a hard-linked source) for writing.
            try:
                flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
                os.close(os.open(directory / INDEX_NAME, flags, 0o600))
            except OSError as exc:
                raise LocalError("Cannot create local sequence index.", details=str(exc)) from exc
            self._index = connect(directory / INDEX_NAME)
            try:
                self._index.execute(SEQ_SCHEMA)
                self._index.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise _index_error(exc) from exc
        except BaseException:
            self.close()
            raise

    def append(
        self,
        name: str,
        sequence: str,
        provenance: Provenance,
        trust_translation: bool = False,
    ) -> None:
        """Append one sequence under the next ``kb<N>`` identifier.

        Fails for an empty sequence and for a name holding a newline character or NUL
        (``models.is_single_line``). Without ``trust_translation`` every code point must be
        ASCII and in the molecule's alphabet (either case; the text is stored as given), else
        the error names the record, the symbol (``textrules.debug_description``), its 1-based
        position and the selected type. With ``trust_translation`` only NUL and ``>`` are
        refused as delimiters. ``length`` and ``total`` count UTF-8 bytes.
        """
        if self._file is None or self._index is None:
            raise LocalError("Local index: the sequence writer is closed.")
        if not sequence:
            raise LocalError("Sequence is empty.")
        if not is_single_line(name):
            raise LocalError("Sequence names must be single-line text.")
        if not trust_translation:
            invalid = first_incompatible(sequence, self.molecule)
            if invalid >= 0:
                raise LocalError(
                    f"Record {name}: incompatible symbol {debug_description(sequence[invalid])} "
                    f"near sequence position {invalid + 1} for selected {self.molecule.value} "
                    "type. Check the selected type and source sequence."
                )
        elif "\0" in sequence or sequence.startswith(">") or find_character(sequence, ">") >= 0:
            # A leading '>' byte starts a FASTA header even if followed by a combining mark.
            raise LocalError(
                "Supplied translation contains a FASTA delimiter or NUL. Correct its text "
                "formatting."
            )
        ordinal = self.count + 1
        identifier = sequence_id(ordinal)
        try:
            residues = sequence.encode("utf-8")
            header = f">{identifier} {name}\n".encode()
        except UnicodeEncodeError as exc:
            raise LocalError("Input is not UTF-8 text.") from exc
        offset = self._position + len(header)
        self._file.write_bytes(header)
        self._file.write_bytes(residues)
        self._file.write_bytes(b"\n")
        self._position = offset + len(residues) + 1
        row = (
            identifier, ordinal, name, len(residues), offset, provenance.encode(),
        )
        try:
            self._index.execute("INSERT INTO seq VALUES (?,?,?,?,?,?)", row)
        except sqlite3.Error as exc:
            raise _index_error(exc) from exc
        self.count = ordinal
        self.total += len(residues)

    def finish(self) -> None:
        """Commit the index, then sync and close the FASTA file. The index connection is
        closed too."""
        if self._file is None or self._index is None:
            raise LocalError("Local index: the sequence writer is closed.")
        try:
            try:
                self._index.execute("COMMIT")
            except sqlite3.Error as exc:
                raise _index_error(exc) from exc
            self._file.finish()
        finally:
            self.close()

    def close(self) -> None:
        """Release both files without committing (used after a failed import)."""
        file, self._file = self._file, None
        index, self._index = self._index, None
        if file is not None:
            file.close()
        if index is not None:
            index.close()


class SequenceReader:
    """Read-only access to one dataset's canonical sequences
    (``reference Sequences.swift:106-154``). Usable as a context manager; not shared
    between threads."""

    def __init__(self, dataset: Dataset):
        self._index: sqlite3.Connection | None = None
        self._fasta = None
        index = connect(dataset.index, read_only=True)
        try:
            self._fasta = open(dataset.fasta, "rb", buffering=0)
        except OSError as exc:
            index.close()
            raise LocalError(
                "The saved canonical sequence is incomplete. Reimport this item.",
                details=str(exc),
            ) from exc
        self._index = index

    def _rows(self, sql: str, parameters: tuple, metadata: bool = False) -> Iterator[SequenceInfo]:
        if self._index is None:
            raise LocalError("Local index: the sequence reader is closed.")
        try:
            for row in self._index.execute(sql, parameters):
                provenance = Provenance.decode(row[5]) if metadata else None
                yield SequenceInfo(row[0], row[1], row[2], row[3], row[4], provenance)
        except sqlite3.Error as exc:
            raise _index_error(exc) from exc

    def info(self, id: str, metadata: bool = False) -> SequenceInfo:
        """The row for ``id`` after ``models.strip_local_prefix``; ``provenance`` is decoded
        only when ``metadata``. An unknown id raises ``NotFound("Result refers to an unknown
        local sequence ID: <id>")``."""
        normalized = strip_local_prefix(id)
        columns = _ROW + (",provenance" if metadata else "")
        rows = self._rows(f"SELECT {columns} FROM seq WHERE id=?", (normalized,), metadata)
        found = next(rows, None)
        if found is None:
            raise NotFound(f"Result refers to an unknown local sequence ID: {normalized}")
        return found

    def page(self, offset: int = 0, limit: int = 100, filter: str = "") -> list[SequenceInfo]:
        """Rows in ordinal order whose name contains ``filter`` case-insensitively
        (``instr(lower(name), lower(?)) > 0``, so ASCII-only case folding); no provenance."""
        sql = f"SELECT {_ROW} FROM seq WHERE {_NAME_FILTER} ORDER BY ordinal LIMIT ? OFFSET ?"
        return list(self._rows(sql, (_filter_text(filter), limit, offset)))

    def count(self, filter: str = "") -> int:
        """Number of rows ``page`` would return over all offsets. Not in the reference: the
        route layer needs totals for filtered pages."""
        if self._index is None:
            raise LocalError("Local index: the sequence reader is closed.")
        sql = f"SELECT count(*) FROM seq WHERE {_NAME_FILTER}"
        try:
            return self._index.execute(sql, (_filter_text(filter),)).fetchone()[0]
        except sqlite3.Error as exc:
            raise _index_error(exc) from exc

    def each(self) -> Iterator[SequenceInfo]:
        """Every row in ordinal order, streamed; no provenance."""
        return self._rows(f"SELECT {_ROW} FROM seq ORDER BY ordinal", ())

    def sequence(self, info: SequenceInfo, *, limit: int | None = None) -> str:
        """The complete sequence: ``info.length`` bytes at ``info.offset`` decoded as UTF-8.
        With a character limit, read at most four bytes per requested character.
        A short read or invalid UTF-8 raises ``LocalError("The saved canonical sequence is
        incomplete. Reimport this item.")``."""
        if self._fasta is None:
            raise LocalError("Local index: the sequence reader is closed.")
        try:
            descriptor = self._fasta.fileno()
            if info.offset < 0 or info.length < 0:
                raise ValueError("invalid byte range")
            if info.length > READ_CHUNK and (
                info.offset + info.length > os.fstat(descriptor).st_size
            ):
                raise ValueError("invalid byte range")
            size = info.length if limit is None else min(info.length, 4 * limit)
            data = os.pread(descriptor, size, info.offset)
            while 0 < len(data) < size:
                more = os.pread(descriptor, size - len(data), info.offset + len(data))
                if not more:
                    break
                data += more
            if len(data) != size:
                raise ValueError("short read")
            if size < info.length:
                return codecs.getincrementaldecoder("utf-8")().decode(data)[:limit]
            return data.decode("utf-8")[:limit]
        except (OSError, OverflowError, ValueError) as exc:
            raise LocalError(
                "The saved canonical sequence is incomplete. Reimport this item.",
                details=str(exc),
            ) from exc

    def close(self) -> None:
        index, self._index = self._index, None
        fasta, self._fasta = self._fasta, None
        if index is not None:
            index.close()
        if fasta is not None:
            fasta.close()

    def __enter__(self) -> SequenceReader:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def __del__(self) -> None:
        self.close()


@contextmanager
def blast_input(dataset: Dataset, directory: Path, cancel: Cancellation) -> Iterator[Path]:
    """Expose ambiguous IDs and redundant deflines as single BLAST local records.

    Normal inputs use the canonical file directly. For an affected collection, stream a
    temporary engine input beside the operation. This also covers existing Library items
    without altering canonical bytes, index offsets, or original provenance.
    """
    if dataset.manifest.sequence_count < 100_000:
        with closing(connect(dataset.index, read_only=True)) as db, cancellable(db, cancel):
            redundant = db.execute("SELECT 1 FROM seq WHERE instr(name,char(1)) LIMIT 1").fetchone()
        if not redundant:
            yield dataset.fasta
            return
    with tempfile.NamedTemporaryFile(dir=directory, suffix=".fa") as output:
        with dataset.fasta.open("rb") as source:
            line_start = True
            header = False
            while chunk := source.readline(READ_CHUNK):
                cancel.check()
                if line_start:
                    header = chunk.startswith(b">")
                    if header:
                        output.write(b">lcl|")
                        chunk = chunk[1:]
                output.write(chunk.replace(b"\x01", b" | ") if header else chunk)
                line_start = chunk.endswith(b"\n")
        output.flush()
        yield Path(output.name)


def _filter_text(filter: str) -> str:
    # The reference binds C strings, so a filter ends at its first NUL.
    return filter.partition("\0")[0]


def _unreadable(path: Path, exc: OSError) -> str:
    """One sentence for a source file the operating system refused."""
    name = path.name
    if exc.errno == errno.ENOENT:
        return f"The file “{name}” couldn’t be opened because there is no such file."
    if exc.errno in (errno.EACCES, errno.EPERM):
        return (
            f"The file “{name}” couldn’t be opened because you don’t have permission to view it."
        )
    if exc.errno == errno.EISDIR:
        return f"“{name}” is a folder. Choose FASTA or GenBank files."
    return f"The file “{name}” couldn’t be read: {exc.strerror or exc}."


def _file_identity(status: os.stat_result) -> tuple[int, int, int, int]:
    return status.st_mtime_ns, status.st_size, status.st_dev, status.st_ino


def _parse_contents(lines, source, allow_raw, writer, template, cancel) -> bool:
    """Dispatch the first content line, with the same BOM and comment rules for previews."""
    lines = (line.removeprefix(BYTE_ORDER_MARK) for line in lines)
    for index, line in enumerate(lines):
        if index == 0:
            line = line.removeprefix(BYTE_ORDER_MARK)
        first = drop_leading_whitespace(line)
        if first and not has_prefix(first, ";"):
            break
    else:
        raise LocalError("The input is empty.")
    if has_prefix(first, "LOCUS") and not allow_raw:
        parse_genbank(lines, first, source, writer, template, cancel)
        return True
    parse_fasta(lines, first, source, allow_raw, writer, cancel)
    return False


PREVIEW_BYTES = 8 * 1024 * 1024
PREVIEW_LIMIT_MESSAGE = "Name preview stopped at 8 MiB. Import reads the complete input."


class _PreviewComplete(Exception):
    pass


class _PreviewLimit(Exception):
    pass


def preview_names(input, molecule, template, cancel) -> tuple[list[str], bool]:
    """Use the import parsers with a name-only writer and a shared scan budget."""
    names = []
    remaining = PREVIEW_BYTES

    class Names:
        def append(self, name, sequence, provenance, trust_translation=False):
            if not is_single_line(name):
                raise LocalError("Sequence names must be single-line text.")
            names.append(name)
            if len(names) == PREVIEW_NAMES:
                raise _PreviewComplete

    writer = Names()
    writer.molecule = molecule

    def lines(handle):
        nonlocal remaining
        while True:
            cancel.check()
            raw = handle.readline(remaining + 1)
            if not raw:
                return
            remaining -= len(raw)
            if remaining < 0:
                raise _PreviewLimit
            try:
                yield raw.removesuffix(b"\n").removesuffix(b"\r").decode()
            except UnicodeDecodeError as exc:
                raise LocalError("Input is not valid UTF-8 text.") from exc

    template.validate(molecule)
    try:
        if isinstance(input, PasteInput):
            # Even a single unterminated line is bounded. A later invalid byte must not
            # make an already complete preview fail.
            prefix = input.text[:PREVIEW_BYTES + 1].encode("utf-8", errors="surrogatepass")
            with io.BytesIO(prefix) as handle:
                _parse_contents(lines(handle), PASTE_SOURCE, True, writer, template, cancel)
        else:
            for path in input.paths:
                try:
                    with _open_input(path) as handle:
                        _parse_contents(lines(handle), path.name, False, writer, template, cancel)
                except OSError as exc:
                    raise LocalError(_unreadable(path, exc), details=str(exc)) from exc
    except _PreviewComplete:
        pass
    except _PreviewLimit:
        return names, True
    return names, False


def import_input(
    input: FilesInput | PasteInput,
    molecule: Molecule,
    role: Role,
    template: NameTemplate,
    directory: Path,
    cancel: Cancellation,
    retain_genbank: Callable[[Path, Path], None] | None = None,
) -> Dataset:
    """Import one collection into ``directory`` and return its staged dataset
    (``reference Sequences.swift:156-244``).

    The template is validated first. Each file is read with ``Lines``; the first content line
    (after one leading BOM and leading whitespace, skipping blank and ``;`` lines) selects
    GenBank (it starts with ``LOCUS`` and the input is a file) or FASTA; a file with no
    content line fails with "The input is empty.". Pasted text is written to
    ``directory/paste.input``, parsed with raw input allowed and removed afterwards; its
    source is ``Pasted input``. A file's source is its base name.

    A file's size, modification time and identity (device and inode) are compared before and
    after reading; a change fails the import. For a database role and a GenBank file,
    ``retain_genbank(source_path, directory/annotations/source-<k>.gbk.gz)`` is called after
    parsing, ``k`` being the 0-based position of the file among the inputs; the callback
    writes the compressed copy.

    Any failure in a file is reported as ``Could not import <name>: <reason> No item was
    imported.`` (cancellation passes through unchanged). Zero sequences overall fails. On
    success the writer is finished and ``manifest.json`` written with a new id, the joined
    sources as provisional name, ``utc_now()``, the counts, the sources and the template.

    The importer never removes ``directory`` on failure; the owning workspace is discarded by
    the caller. A ``SavedInput`` is not accepted here (the Library resolves it).
    """
    template.validate(molecule)
    cancel.check()
    directory = Path(directory)
    writer = SequenceWriter(directory, molecule)
    sources: list[str] = []

    def parse(path: Path, allow_raw: bool, source: str) -> None:
        cancel.check()
        before = _file_identity(path.stat())
        source_lines = Lines(path, cancel)
        try:
            if source_lines.identity != before:
                raise LocalError(_SOURCE_CHANGED)
            genbank = _parse_contents(source_lines, source, allow_raw, writer, template, cancel)
            if genbank and role is Role.DATABASE and retain_genbank is not None:
                annotations = directory / ANNOTATIONS_NAME
                ensure_directory(annotations)
                target = annotations / f"source-{len(sources)}.gbk.gz"
                if os.path.lexists(target):
                    raise LocalError("The import destination already contains this annotation.")
                try:
                    retain_genbank(path, target)
                except OSError as exc:
                    raise LocalError(
                        "The GenBank source could not be retained: "
                        f"{exc.strerror or exc}.",
                        details=str(exc),
                    ) from exc
        finally:
            source_lines.close()
        try:
            after = _file_identity(path.stat())
        except FileNotFoundError as exc:
            raise LocalError(_SOURCE_CHANGED) from exc
        if after != before:
            raise LocalError(_SOURCE_CHANGED)
        sources.append(source)

    try:
        if isinstance(input, FilesInput):
            if not input.paths:
                raise LocalError("Choose at least one FASTA or GenBank file.")
            for path in input.paths:
                path = Path(path)
                try:
                    try:
                        parse(path, allow_raw=False, source=path.name)
                    except OSError as exc:
                        raise LocalError(_unreadable(path, exc), details=str(exc)) from exc
                except LocalError as exc:
                    raise LocalError(
                        f"Could not import {path.name}: {exc.message} No item was imported.",
                        details=exc.details,
                    ) from exc
        elif isinstance(input, PasteInput):
            paste = directory / PASTE_NAME
            pasted = TextWriter(paste, exclusive=True)
            parsed = False
            try:
                try:
                    # A lone surrogate cannot be encoded; written as it is, the line reader
                    # reports the text as not UTF-8.
                    pasted.write_bytes(input.text.encode("utf-8", errors="surrogatepass"))
                    pasted.flush()
                finally:
                    pasted.close()
                try:
                    parse(paste, allow_raw=True, source=PASTE_SOURCE)
                    parsed = True
                except OSError as exc:
                    raise LocalError(
                        "The pasted input could not be read.", details=str(exc)
                    ) from exc
            finally:
                try:
                    paste.unlink(missing_ok=True)
                except OSError as exc:
                    # A failed parse already makes the owning workspace disposable.
                    if parsed:
                        raise LocalError(
                            "The temporary pasted input could not be removed.", details=str(exc)
                        ) from exc
        else:
            raise LocalError("Saved input must be resolved through the Library.")
        if writer.count == 0:
            raise LocalError(
                "No usable records were found. Protein GenBank imports require CDS features."
            )
        cancel.check()
        writer.finish()
    finally:
        writer.close()
    manifest = Manifest(
        id=new_uuid(),
        name=", ".join(sources),
        role=role,
        molecule=molecule,
        created=utc_now(),
        sequence_count=writer.count,
        total_length=writer.total,
        sources=tuple(sources),
        template=template,
    )
    try:
        manifest.write(directory)
    except (OSError, UnicodeError) as exc:
        raise LocalError("Cannot write the imported item's manifest.", details=str(exc)) from exc
    return Dataset(directory=directory, manifest=manifest)
